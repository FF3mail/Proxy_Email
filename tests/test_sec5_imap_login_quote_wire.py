"""SEC-5 issue #286 — IMAP LOGIN username must be IMAP-quoted on the wire (real imaplib)."""
from __future__ import annotations

import base64
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from imap_loopback_for_tests import LoopbackImapSocket, default_imap_responder

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), '..'))  # pragma: allowlist secret
sys.path.insert(0, REPO_ROOT)  # pragma: allowlist secret


def _b64(s: str) -> str:
    return base64.b64decode(s).decode('utf-8')


def _load_daemon():
    watchdog_mod = types.ModuleType('watchdog')
    watchdog_events = types.ModuleType('watchdog.events')
    watchdog_events.FileSystemEventHandler = object
    watchdog_observers = types.ModuleType('watchdog.observers')
    watchdog_observers.Observer = MagicMock
    sys.modules.setdefault('watchdog', watchdog_mod)
    sys.modules.setdefault('watchdog.events', watchdog_events)
    sys.modules.setdefault('watchdog.observers', watchdog_observers)
    daemon_path = os.path.normpath(  # pragma: allowlist secret
        os.path.join(os.path.dirname(__file__), '..', 'mail-proxy-daemon.py')
    )
    spec = importlib.util.spec_from_file_location(
        'mail_proxy_daemon_sec5_wire',
        daemon_path,
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _imap_quote(username: str) -> str:
  return '"' + username.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _login_line_username(login_line: bytes) -> str:
    text = login_line.decode('utf-8', errors='replace')
    idx = text.upper().find(' LOGIN ')
    if idx < 0:
        raise AssertionError('LOGIN missing on wire')
    rest = text[idx + len(' LOGIN ') :].lstrip()
    if not rest.startswith('"'):
        raise AssertionError(f'LOGIN username not quoted (len={len(rest)})')
    out: list[str] = []
    i = 1
    while i < len(rest):
        ch = rest[i]
        if ch == '\\':
            if i + 1 >= len(rest):
                break
            out.append(rest[i + 1])
            i += 2
            continue
        if ch == '"':
            break
        out.append(ch)
        i += 1
    return ''.join(out)


class Sec5ImapLoginWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _poll_with_username(self, username: str) -> LoopbackImapSocket:
        import imaplib

        sock = LoopbackImapSocket(default_imap_responder)
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True
        handler._cryptor = MagicMock()
        handler._cryptor.decrypt.return_value = _b64('cGFzcw==')  # length 4
        acc = {
            'id': 9,
            'email': 'acc@example.test',
            'username': username,
            'password_enc': 'enc',
            'imap_host': 'loopback.test',
            'imap_port': 143,
            'imap_encryption': 'none',
            'smtp_host': 'smtp.example.test',
            'smtp_port': 587,
            'smtp_encryption': 'tls',
            'auth_type': 'plain',
        }
        task = self.mpd.ImapTask({'id': 1, 'username': 'ref'}, acc)

        def _loopback_open(imap_self, host='', port=143, timeout=None):
            imap_self.sock = sock
            imap_self.file = sock.makefile('rb')
            if timeout is not None:
                imap_self.sock.settimeout(timeout)

        with patch.object(self.mpd.imaplib.IMAP4, 'open', _loopback_open):
            with patch.object(self.mpd, 'TEMP_DIR', os.environ.get('TMPDIR', '/tmp')):
                handler.poll_external_imap(task)
        return sock

    def test_plain_address_quoted_on_wire(self) -> None:
        srv = self._poll_with_username('plain@example.test')
        self.assertEqual(len(srv.login_lines), 1)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(user, 'plain@example.test')

    def test_leading_trailing_space_quoted_on_wire(self) -> None:
        name = _b64('IFMgdXNlciA=')
        srv = self._poll_with_username(name)
        self.assertEqual(len(srv.login_lines), 1)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(len(user), len(name))
        self.assertEqual(user, name)

    def test_inner_space_quoted_on_wire(self) -> None:
        name = 'a b@c.example.test'
        srv = self._poll_with_username(name)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(user, name)

    def test_spaces_only_username_quoted_on_wire(self) -> None:
        name = '   '
        srv = self._poll_with_username(name)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(len(user), 3)

    def test_double_quote_escaped_on_wire(self) -> None:
        name = 'say"hi'
        srv = self._poll_with_username(name)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(user, name)

    def test_backslash_escaped_on_wire(self) -> None:
        name = 'a\\b'
        srv = self._poll_with_username(name)
        user = _login_line_username(srv.login_lines[0])
        self.assertEqual(user, name)

    def test_cr_lf_username_rejected_no_login(self) -> None:
        for bad in ("bad\ruser", "bad\nuser", "bad\x00user"):
            trap = LoopbackImapSocket(default_imap_responder)
            handler = self.mpd.MailHandler(MagicMock(), MagicMock())
            handler._validate_account_settings = lambda *_a, **_k: True
            acc = {
                'id': 9,
                'email': 'acc@example.test',
                'username': bad,
                'password_enc': 'enc',
                'imap_host': 'loopback.test',
                'imap_port': 143,
                'imap_encryption': 'none',
                'auth_type': 'plain',
            }
            task = self.mpd.ImapTask({'id': 1, 'username': 'ref'}, acc)
            with self.assertLogs('mail-proxy', level='ERROR') as logs:
                handler.poll_external_imap(task)
            self.assertEqual(len(trap.login_lines), 0)
            joined = '\n'.join(logs.output)
            self.assertIn('forbidden control characters', joined)
            self.assertNotIn(_b64('cGFzcw=='), joined)


if __name__ == '__main__':
    unittest.main()