#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""MkDocs hook of the documentation site (ADR-0267): repository links and build-time math.

The pages under docs/ are read on the forge and on the site. Three things differ there:

1. A relative link to a file the site does not serve (../README.md, ../../scripts/x.py, a
   directory) works on the forge only. on_page_markdown points it at the file on the default
   branch, or at a directory's served README.md. A link to a path that does not exist stays as it
   is, so `mkdocs build --strict` reports it.
2. An accepted decision record is never edited, so a link in one to a record that was renamed since
   stays dead in the file. On the site such a link goes to the record with the same number.
3. The forge renders $...$ math itself. The site has no math script: pymdownx.arithmatex marks the
   formula, and on_page_content turns it into MathML with latex2mathml while the site builds.

on_post_page warns, and so fails a strict build, when a page loads a script or style from another
host.

Usage:
    listed under `hooks:` in mkdocs.yml
    python3 -I scripts/docs/site_hook.py --self-test
"""

from __future__ import annotations

import argparse
import html
import logging
import posixpath
import re
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Collection

LOG = logging.getLogger("mkdocs.hooks.site")
BRANCH = "master"
FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})(.*)$")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
INLINE_LINK = re.compile(r"(\]\()([^()\s<>]+(?:\([^()\s]*\)[^()\s<>]*)*)")
DEFINITION = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]+)(\S+)", re.MULTILINE)
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MATH = re.compile(r'<(span|div) class="arithmatex">(.*?)</\1>', re.DOTALL)
LOADED = re.compile(r"<(?:script|link|iframe|img)\b[^>]*>", re.IGNORECASE)
FOREIGN = re.compile(
    r"""\b(?:src|href)=["']?((?:https?:)?//[^"'\s>]+)""", re.IGNORECASE
)
LINK_ONLY = re.compile(
    r"""\brel=["']?(?:canonical|alternate|edit|next|prev)\b""", re.IGNORECASE
)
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


def rewrite_text(text: str, change: Callable[[str], str]) -> str:
    """Apply change to every link target of a text without fences, leaving code spans alone."""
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

    text = CODE_SPAN.sub(hold, text)
    text = DEFINITION.sub(link, INLINE_LINK.sub(link, text))
    return re.sub(r"\0(\d+)\0", lambda match: held[int(match.group(1))], text)


def rewrite(markdown: str, change: Callable[[str], str]) -> str:
    """Apply change to every link target outside fenced code."""
    out: list[str] = []
    prose: list[str] = []
    fence = ""
    for line in markdown.split("\n"):
        match = FENCE.match(line)
        if fence:
            out.append(line)
            closes = (
                match
                and match.group(1).startswith(fence)
                and not match.group(2).strip()
            )
            fence = "" if closes else fence
        elif match:
            out.extend([rewrite_text("\n".join(prose), change)] if prose else [])
            out.append(line)
            prose, fence = [], match.group(1)
        else:
            prose.append(line)
    out.extend([rewrite_text("\n".join(prose), change)] if prose else [])
    return "\n".join(out)


def render_math(page_html: str, convert: Callable[[str, str], str]) -> str:
    """Replace each formula arithmatex marked with convert(tex, display)."""

    def formula(match: re.Match[str]) -> str:
        """Convert one marked formula; its delimiters say whether it is a block."""
        tex = html.unescape(match.group(2)).strip()
        display = "block" if tex.startswith("\\[") else "inline"
        return convert(tex[2:-2].strip(), display)

    return MATH.sub(formula, page_html)


def on_page_markdown(markdown: str, *, page: Any, config: Any, files: Any) -> str:
    """Point links to unserved files at the repository (MkDocs event)."""
    root = Path(config["config_file_path"]).resolve().parent
    docs = Path(config["docs_dir"]).resolve().relative_to(root).as_posix()
    served = {file.src_uri for file in files if file.inclusion.is_included()}
    site = Site(root, docs, served, config["repo_url"].rstrip("/"))
    return rewrite(markdown, lambda target: resolve(site, page.file.src_uri, target))


def on_page_content(page_html: str, **_: Any) -> str:
    """Render the formulas of a page as MathML (MkDocs event)."""
    if 'class="arithmatex"' not in page_html:
        return page_html
    # Only the site build has this package; the self-test runs without it.
    from latex2mathml.converter import convert

    return render_math(page_html, lambda tex, display: convert(tex, display=display))


def foreign_loads(output: str) -> list[str]:
    """Return the addresses on other hosts that a browser fetches to show the page."""
    tags = (match.group(0) for match in LOADED.finditer(output))
    return [
        address.group(1)
        for tag in tags
        if not LINK_ONLY.search(tag) and (address := FOREIGN.search(tag))
    ]


def on_post_page(output: str, *, page: Any, **_: Any) -> str:
    """Warn about each file a page loads from another host (MkDocs event)."""
    for address in foreign_loads(output):
        LOG.warning(
            "Doc file '%s' loads '%s' from another host", page.file.src_uri, address
        )
    return output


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
    ("other span", '<span class="n">\\(a\\)</span>', '<span class="n">\\(a\\)</span>'),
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
    ("canonical address", '<link rel="canonical" href="https://e.org/">', []),
    ("link in the text", '<a href="https://e.org/a.js">x</a>', []),
)


def self_test() -> int:
    """Run the planted link and formula cases; return 0 when all hold."""
    failures = []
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
        print(
            f"site-hook self-test: {len(LINK_CASES + MATH_CASES + LOAD_CASES)} cases ok"
        )
    return 1 if failures else 0


def main() -> int:
    """Parse the command line; the only command is the self-test."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args()
    return self_test()


if __name__ == "__main__":
    sys.exit(main())
