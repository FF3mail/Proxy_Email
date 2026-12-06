#!/usr/bin/env python3
"""Issue #236 / DEV-59 — panel assets load only from the panel host (NFR-17)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
_WEB = _REPO / "web"

_PANEL_PAGES = (
    _WEB / "index.php",
    _WEB / "logs.php",
    _WEB / "relationship-status.php",
)
_LOCAL_PANEL_CSS = "/assets/panel-tailwind.css"
_PANEL_CSS_FILE = _WEB / "assets" / "panel-tailwind.css"

# HTML tags whose src/href values load subresources (not navigation).
_LOAD_TAGS = frozenset({"link", "script", "img", "source", "video", "audio", "iframe", "embed", "object"})
_LINK_RESOURCE_RELS = frozenset(
    {
        "stylesheet",
        "preload",
        "prefetch",
        "icon",
        "shortcut icon",
        "apple-touch-icon",
        "mask-icon",
        "manifest",
        "font",
    }
)

_EXTERNAL_URL_RE = re.compile(r"(?:https?://|//)[^\s\"')>]+", re.I)
_TAG_RE = re.compile(
    r"<(?P<tag>link|script|img|source|video|audio|iframe|embed|object|a)\b[^>]*>",
    re.I,
)
_ATTR_RE = re.compile(
    r"""(?P<attr>href|src)\s*=\s*(?P<q>['"])(?P<val>.*?)(?P=q)""",
    re.I | re.S,
)
_REL_RE = re.compile(r"""rel\s*=\s*(?P<q>['"])(?P<val>.*?)(?P=q)""", re.I | re.S)
_STYLE_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\()?['"]?(?P<url>(?:https?://|//)[^'")\s;]+)""",
    re.I,
)
_STYLE_URL_RE = re.compile(
    r"""url\(\s*['"]?(?P<url>(?:https?://|//)[^'")\s]+)""",
    re.I,
)


def _is_external(url: str) -> bool:
    u = url.strip()
    return u.startswith("http://") or u.startswith("https://") or u.startswith("//")


def _iter_web_sources() -> list[Path]:
    out: list[Path] = []
    for pattern in ("**/*.php", "**/*.js", "**/*.css"):
        out.extend(_WEB.glob(pattern))
    return sorted(out)


def _external_resource_hits(text: str, path: Path) -> list[str]:
    hits: list[str] = []
    for m in _TAG_RE.finditer(text):
        tag = m.group("tag").lower()
        chunk = m.group(0)
        if tag == "a":
            continue
        rel_m = _REL_RE.search(chunk)
        rel_val = rel_m.group("val").lower() if rel_m else ""
        for am in _ATTR_RE.finditer(chunk):
            attr = am.group("attr").lower()
            val = am.group("val").strip()
            if not _is_external(val):
                continue
            if tag == "link":
                if attr != "href":
                    continue
                if rel_val and not any(r in rel_val for r in _LINK_RESOURCE_RELS):
                    continue
            elif attr != "src":
                continue
            hits.append(f"{path}: <{tag} {attr}={val!r}>")
    for m in _STYLE_IMPORT_RE.finditer(text):
        hits.append(f"{path}: @import {m.group('url')!r}")
    for m in _STYLE_URL_RE.finditer(text):
        url = m.group("url")
        if _is_external(url):
            hits.append(f"{path}: url({url!r})")
    return hits


class Issue236LocalPanelAssetsTests(unittest.TestCase):
    def test_no_cdn_tailwind_anywhere_under_web(self) -> None:
        for path in _iter_web_sources():
            self.assertNotIn(
                "cdn.tailwindcss.com",
                path.read_text(encoding="utf-8"),
                msg=str(path),
            )

    def test_panel_pages_reference_local_tailwind_css(self) -> None:
        for path in _PANEL_PAGES:
            src = path.read_text(encoding="utf-8")
            self.assertIn(_LOCAL_PANEL_CSS, src, msg=str(path))
            self.assertNotIn("cdn.tailwindcss.com", src, msg=str(path))

    def test_panel_tailwind_css_exists_and_nonempty(self) -> None:
        self.assertTrue(_PANEL_CSS_FILE.is_file(), msg=str(_PANEL_CSS_FILE))
        self.assertGreater(_PANEL_CSS_FILE.stat().st_size, 0)

    def test_web_has_no_external_subresource_loads(self) -> None:
        """Fail on external stylesheet/script/font/image loads under web/.

        Matching rules:
        - Scans ``web/**/*.php``, ``web/**/*.js``, and ``web/**/*.css``.
        - Flags ``src`` / ``href`` on tags that fetch subresources
          (``link`` with a resource ``rel`` such as stylesheet, ``script``, ``img``, …).
        - Flags ``@import`` and ``url()`` pointing at ``http(s)://`` or protocol-relative ``//``.
        - Does not flag ``<a href="https://...">`` navigation links.
        - Does not flag bare HTTPS strings in PHP data (e.g. OAuth ``doc_url`` fields)
          because they are not emitted as subresource attributes in these sources.
        """
        all_hits: list[str] = []
        for path in _iter_web_sources():
            hits = _external_resource_hits(path.read_text(encoding="utf-8"), path)
            all_hits.extend(hits)
        self.assertEqual(all_hits, [])


if __name__ == "__main__":
    unittest.main()