#!/usr/bin/env python3
"""Rebuild docs/DELTA_transit_admin_guide.pdf from docs/guide/*.md (WeasyPrint only)."""

from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUIDE_DIR = ROOT / "docs" / "guide"
CSS_FILE = GUIDE_DIR / "admin_guide_print.css"
OUT = ROOT / "docs" / "DELTA_transit_admin_guide.pdf"

GUIDE_VERSION = "4.3"
CODE_COMMIT = "53eabd57e7014008ed03c0ae3863f053b029aec4"
CODE_COMMIT_SHORT = "53eabd5"

# LIM-5 panel HTTP limits — same values as configure_limits.sh / SPEC LIM-5.
# tests/test_issue_229_request_limits.py asserts these literals stay in this file.
PANEL_LIMIT_DOC_MARKERS = (
    '"client_max_body_size", "2M"',
    '"upload_max_filesize", "2M"',
    '"memory_limit", "256M"',
)

CHAPTERS = (
    "01-overview.md",
    "02-requirements.md",
    "03-installation.md",
    "04-configuration.md",
    "05-web-panel.md",
    "06-operations.md",
    "07-troubleshooting.md",
    "08-security.md",
    "09-backup-restore.md",
    "10-deployment-checklist.md",
)

_CHAPTER_FOOTER_RE = re.compile(r"^\*Предыдущий:.*\*Следующий:.*\*$", re.MULTILINE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _strip_chapter_footer(text: str) -> str:
    lines = [line for line in text.splitlines() if not line.startswith("*Предыдущий:")]
    return "\n".join(lines).strip()


def _flatten_internal_links(text: str) -> str:
    """Cross-chapter .md links become visible text (PDF is one document)."""

    def _repl(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        if target.endswith(".md") or ".md#" in target:
            if label == target or target in label:
                return label
            return f"{label} ({target})"
        return match.group(0)

    return _MD_LINK_RE.sub(_repl, text)


def _load_markdown_corpus() -> str:
    chunks: list[str] = []
    for name in CHAPTERS:
        path = GUIDE_DIR / name
        if not path.is_file():
            raise SystemExit(f"Missing chapter: {path}")
        raw = path.read_text(encoding="utf-8")
        chunks.append(_flatten_internal_links(_strip_chapter_footer(raw)))
    return "\n\n".join(chunks)


def _build_html(corpus_md: str, build_date: str) -> str:
    import markdown

    md = markdown.Markdown(
        extensions=[
            "tables",
            "fenced_code",
            "sane_lists",
            "toc",
        ],
        extension_configs={
            "toc": {
                "title": "Содержание",
                "toc_depth": "2-3",
            }
        },
    )
    body_html = md.convert(corpus_md)
    toc_html = md.toc or "<p>Содержание недоступно.</p>"

    title_html = f"""
<section id="title-page" class="title-page">
  <div class="title-band"></div>
  <h1>DELTA-transit</h1>
  <p class="subtitle">Руководство системного администратора</p>
  <p>Версия руководства: <strong>{GUIDE_VERSION}</strong></p>
  <p>Тестируемый коммит кода: <code>{CODE_COMMIT_SHORT}</code>
     (<code>{CODE_COMMIT}</code>)</p>
  <p>Дата сборки PDF: {build_date}</p>
  <p class="meta">Источник: каталог <code>docs/guide/</code> (Markdown), порядок глав 01–10.</p>
</section>
"""
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8"/>
  <title>DELTA-transit — руководство администратора</title>
</head>
<body>
{title_html}
<div class="page-break"></div>
<nav class="toc" id="table-of-contents">
{toc_html}
</nav>
<div class="page-break"></div>
<main class="guide-body">
{body_html}
</main>
</body>
</html>
"""


def build_pdf() -> None:
    if not CSS_FILE.is_file():
        raise SystemExit(f"Missing stylesheet: {CSS_FILE}")

    build_date = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    corpus = _load_markdown_corpus()
    html_doc = _build_html(corpus, build_date)

    from weasyprint import CSS, HTML

    HTML(string=html_doc, base_url=str(GUIDE_DIR)).write_pdf(
        str(OUT),
        stylesheets=[CSS(filename=str(CSS_FILE))],
    )


def main() -> None:
    try:
        build_pdf()
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            f"PDF build failed ({exc}). Install: pip install markdown weasyprint "
            "(Linux: system libraries for Pango/Cairo)."
        ) from exc
    print(f"Wrote {OUT} via WeasyPrint ({len(CHAPTERS)} chapters)")


if __name__ == "__main__":
    main()