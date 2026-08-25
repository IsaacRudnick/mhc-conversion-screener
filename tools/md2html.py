#!/usr/bin/env python3
"""Zero-dependency Markdown -> single-file HTML renderer for this project's docs.

Used by ``build-readme.bat`` to turn ``README.md`` into a ``README.html`` that can
be handed to someone who does not have a Markdown viewer, opened by double-click,
emailed as one file, and printed.

Why not `markdown` / `mistune` from PyPI:

    The HTML doc is a deliverable, and a deliverable should not depend on the
    network, on pip, or on the project's .venv having been built. This module
    imports nothing outside the standard library, so ``build-readme.bat`` works
    against a bare Python 3.8+ interpreter on a machine that has never run the
    screener.

Supported Markdown -- deliberately the subset this repo's docs actually use:

    ATX headings (# .. ######) with GitHub-compatible anchor slugs
    Pipe tables, including the :---: / ---: alignment row
    Fenced code blocks (``` with an optional language word)
    Bulleted and numbered lists, nested, with indented continuation lines
    Blockquotes
    Horizontal rules (---)
    Inline: `code`, **bold**, _italic_, ~~strike~~, [text](url)

Anything else is passed through as escaped text rather than guessed at.

Output is one self-contained file: CSS is inlined, there is no JavaScript and no
external request of any kind, so it renders identically offline and behind a
corporate proxy. It carries a light and a dark theme (following the reader's OS
setting) and a print stylesheet.

Usage:

    python tools/md2html.py README.md
    python tools/md2html.py README.md -o build/README.html
    python tools/md2html.py README.md design.md      # cross-links rewritten

Exit codes: 0 ok, 1 bad usage / unreadable input, 2 write failure.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
import unicodedata
from pathlib import Path

__all__ = ["convert", "render_body", "slugify"]

# --------------------------------------------------------------------------- #
# Block-level patterns
# --------------------------------------------------------------------------- #

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s{0,3}(?:-\s*-\s*-[-\s]*|\*\s*\*\s*\*[\*\s]*|_\s*_\s*_[_\s]*)$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+.-]*)\s*$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d{1,9}[.)])(\s+)(.*)$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")

#: A table's alignment row. Requires a pipe, which is what keeps a bare ``---``
#: (a horizontal rule) from being mistaken for a single-column table.
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

# --------------------------------------------------------------------------- #
# Inline-level patterns
# --------------------------------------------------------------------------- #

#: Backtick runs. The run length must match on both sides, so ``a ` b`` works.
_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_LINK_RE = re.compile(r"!?\[([^\]]*)\]\(\s*<?([^)>\s]*)>?(?:\s+\"([^\"]*)\")?\s*\)")
_STRONG_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.DOTALL)
_EM_STAR_RE = re.compile(r"(?<!\*)\*(?=\S)([^*]+?)(?<=\S)\*(?!\*)")
#: Underscore emphasis only at word boundaries, so ``mhc_ownership_pct`` written
#: outside backticks is left alone instead of turning into italics.
_EM_UNDER_RE = re.compile(r"(?<![\w`])_(?=\S)([^_]+?)(?<=\S)_(?![\w`])")

#: Placeholder for an extracted code span: NUL, index, NUL. Survives html.escape.
_PLACEHOLDER_RE = re.compile("\x00(\\d+)\x00")

_SAFE_SCHEME_RE = re.compile(r"^(?:https?:|mailto:|#|[^:]*$)", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Inline rendering
# --------------------------------------------------------------------------- #


def slugify(text: str) -> str:
    """GitHub-compatible heading anchor, computed from a heading's *plain text*.

    ``"Column reference"`` -> ``"column-reference"``;
    ``"`exclusion_reason` -- Audit sheet only"`` -> ``"exclusion_reason--audit-sheet-only"``.

    Underscores survive (GitHub keeps them: ``_`` is a word character), which is
    why several column names in this project's docs are linkable at all. Any
    leftover Markdown punctuation is stripped defensively, but callers should
    pass text that has already had its inline markup resolved.
    """
    text = _CODE_RE.sub(lambda m: m.group(2), text)
    text = _LINK_RE.sub(lambda m: m.group(1), text)
    text = re.sub(r"[*~`]", "", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().strip()
    # GitHub's exact rule: drop everything that is not a word character, a
    # space or a hyphen, then turn each remaining space into a hyphen WITHOUT
    # collapsing runs. "`x` -- Audit only" therefore keeps its double hyphen,
    # so a [link](#x--audit-only) written against GitHub resolves here too.
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s", "-", text)


def _sanitize_href(url: str, link_map: dict[str, str]) -> str:
    """Rewrite sibling ``.md`` links and refuse anything but http/mailto/anchors.

    ``link_map`` holds the documents being converted in this run (``design.md`` ->
    ``design.html``); a ``.md`` target that is not being converted is left alone,
    because the file it points at does ship alongside the HTML.
    """
    url = url.strip()
    if not url:
        return "#"
    if not _SAFE_SCHEME_RE.match(url):  # javascript:, data:, ...
        return "#"
    base, _, fragment = url.partition("#")
    mapped = link_map.get(base.lower())
    if mapped is not None:
        url = mapped + (("#" + fragment) if fragment else "")
    return url


def render_inline(text: str, link_map: dict[str, str] | None = None) -> str:
    """Render one run of inline Markdown to HTML.

    Order matters and is load-bearing:

    1. code spans are lifted out first, so their contents are never treated as
       Markdown (``**`` inside backticks stays literal);
    2. everything else is HTML-escaped exactly once;
    3. emphasis runs before links, so an ``_`` inside a URL cannot be eaten;
    4. code spans are put back, escaped on the way in.
    """
    link_map = link_map or {}
    codes: list[str] = []

    def stash(match: re.Match) -> str:
        codes.append(match.group(2))
        return f"\x00{len(codes) - 1}\x00"

    text = _CODE_RE.sub(stash, text)
    text = html.escape(text, quote=True)

    text = _STRONG_RE.sub(r"<strong>\1</strong>", text)
    text = _STRIKE_RE.sub(r"<del>\1</del>", text)
    text = _EM_STAR_RE.sub(r"<em>\1</em>", text)
    text = _EM_UNDER_RE.sub(r"<em>\1</em>", text)

    def link(match: re.Match) -> str:
        label, url, title = match.group(1), match.group(2), match.group(3)
        href = _sanitize_href(html.unescape(url), link_map)
        href = html.escape(href, quote=True)
        attrs = f' title="{title}"' if title else ""
        if match.group(0).startswith("!"):
            return f'<img src="{href}" alt="{label}"{attrs}>'
        external = ' target="_blank" rel="noopener noreferrer"' if href.startswith("http") else ""
        return f'<a href="{href}"{attrs}{external}>{label}</a>'

    text = _LINK_RE.sub(link, text)
    text = text.replace("  \n", "<br>\n")

    return _PLACEHOLDER_RE.sub(
        lambda m: "<code>" + html.escape(codes[int(m.group(1))], quote=True) + "</code>", text
    )


# --------------------------------------------------------------------------- #
# Block rendering
# --------------------------------------------------------------------------- #


class _Renderer:
    """Line-oriented block parser. One instance per document."""

    def __init__(self, link_map: dict[str, str] | None = None) -> None:
        self.link_map = link_map or {}
        #: (level, slug, plain text) for every heading, in document order.
        self.headings: list[tuple[int, str, str]] = []
        self._seen_slugs: dict[str, int] = {}

    # -- helpers ---------------------------------------------------------- #

    def _inline(self, text: str) -> str:
        return render_inline(text, self.link_map)

    def _unique_slug(self, text: str) -> str:
        slug = slugify(text) or "section"
        count = self._seen_slugs.get(slug, 0)
        self._seen_slugs[slug] = count + 1
        return slug if count == 0 else f"{slug}-{count}"

    @staticmethod
    def _indent_of(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _starts_block(self, line: str) -> bool:
        """True for a line that must interrupt an open paragraph."""
        return bool(
            not line.strip()
            or _HEADING_RE.match(line)
            or _HR_RE.match(line)
            or _FENCE_RE.match(line)
            or _QUOTE_RE.match(line)
            or _LIST_RE.match(line)
        )

    # -- entry point ------------------------------------------------------ #

    def render(self, lines: list[str]) -> str:
        out: list[str] = []
        i = 0
        n = len(lines)

        while i < n:
            line = lines[i]

            if not line.strip():
                i += 1
                continue

            fence = _FENCE_RE.match(line)
            if fence:
                i = self._code_block(lines, i, fence, out)
                continue

            heading = _HEADING_RE.match(line)
            if heading:
                level = len(heading.group(1))
                raw = heading.group(2)
                # Resolve inline markup, drop the tags, then undo the escaping:
                # `headings` holds PLAIN text, so the slug sees real characters
                # and the table of contents escapes exactly once.
                plain = html.unescape(re.sub(r"<[^>]+>", "", self._inline(raw)))
                slug = self._unique_slug(plain)
                self.headings.append((level, slug, plain))
                out.append(
                    f'<h{level} id="{slug}">{self._inline(raw)}'
                    f'<a class="anchor" href="#{slug}" aria-label="Link to this section">#</a>'
                    f"</h{level}>"
                )
                i += 1
                continue

            if _HR_RE.match(line):
                out.append("<hr>")
                i += 1
                continue

            if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
                i = self._table(lines, i, out)
                continue

            if _QUOTE_RE.match(line):
                i = self._blockquote(lines, i, out)
                continue

            if _LIST_RE.match(line):
                i = self._list(lines, i, out)
                continue

            i = self._paragraph(lines, i, out)

        return "\n".join(out)

    # -- individual blocks ------------------------------------------------ #

    def _code_block(self, lines: list[str], i: int, fence: re.Match, out: list[str]) -> int:
        marker, lang = fence.group(1), fence.group(2)
        body: list[str] = []
        i += 1
        while i < len(lines):
            closing = _FENCE_RE.match(lines[i])
            if closing and closing.group(1)[0] == marker[0] and len(closing.group(1)) >= len(marker):
                i += 1
                break
            body.append(lines[i])
            i += 1
        cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
        code = html.escape("\n".join(body), quote=False)
        out.append(f"<pre><code{cls}>{code}</code></pre>")
        return i

    @staticmethod
    def _split_row(line: str) -> list[str]:
        """Split a table row on unescaped pipes, dropping the outer ones."""
        line = line.strip()
        if line.startswith("|"):
            line = line[1:]
        if line.endswith("|") and not line.endswith("\\|"):
            line = line[:-1]
        cells = re.split(r"(?<!\\)\|", line)
        return [c.strip().replace("\\|", "|") for c in cells]

    def _table(self, lines: list[str], i: int, out: list[str]) -> int:
        header = self._split_row(lines[i])
        aligns: list[str] = []
        for spec in self._split_row(lines[i + 1]):
            left, right = spec.startswith(":"), spec.endswith(":")
            aligns.append(
                "center" if left and right else "right" if right else "left" if left else ""
            )
        i += 2

        rows: list[list[str]] = []
        while i < len(lines) and lines[i].strip() and "|" in lines[i]:
            rows.append(self._split_row(lines[i]))
            i += 1

        def style(index: int) -> str:
            align = aligns[index] if index < len(aligns) else ""
            return f' style="text-align:{align}"' if align else ""

        parts = ['<div class="table-wrap">', "<table>", "<thead>", "<tr>"]
        parts += [f"<th{style(k)}>{self._inline(c)}</th>" for k, c in enumerate(header)]
        parts += ["</tr>", "</thead>", "<tbody>"]
        for row in rows:
            row = (row + [""] * len(header))[: len(header)]
            parts.append("<tr>")
            parts += [f"<td{style(k)}>{self._inline(c)}</td>" for k, c in enumerate(row)]
            parts.append("</tr>")
        parts += ["</tbody>", "</table>", "</div>"]
        out.append("\n".join(parts))
        return i

    def _blockquote(self, lines: list[str], i: int, out: list[str]) -> int:
        body: list[str] = []
        while i < len(lines):
            match = _QUOTE_RE.match(lines[i])
            if match:
                body.append(match.group(1))
            elif lines[i].strip():  # lazy continuation
                body.append(lines[i])
            else:
                break
            i += 1
        out.append("<blockquote>\n" + _Renderer(self.link_map).render(body) + "\n</blockquote>")
        return i

    def _list(self, lines: list[str], i: int, out: list[str]) -> int:
        first = _LIST_RE.match(lines[i])
        assert first is not None
        base = len(first.group(1))
        ordered = not first.group(2)[0] in "-*+"
        start = int(first.group(2)[:-1]) if ordered else 1

        items: list[list[str]] = []
        content_indent = 0
        loose = False

        while i < len(lines):
            line = lines[i]

            if not line.strip():
                j = i + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j >= len(lines):
                    break
                nxt = lines[j]
                nxt_indent = self._indent_of(nxt)
                if (_LIST_RE.match(nxt) and nxt_indent == base) or nxt_indent > base:
                    loose = True
                    if items:
                        items[-1].append("")
                    i = j
                    continue
                break

            indent = self._indent_of(line)
            match = _LIST_RE.match(line)

            if match and indent == base:
                content_indent = len(match.group(1)) + len(match.group(2)) + len(match.group(3))
                items.append([match.group(4)])
            elif not items:
                break
            elif indent > base:
                strip = min(indent, content_indent)
                items[-1].append(line[strip:])
            elif match:  # a marker at a lower indent: this list is over
                break
            else:  # lazy continuation of the current item
                items[-1].append(line.strip())
            i += 1

        rendered: list[str] = []
        for item in items:
            body = _Renderer(self.link_map).render(item)
            if not loose and body.startswith("<p>") and body.endswith("</p>") and body.count("<p>") == 1:
                body = body[3:-4]
            rendered.append(f"<li>{body}</li>")

        tag = "ol" if ordered else "ul"
        attr = f' start="{start}"' if ordered and start != 1 else ""
        out.append(f"<{tag}{attr}>\n" + "\n".join(rendered) + f"\n</{tag}>")
        return i

    def _paragraph(self, lines: list[str], i: int, out: list[str]) -> int:
        body = [lines[i]]
        i += 1
        while i < len(lines) and not self._starts_block(lines[i]):
            if "|" in lines[i] and i + 1 < len(lines) and _TABLE_SEP_RE.match(lines[i + 1]):
                break
            body.append(lines[i])
            i += 1
        out.append("<p>" + self._inline("\n".join(body).strip()) + "</p>")
        return i


# --------------------------------------------------------------------------- #
# Document assembly
# --------------------------------------------------------------------------- #

_CSS = """
:root {
  color-scheme: light dark;
  --bg: #ffffff;
  --bg-soft: #f6f8fa;
  --bg-code: #f6f8fa;
  --fg: #1f2328;
  --fg-muted: #59636e;
  --border: #d1d9e0;
  --border-soft: #e4e8ed;
  --accent: #0a4d8c;
  --accent-soft: #e8f0f8;
  --mark: #fff6d6;
  --content: 58rem;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0d1117;
    --bg-soft: #161b22;
    --bg-code: #161b22;
    --fg: #e6edf3;
    --fg-muted: #9198a1;
    --border: #30363d;
    --border-soft: #21262d;
    --accent: #6cb6ff;
    --accent-soft: #172a3f;
    --mark: #3d3313;
  }
}

* { box-sizing: border-box; }

html { -webkit-text-size-adjust: 100%; }

body {
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", Arial, sans-serif;
  font-size: 16px;
  line-height: 1.65;
}

.page {
  max-width: calc(var(--content) + 20rem);
  margin: 0 auto;
  padding: 2.5rem 1.5rem 6rem;
}

/* ---- layout ---- */
.layout { display: block; }
@media (min-width: 1180px) {
  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 16rem;
    gap: 3rem;
    align-items: start;
  }
  .toc { order: 2; position: sticky; top: 2rem; max-height: calc(100vh - 4rem); overflow-y: auto; }
  .content { order: 1; min-width: 0; }
}

.content { max-width: var(--content); }

/* ---- table of contents ---- */
.toc {
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-soft);
  padding: 1rem 1.15rem;
  margin-bottom: 2rem;
  font-size: 0.875rem;
}
.toc h2 {
  font-size: 0.7rem;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--fg-muted);
  margin: 0 0 0.6rem;
  border: 0;
  padding: 0;
}
.toc ul { list-style: none; margin: 0; padding: 0; }
.toc li { margin: 0.2rem 0; }
.toc li.lvl-3 { padding-left: 0.9rem; font-size: 0.8125rem; }
.toc a { color: var(--fg); text-decoration: none; display: block; padding: 0.1rem 0; }
.toc a:hover { color: var(--accent); text-decoration: underline; }

/* ---- typography ---- */
h1, h2, h3, h4, h5, h6 { line-height: 1.25; font-weight: 600; margin: 2.25rem 0 0.85rem; scroll-margin-top: 1.5rem; }
h1 { font-size: 1.9rem; margin-top: 0; letter-spacing: -0.015em; }
h2 { font-size: 1.4rem; padding-bottom: 0.3rem; border-bottom: 1px solid var(--border-soft); }
h3 { font-size: 1.1rem; }
h4 { font-size: 0.95rem; color: var(--fg-muted); text-transform: uppercase; letter-spacing: 0.05em; }

p { margin: 0 0 1rem; }

a { color: var(--accent); text-decoration: underline; text-underline-offset: 2px; }

.anchor {
  float: right;
  margin-left: 0.5rem;
  color: var(--border);
  text-decoration: none;
  font-weight: 400;
  opacity: 0;
  transition: opacity 0.12s ease-in-out;
}
h1:hover .anchor, h2:hover .anchor, h3:hover .anchor,
h4:hover .anchor, h5:hover .anchor, h6:hover .anchor { opacity: 1; }

hr { border: 0; border-top: 1px solid var(--border-soft); margin: 2.5rem 0; }

ul, ol { margin: 0 0 1rem; padding-left: 1.5rem; }
li { margin: 0.3rem 0; }
li > ul, li > ol { margin: 0.3rem 0; }

blockquote {
  margin: 0 0 1rem;
  padding: 0.1rem 1rem;
  border-left: 3px solid var(--border);
  color: var(--fg-muted);
}

/* ---- code ---- */
code, pre, kbd {
  font-family: ui-monospace, SFMono-Regular, "Cascadia Mono", Consolas, "Liberation Mono", monospace;
}
code {
  background: var(--bg-code);
  border: 1px solid var(--border-soft);
  border-radius: 4px;
  padding: 0.1em 0.35em;
  font-size: 0.875em;
  overflow-wrap: break-word;
}
pre {
  background: var(--bg-code);
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 0.9rem 1rem;
  overflow-x: auto;
  margin: 0 0 1.25rem;
  line-height: 1.5;
}
pre code { background: none; border: 0; padding: 0; font-size: 0.8125rem; }

/* ---- tables ---- */
.table-wrap { overflow-x: auto; margin: 0 0 1.5rem; border: 1px solid var(--border); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 0.875rem; }
th, td { padding: 0.55rem 0.8rem; text-align: left; vertical-align: top; border-bottom: 1px solid var(--border-soft); }
thead th { background: var(--bg-soft); font-weight: 600; white-space: nowrap; position: sticky; top: 0; }
tbody tr:last-child td { border-bottom: 0; }
tbody tr:hover { background: var(--accent-soft); }
td code, th code { white-space: nowrap; }

img { max-width: 100%; height: auto; }

/* ---- print ---- */
@media print {
  :root { --bg: #fff; --fg: #000; --fg-muted: #444; --border: #bbb; --border-soft: #ddd; --accent: #004080; --bg-soft: #f4f4f4; --bg-code: #f4f4f4; }
  body { font-size: 10.5pt; line-height: 1.45; }
  .page { max-width: none; padding: 0; }
  .layout { display: block; }
  .toc { break-inside: avoid; page-break-inside: avoid; }
  .anchor { display: none; }
  h1, h2, h3 { break-after: avoid; page-break-after: avoid; }
  pre, blockquote, .table-wrap { break-inside: avoid; page-break-inside: avoid; }
  thead th { position: static; }
  a { color: #004080; text-decoration: none; }
  a[href^="http"]::after { content: " (" attr(href) ")"; font-size: 0.85em; color: #555; word-break: break-all; }
}
"""

_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="tools/md2html.py">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
<div class="page">
<div class="layout">
{toc}
<main class="content">
{body}
</main>
</div>
</div>
</body>
</html>
"""


def _build_toc(headings: list[tuple[int, str, str]]) -> str:
    """Sidebar contents from the h2/h3 headings. Omitted if there are too few."""
    entries = [h for h in headings if h[0] in (2, 3)]
    if len(entries) < 3:
        return ""
    items = "\n".join(
        f'<li class="lvl-{level}"><a href="#{slug}">{html.escape(text, quote=False)}</a></li>'
        for level, slug, text in entries
    )
    return f'<nav class="toc" aria-label="Contents">\n<h2>Contents</h2>\n<ul>\n{items}\n</ul>\n</nav>'


def render_body(markdown: str, link_map: dict[str, str] | None = None) -> tuple[str, list]:
    """Render Markdown to an HTML fragment. Returns ``(html, headings)``."""
    text = markdown.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    renderer = _Renderer(link_map)
    return renderer.render(text.split("\n")), renderer.headings


def convert(
    markdown: str,
    *,
    source_name: str = "README.md",
    title: str | None = None,
    link_map: dict[str, str] | None = None,
) -> str:
    """Render Markdown to a complete, self-contained HTML document.

    The page is exactly the source document plus a contents sidebar: nothing is
    prepended and nothing is appended. No build-stamp banner, no "generated by"
    footer. The output is a deliverable, and tooling chatter in it only invites
    questions about whether the reader is holding the current copy.

    ``source_name`` is therefore used only as the fallback ``<title>`` when the
    Markdown has no H1, and to key cross-document links.
    """
    body, headings = render_body(markdown, link_map)
    if title is None:
        title = next((text for level, _, text in headings if level == 1), source_name)
    return _TEMPLATE.format(
        title=html.escape(title, quote=True),
        css=_CSS,
        toc=_build_toc(headings),
        body=body,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render Markdown to a self-contained HTML file (no dependencies).",
    )
    parser.add_argument("inputs", nargs="+", metavar="FILE.md", help="Markdown file(s) to render.")
    parser.add_argument(
        "-o",
        "--output",
        metavar="FILE.html",
        help="Output path. Only valid with a single input; defaults to the input with a .html suffix.",
    )
    parser.add_argument("--title", help="Override the <title>. Only valid with a single input.")
    parser.add_argument("--quiet", action="store_true", help="Print nothing on success.")
    args = parser.parse_args(argv)

    if args.output and len(args.inputs) > 1:
        parser.error("--output takes a single input file")
    if args.title and len(args.inputs) > 1:
        parser.error("--title takes a single input file")

    sources = [Path(p) for p in args.inputs]
    for path in sources:
        if not path.is_file():
            print(f"[ERROR] Not found: {path}", file=sys.stderr)
            return 1

    # Cross-document links: only rewrite .md -> .html for files in this run.
    link_map = {p.name.lower(): p.with_suffix(".html").name for p in sources}

    for path in sources:
        try:
            markdown = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"[ERROR] Could not read {path}: {exc}", file=sys.stderr)
            return 1

        destination = Path(args.output) if args.output else path.with_suffix(".html")
        document = convert(
            markdown,
            source_name=path.name,
            title=args.title,
            link_map={k: v for k, v in link_map.items() if k != path.name.lower()},
        )
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(document, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(f"[ERROR] Could not write {destination}: {exc}", file=sys.stderr)
            return 2

        if not args.quiet:
            size = destination.stat().st_size
            print(f"{path.name} -> {destination}  ({size:,} bytes)")

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
