"""Minimal RFC5321-ish SMTP server for local smoke tests (stdlib only)."""

from __future__ import annotations

import socketserver
import threading
from typing import List, Tuple


class _SmtpHandler(socketserver.StreamRequestHandler):
    messages: List[bytes] = []

    def handle(self) -> None:
        self.wfile.write(b'220 mail-tester.test ESMTP\r\n')
        in_data = False
        buf = bytearray()
        while True:
            line = self.rfile.readline()
            if not line:
                break
            if in_data:
                if line in (b'.\r\n', b'.\n'):
                    _SmtpHandler.messages.append(bytes(buf))
                    buf.clear()
                    in_data = False
                    self.wfile.write(b'250 Message accepted\r\n')
                elif line.startswith(b'..'):
                    buf.extend(line[1:])
                else:
                    buf.extend(line)
                continue
            upper = line.decode('ascii', errors='replace').upper()
            if upper.startswith('QUIT'):
                self.wfile.write(b'221 Bye\r\n')
                break
            if upper.startswith('DATA'):
                in_data = True
                self.wfile.write(b'354 End data with <CR><LF>.<CR><LF>\r\n')
            elif upper.startswith('EHLO'):
                self.wfile.write(b'250-localhost Hello\r\n250 PIPELINING\r\n')
            elif upper.startswith('HELO'):
                self.wfile.write(b'250 localhost\r\n')
            elif upper.startswith('MAIL FROM') or upper.startswith('RCPT TO'):
                self.wfile.write(b'250 OK\r\n')
            elif upper.startswith('RSET'):
                self.wfile.write(b'250 OK\r\n')
            elif upper.startswith('NOOP'):
                self.wfile.write(b'250 OK\r\n')
            else:
                self.wfile.write(b'250 OK\r\n')


class LocalSmtpServer:
    def __init__(self) -> None:
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.host = '127.0.0.1'
        self.port = 0

    def start(self) -> Tuple[str, int]:
        _SmtpHandler.messages = []
        self._server = socketserver.TCPServer((self.host, 0), _SmtpHandler)
        self._server.allow_reuse_address = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def received_count(self) -> int:
        return len(_SmtpHandler.messages)