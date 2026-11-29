from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

_LOG_LOCK = threading.Lock()


class DiagnosticLogHandler(RotatingFileHandler):
    def emit(self, record) -> None:
        with _LOG_LOCK:
            super().emit(record)


def export_diagnostics(data_dir: Path, status: dict) -> Path:
    """Save a consistent set of rotating logs and the tray's latest status."""
    exports = data_dir / "diagnostics"
    exports.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    destination = exports / f"LogiPair-diagnostics-{timestamp}-{uuid.uuid4().hex[:8]}.zip"
    temporary = destination.with_suffix(".tmp")
    try:
        with ZipFile(temporary, "x", compression=ZIP_DEFLATED) as archive:
            archive.writestr("status.json", json.dumps(status, indent=2, sort_keys=True))
            with _LOG_LOCK:
                for suffix in ("", ".1", ".2", ".3", ".4"):
                    log_file = data_dir / "logs" / f"logipair.log{suffix}"
                    if log_file.is_file():
                        archive.write(log_file, f"logs/{log_file.name}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
