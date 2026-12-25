#!/usr/bin/env python3
"""Standalone smoke send to a local test SMTP server."""

from __future__ import annotations

import sys

from builders import build_message
from local_smtp_server import LocalSmtpServer
from transport import MailAccount, send_smtp


def main() -> int:
    srv = LocalSmtpServer()
    host, port = srv.start()
    print(f'local SMTP listening on {host}:{port}')
    raw = build_message(
        'inbound_normal',
        from_addr='smoke@local.test',
        to_addr='dest@local.test',
        oversize_bytes=0,
    )
    acct = MailAccount(
        host=host, port=port, encryption='plain', login='', password=''
    )
    mid, summary = send_smtp(acct, raw, 'smoke@local.test', 'dest@local.test')
    print(f'Message-ID={mid}')
    print(f'server_response={summary}')
    print(f'received_messages={srv.received_count}')
    srv.stop()
    return 0 if srv.received_count == 1 and 'OK' in summary.upper() else 1


if __name__ == '__main__':
    sys.exit(main())