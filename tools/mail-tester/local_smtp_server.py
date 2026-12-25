"""Minimal RFC5321-ish SMTP server for local smoke tests (stdlib only)."""

from __future__ import annotations

import base64
import socketserver
import threading
from typing import List, Optional, Tuple


class _SmtpHandler(socketserver.StreamRequestHandler):
    messages: List[bytes] = []
    auth_user: Optional[str] = None
    auth_password: Optional[str] = None

    def handle(self) -> None:
        self.wfile.write(b'220 mail-tester.test ESMTP\r\n')
        in_data = False
        authenticated = self.auth_user is None
        auth_login_step = 0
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
            if auth_login_step:
                decoded = base64.b64decode(line.strip() or b'').decode('utf-8', 'replace')
                if auth_login_step == 1:
                    self._login_user = decoded
                    auth_login_step = 2
                    self.wfile.write(b'334 UGFzc3dvcmQ6\r\n')
                    continue
                if (
                    self._login_user == (self.auth_user or '')
                    and decoded == (self.auth_password or '')
                ):
                    authenticated = True
                    self.wfile.write(b'235 Authentication successful\r\n')
                else:
                    self.wfile.write(b'535 Authentication failed\r\n')
                auth_login_step = 0
                continue
            upper = line.decode('ascii', errors='replace').upper()
            if upper.startswith('QUIT'):
                self.wfile.write(b'221 Bye\r\n')
                break
            if upper.startswith('EHLO'):
                self.wfile.write(b'250-localhost Hello\r\n')
                if self.auth_user is not None:
                    self.wfile.write(b'250-AUTH PLAIN LOGIN\r\n')
                self.wfile.write(b'250 PIPELINING\r\n')
            elif upper.startswith('HELO'):
                self.wfile.write(b'250 localhost\r\n')
            elif upper.startswith('AUTH PLAIN'):
                parts = line.decode('ascii', errors='replace').strip().split(' ', 2)
                if len(parts) == 3:
                    payload = parts[2]
                else:
                    self.wfile.write(b'334 \r\n')
                    payload = self.rfile.readline().decode('ascii', errors='replace').strip()
                try:
                    raw = base64.b64decode(payload).decode('utf-8', 'replace')
                    _authzid, user, password = (raw.split('\x00') + ['', '', ''])[:3]
                except Exception:
                    self.wfile.write(b'535 Authentication failed\r\n')
                    continue
                if user == (self.auth_user or '') and password == (self.auth_password or ''):
                    authenticated = True
                    self.wfile.write(b'235 Authentication successful\r\n')
                else:
                    self.wfile.write(b'535 Authentication failed\r\n')
            elif upper.startswith('AUTH LOGIN'):
                auth_login_step = 1
                self._login_user = ''
                self.wfile.write(b'334 VXNlcm5hbWU6\r\n')
            elif upper.startswith('MAIL FROM') or upper.startswith('RCPT TO') or upper.startswith('DATA'):
                if not authenticated:
                    self.wfile.write(b'530 Authentication required\r\n')
                    continue
                if upper.startswith('DATA'):
                    in_data = True
                    self.wfile.write(b'354 End data with <CR><LF>.<CR><LF>\r\n')
                else:
                    self.wfile.write(b'250 OK\r\n')
            elif upper.startswith('RSET'):
                self.wfile.write(b'250 OK\r\n')
            elif upper.startswith('NOOP'):
                self.wfile.write(b'250 OK\r\n')
            else:
                self.wfile.write(b'250 OK\r\n')


class LocalSmtpServer:
    def __init__(self, username: Optional[str] = None, password: Optional[str] = None) -> None:
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.host = '127.0.0.1'
        self.port = 0
        self.username = username
        self.password = password

    def start(self) -> Tuple[str, int]:
        _SmtpHandler.messages = []
        _SmtpHandler.auth_user = self.username
        _SmtpHandler.auth_password = self.password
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

    @property
    def received_messages(self) -> List[bytes]:
        return list(_SmtpHandler.messages)
