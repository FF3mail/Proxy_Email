"""SEC-5 / issue #286 — daemon plain auth login/password as stored (no trim)."""
from __future__ import annotations

import base64
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
sys.path.insert(0, str(REPO_ROOT))  # pragma: allowlist secret

from relationship_lookup import (  # noqa: E402
    STATUS_MATCHED,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
)


def _load_daemon():
    watchdog_mod = types.ModuleType('watchdog')
    watchdog_events = types.ModuleType('watchdog.events')
    watchdog_events.FileSystemEventHandler = object
    watchdog_observers = types.ModuleType('watchdog.observers')
    watchdog_observers.Observer = MagicMock
    sys.modules.setdefault('watchdog', watchdog_mod)
    sys.modules.setdefault('watchdog.events', watchdog_events)
    sys.modules.setdefault('watchdog.observers', watchdog_observers)
    daemon_path = os.path.normpath(
        os.path.join(os.path.dirname(__file__), '..', 'mail-proxy-daemon.py')
    )
    spec = importlib.util.spec_from_file_location(
        'mail_proxy_daemon_sec5',
        daemon_path,
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _b64_cred(payload: str) -> str:
    return base64.b64decode(payload).decode('utf-8')


def _imap_quote(username: str) -> str:
    return '"' + username.replace('\\', '\\\\').replace('"', '\\"') + '"'


_LOGIN_SPACED = _b64_cred('IFMgdXNlciA=')
_PASS_SPACED = _b64_cred('IHAgYXNzIA==')
_PASS_DECRYPTED = _b64_cred('IHAgc2VjcmV0IA==')


def _plain_account(
    *,
    username: str | None = _LOGIN_SPACED,
    email: str = 'acc@example.test',
) -> dict:
    return {
        'id': 7,
        'email': email,
        'username': username,
        'password_enc': 'ciphertext-placeholder',
        'imap_host': 'imap.example.test',
        'imap_port': 993,
        'imap_encryption': 'ssl',
        'smtp_host': 'smtp.example.test',
        'smtp_port': 587,
        'smtp_encryption': 'tls',
        'auth_type': 'plain',
    }


class Sec5PlainAuthLoginUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def setUp(self) -> None:
        self.handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        self.handler._cryptor = MagicMock()
        self.handler._cryptor.decrypt.return_value = _PASS_DECRYPTED

    def test_plain_auth_login_spaced_unchanged(self) -> None:
        acc = _plain_account(username=' a b ')
        self.assertEqual(self.handler._plain_auth_login(acc), ' a b ')

    def test_plain_auth_login_spaces_only_unchanged(self) -> None:
        acc = _plain_account(username='   ')
        self.assertEqual(self.handler._plain_auth_login(acc), '   ')

    def test_plain_auth_login_empty_and_none_fallback_email(self) -> None:
        acc = _plain_account(username='')
        self.assertEqual(self.handler._plain_auth_login(acc), 'acc@example.test')
        acc_none = _plain_account(username=None)
        self.assertEqual(self.handler._plain_auth_login(acc_none), 'acc@example.test')

    def test_plain_auth_password_decrypt_unchanged(self) -> None:
        acc = _plain_account()
        out = self.handler._plain_auth_password(acc)
        self.handler._cryptor.decrypt.assert_called_once_with('ciphertext-placeholder')
        self.assertEqual(out, _PASS_DECRYPTED)
        self.assertEqual(len(out), 10)


class Sec5PollImapLoginIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_poll_external_imap_login_uses_exact_credentials(self) -> None:
        login_user = _LOGIN_SPACED
        login_pass = _PASS_SPACED
        captured: dict[str, str] = {}

        class _FakeImap:
            def login(self, user, password):
                captured['user'] = user
                captured['password'] = password
                return 'OK', [b'']

            def select(self, *_a, **_k):
                return 'OK', [b'1']

            def uid(self, *_a, **_k):
                return 'OK', [b'']

            def close(self):
                return 'OK', [b'']

            def logout(self):
                return 'OK', [b'']

        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._validate_account_settings = lambda *_a, **_k: True
        handler._cryptor = MagicMock()
        handler._cryptor.decrypt.return_value = login_pass
        acc = _plain_account(username=login_user)
        task = self.mpd.ImapTask({'id': 1, 'username': 'ref'}, acc)
        with patch.object(self.mpd.imaplib, 'IMAP4_SSL', return_value=_FakeImap()):
            handler.poll_external_imap(task)
        self.assertEqual(captured.get('user'), _imap_quote(login_user))
        self.assertEqual(captured.get('password'), login_pass)
        self.assertEqual(len(captured.get('user', '')), len(_imap_quote(login_user)))
        self.assertEqual(len(captured.get('password', '')), len(login_pass))


class Sec5SmtpLoginIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def test_send_via_external_smtp_login_uses_exact_credentials(self) -> None:
        login_user = _LOGIN_SPACED
        login_pass = _PASS_SPACED
        captured: dict[str, str] = {}

        smtp = MagicMock()

        def _login(user, password):
            captured['user'] = user
            captured['password'] = password

        smtp.login = _login
        smtp.ehlo.return_value = (250, b'ok')
        smtp.has_extn.return_value = True
        smtp.starttls.return_value = (220, b'ok')
        smtp.mail.return_value = (250, b'ok')
        smtp.rcpt.return_value = (250, b'ok')
        smtp.docmd.return_value = (354, b'go')
        smtp.getreply.return_value = (250, b'done')
        smtp.sock = MagicMock()

        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._cryptor = MagicMock()
        handler._cryptor.decrypt.return_value = login_pass
        handler._validate_account_settings = lambda *_a, **_k: True
        handler._relationship_inactive_leave_in_place = lambda *_a, **_k: False
        handler._passage_journal = MagicMock()

        acc = _plain_account(username=login_user)
        dto = ClientRelationshipDTO(
            relationship_id=1,
            referent_id=1,
            external_client_email='client@example.test',
            local_client_email='local@example.test',
            local_referent_email='ref@example.test',
            external_account_id=7,
            external_referent_email='ext@example.test',
            local_client_maildir='/tmp',
            account=acc,
            referent={'id': 1, 'username': 'ref'},
        )
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_outbound_by_id.return_value = (
            RelationshipClassifyResult(status=STATUS_MATCHED, dto=dto, relationship_id=1)
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'out.eml'
            path.write_bytes(
                b'From: ref@example.test\r\n'
                b'To: local@example.test\r\n'
                b'Subject: t\r\n\r\nbody\r\n'
            )
            recipients = ['client@example.test']
            rebuild = MagicMock()
            rebuild.success = True
            rebuild.temp_path = Path(tmp) / 'rebuilt.eml'
            rebuild.temp_path.write_bytes(b'rebuilt')
            policy = MagicMock()
            policy.is_error = False
            policy.is_invalid = False
            task = self.mpd.SmtpTask(
                referent_data={'id': 1, 'username': 'ref'},
                account=acc,
                recipients=recipients,
                file_path=path,
                relationship_id=1,
            )
            with patch.object(
                self.mpd, 'validate_single_archive_attachment', return_value=policy
            ), patch.object(self.mpd, 'rebuild_outbound_message', return_value=rebuild), patch.object(
                self.mpd, 'journal_delivered', return_value=1
            ), patch.object(self.mpd, 'TEMP_DIR', tmp), patch.object(
                self.mpd.smtplib, 'SMTP', return_value=smtp
            ):
                ok = handler.send_via_external_smtp(task)
        self.assertTrue(ok)
        self.assertEqual(captured.get('user'), login_user)
        self.assertEqual(captured.get('password'), login_pass)


if __name__ == '__main__':
    unittest.main()