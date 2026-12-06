"""Issue #241 — lower bound for LARGE_MESSAGE_THRESHOLD_BYTES (NFR-2 gate)."""

from __future__ import annotations

import importlib.util
import logging
import logging.handlers
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from large_message_gate import (
    MIN_LARGE_MESSAGE_THRESHOLD_BYTES,
    build_large_message_gate,
    clear_pending_configuration_warnings,
    emit_pending_configuration_warnings,
    parse_large_message_threshold_bytes,
    pending_configuration_warnings,
)

_DEFAULT_THRESHOLD = 20 * 1024 * 1024
_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
_DAEMON_PY = _REPO / 'mail-proxy-daemon.py'


class ParseLargeMessageThresholdTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_pending_configuration_warnings()

    def tearDown(self) -> None:
        clear_pending_configuration_warnings()

    def test_unset_uses_default(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes({}),
            _DEFAULT_THRESHOLD,
        )

    def test_empty_string_uses_default(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': ''}
            ),
            _DEFAULT_THRESHOLD,
        )

    def test_non_numeric_falls_back_with_warning(self) -> None:
        with self.assertLogs('large_message_gate', level='WARNING') as logs:
            value = parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': 'abc'}
            )
        self.assertEqual(value, _DEFAULT_THRESHOLD)
        self.assertTrue(
            any(
                'LARGE_MESSAGE_THRESHOLD_BYTES' in line and '20971520' in line
                for line in logs.output
            )
        )

    def test_negative_falls_back(self) -> None:
        with self.assertLogs('large_message_gate', level='WARNING'):
            value = parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '-1'}
            )
        self.assertEqual(value, _DEFAULT_THRESHOLD)

    def test_zero_falls_back(self) -> None:
        with self.assertLogs('large_message_gate', level='WARNING'):
            value = parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '0'}
            )
        self.assertEqual(value, _DEFAULT_THRESHOLD)

    def test_below_minimum_falls_back(self) -> None:
        with self.assertLogs('large_message_gate', level='WARNING') as logs:
            value = parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '1048575'}
            )
        self.assertEqual(value, _DEFAULT_THRESHOLD)
        self.assertTrue(
            any(
                f'must be >= {MIN_LARGE_MESSAGE_THRESHOLD_BYTES}' in line
                for line in logs.output
            )
        )

    def test_minimum_accepted(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '1048576'}
            ),
            MIN_LARGE_MESSAGE_THRESHOLD_BYTES,
        )

    def test_default_constant_matches_parser_default(self) -> None:
        self.assertEqual(_DEFAULT_THRESHOLD, 20971520)

    def test_large_valid_value(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '52428800'}
            ),
            52428800,
        )

    def test_whitespace_around_valid_number(self) -> None:
        self.assertEqual(
            parse_large_message_threshold_bytes(
                {'LARGE_MESSAGE_THRESHOLD_BYTES': '  10485760  '}
            ),
            10485760,
        )

    def test_valid_parse_leaves_no_pending_warnings(self) -> None:
        parse_large_message_threshold_bytes(
            {'LARGE_MESSAGE_THRESHOLD_BYTES': '20971520'}
        )
        self.assertEqual(pending_configuration_warnings(), [])


class DaemonStartupWarningReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_pending_configuration_warnings()

    def tearDown(self) -> None:
        clear_pending_configuration_warnings()

    def _load_daemon_fresh(self, extra_env: dict[str, str]) -> object:
        watchdog_mod = types.ModuleType('watchdog')
        watchdog_events = types.ModuleType('watchdog.events')
        watchdog_events.FileSystemEventHandler = object
        watchdog_observers = types.ModuleType('watchdog.observers')
        watchdog_observers.Observer = MagicMock
        sys.modules.setdefault('watchdog', watchdog_mod)
        sys.modules.setdefault('watchdog.events', watchdog_events)
        sys.modules.setdefault('watchdog.observers', watchdog_observers)

        name = f'mail_proxy_daemon_issue241_{id(self)}'
        spec = importlib.util.spec_from_file_location(name, str(_DAEMON_PY))
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        with patch.dict(os.environ, extra_env, clear=False):
            spec.loader.exec_module(module)
        return module

    def test_rejected_threshold_warning_reaches_mail_proxy_log_after_setup(
        self,
    ) -> None:
        mod = self._load_daemon_fresh({'LARGE_MESSAGE_THRESHOLD_BYTES': '0'})
        self.assertEqual(mod.LARGE_MESSAGE_GATE.threshold_bytes, _DEFAULT_THRESHOLD)
        pending = pending_configuration_warnings()
        self.assertTrue(pending)
        self.assertTrue(
            any(
                'LARGE_MESSAGE_THRESHOLD_BYTES' in line for line in pending
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / 'mail-proxy-daemon.log'
            mail_logger = logging.getLogger('mail-proxy')
            old_handlers = list(mail_logger.handlers)
            old_level = mail_logger.level
            mail_logger.handlers.clear()
            mail_logger.setLevel(logging.INFO)
            handler = logging.handlers.WatchedFileHandler(
                str(log_path), encoding='utf-8'
            )
            handler.setFormatter(
                logging.Formatter('%(levelname)s %(message)s')
            )
            mail_logger.addHandler(handler)
            try:
                emit_pending_configuration_warnings(mail_logger)
            finally:
                handler.flush()
                handler.close()
                mail_logger.handlers.clear()
                for h in old_handlers:
                    mail_logger.addHandler(h)
                mail_logger.setLevel(old_level)

            text = log_path.read_text(encoding='utf-8')
            self.assertIn('WARNING', text)
            self.assertIn('LARGE_MESSAGE_THRESHOLD_BYTES', text)
            self.assertIn('20971520', text)

    def test_build_gate_valid_threshold_unchanged(self) -> None:
        built = build_large_message_gate(
            {'LARGE_MESSAGE_THRESHOLD_BYTES': '41943040'}
        )
        self.assertEqual(built.threshold_bytes, 41943040)


class GuideDocumentationTests(unittest.TestCase):
    def test_guide_documents_minimum_threshold(self) -> None:
        guide = (_REPO / 'docs' / 'guide' / '04-configuration.md').read_text(
            encoding='utf-8'
        )
        self.assertIn('1048576', guide)
        self.assertIn('1 MiB', guide)


if __name__ == '__main__':
    unittest.main()