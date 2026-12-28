<!-- markdownlint-disable MD013 -->
# ADR-0267: The documentation is served as a website from the repository

- **Status**: Accepted
- **Date**: 2026-12-26
- **Deciders**: Lusoris
- **Tags**: docs, ci, supply-chain

## Context

The documentation under `docs/` could only be read on the forge: no front page, no search, no navigation, and nothing to give a newcomer except the README. The sibling project vmafx already serves its documentation as a website, with a look that readers of both projects should recognise.

The pages have two readers from now on, the forge and the site, and the two differ in three ways. A relative link to a file outside `docs/` works only on the forge. Formulas are rendered by the forge but not by a static site. An accepted decision record is never edited, so its links to a record that was renamed later stay dead.

## Decision

We will build `docs/` with MkDocs and Material for MkDocs and publish it at <https://vidiko.github.io/pelorus/>.

1. `make docs-site` builds the site with `mkdocs build --strict`: a dead link or a missing anchor fails it. The docs job of `ci.yml`, which every pull request must pass, runs it. `.github/workflows/docs-site.yml` publishes each push to `master` to GitHub Pages; only its deploy job can write to Pages.
2. The site loads no font, script or style from another host. The two typefaces are subsets under `docs/assets/fonts/` with their licences. The generator and all its dependencies are locked with hashes in `.config/docs/requirements.txt`.
3. `scripts/docs/site_hook.py` closes the three differences while the site builds, so the Markdown files stay as the forge needs them. Formulas become MathML, which browsers draw without a script. The hook also reports a page that loads a script or style from another host, which fails the strict build.
4. The design in `docs/stylesheets/site.css` comes from the vmafx site and keeps its class names, so that a theme shared by both can replace it.
5. The front page says what Pelorus is, shows one command that runs, and leads to the start page, the filters and the status page. Decision records and other working papers are under Development.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Keep the documentation on the forge only | No front page, no search across pages, no navigation |
| Another generator (Astro Starlight, Docusaurus) | vmafx uses Material, and the figure tools in `tools/figures/` already have a hook for MkDocs |
| A site workflow that also runs on pull requests | One more required check in the ruleset for a step that takes seconds in the docs job |
| Commit the built site to a branch | Adds generated files to the history and a job that can push; a Pages deployment needs neither |
| KaTeX as in vmafx | Adds a script and its fonts for a handful of formulas; MathML needs neither |
| Rewrite the links in the Markdown files to full addresses | They would leave the branch and the fork the reader is on, and accepted records must not change |

## Consequences

- Positive: every pull request proves that the links between the pages work.
- Positive: a fork publishes its own copy by turning on Pages and changing `site_url` and `repo_url` in `mkdocs.yml`.
- Negative: a new page outside the decision records and research digests needs a line in the `nav` of `mkdocs.yml` to be found from the menu.
- Neutral: the header asks the forge's public interface for the release number and the star count. The page works without the answer.

## References

- [Build the documentation site](../development/build.md#documentation-site).
- [Material for MkDocs](https://squidfunk.github.io/mkdocs-material/), [MkDocs](https://www.mkdocs.org/user-guide/configuration/#validation) on validation.
- Source: `req` (2026-12-26): a live website and a README of the same standard as vmafx, with no external font or script (paraphrased).
