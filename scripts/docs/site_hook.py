#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""MkDocs hook of the documentation site (ADR-0267): links, lists, alerts and build-time math.

The pages under docs/ are read on the forge and on the site. Eight things differ there:

1. A relative link to a file the site does not serve (../README.md, ../../scripts/x.py, a
   directory) works on the forge only. on_page_markdown points it at the file on the default
   branch, or at a directory's served README.md. A link to a path that does not exist stays as it
   is, so `mkdocs build --strict` reports it.
2. An accepted decision record is never edited, so a link in one to a record that was renamed since
   stays dead in the file. On the site such a link goes to the record with the same number.
3. The forge renders $...$ math itself. The site has no math script: pymdownx.arithmatex marks the
   formula, and on_page_content turns it into MathML with latex2mathml while the site builds.
4. The forge nests a list under an item from the column of the item's text on. Python-Markdown wants
   four spaces for each level, so on_page_markdown indents the lists that way.
   It also ends the paragraph above a list with a blank line, which the forge does not need,
   and writes `1)` as `1.`, the only form Python-Markdown knows.
5. The forge draws `> [!NOTE]` as an alert. on_page_markdown makes it an admonition.
6. A line that starts with `#218` is text on the forge and a heading to Python-Markdown.
   on_page_markdown escapes the sign.
7. MkDocs names a page after its first element. on_page_markdown drops a comment above the heading,
   so that the heading names the page.
8. In a table the forge reads `\\|` as a bar everywhere. Python-Markdown keeps the backslash in code
   and in formulas, so on_page_markdown writes the bar there.

on_post_page and on_post_build warn, and so fail a strict build, when a page or a style sheet loads
anything from another host, or a font differs from its pin. page_shape_hook.py compares each built
page with a CommonMark rendering of its source, and so finds a difference this hook does not close.

Usage:
    listed under `hooks:` in mkdocs.yml
    python3 -I scripts/docs/site_hook.py --self-test
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import posixpath
import re
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Collection

LOG = logging.getLogger("mkdocs.hooks.site")
BRANCH = "master"
FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})(.*)$")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
CODE_OR_FORMULA = re.compile(
    CODE_SPAN.pattern + r"|(\$(?![\s$])(?:\\.|[^\\$])+(?<!\s)\$)"
)
DISPLAY = re.compile(
    r"(?<![\\$])\$\$(?!\$)\s*(?:(?<=\n)[ >]*)?((?:\\.|[^\\$])+?)\s*(?:(?<=\n)[ >]*)?\$\$(?!\$)",
    re.DOTALL,
)
# Marks a formula in a line of text that the forge sets on a line of its own. page_shape_hook.py
# knows the same mark.
OWN_LINE = r"\displaystyle{}"
TABLE_ROW = re.compile(r"^[ >]*\|.*$", re.MULTILINE)
INLINE_LINK = re.compile(r"(\]\()([^()\s<>]+(?:\([^()\s]*\)[^()\s<>]*)*)")
DEFINITION = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]+)(\S+)", re.MULTILINE)
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MATH = re.compile(r'<(span|div) class="arithmatex">(.*?)</\1>', re.DOTALL)
TITLE_MATH = re.compile(r"\\\((.+?)\\\)")
TEX_TEXT = re.compile(r"\\text\{[^{}]*\}")
LIST_ITEM = re.compile(r"^( *)([-*+]|\d{1,9}[.)])( +)(?=\S)")
NOT_A_HEADING = re.compile(r"^((?: *(?:>|(?:[-*+]|\d{1,9}[.)])(?= )))* *)(?=#+[^#\s])")
LEADING_COMMENTS = re.compile(r"\A(?:\s*<!--.*?-->[ \t]*\n)+", re.DOTALL)
STARTS_WITH_TEXT = (
    1000  # deeper than any list: every item below needs a blank line first
)
ALERT = re.compile(
    r"^ {0,3}> {0,4}\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*$", re.IGNORECASE
)
QUOTE = re.compile(r"^ {0,3}> ?")
HEADING = re.compile(r"^ *#{1,6}(?:\s|$)")
ALERT_KINDS = {"IMPORTANT": "info", "CAUTION": "danger"}
FOREIGN = re.compile(r"(?:https?:)?//[^\"'\s>)]+", re.IGNORECASE)
CSS_LOAD = re.compile(
    r"""(?:url\(|@import)\s*["']?((?:https?:)?//[^"'\s)]+)""", re.IGNORECASE
)
LOADING_ATTRIBUTES = frozenset({"src", "srcset", "poster", "data"})
LINK_ONLY = frozenset({"canonical", "alternate", "edit", "next", "prev"})
INDEX_NAMES = ("index.md", "README.md")
RECORDS = "adr/"
RECORD_LINK = re.compile(r"^(\d{4}-)[\w.-]+\.md$")


class Site(NamedTuple):
    """What a link is resolved against."""

    root: Path
    docs: str
    served: Collection[str]
    repo_url: str


def renamed_record(site: Site, page: str, path: str) -> str:
    """Return the record a dead link of a decision record means, or an empty string."""
    match = RECORD_LINK.match(path)
    if not match or not page.startswith(RECORDS):
        return ""
    found = [name for name in site.served if name.startswith(RECORDS + match.group(1))]
    return found[0].removeprefix(RECORDS) if len(found) == 1 else ""


def resolve(site: Site, page: str, target: str) -> str:
    """Return the target a page of the site needs, or the target unchanged."""
    if SCHEME.match(target) or target.startswith(("#", "/")):
        return target
    path, mark, fragment = target.partition("#")
    base = posixpath.dirname(posixpath.join(site.docs, page))
    wanted = posixpath.normpath(posixpath.join(base, path))
    if wanted.startswith(".."):
        return target
    if not (site.root / wanted).exists():
        record = renamed_record(site, page, path)
        return record + mark + fragment if record else target
    inside = posixpath.relpath(wanted, site.docs)
    if inside in site.served:
        return target
    for name in INDEX_NAMES:
        index = posixpath.normpath(posixpath.join(inside, name))
        if index in site.served:
            return (
                posixpath.relpath(index, posixpath.dirname(page) or ".")
                + mark
                + fragment
            )
    kind = "tree" if (site.root / wanted).is_dir() else "blob"
    return f"{site.repo_url}/{kind}/{BRANCH}/{wanted}{mark}{fragment}"


def bare_bars(row: re.Match[str]) -> str:
    """Return a table row whose code and formulas hold a bar for each `\\|`."""

    def bar(match: re.Match[str]) -> str:
        """Change one code span or formula; a bare bar in a formula would end the cell."""
        return match.group(0).replace(r"\|", r"{\vert}" if match.group(3) else "|")

    return CODE_OR_FORMULA.sub(bar, row.group(0))


def display_formula(match: re.Match[str]) -> str:
    """Mark a `$$` formula that is no block of its own; arithmatex reads only a block with `$$`."""
    before = match.string[: match.start()].rstrip(" ")
    after = match.string[match.end() :].lstrip(" ")
    alone = (not before or before.endswith("\n\n")) and (
        not after or after.startswith("\n\n") or after == "\n"
    )
    if alone or "\n\n" in match.group(0):
        return match.group(0)
    return f"${OWN_LINE}{match.group(1)}$"


def rewrite_text(text: str, change: Callable[[str], str]) -> str:
    """Apply change to every link target of a text without fences, and write bars in its tables."""
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        """Put a code span aside so no link pattern can match inside it."""
        if "\n\n" in match.group(0):
            return match.group(0)
        held.append(match.group(0))
        return f"\0{len(held) - 1}\0"

    def link(match: re.Match[str]) -> str:
        """Rewrite the target of one link."""
        return match.group(1) + change(match.group(2))

    text = CODE_SPAN.sub(hold, TABLE_ROW.sub(bare_bars, text))
    text = DISPLAY.sub(display_formula, text)
    text = DEFINITION.sub(link, INLINE_LINK.sub(link, text))
    return re.sub(r"\0(\d+)\0", lambda match: held[int(match.group(1))], text)


class Fences:
    """Tells, line by line, which lines of a page belong to fenced code."""

    def __init__(self) -> None:
        """Start outside every fence."""
        self.sign = ""
        self.quoted = False
        self.opens = False

    def holds(self, line: str) -> bool:
        """Return whether a line opens, fills or closes a fence; read every line once, in order."""
        quoted = line.lstrip(" ").startswith(">")
        if self.quoted and not quoted:
            self.sign = ""  # a fence in a quote ends with the quote
        match = FENCE.match(line)
        self.opens = bool(match) and not self.sign
        if match and self.opens:
            self.sign, self.quoted = match.group(1), quoted
            return True
        if not self.sign:
            return False
        if match and quoted == self.quoted and not match.group(2).strip():
            self.sign = "" if match.group(1).startswith(self.sign) else self.sign
        return True


def rewrite(markdown: str, change: Callable[[str], str]) -> str:
    """Apply change to every link target outside fenced code, and mark the `$$` formulas there."""
    out: list[str] = []
    prose: list[str] = []
    fences = Fences()
    for line in markdown.split("\n"):
        if fences.holds(line):
            out.extend([rewrite_text("\n".join(prose), change)] if prose else [])
            out.append(line)
            prose = []
        else:
            prose.append(line)
    out.extend([rewrite_text("\n".join(prose), change)] if prose else [])
    return "\n".join(out)


def escape_number(line: str) -> str:
    """Escape a `#` that starts the text of a line without starting a heading."""
    return NOT_A_HEADING.sub(r"\1\\", line)


class ListLevels:
    """The open list items of a page, each with the column its text starts at."""

    def __init__(self) -> None:
        """Start outside every list."""
        self.columns: list[int] = []
        self.blank = True
        self.paragraph = False
        self.start = STARTS_WITH_TEXT

    def depth(self, indent: int) -> int:
        """Return how many open items a line with this indent belongs to."""
        return sum(1 for column in self.columns if column <= indent)

    def opens_item(self, item: re.Match[str], depth: int) -> bool:
        """Return whether a marker starts an item; inside a paragraph only a bullet or a 1 does."""
        return (
            not self.paragraph
            or depth < len(self.columns)
            or item.group(2) in ("-", "*", "+", "1.", "1)")
        )

    def place_item(self, line: str, item: re.Match[str], depth: int) -> str:
        """Return the first line of an item, after a blank line if its block starts deeper."""
        self.columns[depth:] = [item.end()]
        self.paragraph = True
        gap = "\n" if self.start > depth else ""
        self.start = min(self.start, depth)
        marker = item.group(2).replace(")", ".") + item.group(3)
        return gap + " " * (4 * depth) + marker + escape_number(line[item.end() :])

    def place(self, line: str) -> str:
        """Return one line outside a fence as Python-Markdown needs it."""
        if not line.strip():
            self.blank, self.paragraph = True, False
            return line
        after_blank, self.blank = self.blank, False
        indent = len(line) - len(line.lstrip(" "))
        depth = self.depth(indent)
        base = self.columns[depth - 1] if depth else 0
        item = LIST_ITEM.match(line)
        if item and indent - base < 4 and self.opens_item(item, depth):
            self.start = depth if after_blank else self.start
            return self.place_item(line, item, depth)
        if after_blank:
            self.start = STARTS_WITH_TEXT
            del self.columns[depth:]
        elif line.startswith("#"):
            self.columns.clear()
        code = indent - base >= 4 and not self.paragraph
        self.paragraph = not code and not HEADING.match(line)
        rest = line[indent:] if code else escape_number(line[indent:])
        return " " * (4 * depth + indent - base) + rest

    def inside_fence(self, line: str, opening: int) -> str:
        """Return one line of a fence that opened at this indent, moved with its item."""
        self.paragraph = False
        depth = self.depth(opening)
        if not depth or not line.strip():
            return line
        column = self.columns[depth - 1]
        kept = max(len(line) - len(line.lstrip(" ")) - column, 0)
        return " " * (4 * depth + kept) + line.lstrip(" ")


def indent_lists(markdown: str) -> str:
    """Fit lists, and lines that only look like a heading, to Python-Markdown."""
    levels = ListLevels()
    out: list[str] = []
    fences, opening = Fences(), 0
    for line in markdown.split("\n"):
        if fences.holds(line) and not fences.opens:
            out.append(levels.inside_fence(line, opening))
            continue
        out.append(levels.place(line))
        if fences.opens:
            opening = len(line) - len(line.lstrip(" "))
    return "\n".join(out)


def alerts(markdown: str) -> str:
    """Turn each alert of the forge outside fenced code into an admonition."""
    out: list[str] = []
    fences, inside = Fences(), False
    for line in markdown.split("\n"):
        found = None if fences.holds(line) else ALERT.match(line)
        if found:
            name = found.group(1).upper()
            kind = ALERT_KINDS.get(name, name.lower())
            out += [f'!!! {kind} "{name.capitalize()}"', ""]
            inside = True
        elif inside and QUOTE.match(line):
            out.append("    " + QUOTE.sub("", line))
        else:
            inside = False
            out.append(line)
    return "\n".join(out)


def plain_tex(tex: str) -> str:
    """Return a formula whose text parts hold a bare underscore; MathML shows the escape."""
    return TEX_TEXT.sub(lambda match: match.group(0).replace(r"\_", "_"), tex)


def render_title(title: str, convert: Callable[[str, str], str]) -> str:
    """Replace the formulas in a title of the page's table of contents."""

    def formula(match: re.Match[str]) -> str:
        """Convert one formula; a title has no line of its own for it."""
        tex = html.unescape(match.group(1)).removeprefix(OWN_LINE)
        return convert(plain_tex(tex), "inline")

    return TITLE_MATH.sub(formula, title)


def render_math(page_html: str, convert: Callable[[str, str], str]) -> str:
    """Replace each formula arithmatex marked with convert(tex, display)."""

    def formula(match: re.Match[str]) -> str:
        """Convert one marked formula; its delimiters say whether it is a block."""
        tex = html.unescape(match.group(2)).strip()
        inner = tex[2:-2].strip()
        own_line = tex.startswith("\\[") or inner.startswith(OWN_LINE)
        display = "block" if own_line else "inline"
        return convert(plain_tex(inner.removeprefix(OWN_LINE)), display)

    return MATH.sub(formula, page_html)


def on_page_markdown(markdown: str, *, page: Any, config: Any, files: Any) -> str:
    """Fit links, lists and alerts to the site (MkDocs event)."""
    root = Path(config["config_file_path"]).resolve().parent
    docs = Path(config["docs_dir"]).resolve().relative_to(root).as_posix()
    served = {file.src_uri for file in files if file.inclusion.is_included()}
    site = Site(root, docs, served, config["repo_url"].rstrip("/"))
    fitted = alerts(indent_lists(LEADING_COMMENTS.sub("", markdown)))
    return rewrite(fitted, lambda target: resolve(site, page.file.src_uri, target))


def on_page_content(page_html: str, *, page: Any, **_: Any) -> str:
    """Render the formulas of a page as MathML (MkDocs event)."""
    if 'class="arithmatex"' not in page_html:
        return page_html
    # Only the site build has this package; the self-test runs without it.
    from latex2mathml.converter import convert

    def formula(tex: str, display: str) -> str:
        """Convert one formula."""
        return convert(tex, display=display)

    for entry in toc_entries(page.toc):
        entry.title = render_title(entry.title, formula)
    return render_math(page_html, formula)


def toc_entries(toc: Any) -> list[Any]:
    """Return every entry of a page's table of contents."""
    entries = list(toc)
    for entry in entries:  # grows while it runs; a table of contents is finite
        entries.extend(entry.children)
    return entries


class Loads(HTMLParser):
    """Collects the addresses on other hosts that a browser fetches to show a page."""

    def __init__(self) -> None:
        """Start with nothing found."""
        super().__init__()
        self.found: list[str] = []
        self.style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Read the attributes of one tag that make a browser fetch something."""
        self.style = tag == "style"
        # A browser keeps the first of two attributes with one name.
        values = {name: value or "" for name, value in reversed(attrs)}
        relation = set(values.get("rel", "").lower().split())
        for name, value in values.items():
            if name == "style":
                self.found += CSS_LOAD.findall(value)
            elif name in LOADING_ATTRIBUTES or (
                tag == "link" and name == "href" and not relation & LINK_ONLY
            ):
                self.found += self.addresses(name, value)

    def handle_data(self, data: str) -> None:
        """Read the text of a style element."""
        if self.style:
            self.found += CSS_LOAD.findall(data)

    def handle_endtag(self, tag: str) -> None:
        """Leave a style element."""
        self.style = False

    @staticmethod
    def addresses(name: str, value: str) -> list[str]:
        """Return the foreign addresses of an attribute; srcset holds several."""
        parts = value.split(",") if name == "srcset" else [value]
        return [
            match.group(0) for part in parts if (match := FOREIGN.match(part.strip()))
        ]


def foreign_loads(output: str) -> list[str]:
    """Return the addresses on other hosts that a browser fetches to show the page."""
    loads = Loads()
    loads.feed(output)
    loads.close()
    return loads.found


def on_post_page(output: str, *, page: Any, **_: Any) -> str:
    """Warn about each file a page loads from another host (MkDocs event)."""
    for address in foreign_loads(output):
        LOG.warning(
            "Doc file '%s' loads '%s' from another host", page.file.src_uri, address
        )
    return output


def changed_fonts(site: Path) -> list[str]:
    """Return the font files that differ from the hash in a vendor.json, or are in none."""
    folder = site / "assets/fonts"
    pins: dict[Path, str] = {}
    for record in folder.rglob("vendor.json"):
        files = json.loads(record.read_text(encoding="utf-8"))["files"]
        pins |= {record.parent / name: pin["sha256"] for name, pin in files.items()}
    found = {
        file: hashlib.sha256(file.read_bytes()).hexdigest()
        for file in folder.rglob("*")
        if file.is_file() and file.name != "vendor.json"
    }
    return sorted(
        file.relative_to(site).as_posix()
        for file in pins.keys() | found.keys()
        if found.get(file) != pins.get(file)
    )


def on_post_build(*, config: Any, **_: Any) -> None:
    """Warn about a style sheet that loads from another host and a changed font (MkDocs event)."""
    for name in changed_fonts(Path(config["site_dir"])):
        LOG.warning("Font file '%s' differs from its vendor.json", name)
    for sheet in sorted(Path(config["site_dir"]).rglob("*.css")):
        for address in CSS_LOAD.findall(sheet.read_text(encoding="utf-8")):
            LOG.warning("Style sheet '%s' loads '%s'", sheet.name, address)


LINK_CASES = (
    ("served page kept", "usage/a.md", "[x](../index.md#top)", "[x](../index.md#top)"),
    (
        "file outside docs",
        "usage/a.md",
        "[x](../../README.md#s)",
        "[x](R/blob/master/README.md#s)",
    ),
    (
        "directory outside docs",
        "index.md",
        "[x](../scripts/)",
        "[x](R/tree/master/scripts)",
    ),
    (
        "directory with a served index",
        "usage/a.md",
        "[x](../adr/)",
        "[x](../adr/README.md)",
    ),
    (
        "unserved file in docs",
        "index.md",
        "[x](plans/p.md)",
        "[x](R/blob/master/docs/plans/p.md)",
    ),
    ("missing file kept", "index.md", "[x](../gone.md)", "[x](../gone.md)"),
    ("above the repository kept", "index.md", "[x](../../../etc)", "[x](../../../etc)"),
    ("renamed record", "adr/0002-b.md", "[x](0001-old.md#s)", "[x](0001-new.md#s)"),
    (
        "renamed record cited elsewhere",
        "index.md",
        "[x](adr/0001-old.md)",
        "[x](adr/0001-old.md)",
    ),
    ("record name on another page", "index.md", "[x](0001-old.md)", "[x](0001-old.md)"),
    ("two records of one number", "adr/0002-b.md", "[x](0003-c.md)", "[x](0003-c.md)"),
    ("address kept", "index.md", "[x](https://e.org/a)", "[x](https://e.org/a)"),
    ("anchor kept", "index.md", "[x](#a)", "[x](#a)"),
    (
        "title kept",
        "index.md",
        '[x](../README.md "t")',
        '[x](R/blob/master/README.md "t")',
    ),
    ("code span kept", "index.md", "`[x](../README.md)`", "`[x](../README.md)`"),
    (
        "fence sign in a quote closes no other fence",
        "index.md",
        "```\n> ```\n[x](../README.md)\n```",
        "```\n> ```\n[x](../README.md)\n```",
    ),
    (
        "fence kept",
        "index.md",
        "```\n[x](../README.md)\n```",
        "```\n[x](../README.md)\n```",
    ),
    (
        "longer fence closes only itself",
        "index.md",
        "````\n```\n[x](../README.md)\n````\n[x](../README.md)",
        "````\n```\n[x](../README.md)\n````\n[x](R/blob/master/README.md)",
    ),
    (
        "sign with a language closes no fence",
        "index.md",
        "```md\n```sh\n[x](../README.md)\n```",
        "```md\n```sh\n[x](../README.md)\n```",
    ),
    (
        "backticks of two paragraphs",
        "index.md",
        "a ` b\n\n[x](../README.md) ` c",
        "a ` b\n\n[x](R/blob/master/README.md) ` c",
    ),
    (
        "bar in code",
        "index.md",
        r"| `a \| b` \| `` ` \| `` |",
        r"| `a | b` \| `` ` | `` |",
    ),
    ("bar in a formula", "index.md", r"> | $\|a\|$ |", r"> | ${\vert}a{\vert}$ |"),
    ("bar outside a table", "index.md", r"a `b \| c`", r"a `b \| c`"),
    (
        "bar in a fence",
        "index.md",
        "```\n| `a \\| b` |\n```",
        "```\n| `a \\| b` |\n```",
    ),
    (
        "formula with two signs in a line",
        "index.md",
        "a $$b$$ c\n$$d$$",
        r"a $\displaystyle{}b$ c" + "\n" + r"$\displaystyle{}d$",
    ),
    (
        "formula with two signs over lines of a quote",
        "index.md",
        "> a\n> $$\n> b\n> $$",
        "> a\n> " + r"$\displaystyle{}b$",
    ),
    ("formula block kept", "index.md", "a\n\n$$b$$ \n\nc", "a\n\n$$b$$ \n\nc"),
    ("only formula kept", "index.md", "$$\nb\n$$\n", "$$\nb\n$$\n"),
    ("two signs in code kept", "index.md", "a `$$b$$`", "a `$$b$$`"),
    ("two signs in a fence kept", "index.md", "```\na $$b$$\n```", "```\na $$b$$\n```"),
    ("escaped signs kept", "index.md", r"a \$$b$$", r"a \$$b$$"),
    ("signs of two paragraphs", "index.md", "a $$b\n\nc$$ d", "a $$b\n\nc$$ d"),
    ("definition", "index.md", "[x]: ../README.md", "[x]: R/blob/master/README.md"),
    (
        "code in the label",
        "index.md",
        "[`x`](../README.md)",
        "[`x`](R/blob/master/README.md)",
    ),
)

MATH_CASES = (
    ("inline", r'<span class="arithmatex">\(a &lt; b\)</span>', "<inline:a < b>"),
    ("block", '<div class="arithmatex">\\[\nx\n\\]</div>', "<block:x>"),
    (
        "on its own line in a paragraph",
        r'<span class="arithmatex">\(\displaystyle{}x\)</span>',
        "<block:x>",
    ),
    ("other span", '<span class="n">\\(a\\)</span>', '<span class="n">\\(a\\)</span>'),
    (
        "underscore in text",
        r'<span class="arithmatex">\(\text{a\_b} \_ c\)</span>',
        r"<inline:\text{a_b} \_ c>",
    ),
)

TITLE_CASES = (
    ("formula in a title", r"Row (\(V_q\))", "Row (<inline:V_q>)"),
    ("formula with two signs in a title", r"\(\displaystyle{}V\)", "<inline:V>"),
    ("title without a formula", "Row (V)", "Row (V)"),
)

LIST_CASES = (
    ("under a number", "1. a\n   - b\n     c", "1. a\n    - b\n        c"),
    ("under a bullet", "- a\n  - b\n    - c", "- a\n    - b\n        - c"),
    ("back to the first level", "1. a\n   - b\n2. c", "1. a\n    - b\n2. c"),
    ("four spaces kept", "- a\n    - b", "- a\n    - b"),
    ("paragraph of an item", "- a\n\n  b", "- a\n\n    b"),
    ("list ended", "- a\n\nb\n\n    - c", "- a\n\nb\n\n    - c"),
    ("text after a list", "- a\n\nb\n\n  c", "- a\n\nb\n\n  c"),
    (
        "second list after a paragraph of the item",
        "- a\n  - b\n\n  c\n\n    - d",
        "- a\n    - b\n\n    c\n\n    - d",
    ),
    ("lazy line", "1. a\nb\n   - c", "1. a\nb\n    - c"),
    (
        "fence in an item",
        "1. a\n   ```\n   - b\n     c\n   ```",
        "1. a\n    ```\n    - b\n      c\n    ```",
    ),
    ("fence outside", "```\n- a\n  - b\n```", "```\n- a\n  - b\n```"),
    ("list under a line of text", "a\n- b\n- c", "a\n\n- b\n- c"),
    ("bracket after a number", "1) a\n2) - b", "1. a\n2. - b"),
    ("number under a line of text", "a\n2. b", "a\n2. b"),
    ("first item under a line of text", "a\n1. b", "a\n\n1. b"),
    ("first item with a bracket under text", "a\n1) b", "a\n\n1. b"),
    (
        "fence sign with a language does not close",
        "```\n```sh\n- a\n  - b\n```",
        "```\n```sh\n- a\n  - b\n```",
    ),
    ("next item under a paragraph", "7. a\n\n   b\n8. c", "7. a\n\n    b\n\n8. c"),
    (
        "next item under a nested list",
        "1. a\n\n   - b\n2. c",
        "1. a\n\n    - b\n\n2. c",
    ),
    ("list under a heading", "# a\n2. b", "# a\n\n2. b"),
    ("list after a heading that ends one", "- a\n# b\n  - c", "- a\n# b\n- c"),
    ("list under a fence", "```\nx\n```\n2. b", "```\nx\n```\n\n2. b"),
    ("number at the start", "#1 a\n#2", "\\#1 a\n\\#2"),
    ("number in an item", "- #1 a\n  #2", "- \\#1 a\n    \\#2"),
    ("number in a quote", "> #1 a", "> \\#1 a"),
    ("heading kept", "## a\n\n- # b", "## a\n\n- # b"),
    ("number in code", "a\n\n    #1", "a\n\n    #1"),
    ("number in a fence", "```\n#1\n```", "```\n#1\n```"),
)

ALERT_CASES = (
    (
        "note",
        "> [!NOTE]\n> a\n>\n> b\n\nc",
        '!!! note "Note"\n\n    a\n    \n    b\n\nc',
    ),
    ("important", "> [!IMPORTANT]\n> a", '!!! info "Important"\n\n    a'),
    ("caution", "> [!CAUTION]\n> a", '!!! danger "Caution"\n\n    a'),
    ("small letters", "> [!caution]\n> a", '!!! danger "Caution"\n\n    a'),
    ("indented", "  >  [!NOTE]\n  > a", '!!! note "Note"\n\n    a'),
    ("quote kept", "> a\n> [!x]", "> a\n> [!x]"),
    (
        "fence sign with a language does not close",
        "```md\n```sh\n```\n> [!TIP]\n> a",
        '```md\n```sh\n```\n!!! tip "Tip"\n\n    a',
    ),
    ("fence kept", "```\n> [!NOTE]\n> a\n```", "```\n> [!NOTE]\n> a\n```"),
    (
        "fence sign behind a quote sign does not close",
        "```\n> ```\n> [!NOTE]\n```",
        "```\n> ```\n> [!NOTE]\n```",
    ),
    (
        "fence in a quote kept",
        "> ```\n> [!NOTE]\n> a\n> ```",
        "> ```\n> [!NOTE]\n> a\n> ```",
    ),
    (
        "fence in a quote ends with the quote",
        "> ```\n> a\n\n> [!TIP]\n> b",
        '> ```\n> a\n\n!!! tip "Tip"\n\n    b',
    ),
    (
        "fence in an alert",
        "> [!TIP]\n> ```\n> [!NOTE]\n> ```",
        '!!! tip "Tip"\n\n    ```\n    [!NOTE]\n    ```',
    ),
)

LOAD_CASES = (
    (
        "script elsewhere",
        '<script src="https://e.org/a.js"></script>',
        ["https://e.org/a.js"],
    ),
    (
        "style without scheme",
        "<link rel=stylesheet href=//e.org/a.css>",
        ["//e.org/a.css"],
    ),
    ("own script", '<script src="../assets/a.js"></script>', []),
    (
        "first of two addresses",
        '<script src="https://e.org/a.js" src="b.js"></script>',
        ["https://e.org/a.js"],
    ),
    ("second of two addresses", '<img src="b.png" src="https://e.org/a.png">', []),
    ("canonical address", '<link rel="canonical" href="https://e.org/">', []),
    ("link in the text", '<a href="https://e.org/a.js">x</a>', []),
    ("frame", '<iframe src="https://e.org/f"></iframe>', ["https://e.org/f"]),
    ("picture", '<img alt="x" src="http://e.org/p.png">', ["http://e.org/p.png"]),
    (
        "second picture size",
        '<img srcset="a.png 1x, https://e.org/b.png 2x">',
        ["https://e.org/b.png"],
    ),
    ("video poster", '<video poster="//e.org/v.png">', ["//e.org/v.png"]),
    ("media source", '<source src="https://e.org/v.mp4">', ["https://e.org/v.mp4"]),
    (
        "font in a style element",
        "<style>@font-face{src:url(https://e.org/f.woff2)}</style>",
        ["https://e.org/f.woff2"],
    ),
    (
        "import in a style element",
        "<style>@import 'https://e.org/a.css';</style>",
        ["https://e.org/a.css"],
    ),
    (
        "style attribute",
        '<p style="background:url(//e.org/b.png)">x</p>',
        ["//e.org/b.png"],
    ),
    ("address in the text", "<p>url(https://e.org/a)</p>", []),
)


def text_failures() -> list[str]:
    """Return the planted list, alert and title cases that do not hold."""

    def title(source: str) -> str:
        """Render a title with a converter that shows what it was given."""
        return render_title(source, lambda tex, display: f"<{display}:{tex}>")

    checks = (
        (LIST_CASES, indent_lists),
        (ALERT_CASES, alerts),
        (TITLE_CASES, title),
    )
    return [
        f"{name}: got {got!r}, wanted {wanted!r}"
        for cases, change in checks
        for name, source, wanted in cases
        if (got := change(source)) != wanted
    ]


def warnings_of(event: Callable[[], object]) -> list[str]:
    """Return what the hook logs while an event runs."""
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
    LOG.addHandler(handler)
    try:
        event()
    finally:
        LOG.removeHandler(handler)
    return records


def build_warnings() -> list[str]:
    """Return the warnings about a small built site with two sheets and five fonts."""
    with tempfile.TemporaryDirectory() as name:
        site = Path(name)
        (site / "a.css").write_text("a{src:url(//e.org/f)}", encoding="utf-8")
        (site / "b.css").write_text("a{src:url(../f)}", encoding="utf-8")
        fonts = site / "assets/fonts/x"
        fonts.mkdir(parents=True)
        for font in ("changed", "kept", "unlisted"):
            (fonts / font).write_text(font, encoding="utf-8")
        (site / "assets/fonts/y").mkdir()
        (site / "assets/fonts/y/unpinned").write_text("y", encoding="utf-8")
        pin = hashlib.sha256(b"kept").hexdigest()
        files = {font: {"sha256": pin} for font in ("changed", "gone", "kept")}
        (fonts / "vendor.json").write_text(
            json.dumps({"files": files}), encoding="utf-8"
        )
        return warnings_of(lambda: on_post_build(config={"site_dir": name}))


def page_markdown() -> str:
    """Return a small page after on_page_markdown."""
    with tempfile.TemporaryDirectory() as name:
        (Path(name) / "README.md").write_text("x\n", encoding="utf-8")
        (Path(name) / "docs").mkdir()
        config = {
            "config_file_path": f"{name}/mkdocs.yml",
            "docs_dir": f"{name}/docs",
            "repo_url": "R/",
        }
        page = SimpleNamespace(file=SimpleNamespace(src_uri="index.md"))
        source = "<!-- x -->\n# T\n\n> [!NOTE]\n> [a](../README.md)\n\n- b\n  - c"
        return on_page_markdown(source, page=page, config=config, files=[])


def page_content() -> list[str]:
    """Return the text and the titles of a small page after on_page_content."""
    formula = r"\(a\)"
    child = SimpleNamespace(title=formula, children=[])
    entry = SimpleNamespace(title=formula, children=[child])
    fake: Any = ModuleType("latex2mathml.converter")
    fake.convert = lambda tex, display: f"<{display}:{tex}>"
    names = {"latex2mathml": ModuleType("latex2mathml"), "latex2mathml.converter": fake}
    before = {name: sys.modules.get(name) for name in names}
    sys.modules.update(names)
    try:
        text = on_page_content(
            f'<span class="arithmatex">{formula}</span>',
            page=SimpleNamespace(toc=[entry]),
        )
    finally:
        for name, module in before.items():
            if module is None:
                del sys.modules[name]
            else:
                sys.modules[name] = module
    return [text, entry.title, child.title]


def event_checks() -> list[tuple[str, object, object]]:
    """Return a name, the result and the wanted result for each MkDocs event."""
    page = SimpleNamespace(file=SimpleNamespace(src_uri="a.md"))
    output = '<img src="//e.org/a.png">'
    return [
        (
            "on_page_markdown",
            page_markdown(),
            '# T\n\n!!! note "Note"\n\n    [a](R/blob/master/README.md)\n\n- b\n    - c',
        ),
        ("on_page_content", page_content(), ["<inline:a>"] * 3),
        (
            "on_post_page",
            warnings_of(lambda: on_post_page(output, page=page)),
            ["Doc file 'a.md' loads '//e.org/a.png' from another host"],
        ),
        (
            "on_post_build",
            build_warnings(),
            [
                "Font file 'assets/fonts/x/changed' differs from its vendor.json",
                "Font file 'assets/fonts/x/gone' differs from its vendor.json",
                "Font file 'assets/fonts/x/unlisted' differs from its vendor.json",
                "Font file 'assets/fonts/y/unpinned' differs from its vendor.json",
                "Style sheet 'a.css' loads '//e.org/f'",
            ],
        ),
    ]


def event_failures() -> list[str]:
    """Return the MkDocs events that do not do their whole work."""
    return [
        f"{name}: got {got!r}, wanted {wanted!r}"
        for name, got, wanted in event_checks()
        if got != wanted
    ]


def self_test() -> int:
    """Run the planted cases; return 0 when all hold."""
    failures = text_failures() + event_failures()
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        for path in (
            "README.md",
            "scripts/x.py",
            "docs/index.md",
            "docs/usage/a.md",
            "docs/adr/README.md",
            "docs/plans/p.md",
        ):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("x\n", encoding="utf-8")
        served = {
            "index.md",
            "usage/a.md",
            "adr/README.md",
            "adr/0001-new.md",
            "adr/0002-b.md",
        }
        site = Site(root, "docs", served | {"adr/0003-a.md", "adr/0003-b.md"}, "R")
        for title, page, source, wanted in LINK_CASES:
            got = rewrite(source, lambda target, page=page: resolve(site, page, target))
            if got != wanted:
                failures.append(f"{title}: got {got!r}, wanted {wanted!r}")
    for title, source, wanted in MATH_CASES:
        got = render_math(source, lambda tex, display: f"<{display}:{tex}>")
        if got != wanted:
            failures.append(f"{title}: got {got!r}, wanted {wanted!r}")
    for title, source, addresses in LOAD_CASES:
        if (loads := foreign_loads(source)) != addresses:
            failures.append(f"{title}: got {loads!r}, wanted {addresses!r}")
    for failure in failures:
        print(f"site-hook self-test: {failure}", file=sys.stderr)
    if not failures:
        text_cases = LIST_CASES + ALERT_CASES + TITLE_CASES
        count = len(LINK_CASES + MATH_CASES + LOAD_CASES + text_cases) + len(
            event_checks()
        )
        print(f"site-hook self-test: {count} cases ok")
    return 1 if failures else 0


def main() -> int:
    """Parse the command line; the only command is the self-test."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args()
    return self_test()


if __name__ == "__main__":
    sys.exit(main())
