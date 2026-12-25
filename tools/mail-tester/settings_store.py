"""Persist non-secret UI fields in a local JSON file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

SETTINGS_VERSION = 1
SECRET_KEYS = frozenset({'password', 'referent_password', 'imap_append_password'})


def settings_path() -> Path:
    return Path(__file__).resolve().parent / 'mail_tester_settings.json'


def default_settings() -> Dict[str, Any]:
    return {
        'version': SETTINGS_VERSION,
        'client': {
            'host': '',
            'port': '587',
            'encryption': 'starttls',
            'login': '',
            'to': '',
            'from_override': '',
            'imap_append': False,
            'referent_imap_host': '',
            'referent_imap_port': '993',
            'referent_imap_encryption': 'ssl',
            'referent_imap_login': '',
        },
        'referent': {
            'host': '',
            'port': '587',
            'encryption': 'starttls',
            'login': '',
            'to': '',
        },
        'allow_self_signed': False,
        'oversize_bytes': 200 * 1024 * 1024 + 1,
        'template_prefix': 'Re: ',
        'sent_folder': 'sent',
        'last_scenario_client': 'inbound_normal',
        'last_scenario_referent': 'outbound_normal',
    }


def _strip_secrets(data: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, val in data.items():
        if key in SECRET_KEYS:
            continue
        if isinstance(val, dict):
            out[key] = _strip_secrets(val)
        else:
            out[key] = val
    return out


def load_settings() -> Dict[str, Any]:
    path = settings_path()
    base = default_settings()
    if not path.is_file():
        return base
    try:
        with open(path, 'r', encoding='utf-8') as f:
            stored = json.load(f)
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(stored, dict):
        return base
    for section in ('client', 'referent'):
        if section in stored and isinstance(stored[section], dict):
            base[section].update(_strip_secrets(stored[section]))
    for key in (
        'allow_self_signed',
        'oversize_bytes',
        'template_prefix',
        'sent_folder',
        'last_scenario_client',
        'last_scenario_referent',
    ):
        if key in stored:
            base[key] = stored[key]
    return base


def save_settings(data: Dict[str, Any]) -> None:
    path = settings_path()
    to_write = _strip_secrets(data)
    to_write['version'] = SETTINGS_VERSION
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(to_write, f, ensure_ascii=False, indent=2)
        f.write('\n')