"""Synchronous loopback socket for imaplib wire tests."""
from __future__ import annotations

from typing import Callable


def default_imap_responder(data: bytes) -> list[bytes]:
    line = data.strip()
    if not line:
        return []
    tag = line.split()[0]
    upper = line.upper()
    if b'CAPABILITY' in upper:
        return [b'* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n', tag + b' OK CAPABILITY completed\r\n']
    if b'LOGOUT' in upper:
        return [tag + b' OK LOGOUT completed\r\n']
    if b'LOGIN' in upper:
        return [tag + b' OK LOGIN completed\r\n']
    if b'SEARCH' in upper:
        return [tag + b' OK SEARCH completed\r\n']
    return [tag + b' OK completed\r\n']


class LoopbackImapSocket:
    """Minimal socket stand-in; scripts replies when the client sendall() runs."""

    def __init__(self, responder: Callable[[bytes], list[bytes]] | None = None) -> None:
        self._responder = responder or default_imap_responder
        self._rx = bytearray(b'* OK [CAPABILITY IMAP4rev1] ready\r\n')
        self._tx = bytearray()
        self.login_lines: list[bytes] = []
        self._timeout: float | None = None

    def sendall(self, data: bytes) -> None:
        self._tx.extend(data)
        if b' LOGIN ' in data.upper():
            self.login_lines.append(bytes(data))
        for chunk in self._responder(data):
            self._rx.extend(chunk)

    def recv(self, nbytes: int) -> bytes:
        if not self._rx and self._timeout is not None:
            raise TimeoutError()
        chunk = bytes(self._rx[:nbytes])
        del self._rx[:nbytes]
        return chunk

    def settimeout(self, value: float | None) -> None:
        self._timeout = value

    def close(self) -> None:
        return

    def shutdown(self, *_a, **_k) -> None:
        return

    def makefile(self, mode: str = 'rb', *_, **__):
        import io

        sock = self

        class _Reader(io.RawIOBase):
            def readable(self) -> bool:
                return True

            def readinto(self, buffer) -> int:
                data = sock.recv(len(buffer))
                if not data:
                    return 0
                buffer[: len(data)] = data
                return len(data)

        return io.BufferedReader(_Reader())