"""Build test MIME messages in memory (stdlib only)."""

from __future__ import annotations

import io
import zipfile
from email import encoders, policy
from email.mime.base import MIMEBase
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from typing import List, Optional, Sequence, Tuple

DEFAULT_OVERSIZE_BYTES = 2 * 1024 * 1024


def _tiny_zip(name: str = 'payload.txt', data: bytes = b'test') -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, data)
    return buf.getvalue()


def _stored_zip(name: str, data: bytes) -> bytes:
    """Uncompressed ZIP so the attachment size stays on the wire."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as zf:
        zf.writestr(name, data)
    return buf.getvalue()


def _incompressible_bytes(length: int) -> bytes:
    """Deterministic bytes that do not collapse under DEFLATE."""
    if length <= 0:
        return b''
    return bytes((i * 37 + 11) % 256 for i in range(length))


def _attach_bytes(
    mixed: MIMEMultipart,
    payload: bytes,
    filename: Optional[str],
    maintype: str = 'application',
    subtype: str = 'octet-stream',
) -> None:
    part = MIMEBase(maintype, subtype, policy=policy.SMTP)
    part.set_payload(payload)
    encoders.encode_base64(part)
    if filename is None:
        part.add_header('Content-Disposition', 'attachment')
    else:
        part.add_header('Content-Disposition', 'attachment', filename=filename)
    mixed.attach(part)


def build_message(
    scenario_id: str,
    *,
    from_addr: str,
    to_addr: str,
    oversize_bytes: int,
    template_prefix: str = 'Re: ',
) -> bytes:
    """Return raw RFC822 bytes for a scenario."""
    builders = {
        'inbound_normal': _inbound_normal,
        'inbound_multi': _inbound_multi,
        'inbound_wrong_subject': _inbound_wrong_subject,
        'inbound_disallowed_ext': _inbound_disallowed_ext,
        'inbound_no_attachments': _inbound_no_attachments,
        'inbound_too_many': _inbound_too_many,
        'inbound_nameless': _inbound_nameless,
        'inbound_oversize': lambda f, t: _inbound_oversize(f, t, oversize_bytes),
        'inbound_nested': _inbound_nested,
        'inbound_unknown_sender_hint': _inbound_unknown_sender_hint,
        'outbound_normal': _outbound_normal,
        'outbound_wrong_subject': _outbound_wrong_subject,
        'outbound_template_subject': lambda f, t: _outbound_template_subject(
            f, t, template_prefix
        ),
    }
    fn = builders.get(scenario_id)
    if fn is None:
        raise ValueError(f'unknown scenario: {scenario_id}')
    return fn(from_addr, to_addr)


def _envelope(from_addr: str, to_addr: str, subject: str) -> MIMEMultipart:
    mixed = MIMEMultipart('mixed', policy=policy.SMTP)
    mixed['From'] = from_addr
    mixed['To'] = to_addr
    mixed['Date'] = formatdate(localtime=True)
    mixed['Message-ID'] = make_msgid()
    mixed['Subject'] = subject
    mixed.attach(MIMEText('Тестовое письмо mail-tester.', 'plain', 'utf-8', policy=policy.SMTP))
    return mixed


def _inbound_normal(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    _attach_bytes(mixed, _tiny_zip(), 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_multi(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'ignored-for-images')
    _attach_bytes(mixed, b'\xff\xd8\xff\xe0' + b'\x00' * 20, 'p.jpg', 'image', 'jpeg')
    _attach_bytes(mixed, b'\x89PNG\r\n' + b'\x00' * 16, 'q.png', 'image', 'png')
    _attach_bytes(mixed, b'other', 'p.jpg')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_wrong_subject(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'Отчёт')
    _attach_bytes(mixed, _tiny_zip(), 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_disallowed_ext(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'x.exe')
    _attach_bytes(mixed, b'MZ', 'x.exe')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_no_attachments(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'Тест')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_too_many(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'many')
    for i in range(21):
        _attach_bytes(mixed, b'x', f'img{i}.png', 'image', 'png')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_nameless(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    _attach_bytes(mixed, _tiny_zip(), None)
    return mixed.as_bytes(policy=policy.SMTP)


def _oversize_raw(from_addr: str, to_addr: str, payload_len: int) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    payload = _stored_zip('big.bin', _incompressible_bytes(max(payload_len, 0)))
    _attach_bytes(mixed, payload, 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_oversize(from_addr: str, to_addr: str, target_size: int) -> bytes:
    """Build a letter whose RFC822 size is at least target_size (whole message)."""
    target = int(target_size) if target_size else DEFAULT_OVERSIZE_BYTES
    if target < 1:
        target = DEFAULT_OVERSIZE_BYTES
    # Base64 expands stored ZIP bytes by about 4/3; start near the target.
    payload_len = max(int(target * 3 / 4) - 800, 0)
    raw = _oversize_raw(from_addr, to_addr, payload_len)
    for _ in range(24):
        size = len(raw)
        if size >= target and size - target <= 256:
            return raw
        delta = target - size
        step = int(delta * 3 / 4)
        if step == 0:
            step = 1 if delta > 0 else -1
        payload_len = max(0, payload_len + step)
        raw = _oversize_raw(from_addr, to_addr, payload_len)
    if len(raw) < target:
        while len(raw) < target:
            payload_len += max(64, int((target - len(raw)) * 3 / 4))
            raw = _oversize_raw(from_addr, to_addr, payload_len)
    return raw


def _inbound_nested(from_addr: str, to_addr: str) -> bytes:
    inner = MIMEText('inner', 'plain', 'utf-8', policy=policy.SMTP)
    inner['Subject'] = 'inner'
    inner['From'] = from_addr
    inner['To'] = to_addr
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    nested = MIMEMessage(inner, policy=policy.SMTP)
    nested.add_header('Content-Disposition', 'attachment', filename='fwd.eml')
    mixed.attach(nested)
    _attach_bytes(mixed, _tiny_zip(), 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _inbound_unknown_sender_hint(from_addr: str, to_addr: str) -> bytes:
    """Same body as normal; From is replaced by caller / UI hint (unregistered address)."""
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    _attach_bytes(mixed, _tiny_zip(), 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _outbound_normal(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'a.zip')
    _attach_bytes(mixed, _tiny_zip(), 'a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def _outbound_wrong_subject(from_addr: str, to_addr: str) -> bytes:
    mixed = _envelope(from_addr, to_addr, 'Отчёт')
    _attach_bytes(mixed, _tiny_zip('photo.jpg'), 'Photo.JPG')
    return mixed.as_bytes(policy=policy.SMTP)


def _outbound_template_subject(
    from_addr: str, to_addr: str, template_prefix: str
) -> bytes:
    mixed = _envelope(from_addr, to_addr, f'{template_prefix}a.zip')
    return mixed.as_bytes(policy=policy.SMTP)


def list_attachment_names(raw: bytes) -> List[str]:
    from email import message_from_bytes

    msg = message_from_bytes(raw, policy=policy.SMTP)
    names: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() != 'attachment':
                continue
            fn = part.get_filename()
            names.append(fn if fn else '')
    return names


def subject_of(raw: bytes) -> str:
    from email import message_from_bytes

    msg = message_from_bytes(raw, policy=policy.SMTP)
    return str(msg.get('Subject') or '')


def scenario_panel_meta(raw: bytes) -> str:
    names = list_attachment_names(raw)
    shown = ', '.join(n if n else '(без имени)' for n in names) if names else 'нет'
    return (
        f'Тема: {subject_of(raw)}\n'
        f'Размер письма: {len(raw)} байт\n'
        f'Вложения ({len(names)}): {shown}'
    )