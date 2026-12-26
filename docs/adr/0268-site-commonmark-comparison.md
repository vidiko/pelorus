<!-- markdownlint-disable MD013 -->
# ADR-0268: The site build compares every page with a CommonMark rendering

- **Status**: Proposed
- **Date**: 2026-12-26
- **Deciders**: Lusoris
- **Tags**: docs, ci
- **Implementation**: pending (#719)

## Context

The forge renders the Markdown files as CommonMark; the site renders them with Python-Markdown ([ADR-0267](0267-docs-site.md)). The two read many small things differently. The forge nests a list from two spaces on, the generator from four. The forge's alert blocks are plain quotes to the generator, and a line that starts with an issue number is a heading to it.

`mkdocs build --strict` sees dead links but not this. The first version of the site lost text, links or list numbers on more than 25 pages, and the build passed. Repairing the pages found by eye left others behind.

## Decision

`scripts/docs/page_shape_hook.py` renders the source of every page with markdown-it-py while the site builds and compares it with the page the generator made. A difference is a warning, so it fails the strict build that every pull request must pass.

1. Compared are the complete text and the place it stands in, headings, lists and their first number, table cells, code, emphasis, line breaks, alerts, links and pictures.
2. `scripts/docs/site_hook.py` closes the known differences, so the Markdown files stay as the forge needs them. Generator extensions that no page uses are off, because each one reads some plain text as markup.
3. Outside the comparison are:
   - where a link into the repository leads; the link check and the self-test of `site_hook.py` cover that
   - formulas after their change to MathML
   - drawn figures and comments
   - what the forge adds to CommonMark by itself: a link for a bare web address, a box for a task item, footnotes, text struck with a single tilde, emoji codes such as `:warning:`, and drawings from `math` and `mermaid` code blocks. Both renderings keep the source of these as text

## Alternatives considered

| Option | Why not |
| --- | --- |
| Compare headings, lists, code and tables only | Tried first; it missed lost text, links and list numbers |
| Repair the pages found by reading | Tried first; each review found more, and a new page starts from nothing |
| Write the Markdown for the generator | The pages would read wrongly on the forge, and accepted records must not change |
| A generator that reads CommonMark | The site would lose Material and the figure hook, the reasons for the choice in ADR-0267 |

## Consequences

- Positive: a page that reads differently on the site cannot land unseen, except in the listed points.
- Negative: one more pinned package, markdown-it-py, in the documentation build.
- Negative: an author who uses markup that only the generator knows gets a failed build. The message quotes the first difference.

## References

- [Build the documentation site](../development/build.md#documentation-site).
- [markdown-it-py](https://markdown-it-py.readthedocs.io/), [CommonMark](https://spec.commonmark.org/).
- Source: `req` (2026-12-26): a live website of the same standard as vmafx (paraphrased).
