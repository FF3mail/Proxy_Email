"""Deliver test messages via SMTP and/or IMAP APPEND (client tab)."""

from __future__ import annotations

from typing import Literal, Optional, Tuple

from transport import MailAccount, imap_append_inbox, send_smtp

DeliveryChannel = Literal['imap_append', 'smtp']


class ImapAppendFailed(Exception):
    pass


def deliver_client_message(
    *,
    use_imap_append: bool,
    imap_account: Optional[MailAccount],
    smtp_account: MailAccount,
    raw_message: bytes,
    envelope_from: str,
    envelope_to: str,
) -> Tuple[DeliveryChannel, str, str]:
    """
    Client-tab delivery. When use_imap_append is True, only IMAP APPEND runs;
    SMTP is not used on success or failure.
    Returns (channel, message_id, server_summary).
    """
    if use_imap_append:
        if imap_account is None:
            raise ValueError('IMAP account required for APPEND')
        ok, msg = imap_append_inbox(imap_account, raw_message)
        if not ok:
            raise ImapAppendFailed(msg)
        return 'imap_append', '', msg
    message_id, summary = send_smtp(
        smtp_account, raw_message, envelope_from, envelope_to
    )
    return 'smtp', message_id, summary