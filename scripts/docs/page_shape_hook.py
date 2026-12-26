#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""MkDocs hook that compares each built page with a CommonMark rendering of its source (ADR-0268).

The forge renders CommonMark, the site renders with Python-Markdown, and the two read lists, code,
tables and inline markup differently in many small ways. scripts/docs/site_hook.py closes the known
ones. This hook renders the source of every page with markdown-it-py as well and compares what a
reader sees, in order:

- the complete text, and for each piece the headings, lists, quotes and table cells it stands in;
- the number each list starts at, and every item, row, cell and rule;
- emphasis, code spans, line breaks, links and pictures, with their titles and addresses. A link
  into this repository counts as such, with its anchor: site_hook.py writes it differently;
- code blocks, character for character.

A difference is a warning, so it fails `mkdocs build --strict`. Left out are drawn figures, comments
and the colours of code. Alerts and formulas, which CommonMark does not know, are read as the forge
reads them; this hook stands before site_hook.py turns the formulas into MathML.

The forge draws more that CommonMark does not know. Both renderings here keep its source as text, so
the comparison does not see it: bare web addresses, boxes of task items, footnotes (`[^1]`), text
struck with a single tilde, emoji codes (`:warning:`), and code blocks in the languages math and
mermaid.

Usage:
    listed under `hooks:` in mkdocs.yml, before scripts/docs/site_hook.py
    python3 -I scripts/docs/page_shape_hook.py --self-test
"""

from __future__ import annotations

import argparse
import difflib
import functools
import html
import logging
import re
import sys
from html.parser import HTMLParser
from importlib import util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable
from urllib.parse import unquote

LOG = logging.getLogger("mkdocs.hooks.page_shape")
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
FORMULA = re.compile(
    r"\$\$(?:\\.|[^\\])+?\$\$|\$(?![\s$])(?:\\.|[^\\$])*(?<!\s)\$", re.DOTALL
)
SCHEME = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)")
ALERT = re.compile(
    r"^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*(?:\x02br\x03|\n|$)",
    re.IGNORECASE,
)
BLOCKS = frozenset(
    "blockquote dd details div dl dt h1 h2 h3 h4 h5 h6 hr li ol p summary table tbody td th thead"
    " tr ul".split()
)
# Text is recorded with the elements of this kind it stands in.
PLACES = frozenset("blockquote h1 h2 h3 h4 h5 h6 ol td th ul".split())
# Inline elements stand in the text between these two; no page has such characters, so a page that
# writes about `<em>` does not read like one that uses it.
OPEN, CLOSE = "\x02", "\x03"
READABLE = str.maketrans({OPEN: "<", CLOSE: ">"})
# What site_hook.py puts before a formula in a paragraph that the forge sets on its own line.
OWN_LINE = r"\displaystyle{}"
MARKS = frozenset("b code del em i kbd s strong sub sup".split())
# The two renderers name struck text differently.
SAME_MARK = {"s": "del"}
FIGURE_HOOK = Path(__file__).parents[2] / "tools" / "figures" / "mkdocs_hook.py"


def mark(name: str) -> str:
    """Return the mark of an inline element."""
    return f"{OPEN}{name}{CLOSE}"


class Shape(HTMLParser):
    """Collects what a reader sees of a page, in order."""

    def __init__(self, repo_url: str = "", forge: bool = False) -> None:
        """Start outside every element; only the forge draws an alert from its sign."""
        super().__init__()
        self.repo_url = repo_url
        self.forge = forge
        self.found: list[str] = []
        self.places: list[str] = []
        self.closing: dict[str, list[str]] = {"a": [], "div": [], "span": []}
        self.text = ""
        self.code: list[str] | None = None
        self.skipped = ""
        self.title = False

    def flush(self) -> None:
        """Record the text collected since the last block began or ended."""
        alert = (
            ALERT.match(self.text)
            if self.forge and self.places[-1:] == ["blockquote"]
            else None
        )
        raw = self.text[alert.end() :] if alert else self.text
        line_break = mark("br")
        text = re.sub(f" ?{line_break} ?", line_break, " ".join(raw.split()))
        self.text = ""
        if self.title:
            self.found.append(f"alert {text.lower()}")
            self.title = False
            return
        if alert:
            self.found.append(f"alert {alert.group(1).lower()}")
        if text:
            self.found.append(f"{'/'.join([*self.places, 'text'])} {text}")

    def target(self, address: str) -> str:
        """Return an address both renderings write alike; one into this repository keeps its anchor."""
        path, sign, anchor = unquote(address).partition("#")
        inside = self.repo_url and path.startswith(
            (f"{self.repo_url}/blob/", f"{self.repo_url}/tree/")
        )
        return ("own" if inside or not SCHEME.match(path) else path) + sign + anchor

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record a block, or add the mark of an inline element to the text."""
        # A browser keeps the first of two attributes with one name.
        values = {name: value or "" for name, value in reversed(attrs)}
        names = values.get("class", "").split()
        if self.skipped or self.code is not None:
            return
        if tag == "figure" or "headerlink" in names:
            self.skipped = tag
        elif tag == "pre":
            self.flush()
            self.code = []
        elif tag in BLOCKS:
            self.open_block(tag, values, names)
        else:
            self.open_inline(tag, values, names)

    def open_block(self, tag: str, values: dict[str, str], names: list[str]) -> None:
        """Record the start of a block element."""
        self.flush()
        self.title = "admonition-title" in names
        if tag == "div":
            alert = "admonition" in names
            self.closing[tag].append("blockquote" if alert else "")
            tag = "blockquote" if alert else tag
        if tag in PLACES:
            self.places.append(tag)
        if tag == "ol":
            self.found.append(f"ol from {values.get('start') or '1'}")
        elif tag in PLACES or tag in ("hr", "li", "tr"):
            self.found.append(tag)
        if "arithmatex" in names:
            self.closing["div"][-1] = "formula"

    def open_inline(self, tag: str, values: dict[str, str], names: list[str]) -> None:
        """Add the mark of an inline element to the text."""
        title = f" {values['title']}" if values.get("title") else ""
        if tag == "a":
            link = "href" in values
            self.closing[tag].append(mark("/a") if link else "")
            self.text += mark(f"a {self.target(values['href'])}{title}") if link else ""
        elif tag == "img":
            source = self.target(values.get("src", ""))
            self.text += mark(f"img {source}{title}: {values.get('alt', '')}")
        elif tag == "span":
            self.closing[tag].append("formula" if "arithmatex" in names else "")
        elif tag == "br" or tag in MARKS:
            self.text += mark(SAME_MARK.get(tag, tag))

    def handle_data(self, data: str) -> None:
        """Keep text; a formula becomes a mark, so that signs left around it stay visible."""
        if self.skipped:
            return
        if self.code is not None:
            self.code.append(data)
            return
        if "formula" in (self.closing["span"][-1:] + self.closing["div"][-1:]):
            data = self.formula(data.strip())
        self.text += data

    def formula(self, data: str) -> str:
        """Return the mark of a formula: its text, and whether it has its own line."""
        tex = data[2:-2].strip()
        own_line = data.startswith("\\[")
        if not self.forge:
            own_line = own_line or tex.startswith(OWN_LINE)
            # site_hook.py writes the bar of a formula in a table as {\vert}; both mean the same.
            tex = tex.removeprefix(OWN_LINE).replace(r"{\vert}", "|")
        return mark(f"{'formula block' if own_line else 'formula'} {tex}")

    def handle_endtag(self, tag: str) -> None:
        """Leave an element, or record a finished code block with its text."""
        if self.skipped:
            self.skipped = "" if tag == self.skipped else self.skipped
        elif self.code is not None:
            if tag == "pre":
                code = "".join(self.code).removesuffix("\n")
                self.found.append(f"{'/'.join([*self.places, 'code'])} {code}")
                self.code = None
        elif tag in BLOCKS:
            self.flush()
            place = self.closing["div"].pop() if self.closing.get(tag) else tag
            if place in self.places:
                self.places.pop()
        elif self.closing.get(tag):
            closing = self.closing[tag].pop()
            self.text += closing if tag == "a" else ""
        elif tag in MARKS:
            self.text += mark("/" + SAME_MARK.get(tag, tag))


def shape(page_html: str, repo_url: str = "", forge: bool = False) -> list[str]:
    """Return what both renderings of a page must have in common."""
    parser = Shape(repo_url, forge)
    parser.feed(page_html)
    parser.close()
    parser.flush()
    return parser.found


def around(text: str, other: str) -> str:
    """Return the part of a text where it stops being like another one."""
    same = 0
    for mine, theirs in zip(text, other):
        if mine != theirs:
            break
        same += 1
    return text[max(same - 30, 0) : same + 50]


def difference(forge: list[str], site: list[str]) -> str:
    """Describe the first difference between two shapes, or return an empty string."""
    matcher = difflib.SequenceMatcher(a=forge, b=site, autojunk=False)
    for kind, a, b, c, d in matcher.get_opcodes():
        if kind != "equal":
            last = forge[a - 1] if a else "the start"
            left, right = "".join(forge[a:b][:1]), "".join(site[c:d][:1])
            mine = around(left, right).translate(READABLE)
            other = around(right, left).translate(READABLE)
            return (
                f"after {last[:60].translate(READABLE)!r} (part {a}) the forge has "
                f"{mine!r}, the site {other!r}"
            )
    return ""


@functools.cache
def figure_hook() -> ModuleType:
    """Load the hook that draws the figures; it alone knows which fences are figures."""
    spec = util.spec_from_file_location("pelorus_figure_hook", FIGURE_HOOK)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {FIGURE_HOOK}")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def without_figures(text: str, fence_blocks: Callable[[str], list[Any]]) -> str:
    """Return a page without the fences the figure hook draws; the site shows a figure there."""
    lines = text.split("\n")
    for block in reversed(fence_blocks(text)):
        if block.info == "figure":
            del lines[block.start : block.end]
    return "\n".join(lines)


def compare(
    page: Any, page_html: str, repo_url: str, render: Callable[[str], str]
) -> None:
    """Warn when a built page reads differently from its source rendered as CommonMark."""
    source = FRONT_MATTER.sub("", page.file.content_string)
    text = without_figures(source, figure_hook().fence_blocks)
    found = difference(shape(render(text), repo_url, True), shape(page_html, repo_url))
    if found:
        LOG.warning(
            "Doc file '%s' reads differently on the site: %s", page.file.src_uri, found
        )


def formula(state: Any, silent: bool) -> bool:
    """Keep the text of a formula and mark it like the site does (markdown-it-py inline rule)."""
    match = FORMULA.match(state.src, state.pos)
    if not match:
        return False
    if not silent:
        source = match.group(0)
        size = 2 if source.startswith("$$") else 1
        left, right = (r"\[", r"\]") if size == 2 else (r"\(", r"\)")
        tex = html.escape(source[size:-size], quote=False)
        marked = f'<span class="arithmatex">{left}{tex}{right}</span>'
        state.push("html_inline", "", 0).content = marked
    state.pos = match.end()
    return True


def on_page_content(page_html: str, *, page: Any, config: Any, **_: Any) -> str:
    """Compare one page with its source (MkDocs event)."""
    # Only the site build has this package; the self-test runs without it.
    from markdown_it import MarkdownIt

    renderer = MarkdownIt("commonmark", {"html": True}).enable(
        ["table", "strikethrough"]
    )
    renderer.normalizeLinkText = lambda url: url  # type: ignore[method-assign]
    renderer.inline.ruler.before("escape", "formula", formula)
    compare(page, page_html, (config["repo_url"] or "").rstrip("/"), renderer.render)
    return page_html


REPO = "https://forge.example/o/r"
# Pairs of HTML that read alike: name, forge, site.
SAME = (
    ("blanks and ids", "<h1>a</h1>\n<p>b\nc</p>", '<h1 id="a">a</h1><p>b c</p>'),
    ("colours of code", "<pre><code>a b\n</code></pre>", "<pre><b>a</b> b</pre>"),
    ("permalink", "<h2>a</h2>", '<h2>a<a class="headerlink" href="#a">P</a></h2>'),
    ("drawn figure", "<p>a</p>", "<p>a</p><figure><p>b</p></figure>"),
    ("struck text", "<p><s>a</s></p>", "<p><del>a</del></p>"),
    ("blank at a line break", "<p>a<br>\nb</p>", "<p>a<br />b</p>"),
    (
        "link into the repository",
        '<p><a href="../a.c#L1">a</a> <a href="b.md">b</a></p>',
        f'<p><a href="{REPO}/blob/m/a.c#L1">a</a> <a href="../b/">b</a></p>',
    ),
    (
        "alert",
        "<blockquote><p>[!NOTE]\na</p></blockquote>",
        '<div class="admonition note"><p class="admonition-title">Note</p><p>a</p></div>',
    ),
    (
        "alert in small letters",
        "<blockquote><p>[!note]\na</p></blockquote>",
        '<div class="admonition note"><p class="admonition-title">Note</p><p>a</p></div>',
    ),
    (
        "sign with text behind it is no alert",
        "<blockquote><p>[!NOTE] a</p></blockquote>",
        "<blockquote><p>[!NOTE] a</p></blockquote>",
    ),
    (
        "sign outside a quote is no alert",
        "<p>[!NOTE]\na</p>",
        "<p>[!NOTE]\na</p>",
    ),
    (
        "address with coded letters",
        '<p><a href="https://a.example/%C3%A4">b</a></p>',
        '<p><a href="https://a.example/\u00e4">b</a></p>',
    ),
    (
        "unknown sign is no alert",
        "<blockquote><p>[!x]\na</p></blockquote>",
        "<blockquote><p>[!x]\na</p></blockquote>",
    ),
    (
        "alert before a line break",
        "<blockquote><p>[!TIP]<br>\na</p></blockquote>",
        '<div class="admonition tip"><p class="admonition-title">Tip</p><p>a</p></div>',
    ),
    (
        "formula",
        r'<p><span class="arithmatex">\(a|b\)</span> c</p>'
        r'<p><span class="arithmatex">\[d\]</span></p>',
        r'<p><span class="arithmatex">\(a{\vert}b\)</span> c</p>'
        r'<div class="arithmatex">\[d\]</div>',
    ),
    (
        "formula on its own line in a paragraph",
        r'<p>a <span class="arithmatex">\[d\]</span></p>',
        r'<p>a <span class="arithmatex">\(\displaystyle{}d\)</span></p>',
    ),
)
# Pairs that read differently: name, forge, site.
OTHER = (
    ("text lost", "<p>a b</p>", "<p>a</p>"),
    ("letter case", "<p>a</p>", "<p>A</p>"),
    ("heading more", "<p>#1</p>", "<h1>1</h1>"),
    ("heading level", "<h2>a</h2>", "<h3>a</h3>"),
    ("paragraph in the heading", "<h2>a</h2><p>b</p>", "<h2>a b</h2>"),
    ("paragraphs joined", "<p>a</p><p>b</p>", "<p>a b</p>"),
    ("item merged", "<ul><li>a</li><li>b</li></ul>", "<ul><li>a b</li></ul>"),
    (
        "item on another level",
        "<ul><li>a<ul><li>b</li></ul></li></ul>",
        "<ul><li>a</li><li>b</li></ul>",
    ),
    (
        "second list nested",
        "<ul><li>a</li></ul><ul><li>b</li></ul>",
        "<ul><li>a<ul><li>b</li></ul></li></ul>",
    ),
    ("other list", "<ol><li>a</li></ol>", "<ul><li>a</li></ul>"),
    ("first number", '<ol start="3"><li>a</li></ol>', "<ol><li>a</li></ol>"),
    (
        "text left its item",
        "<ul><li>a<p>b</p></li></ul>",
        "<ul><li>a</li></ul><p>b</p>",
    ),
    ("quote lost", "<blockquote><p>a</p></blockquote>", "<p>a</p>"),
    (
        "quote for an alert",
        "<blockquote><p>[!NOTE]\na</p></blockquote>",
        "<blockquote><p>a</p></blockquote>",
    ),
    (
        "alert left as its sign",
        "<blockquote><p>[!NOTE]\na</p></blockquote>",
        "<blockquote><p>[!NOTE]\na</p></blockquote>",
    ),
    (
        "alert sign outside a quote",
        "<p>[!NOTE] a</p>",
        '<p class="admonition-title">Note</p><p>a</p>',
    ),
    ("empty item lost", "<ul><li>a</li><li></li></ul>", "<ul><li>a</li></ul>"),
    ("indentation of the first line", "<pre>  a</pre>", "<pre>a</pre>"),
    ("rule lost", "<p>a</p><hr><p>b</p>", "<p>a</p><p>b</p>"),
    ("row lost", "<table><tr></tr></table>", "<table></table>"),
    (
        "cell shifted",
        "<table><tr><td></td><td>a</td></tr></table>",
        "<table><tr><td>a</td><td></td></tr></table>",
    ),
    (
        "head cell",
        "<table><tr><th>a</th></tr></table>",
        "<table><tr><td>a</td></tr></table>",
    ),
    ("emphasis lost", "<p>a <em>b</em></p>", "<p>a b</p>"),
    ("emphasis shorter", "<p><em>a b</em></p>", "<p><em>a</em> b</p>"),
    ("code span shows its signs", "<p><code>a</code></p>", "<p>`a`</p>"),
    ("line break lost", "<p>a<br>b</p>", "<p>a b</p>"),
    ("link lost", '<p><a href="a">b</a></p>', "<p>b</p>"),
    ("link shorter", '<p><a href="a">b c</a></p>', '<p><a href="a">b</a> c</p>'),
    ("address", '<p><a href="//a">b</a></p>', '<p><a href="//c">b</a></p>'),
    ("anchor", '<p><a href="a#1">b</a></p>', '<p><a href="a#2">b</a></p>'),
    (
        "other host for an own link",
        '<p><a href="a.c">b</a></p>',
        '<p><a href="https://forge.example/o/other/blob/m/a.c">b</a></p>',
    ),
    ("link title", '<p><a href="a" title="t">b</a></p>', '<p><a href="a">b</a></p>'),
    ("picture lost", '<p>a<img src="b"></p>', "<p>a</p>"),
    ("picture text", '<p><img src="a" alt="b"></p>', '<p><img src="a" alt=""></p>'),
    ("code indentation", "<pre>a\n  b</pre>", "<pre>a\nb</pre>"),
    ("code lost", "<pre>a</pre>", "<p>a</p>"),
    ("empty line above code lost", "<pre>\n\na</pre>", "<pre>a</pre>"),
    ("empty line under code lost", "<pre>a\n\n</pre>", "<pre>a\n</pre>"),
    (
        "second of two addresses",
        '<p><a href="//a">b</a></p>',
        '<p><a href="//c" href="//a">b</a></p>',
    ),
    (
        "code left its item",
        "<ul><li><pre>a</pre></li></ul>",
        "<ul><li></li></ul><pre>a</pre>",
    ),
    (
        "formula text",
        r'<p><span class="arithmatex">\(a\)</span></p>',
        r'<p><span class="arithmatex">\(b\)</span></p>',
    ),
    (
        "signs left around a formula",
        r'<p><span class="arithmatex">\[a\]</span></p>',
        r'<p>$<span class="arithmatex">\(a\)</span>$</p>',
    ),
    (
        "formula left as its source",
        r'<p><span class="arithmatex">\(a\)</span></p>',
        "<p>$a$</p>",
    ),
    ("text that looks like emphasis", "<p><em>a</em></p>", "<p>&lt;em>a&lt;/em></p>"),
    ("text that looks like a break", "<p>a<br>b</p>", "<p>a&lt;br>b</p>"),
    (
        "formula not drawn as a block",
        r'<p><span class="arithmatex">\[a\]</span></p>',
        r'<p><span class="arithmatex">\(a\)</span></p>',
    ),
)
# Source text, the formula that begins there, and its text as the page has it.
FORMULAS = (
    ("$a_b$ c", "$a_b$", r"\(a_b\)"),
    (r"$a\$b$", r"$a\$b$", r"\(a\$b\)"),
    ("$a<b$", "$a<b$", r"\(a&lt;b\)"),
    ("$$a\nb$$ c", "$$a\nb$$", "\\[a\nb\\]"),
    ("$ a$", "", ""),
    ("$a $", "", ""),
    ("a $b$", "", ""),
)


def warned(source: str, page_html: str, render: Callable[[str], str]) -> int:
    """Return how many warnings a comparison gives."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign,assignment]
    LOG.addHandler(handler)
    page = SimpleNamespace(file=SimpleNamespace(content_string=source, src_uri="a.md"))
    try:
        compare(page, page_html, REPO, render)
    finally:
        LOG.removeHandler(handler)
    return len(records)


def formula_failures() -> list[str]:
    """Return the sources whose formula is read wrongly."""
    failures = []
    for source, taken, text in FORMULAS:
        wanted = f'<span class="arithmatex">{text}</span>' if text else ""
        kept: list[Any] = []

        def push(*_: Any, kept: list[Any] = kept) -> Any:
            """Keep the token the rule makes."""
            kept.append(SimpleNamespace(content=""))
            return kept[-1]

        state: Any = SimpleNamespace(src=source, pos=0, push=push)
        took = formula(state, False)
        got = kept[0].content if kept else ""
        if (took, got, state.pos) != (bool(wanted), wanted, len(taken)):
            failures.append(f"formula {source!r}: got {got!r}, position {state.pos}")
        kept.clear()
        state.pos = 0
        if formula(state, True) != bool(wanted) or kept:
            failures.append(f"formula {source!r}: the silent call leaves a token")
    return failures


def event_failures() -> list[str]:
    """Return a failure when the MkDocs event does not compare the page as CommonMark."""
    seen: list[Any] = []
    renderer: Any = SimpleNamespace(
        inline=SimpleNamespace(
            ruler=SimpleNamespace(before=lambda *rule: seen.append(rule))
        ),
        render=lambda text: (
            seen.append(text) or f'<p><a href="{REPO}/blob/m/a">x</a></p>'
        ),
    )
    renderer.enable = lambda rules: seen.append(rules) or renderer
    fake: Any = SimpleNamespace(MarkdownIt=lambda *_: renderer)
    before = sys.modules.get("markdown_it")
    sys.modules["markdown_it"] = fake
    page = SimpleNamespace(
        file=SimpleNamespace(content_string="---\na: b\n---\nx", src_uri="a.md")
    )
    built = '<p><a href="../a">y</a></p>'
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign,assignment]
    LOG.addHandler(handler)
    try:
        out = on_page_content(built, page=page, config={"repo_url": f"{REPO}/"})
    finally:
        LOG.removeHandler(handler)
        del sys.modules["markdown_it"]
        if before is not None:
            sys.modules["markdown_it"] = before
    wanted = [["table", "strikethrough"], ("escape", "formula", formula), "x"]
    # The two texts differ in one letter only: the address of the link is the same.
    message = records[0].getMessage() if len(records) == 1 else ""
    if (seen, out) != (wanted, built) or "<a own>x</a>" not in message:
        return [f"event: {seen!r}, {out!r}, {message!r}"]
    if renderer.normalizeLinkText("a%20b") != "a%20b":
        return ["event: the text of a bare address changes"]
    return []


def message_failures() -> list[str]:
    """Return a failure when a message about a long text leaves out where it differs."""
    same = "a" * 200
    message = difference([f"text {same}b"], [f"text {same}c"])
    return [] if "ab'" in message and "ac'" in message else [f"message: {message}"]


# What is left of a page once the figures that the site draws are taken out.
FIGURES = (
    ("figure", "```figure\na\n```\nx", "x"),
    ("last lines", "x\n```figure\na\n```", "x"),
    ("large letters", "```FIGURE\na\n```\nx", "x"),
    ("tilde signs", "~~~figure\na\n~~~\nx", "x"),
    ("indented", "- b\n\n  ```figure\n  a\n  ```\nx", "- b\n\nx"),
    ("longer closing sign", "```figure\na\n````\nx", "x"),
    ("shown as code", "````md\n```figure\na\n```\n````", None),
    ("other language", "```figures\na\n```", None),
)


def figure_failures() -> list[str]:
    """Return the planted pages whose figures are not taken out, or whose code is."""
    fence_blocks = figure_hook().fence_blocks
    failures = []
    for name, page, rest in FIGURES:
        wanted = page if rest is None else rest
        found = without_figures(page, fence_blocks)
        if found != wanted:
            failures.append(f"figure, {name}: got {found!r}, wanted {wanted!r}")
    return failures


def self_test() -> int:
    """Run the planted cases; return 0 when all hold."""
    failures = [*event_failures(), *formula_failures(), *message_failures()]
    failures += figure_failures()
    for cases, wanted in ((SAME, 0), (OTHER, 1)):
        for name, forge, site in cases:
            if warned("x", site, lambda _, forge=forge: forge) != wanted:
                failures.append(f"{name}: wanted {wanted} warning(s)")
    if warned("```figure\na\n```\nx", "", lambda text: "" if text == "x" else "<h1>"):
        failures.append("figure: a drawn figure is no code block")
    for failure in failures:
        print(f"page-shape self-test: {failure}", file=sys.stderr)
    if not failures:
        count = len(SAME) + len(OTHER) + len(FORMULAS) + len(FIGURES) + 3
        print(f"page-shape self-test: {count} cases ok")
    return 1 if failures else 0


def main() -> int:
    """Parse the command line; the only command is the self-test."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args()
    return self_test()


if __name__ == "__main__":
    sys.exit(main())
