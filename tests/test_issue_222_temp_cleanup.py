#!/usr/bin/env python3
"""Issue #222 / DEV-57 / NFR-10 — TEMP_DIR stale file cleanup."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret


def _install_watchdog_stubs() -> None:
    import types

    watchdog_mod = types.ModuleType('watchdog')
    watchdog_events = types.ModuleType('watchdog.events')
    watchdog_events.FileSystemEventHandler = object
    watchdog_observers = types.ModuleType('watchdog.observers')
    watchdog_observers.Observer = MagicMock
    sys.modules.setdefault('watchdog', watchdog_mod)
    sys.modules.setdefault('watchdog.events', watchdog_events)
    sys.modules.setdefault('watchdog.observers', watchdog_observers)


def _load_daemon():
    _install_watchdog_stubs()
    name = f'mail_proxy_daemon_issue222_{id(object())}'
    spec = importlib.util.spec_from_file_location(
        name,
        str(_REPO / 'mail-proxy-daemon.py'),
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class CleanupStaleTempFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = self._tmpdir.name
        self.now = 1_700_000_000.0
        self.age = float(self.mpd.TEMP_CLEANUP_MAX_AGE_SEC)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _touch(self, rel: str, *, age_sec: float) -> Path:
        path = Path(self.tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x')
        mtime = self.now - age_sec
        os.utime(path, (mtime, mtime))
        return path

    def test_removes_old_file_keeps_fresh(self) -> None:
        old = self._touch('old.dat', age_sec=self.age + 60)
        fresh = self._touch('fresh.dat', age_sec=60)
        removed = self.mpd.cleanup_stale_temp_files(
            self.tmp, now=self.now,
        )
        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_just_under_24h_kept_just_over_removed(self) -> None:
        kept = self._touch('border_kept', age_sec=self.age - 1)
        gone = self._touch('border_gone', age_sec=self.age + 1)
        removed = self.mpd.cleanup_stale_temp_files(
            self.tmp, now=self.now,
        )
        self.assertEqual(removed, 1)
        self.assertTrue(kept.exists())
        self.assertFalse(gone.exists())

    def test_subdir_and_files_inside_untouched(self) -> None:
        sub = Path(self.tmp) / 'nest'
        sub.mkdir()
        os.utime(sub, (self.now - self.age - 100, self.now - self.age - 100))
        inner = sub / 'inner.dat'
        inner.write_bytes(b'in')
        os.utime(inner, (self.now - self.age - 100, self.now - self.age - 100))
        removed = self.mpd.cleanup_stale_temp_files(
            self.tmp, now=self.now,
        )
        self.assertEqual(removed, 0)
        self.assertTrue(sub.is_dir())
        self.assertTrue(inner.exists())

    def test_symlink_to_outside_not_followed_target_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'secret.dat'
            target.write_bytes(b'keep')
            link = Path(self.tmp) / 'link_out'
            os.symlink(target, link)
            os.utime(link, (self.now - self.age - 100, self.now - self.age - 100))
            removed = self.mpd.cleanup_stale_temp_files(
                self.tmp, now=self.now,
            )
            self.assertEqual(removed, 0)
            self.assertTrue(link.is_symlink())
            self.assertTrue(target.exists())

    def test_missing_temp_dir_handled(self) -> None:
        missing = os.path.join(self.tmp, 'nope')
        with self.assertLogs('mail-proxy', level='WARNING') as cm:
            removed = self.mpd.cleanup_stale_temp_files(missing, now=self.now)
        self.assertEqual(removed, 0)
        self.assertTrue(
            any('directory missing' in line for line in cm.output),
        )

    def test_per_file_error_does_not_abort_pass(self) -> None:
        old = self._touch('a.old', age_sec=self.age + 10)
        old2 = self._touch('b.old', age_sec=self.age + 10)
        real_unlink = os.unlink

        def flaky_unlink(path: str) -> None:
            if path.endswith('a.old'):
                raise PermissionError('denied')
            real_unlink(path)

        with patch('os.unlink', side_effect=flaky_unlink), self.assertLogs(
            'mail-proxy', level='WARNING',
        ) as cm:
            removed = self.mpd.cleanup_stale_temp_files(
                self.tmp, now=self.now,
            )
        self.assertEqual(removed, 1)
        self.assertTrue(old.exists())
        self.assertFalse(old2.exists())
        self.assertTrue(any('a.old' in line for line in cm.output))

    def test_info_log_removed_count(self) -> None:
        self._touch('x', age_sec=self.age + 1)
        with self.assertLogs('mail-proxy', level='INFO') as cm:
            self.mpd.cleanup_stale_temp_files(self.tmp, now=self.now)
        self.assertTrue(
            any('removed 1 stale file(s)' in line for line in cm.output),
        )


class HourlyTempCleanupSchedulingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _daemon_shell(self):
        daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
        daemon._last_temp_cleanup_at = 1000.0
        return daemon

    def test_not_before_one_hour(self) -> None:
        daemon = self._daemon_shell()
        clock = MagicMock(return_value=1000.0 + self.mpd.TEMP_CLEANUP_INTERVAL_SEC - 1)
        with patch.object(self.mpd, '_temp_cleanup_time_fn', clock), patch.object(
            self.mpd, 'cleanup_stale_temp_files',
        ) as cleanup:
            daemon._maybe_run_hourly_temp_cleanup()
        cleanup.assert_not_called()

    def test_runs_at_or_after_one_hour(self) -> None:
        daemon = self._daemon_shell()
        t0 = 1000.0
        clock = MagicMock(
            side_effect=[t0 + self.mpd.TEMP_CLEANUP_INTERVAL_SEC, t0 + 3600.0],
        )
        with patch.object(self.mpd, '_temp_cleanup_time_fn', clock), patch.object(
            self.mpd, 'cleanup_stale_temp_files', return_value=0,
        ) as cleanup:
            daemon._maybe_run_hourly_temp_cleanup()
        cleanup.assert_called_once()
        self.assertEqual(daemon._last_temp_cleanup_at, t0 + 3600.0)

    def test_runs_again_after_next_hour(self) -> None:
        daemon = self._daemon_shell()
        interval = float(self.mpd.TEMP_CLEANUP_INTERVAL_SEC)
        base = 1000.0
        t1 = base + interval
        t2 = base + 2 * interval
        clock = MagicMock(side_effect=[t1, t1, t2, t2])
        with patch.object(self.mpd, '_temp_cleanup_time_fn', clock), patch.object(
            self.mpd, 'cleanup_stale_temp_files', return_value=0,
        ) as cleanup:
            daemon._maybe_run_hourly_temp_cleanup()
            daemon._maybe_run_hourly_temp_cleanup()
        self.assertEqual(cleanup.call_count, 2)


class StartupTempCleanupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_start_runs_cleanup_pass(self) -> None:
        daemon = self.mpd.ProxyDaemon.__new__(self.mpd.ProxyDaemon)
        daemon._stop_event = MagicMock()
        daemon._stop_event.is_set.return_value = True
        daemon._imap_pool = MagicMock()
        daemon._smtp_pool = MagicMock()
        daemon._imap_poller = MagicMock()
        daemon._observer = None
        daemon._observer_started = False
        daemon._watch_path_relationship_ids = {}
        daemon._watched_relationship_ids = set()
        daemon._past_shutdown_deadline = MagicMock(return_value=False)
        daemon._load_referents = MagicMock(return_value=[])
        daemon._last_temp_cleanup_at = 0.0
        with patch.object(
            self.mpd.ProxyDaemon, '_run_temp_cleanup_pass',
        ) as run_pass:
            daemon.start()
        run_pass.assert_called_once()


if __name__ == '__main__':
    unittest.main()