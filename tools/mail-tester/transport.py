"""SMTP send, connection test, optional IMAP APPEND."""

from __future__ import annotations

import imaplib
import smtplib
import ssl
import time
from dataclasses import dataclass
from email import message_from_bytes, policy
from typing import Optional, Tuple


@dataclass
class MailAccount:
    host: str
    port: int
    encryption: str  # ssl | starttls | plain
    login: str
    password: str
    allow_self_signed: bool = False


def _ssl_context(allow_self_signed: bool) -> ssl.SSLContext:
    if allow_self_signed:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


def test_connection(account: MailAccount) -> Tuple[bool, str]:
    host = (account.host or '').strip()
    if not host:
        return False, 'Не указан сервер.'
    try:
        if account.encryption == 'ssl':
            smtp = smtplib.SMTP_SSL(
                host,
                account.port,
                timeout=30,
                context=_ssl_context(account.allow_self_signed),
            )
        else:
            smtp = smtplib.SMTP(host, account.port, timeout=30)
            if account.encryption == 'starttls':
                smtp.starttls(context=_ssl_context(account.allow_self_signed))
        if account.login:
            smtp.login(account.login, account.password)
        smtp.noop()
        smtp.quit()
        return True, 'SMTP: соединение и вход успешны.'
    except Exception as exc:
        return False, f'SMTP: {exc}'


def send_smtp(
    account: MailAccount,
    raw_message: bytes,
    envelope_from: str,
    envelope_to: str,
) -> Tuple[str, str]:
    """Returns (message_id, server_summary)."""
    msg = message_from_bytes(raw_message, policy=policy.SMTP)
    message_id = str(msg.get('Message-ID') or '').strip()
    host = account.host.strip()
    if account.encryption == 'ssl':
        smtp = smtplib.SMTP_SSL(
            host,
            account.port,
            timeout=120,
            context=_ssl_context(account.allow_self_signed),
        )
    else:
        smtp = smtplib.SMTP(host, account.port, timeout=120)
        if account.encryption == 'starttls':
            smtp.starttls(context=_ssl_context(account.allow_self_signed))
    if account.login:
        smtp.login(account.login, account.password)
    refused = smtp.sendmail(envelope_from, [envelope_to], raw_message)
    smtp.quit()
    summary = '250 OK' if not refused else repr(refused)
    return message_id, summary


def imap_append_inbox(account: MailAccount, raw_message: bytes) -> Tuple[bool, str]:
    host = account.host.strip()
    ctx = _ssl_context(account.allow_self_signed)
    if account.encryption == 'ssl':
        imap = imaplib.IMAP4_SSL(host, account.port, ssl_context=ctx)
    elif account.encryption == 'starttls':
        imap = imaplib.IMAP4(host, account.port)
        imap.starttls(ssl_context=ctx)
    else:
        imap = imaplib.IMAP4(host, account.port)
    imap.login(account.login, account.password)
    # Leave the message UNSEEN: the daemon polls UID SEARCH UNSEEN.
    # Time2Internaldate(None) raises on Python 3.14.
    typ, data = imap.append(
        'INBOX',
        None,
        imaplib.Time2Internaldate(time.time()),
        raw_message,
    )
    imap.logout()
    if typ != 'OK':
        return False, f'APPEND failed: {typ} {data}'
    return True, 'IMAP APPEND INBOX OK'