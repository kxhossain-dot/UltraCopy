# UltraCopy

A fast, safe file copier with a clean desktop UI: parallel copying, pause/resume,
skip, restart, live throughput graph, light/dark theme and checksum verification.

## Features
- Parallel workers ("Turbo") for many-file jobs
- Every file is copied to `name.ucpart`, fsynced, **verified with BLAKE2b**, then atomically renamed
- Pause, resume, skip current file, cancel, restart; no partial files are left behind
- Retries with backoff; failed files are listed under **Unfold** and the job continues
- Conflict policies in the engine: overwrite, skip, rename
- Copying a folder into its own subfolder is handled safely
- Rotating log at `~/.ultracopy/ultracopy.log`

## Run
```bash
pip install -e .
ultracopy                 # or: python -m ultracopy [source] [destination]
```

## Develop
```bash
pip install -e ".[dev]"
pytest -q && ruff check .
```

## Build a Windows .exe
```bash
pyinstaller --noconsole --onefile --name UltraCopy ultracopy/__main__.py
```
Pushing a tag like `v1.0.0` builds and attaches `UltraCopy.exe` to a GitHub Release.

## Layout
- `ultracopy/engine.py` GUI-free, tested copy engine
- `ultracopy/app.py` PySide6 interface
- `tests/` pytest suite, run on Windows, Linux and macOS in CI

## Limits
Speeds depend on your drive and OS; the app reports measured throughput only.
Symlinks are skipped. Very long Windows paths (>260 chars) need long-path support enabled.

## License
MIT
