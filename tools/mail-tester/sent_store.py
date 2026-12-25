"""Save exact sent RFC822 bytes and decoded attachments for later comparison."""

from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from email import message_from_bytes, policy
from pathlib import Path
from typing import List, Optional, Sequence


_UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    'CON', 'PRN', 'AUX', 'NUL',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
}


@dataclass(frozen=True)
class SavedCopy:
    eml_path: Path
    attachments_dir: Path
    sha256_path: Path
    attachment_paths: List[Path]


def app_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resolve_sent_dir(folder_value: str) -> Path:
    raw = (folder_value or '').strip() or 'sent'
    path = Path(raw)
    if not path.is_absolute():
        path = app_dir() / path
    return path


def safe_attachment_filename(name: Optional[str], index: int) -> str:
    raw = (name or '').replace('\\', '/')
    base = raw.split('/')[-1].strip()
    base = _UNSAFE_CHARS.sub('_', base).strip(' .')
    if base in ('', '.', '..'):
        base = f'attachment_{index}'
    stem = base.split('.')[0].upper()
    if stem in _WINDOWS_RESERVED:
        base = f'_{base}'
    return base


def _unique_name(directory: Path, filename: str) -> str:
    candidate = filename
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    n = 2
    while (directory / candidate).exists():
        candidate = f'{stem}_{n}{suffix}'
        n += 1
    return candidate


def _part_payload_bytes(part) -> bytes:
    decoded = part.get_payload(decode=True)
    if decoded is not None:
        return decoded
    payload = part.get_payload()
    if isinstance(payload, list):
        chunks: List[bytes] = []
        for item in payload:
            if hasattr(item, 'as_bytes'):
                chunks.append(item.as_bytes(policy=policy.SMTP))
            elif isinstance(item, bytes):
                chunks.append(item)
            elif isinstance(item, str):
                chunks.append(item.encode('utf-8', 'replace'))
        return b''.join(chunks)
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        charset = part.get_content_charset() or 'utf-8'
        return payload.encode(charset, 'replace')
    return b''


def extract_attachments(raw_message: bytes) -> List[tuple[str, bytes]]:
    msg = message_from_bytes(raw_message, policy=policy.SMTP)
    found: List[tuple[str, bytes]] = []
    index = 1
    parts: Sequence = msg.walk() if msg.is_multipart() else (msg,)
    for part in parts:
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        if disposition != 'attachment' and not filename:
            continue
        if part.get_content_maintype() == 'multipart':
            continue
        safe = safe_attachment_filename(filename, index)
        found.append((safe, _part_payload_bytes(part)))
        index += 1
    return found


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp_and_base(sent_dir: Path, scenario_id: str, when: Optional[datetime]) -> str:
    stamp = (when or datetime.now()).strftime('%Y%m%d_%H%M%S')
    base = f'{stamp}_{scenario_id}'
    candidate = base
    n = 2
    while (sent_dir / f'{candidate}.eml').exists() or (sent_dir / candidate).exists():
        candidate = f'{base}_{n}'
        n += 1
    return candidate


def save_sent_copy(
    raw_message: bytes,
    scenario_id: str,
    folder_value: str,
    *,
    when: Optional[datetime] = None,
) -> SavedCopy:
    sent_dir = resolve_sent_dir(folder_value)
    sent_dir.mkdir(parents=True, exist_ok=True)
    base = _stamp_and_base(sent_dir, scenario_id, when)
    eml_path = sent_dir / f'{base}.eml'
    attachments_dir = sent_dir / base
    sha256_path = sent_dir / f'{base}.sha256'
    eml_path.write_bytes(raw_message)
    attachments_dir.mkdir(parents=True, exist_ok=True)
    attachment_paths: List[Path] = []
    hash_lines = [f'{_sha256_hex(raw_message)}  {eml_path.name}']
    for index, (name, payload) in enumerate(extract_attachments(raw_message), start=1):
        unique = _unique_name(attachments_dir, name)
        dest = attachments_dir / unique
        dest.write_bytes(payload)
        # Refuse any resolved path outside the attachments folder.
        dest.resolve().relative_to(attachments_dir.resolve())
        attachment_paths.append(dest)
        hash_lines.append(f'{_sha256_hex(payload)}  {base}/{unique}')
    sha256_path.write_text('\n'.join(hash_lines) + '\n', encoding='utf-8')
    return SavedCopy(
        eml_path=eml_path,
        attachments_dir=attachments_dir,
        sha256_path=sha256_path,
        attachment_paths=attachment_paths,
    )
