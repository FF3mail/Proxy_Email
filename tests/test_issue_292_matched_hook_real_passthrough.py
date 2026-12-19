#!/usr/bin/env python3
"""
Issue #292 blocker 2 — hook-level tests driving real passthrough helper.

No imports of PASSTHROUGH_* (must load on commit 5402da0 for before-run).
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from email import encoders, policy
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Sequence
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from attachment_policy import InboundAttachmentClassification
from relationship_lookup import (
    STATUS_INACTIVE,
    STATUS_MATCHED,
    ClientRelationshipDTO,
    RelationshipClassifyResult,
)
from relationship_routing import InboundDeliveryPlan, InboundRoutingMode
from subject_templates import INITIAL_SUBJECT_TEMPLATES, SubjectTemplateLoadError

DAEMON_SOURCE = ROOT / 'mail-proxy-daemon.py'


def _install_watchdog_stubs() -> None:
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
    name = f'mail_proxy_daemon_hook292_{id(object())}'
    spec = importlib.util.spec_from_file_location(name, str(DAEMON_SOURCE))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _dto() -> ClientRelationshipDTO:
    return ClientRelationshipDTO(
        relationship_id=3,
        referent_id=1,
        external_client_email='client-a@lab-a.example.test',
        local_client_email='clientloc1@testvps.loc',
        local_referent_email='refloc1@testvps.loc',
        external_account_id=1,
        external_referent_email='referent-a@lab-a.example.test',
        local_client_maildir='/var/vmail/clientloc1/Maildir',
        account={
            'id': 1,
            'email': 'referent-a@lab-a.example.test',
            'auth_type': 'plain',
        },
        referent={'username': 'refloc1'},
    )


def _plain_msg(subject: str) -> bytes:
    msg = MIMEText('body', 'plain', 'utf-8', policy=policy.SMTP)
    msg['Subject'] = subject
    msg['From'] = 'client-a@lab-a.example.test'
    return msg.as_bytes(policy=policy.SMTP)


class MockTemplateSource:
    def __init__(self, templates: Sequence[str]) -> None:
        self._templates = tuple(templates)

    def get_templates(self) -> tuple[str, ...]:
        return self._templates


class Issue292MatchedHookRealPassthroughTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mpd = _load_daemon()

    def _active_plan(self) -> InboundDeliveryPlan:
        return InboundDeliveryPlan(
            mode=InboundRoutingMode.RELATIONSHIP_LIVE,
            mail_from='clientloc1@testvps.loc',
            local_rcpts=['refloc1@testvps.loc'],
            relationship_id=3,
            local_target_email='refloc1@testvps.loc',
            local_mailbox='refloc1@testvps.loc',
            referent_name='refloc1',
            client_name='client-a@lab-a.example.test',
            external_mailbox='referent-a@lab-a.example.test',
        )

    def _assert_no_dispose_leave_in_place(self, result, disposed) -> None:
        self.assertFalse(result.local_delivered, 'finalize must be success False')
        self.assertFalse(result.dispose_imap, 'source IMAP delete must not run')
        disposed.assert_not_called()

    def _run_zero_attachments_hook(self, handler, mail_path: Path):
        zero = InboundAttachmentClassification(
            status='invalid',
            reason='zero_attachments',
            total_count=0,
        )
        referent = {'username': 'refloc1'}
        account = {'id': 1, 'email': 'referent-a@lab-a.example.test'}
        with patch.object(
            self.mpd, 'plan_inbound_delivery', return_value=self._active_plan()
        ):
            with patch.object(
                self.mpd, 'classify_inbound_attachments', return_value=zero
            ):
                with patch.object(self.mpd, 'journal_disposed') as disposed:
                    result = handler._deliver_to_local_smtp(
                        mail_path, referent, account
                    )
        return result, disposed

    def _matched_handler(self) -> MagicMock:
        handler = self.mpd.MailHandler(MagicMock(), MagicMock())
        handler._relationship_lookup = MagicMock()
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_MATCHED,
                relationship_id=3,
                dto=_dto(),
            )
        )
        handler._relationship_inactive_leave_in_place = MagicMock(return_value=False)
        handler._passage_journal = MagicMock()
        handler._subject_templates = MockTemplateSource(INITIAL_SUBJECT_TEMPLATES)
        return handler

    def _mail_path(self, raw: bytes) -> Path:
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.write(raw)
        tmp.close()
        return Path(tmp.name)

    def test_hook_matched_smtp_failure_no_dispose_no_delete_finalize_false(
        self,
    ) -> None:
        handler = self._matched_handler()
        handler._stream_file_via_smtp = MagicMock(return_value=False)
        raw = _plain_msg('Re: smtp failure hook')
        path = self._mail_path(raw)
        try:
            with patch.object(self.mpd.smtplib, 'SMTP', return_value=MagicMock()):
                result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self._assert_no_dispose_leave_in_place(result, disposed)

    def test_hook_matched_journal_write_failure_no_dispose_no_delete_finalize_false(
        self,
    ) -> None:
        handler = self._matched_handler()
        handler._stream_file_via_smtp = MagicMock(return_value=True)
        raw = _plain_msg('Re: journal failure hook')
        path = self._mail_path(raw)
        try:
            with patch.object(self.mpd.smtplib, 'SMTP', return_value=MagicMock()):
                with patch.object(
                    self.mpd, 'journal_delivered', side_effect=RuntimeError('journal')
                ):
                    result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self._assert_no_dispose_leave_in_place(result, disposed)

    def test_hook_matched_rebuild_failure_no_dispose_no_delete_finalize_false(
        self,
    ) -> None:
        handler = self._matched_handler()
        raw = _plain_msg('Re: rebuild failure hook')
        path = self._mail_path(raw)
        try:
            fail = MagicMock(success=False, temp_path=None, error='malformed_mime')
            with patch.object(
                self.mpd, 'rebuild_inbound_subject_template', return_value=fail
            ):
                result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self._assert_no_dispose_leave_in_place(result, disposed)

    def test_hook_matched_relationship_deactivated_between_checks_no_dispose_no_delete_finalize_false(
        self,
    ) -> None:
        handler = self._matched_handler()
        handler._relationship_lookup.classify_inbound.return_value = (
            RelationshipClassifyResult(
                status=STATUS_INACTIVE,
                relationship_id=3,
                dto=None,
            )
        )
        raw = _plain_msg('Re: inactive between checks')
        path = self._mail_path(raw)
        try:
            result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self._assert_no_dispose_leave_in_place(result, disposed)

    def test_hook_no_match_still_disposes_zero_attachments(self) -> None:
        handler = self._matched_handler()
        raw = _plain_msg('Not a template prefix')
        path = self._mail_path(raw)
        try:
            result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self.assertFalse(result.local_delivered)
        self.assertTrue(result.dispose_imap)
        disposed.assert_called_once()

    def test_hook_template_read_error_leaves_letter(self) -> None:
        handler = self._matched_handler()
        broken = MagicMock()
        broken.get_templates.side_effect = SubjectTemplateLoadError('db down')
        handler._subject_templates = broken
        raw = _plain_msg('Re: db down')
        path = self._mail_path(raw)
        try:
            result, disposed = self._run_zero_attachments_hook(handler, path)
        finally:
            path.unlink(missing_ok=True)
        self.assertFalse(result.local_delivered)
        self.assertFalse(result.dispose_imap)
        disposed.assert_not_called()


if __name__ == '__main__':
    unittest.main()