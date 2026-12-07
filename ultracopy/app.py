"""PySide6 front-end for UltraCopy."""
from __future__ import annotations

import logging
import os
import sys
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .engine import CopyJob, Snapshot, State

THEMES = {
    "light": {"bg": "#eef3f9", "card": "#ffffff", "border": "#dbe3ee", "text": "#1f2937", "sub": "#6b7280",
                  "btn": "#ffffff", "track": "#e5ebf3", "accent": "#2563eb", "accent2": "#22d3ee"},
    "dark": {"bg": "#0f1722", "card": "#172231", "border": "#26364a", "text": "#e5edf7", "sub": "#8aa0b8",
                 "btn": "#1c2b3d", "track": "#223247", "accent": "#3b82f6", "accent2": "#22d3ee"},
}


def qss(t: dict) -> str:
    return f"""
    QWidget#root {{ background:{t['bg']}; }}
    QWidget {{ color:{t['text']}; font-family:'Segoe UI Variable','Segoe UI','Inter',sans-serif; font-size:13px; }}
    QFrame#card {{ background:{t['card']}; border:1px solid {t['border']}; border-radius:14px; }}
    QLabel {{ background:transparent; }}
    QLabel#sub {{ color:{t['sub']}; }}
    QLabel#big {{ font-size:30px; font-weight:600; }}
    QLabel#ok {{ color:{t['accent']}; font-weight:600; }}
    QLineEdit {{ background:{t['btn']}; border:1px solid {t['border']}; border-radius:7px; padding:5px 8px; }}
    QPlainTextEdit {{ background:{t['btn']}; border:1px solid {t['border']}; border-radius:10px; padding:6px; }}
    QPushButton {{ background:{t['btn']}; border:1px solid {t['border']}; border-radius:9px;
                   padding:9px 18px; font-weight:600; }}
    QPushButton:hover {{ border-color:{t['accent']}; }}
    QPushButton:disabled {{ color:{t['sub']}; background:transparent; }}
    QPushButton#turbo {{ border-radius:11px; padding:6px 14px; color:white; background:{t['accent']}; border:none; }}
    QPushButton#turbo:!checked {{ background:{t['btn']}; color:{t['sub']}; border:1px solid {t['border']}; }}
    QLabel#badge {{ background:{t['btn']}; border:1px solid {t['border']}; border-radius:11px;
                    padding:6px 14px; font-weight:600; }}
    QProgressBar {{ background:{t['track']}; border:1px solid {t['border']}; border-radius:9px;
                    min-height:18px; max-height:18px; text-align:center; color:white; font-weight:600; }}
    QProgressBar::chunk {{ border-radius:8px; background:qlineargradient(x1:0,y1:0,x2:1,y2:0,
                           stop:0 {t['accent']}, stop:1 {t['accent2']}); }}
    """


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


class Spark(QWidget):
    def __init__(self):
        super().__init__()
        self.data: deque = deque([0.0] * 90, maxlen=90)
        self.label = "Waiting to start"
        self.setMinimumHeight(70)

    def push(self, v: float) -> None:
        self.data.append(v)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        top = max(max(self.data), 1.0)
        step = w / (len(self.data) - 1)
        line = QPainterPath()
        for i, v in enumerate(self.data):
            x, y = i * step, h - 8 - (h - 26) * v / top
            line.moveTo(x, y) if i == 0 else line.lineTo(x, y)
        area = QPainterPath(line)
        area.lineTo(w, h)
        area.lineTo(0, h)
        p.fillPath(area, QColor(34, 211, 238, 60))
        p.setPen(QPen(QColor("#22d3ee"), 1.6))
        p.drawPath(line)
        p.setPen(QColor("#8aa0b8"))
        p.drawText(8, 14, self.label)


class Window(QWidget):
    NAMES: ClassVar[dict] = {State.RUNNING: "Copying", State.PAUSED: "Paused", State.DONE: "Completed",
             State.CANCELLED: "Cancelled", State.FAILED: "Finished with errors", State.IDLE: ""}

    def __init__(self, src: str = "", dst: str = ""):
        super().__init__()
        self.setObjectName("root")
        self.setWindowTitle("UltraCopy")
        self.resize(780, 580)
        self.job: CopyJob | None = None
        self.theme = "light"

        self.src, self.dst = QLineEdit(src), QLineEdit(dst)
        self.src.setPlaceholderText("File or folder to copy")
        self.dst.setPlaceholderText("Destination folder")
        b1, b2 = QPushButton("Browse"), QPushButton("Browse")
        b1.clicked.connect(lambda: self._browse(self.src))
        b2.clicked.connect(lambda: self._browse(self.dst))
        self.verify = QLabel("Verify: BLAKE2b")
        self.verify.setObjectName("badge")
        self.turbo = QPushButton()
        self.turbo.setObjectName("turbo")
        self.turbo.setCheckable(True)
        self.turbo.setChecked(True)
        self.turbo.toggled.connect(self._turbo_label)
        self.theme_btn = QPushButton("Dark")
        self.theme_btn.clicked.connect(self._toggle_theme)
        self._turbo_label()

        card1 = self._card()
        g = QGridLayout(card1)
        g.addWidget(QLabel("From:"), 0, 0)
        g.addWidget(self.src, 0, 1)
        g.addWidget(b1, 0, 2)
        g.addWidget(self.verify, 0, 3)
        g.addWidget(QLabel("To:"), 1, 0)
        g.addWidget(self.dst, 1, 1)
        g.addWidget(b2, 1, 2)
        g.addWidget(self.turbo, 1, 3)
        g.setColumnStretch(1, 1)

        self.l_files, self.l_total, self.l_state = QLabel("Ready"), QLabel(""), QLabel("")
        self.l_cur, self.l_cur_state = QLabel(""), QLabel("")
        self.l_state.setObjectName("ok")
        self.l_cur_state.setObjectName("ok")
        self.l_total.setObjectName("sub")
        self.l_cur.setObjectName("sub")
        self.bar, self.bar2 = self._bar(), self._bar()

        card2 = self._card()
        self.l_speed, self.l_peak = QLabel("0.00 MB/s"), QLabel("Peak: 0 MB/s")
        self.l_speed.setObjectName("big")
        self.l_peak.setObjectName("sub")
        self.spark = Spark()
        gl = QGridLayout(card2)
        gl.addWidget(QLabel("Throughput"), 0, 0)
        gl.addWidget(self.l_speed, 1, 0)
        gl.addWidget(self.l_peak, 2, 0)
        gl.addWidget(self.spark, 0, 1, 3, 1)
        gl.setColumnStretch(1, 1)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("No errors.")
        self.log_box.setMaximumHeight(110)
        self.log_box.hide()

        self.b_unfold, self.b_pause = QPushButton("Unfold"), QPushButton("Pause")
        self.b_skip, self.b_restart = QPushButton("Skip"), QPushButton("Restart")
        self.b_start, self.b_cancel = QPushButton("Start"), QPushButton("Cancel")
        self.b_unfold.clicked.connect(self._unfold)
        self.b_pause.clicked.connect(self._pause)
        self.b_skip.clicked.connect(lambda: self.job and self.job.skip_current())
        self.b_restart.clicked.connect(self._restart)
        self.b_start.clicked.connect(self._start)
        self.b_cancel.clicked.connect(lambda: self.job and self.job.cancel())

        row = QHBoxLayout()
        row.addWidget(self.b_unfold)
        row.addStretch()
        for b in (self.b_pause, self.b_skip, self.b_restart, self.b_cancel, self.b_start, self.theme_btn):
            row.addWidget(b)

        def line(a, b, c):
            r = QHBoxLayout()
            r.addWidget(a)
            r.addWidget(b)
            r.addStretch()
            r.addWidget(c)
            return r

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)
        lay.addWidget(card1)
        lay.addLayout(line(self.l_files, self.l_total, self.l_state))
        lay.addWidget(self.bar)
        lay.addLayout(line(self.l_cur, QLabel(""), self.l_cur_state))
        lay.addWidget(self.bar2)
        lay.addWidget(card2)
        lay.addWidget(self.log_box)
        lay.addLayout(row)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(100)
        self._apply_theme()
        self._tick()

    # ---- helpers -------------------------------------------------------
    @staticmethod
    def _card() -> QFrame:
        f = QFrame()
        f.setObjectName("card")
        return f

    @staticmethod
    def _bar() -> QProgressBar:
        b = QProgressBar()
        b.setRange(0, 1000)
        return b

    def _workers(self) -> int:
        return min(32, (os.cpu_count() or 4) * 2) if self.turbo.isChecked() else 2

    def _turbo_label(self) -> None:
        self.turbo.setText(f"Turbo: ON ({self._workers()}-Thread)" if self.turbo.isChecked() else "Turbo: OFF")

    def _apply_theme(self) -> None:
        self.setStyleSheet(qss(THEMES[self.theme]))
        self.theme_btn.setText("Light" if self.theme == "dark" else "Dark")

    def _toggle_theme(self) -> None:
        self.theme = "dark" if self.theme == "light" else "light"
        self._apply_theme()

    def _browse(self, edit: QLineEdit) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose folder", edit.text() or str(Path.home()))
        if d:
            edit.setText(d)

    def _unfold(self) -> None:
        show = not self.log_box.isVisible()
        self.log_box.setVisible(show)
        self.b_unfold.setText("Fold" if show else "Unfold")

    # ---- actions -------------------------------------------------------
    def _start(self) -> None:
        if self.job and self.job.active:
            return
        s, d = self.src.text().strip(), self.dst.text().strip()
        if not s or not d:
            QMessageBox.warning(self, "UltraCopy", "Choose both a source and a destination.")
            return
        try:
            self.job = CopyJob(s, d, workers=self._workers())
            self.job.start()
        except (OSError, ValueError) as e:
            QMessageBox.critical(self, "UltraCopy", str(e))
            self.job = None

    def _pause(self) -> None:
        if not self.job:
            return
        if self.job.snapshot().state == State.PAUSED:
            self.job.resume()
        else:
            self.job.pause()

    def _restart(self) -> None:
        if self.job:
            self.job.cancel()
            self.job.join(10)
        self._start()

    def _tick(self) -> None:
        j = self.job
        s: Snapshot | None = j.snapshot() if j else None
        active = bool(j and j.active)
        self.b_start.setEnabled(not active)
        self.b_pause.setEnabled(active)
        self.b_skip.setEnabled(active)
        self.b_cancel.setEnabled(active)
        self.b_restart.setEnabled(j is not None)
        if not s:
            return
        pct = s.fraction * 100
        self.bar.setValue(int(s.fraction * 1000))
        self.bar.setFormat(f"{pct:.0f} %")
        self.bar2.setValue(int(s.current_fraction * 1000))
        self.bar2.setFormat(f"{s.current_fraction * 100:.0f} %")
        self.l_files.setText(f"File {s.files_processed}/{s.files_total}")
        self.l_total.setText(f"Total: {fmt_bytes(s.bytes_done)} / {fmt_bytes(s.bytes_total)}")
        self.l_cur.setText(f"{s.current_name}  ({fmt_bytes(s.current_size)})" if s.current_name else "")
        name = self.NAMES[s.state]
        self.l_state.setText(f"{pct:.0f}%  {name}")
        self.l_cur_state.setText("Done" if s.state == State.DONE else "")
        self.l_speed.setText(f"{s.speed / 1048576:.2f} MB/s")
        self.l_peak.setText(f"Peak: {s.peak / 1048576:,.0f} MB/s    Skipped: {s.skipped}")
        self.b_pause.setText("Resume" if s.state == State.PAUSED else "Pause")
        self.spark.label = "Transfer verified & complete" if s.state == State.DONE else (name or "Waiting to start")
        if s.state != State.IDLE:
            self.spark.push(s.speed)
        self.setWindowTitle(f"{pct:.0f}% - {name or 'UltraCopy'} to {self.dst.text()}")
        if s.errors:
            self.log_box.setPlainText("\n".join(f"{p}: {m}" for p, m in s.errors))

    def closeEvent(self, e) -> None:
        if self.job and self.job.active:
            if QMessageBox.question(self, "UltraCopy", "A copy is in progress. Cancel and quit?") != QMessageBox.Yes:
                e.ignore()
                return
            self.job.cancel()
            self.job.join(10)
        e.accept()


def setup_logging() -> None:
    d = Path.home() / ".ultracopy"
    d.mkdir(exist_ok=True)
    h = RotatingFileHandler(d / "ultracopy.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
    log = logging.getLogger("ultracopy")
    log.addHandler(h)
    log.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    setup_logging()
    app = QApplication(sys.argv)
    app.setApplicationName("UltraCopy")
    app.setApplicationVersion(__version__)
    w = Window(*(argv + ["", ""])[:2])
    w.show()
    return app.exec()
