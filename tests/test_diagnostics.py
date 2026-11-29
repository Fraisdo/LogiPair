from __future__ import annotations

import json
import logging
from zipfile import ZipFile

from logipair.diagnostics import DiagnosticLogHandler, export_diagnostics


def test_diagnostic_archive_contains_current_and_rotated_logs(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    handler = DiagnosticLogHandler(logs / "logipair.log", maxBytes=30, backupCount=4, encoding="utf-8")
    try:
        for message in ("Rotated record", "Most recent record"):
            handler.handle(logging.LogRecord("test", logging.INFO, __file__, 1, message, (), None))
        status = {"app_version": "1.1.0", "pair": "PAIR_READY"}
        destination = export_diagnostics(tmp_path, status)
    finally:
        handler.close()
    assert destination.parent == tmp_path / "diagnostics"
    with ZipFile(destination) as archive:
        assert json.loads(archive.read("status.json")) == status
        assert b"Most recent record" in archive.read("logs/logipair.log")
        assert b"Rotated record" in archive.read("logs/logipair.log.1")
