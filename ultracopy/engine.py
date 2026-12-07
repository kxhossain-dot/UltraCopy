"""Thread-safe copy engine. No GUI dependencies, fully unit-testable.

Safety features: atomic writes (.ucpart -> os.replace), fsync, BLAKE2b
verification, retries with backoff, pause/resume/skip/cancel, and protection
against copying a folder into itself.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

log = logging.getLogger("ultracopy")
CHUNK = 4 * 1024 * 1024
PART_SUFFIX = ".ucpart"


class State(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"


class _Cancelled(Exception):
    pass


class _Skipped(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    state: State
    files_total: int
    files_processed: int
    bytes_total: int
    bytes_done: int
    current_name: str
    current_size: int
    current_done: int
    speed: float
    peak: float
    skipped: int
    errors: tuple
    elapsed: float

    @property
    def fraction(self) -> float:
        if self.bytes_total <= 0:
            return 1.0 if self.state == State.DONE else 0.0
        return min(1.0, self.bytes_done / self.bytes_total)

    @property
    def current_fraction(self) -> float:
        if self.current_size <= 0:
            return 1.0 if self.current_name else 0.0
        return min(1.0, self.current_done / self.current_size)


class _Item:
    __slots__ = ("done", "dst", "size", "skip", "src")

    def __init__(self, src: Path, dst: Path, size: int):
        self.src, self.dst, self.size = src, dst, size
        self.done = 0
        self.skip = threading.Event()


class CopyJob:
    """Copy a file or folder. conflict: 'overwrite' | 'skip' | 'rename'."""

    def __init__(self, source, dest, *, workers: int = 4, verify: bool = True,
                 conflict: str = "overwrite", chunk: int = CHUNK, retries: int = 3):
        if conflict not in ("overwrite", "skip", "rename"):
            raise ValueError(f"bad conflict policy: {conflict}")
        self.source, self.dest = Path(source), Path(dest)
        self.workers = max(1, int(workers))
        self.verify, self.conflict = verify, conflict
        self.chunk, self.retries = max(64 * 1024, chunk), max(1, retries)
        self._lock = threading.Lock()
        self._run = threading.Event()
        self._run.set()
        self._cancel = threading.Event()
        self._items: list[_Item] = []
        self._samples: deque = deque(maxlen=64)
        self._thread: threading.Thread | None = None
        self._current: _Item | None = None
        self._state = State.IDLE
        self._t0 = self._t_end = 0.0
        self._peak = 0.0
        self._bytes_total = self._bytes_done = 0
        self._processed = self._skipped = 0
        self._errors: list[tuple[str, str]] = []

    # ---- control -------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            raise RuntimeError("job already running")
        if not self.source.exists():
            raise FileNotFoundError(f"Source not found: {self.source}")
        if self.source.resolve() == self.dest.resolve():
            raise ValueError("Source and destination are the same")
        self._state = State.RUNNING
        self._thread = threading.Thread(target=self._main, name="ultracopy-main", daemon=True)
        self._thread.start()

    def pause(self) -> None:
        with self._lock:
            if self._state == State.RUNNING:
                self._state = State.PAUSED
                self._run.clear()

    def resume(self) -> None:
        with self._lock:
            if self._state == State.PAUSED:
                self._state = State.RUNNING
                self._run.set()

    def skip_current(self) -> None:
        item = self._current
        if item:
            item.skip.set()

    def cancel(self) -> None:
        self._cancel.set()
        self._run.set()

    def join(self, timeout: float | None = None) -> bool:
        if self._thread:
            self._thread.join(timeout)
            return not self._thread.is_alive()
        return True

    @property
    def active(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ---- state ---------------------------------------------------------
    def snapshot(self) -> Snapshot:
        with self._lock:
            now = time.monotonic()
            speed = 0.0
            if self._state == State.RUNNING and len(self._samples) >= 2:
                recent = [s for s in self._samples if now - s[0] <= 2.0]
                if len(recent) >= 2 and recent[-1][0] > recent[0][0] and now - recent[-1][0] < 1.0:
                    speed = (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0])
            self._peak = max(self._peak, speed)
            cur = self._current
            end = self._t_end or now
            return Snapshot(
                self._state, len(self._items), self._processed, self._bytes_total,
                self._bytes_done, cur.src.name if cur else "", cur.size if cur else 0,
                cur.done if cur else 0, speed, self._peak, self._skipped,
                tuple(self._errors), (end - self._t0) if self._t0 else 0.0)

    # ---- internals -----------------------------------------------------
    def _main(self) -> None:
        self._t0 = time.monotonic()
        try:
            self._scan()
            self.dest.mkdir(parents=True, exist_ok=True)
            with ThreadPoolExecutor(self.workers, thread_name_prefix="ultracopy") as ex:
                for f in [ex.submit(self._do, i) for i in self._items]:
                    f.result()
            final = (State.CANCELLED if self._cancel.is_set()
                     else State.FAILED if self._errors else State.DONE)
        except Exception as e:  # pragma: no cover - defensive
            log.exception("job crashed")
            self._errors.append((str(self.source), str(e)))
            final = State.FAILED
        with self._lock:
            self._t_end = time.monotonic()
            self._state = final
        log.info("job finished: %s (%d errors)", final.value, len(self._errors))

    def _inside_dest(self, p: Path) -> bool:
        try:
            return p.resolve() == self.dest.resolve()
        except OSError:
            return False

    def _scan(self) -> None:
        items: list[_Item] = []
        if self.source.is_file():
            pairs = [(self.source, self.dest / self.source.name)]
        else:
            base = self.dest / (self.source.name or "root")
            pairs = []
            for dp, dn, fn in os.walk(self.source, onerror=lambda e: self._fail(e.filename, e)):
                dn[:] = [d for d in dn if not self._inside_dest(Path(dp) / d)]
                for f in fn:
                    s = Path(dp) / f
                    pairs.append((s, base / s.relative_to(self.source)))
        for s, d in pairs:
            try:
                if s.is_symlink() or not s.is_file():
                    continue
                items.append(_Item(s, d, s.stat().st_size))
            except OSError as e:
                self._fail(s, e)
        with self._lock:
            self._items = items
            self._bytes_total = sum(i.size for i in items)

    def _fail(self, path, exc) -> None:
        log.warning("%s: %s", path, exc)
        with self._lock:
            self._errors.append((str(path), str(exc)))

    def _forfeit(self, item: _Item) -> None:
        """Remove an unfinished item from the totals so progress can still reach 100%."""
        with self._lock:
            self._bytes_done -= item.done
            self._bytes_total -= item.size
            item.done = 0

    def _target(self, item: _Item) -> Path | None:
        if not item.dst.exists():
            return item.dst
        if self.conflict == "skip":
            return None
        if self.conflict == "rename":
            n = 1
            while True:
                cand = item.dst.with_name(f"{item.dst.stem} ({n}){item.dst.suffix}")
                if not cand.exists():
                    return cand
                n += 1
        return item.dst

    def _do(self, item: _Item) -> None:
        if self._cancel.is_set():
            return
        self._current = item
        try:
            target = self._target(item)
            if target is None:
                self._forfeit(item)
                with self._lock:
                    self._skipped += 1
                return
            for attempt in range(1, self.retries + 1):
                try:
                    self._copy(item, target)
                    return
                except _Cancelled:
                    return
                except _Skipped:
                    self._forfeit(item)
                    with self._lock:
                        self._skipped += 1
                    return
                except OSError as e:
                    with self._lock:
                        self._bytes_done -= item.done
                        item.done = 0
                    log.warning("attempt %d/%d failed for %s: %s", attempt, self.retries, item.src, e)
                    if attempt == self.retries:
                        self._fail(item.src, e)
                        self._forfeit(item)
                        return
                    time.sleep(0.25 * 2 ** (attempt - 1))
        finally:
            with self._lock:
                self._processed += 1

    def _gate(self, item: _Item) -> None:
        while True:
            if self._cancel.is_set():
                raise _Cancelled
            if item.skip.is_set():
                raise _Skipped
            if self._run.is_set():
                return
            self._run.wait(0.1)

    def _copy(self, item: _Item, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + PART_SUFFIX)
        h = hashlib.blake2b() if self.verify else None
        try:
            with open(item.src, "rb") as fi, open(tmp, "wb") as fo:
                while True:
                    self._gate(item)
                    buf = fi.read(self.chunk)
                    if not buf:
                        break
                    fo.write(buf)
                    if h:
                        h.update(buf)
                    with self._lock:
                        item.done += len(buf)
                        self._bytes_done += len(buf)
                        self._samples.append((time.monotonic(), self._bytes_done))
                fo.flush()
                os.fsync(fo.fileno())
            if h and self._digest(tmp) != h.hexdigest():
                raise OSError("verification failed: destination differs from source")
            try:
                shutil.copystat(item.src, tmp)
            except OSError:
                pass
            os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _digest(self, path: Path) -> str:
        h = hashlib.blake2b()
        with open(path, "rb") as f:
            while chunk := f.read(self.chunk):
                if self._cancel.is_set():
                    raise _Cancelled
                h.update(chunk)
        return h.hexdigest()
