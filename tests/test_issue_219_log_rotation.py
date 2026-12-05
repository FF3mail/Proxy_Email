#!/usr/bin/env python3
"""Issue #219 (DEV-46) — logrotate-only rotation; WatchedFileHandler, no RotatingFileHandler."""

from __future__ import annotations

import importlib.util
import logging
import logging.handlers
import os
import signal
import tempfile
from pathlib import Path
from unittest import mock
import unittest

def _daemon_py_path() -> Path:
    return Path(__file__).resolve().parent.parent / 'mail-proxy-daemon.py'


def _load_daemon_module():
    name = f'_issue219_daemon_{os.getpid()}_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, _daemon_py_path())
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _LoggingStateRestore:
    """Save and restore stdlib logging state; clear handlers for isolated setup_logging."""

    def __init__(self) -> None:
        rl = logging.getLogger()
        self._prior_handlers = list(rl.handlers)
        self._prior_level = rl.level
        self._prior_mp_handlers = list(logging.getLogger('mail-proxy').handlers)
        self._prior_mp_propagate = logging.getLogger('mail-proxy').propagate

    def __enter__(self) -> _LoggingStateRestore:
        rl = logging.getLogger()
        for h in list(rl.handlers):
            rl.removeHandler(h)
        rl.setLevel(logging.WARNING)
        mp = logging.getLogger('mail-proxy')
        mp.handlers.clear()
        mp.propagate = True
        mp.setLevel(logging.NOTSET)
        mp.filters.clear()
        return self

    def __exit__(self, *args: object) -> None:
        rl = logging.getLogger()
        for h in list(rl.handlers):
            h.close()
            rl.removeHandler(h)
        rl.handlers[:] = self._prior_handlers
        rl.setLevel(self._prior_level)
        mp = logging.getLogger('mail-proxy')
        mp.handlers[:] = self._prior_mp_handlers
        mp.propagate = self._prior_mp_propagate
        mp.setLevel(logging.NOTSET)
        try:
            signal.signal(signal.SIGUSR1, signal.SIG_DFL)
        except (ValueError, OSError):
            pass


def _setup_logging_in_tempdir(mod, tmp: Path) -> tuple[logging.Logger, Path]:
    log_path = tmp / 'mail-proxy-daemon.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with mock.patch.object(mod, 'LOG_FILE', str(log_path)):
        with mock.patch('sys.stdout', new_callable=mock.MagicMock):
            mod.setup_logging()
    return logging.getLogger('mail-proxy'), log_path


class Issue219LogRotationTests(unittest.TestCase):
    def test_setup_logging_uses_watched_not_rotating(self) -> None:
        """WatchedFileHandler on stdlib logger; no RotatingFileHandler (DMN-13)."""
        mod = _load_daemon_module()
        with _LoggingStateRestore(), tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            _, log_path = _setup_logging_in_tempdir(mod, tmp)
            rl = logging.getLogger()
            file_handlers = [
                h for h in rl.handlers if isinstance(h, logging.FileHandler)
            ]
            self.assertEqual(len(file_handlers), 1)
            self.assertIsInstance(file_handlers[0], logging.handlers.WatchedFileHandler)
            self.assertNotIsInstance(
                file_handlers[0], logging.handlers.RotatingFileHandler
            )
            self.assertFalse(hasattr(file_handlers[0], 'maxBytes'))
            self.assertEqual(str(log_path), file_handlers[0].baseFilename)

    def test_large_write_does_not_create_rotating_backup_suffix(self) -> None:
        """Writes >10 MiB do not create .1 backup (builtin rotation disabled)."""
        mod = _load_daemon_module()
        with _LoggingStateRestore(), tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log, log_path = _setup_logging_in_tempdir(mod, tmp)
            chunk = b'x' * (1024 * 1024)
            for _ in range(11):
                log.info('%s', chunk.decode('ascii'))
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()
            backup = Path(f'{log_path}.1')
            self.assertFalse(backup.exists())
            self.assertGreater(log_path.stat().st_size, 10 * 1024 * 1024)

    def test_sigusr1_reopen_writes_to_new_file_at_original_path(self) -> None:
        """After logrotate-style rename + new file, SIGUSR1 path logs to original path."""
        mod = _load_daemon_module()
        with _LoggingStateRestore(), tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log, log_path = _setup_logging_in_tempdir(mod, tmp)
            marker_before = 'issue219-before-rotate'
            marker_after = 'issue219-after-sigusr1-reopen'
            log.info(marker_before)
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()

            rotated = Path(f'{log_path}.1')
            os.rename(log_path, rotated)
            log_path.touch(mode=0o644)
            os.chmod(log_path, 0o644)

            reopen = mod.ProxyDaemon._handle_log_reopen
            stub = object.__new__(mod.ProxyDaemon)
            reopen(stub, signal.SIGUSR1, None)

            log.info(marker_after)
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()

            rotated_text = rotated.read_text(encoding='utf-8')
            active_text = log_path.read_text(encoding='utf-8')
            self.assertIn(marker_before, rotated_text)
            self.assertNotIn(marker_after, rotated_text)
            self.assertIn(marker_after, active_text)

    def test_watched_file_handler_reopens_without_sigusr1_on_emit(self) -> None:
        """WatchedFileHandler detects rename on emit; SIGUSR1 is still the OPS path."""
        mod = _load_daemon_module()
        with _LoggingStateRestore(), tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            log, log_path = _setup_logging_in_tempdir(mod, tmp)
            marker_before = 'issue219-before-auto-reopen'
            marker_auto = 'issue219-after-auto-reopen-no-signal'
            log.info(marker_before)
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()

            rotated = Path(f'{log_path}.1')
            os.rename(log_path, rotated)
            log_path.touch(mode=0o644)
            os.chmod(log_path, 0o644)

            # Production uses SIGUSR1 after logrotate; WatchedFileHandler also
            # reopens when baseFilename inode changes on the next log emit.
            log.info(marker_auto)
            for handler in logging.getLogger().handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()

            rotated_text = rotated.read_text(encoding='utf-8')
            active_text = log_path.read_text(encoding='utf-8')
            self.assertIn(marker_before, rotated_text)
            self.assertNotIn(marker_auto, rotated_text)
            self.assertIn(marker_auto, active_text)


if __name__ == '__main__':
    unittest.main()