<!-- markdownlint-disable MD013 -->
# ADR-0261: Review repository identity lines in workflows

- **Status**: Proposed
- **Implementation**: pending (#659)
- **Date**: 2026-12-15
- **Deciders**: lusoris
- **Tags**: `ci`, `build`

## Context

A job that compares the running repository with a fixed name can silently stop running after a rename. The scheduled changelog job in [ADR-0252](0252-scheduled-changelog-render-pull-request.md) exposed this risk. A job can instead check the setting it needs.

## Decision

[The checker](../../scripts/check-repo-name-literals.py) reviews one physical line at a time under `.github/workflows/`. After converting CRLF to LF, it accepts only LF and characters for which Python's `str.isprintable()` returns true. It skips lines whose first non-whitespace character is `#` for the identity check. Matching ignores case. A line needs review if it contains any of the following.

- The substring `repositor`, `full_name`, `workflow_ref` or `toJSON`
- The whole word `repo` or `owner`, which covers the head and base repositories of a pull request
- The whole word `github` followed later by an object filter such as `.*`, `[ * ]` or `['*']`. Spaces between the dot or opening bracket and the star are allowed.

Each match must appear in `IDENTITY_ROWS`. Each row is a four-field tuple containing the file, the exact line stripped of surrounding whitespace, the expected count and a short reason the line is safe. The three text fields must be non-empty strings. Counts must be positive integers and cannot be booleans. Each file and line pair must be unique. Invalid rows fail the check with their index and the reason. A missing file, deleted line or changed count makes a row stale. Never list a comparison with a repository name.

## Threat model and limits

The check targets accidental repository-name gates in this repository's workflows. The identity check treats a line starting with `#` after indentation as a comment even inside a YAML block scalar. It can miss a name that never appears in full on one line, for example when a script builds it from parts, escapes letters or reads it from a Git remote address or the checkout path.

## Alternatives considered

- Patterns for comparisons missed reversed operands, index access, grouped expressions and variations in quoting.
- A YAML, expression and shell reader with a shell command allow-list grew to 1,127 lines. It still missed gates in interpreter arguments, here-documents, parameter expansions and object filters.
- Enumerating access syntax covered dot and index references, pull request head and base repositories, selected objects passed to `toJSON` and event filters. Review x8 found that grouping the object or field, as in `(github).repository` or `github[('repository')]`, defeated these patterns.

## Consequences

Review each new or edited match in context before updating the list. For example, the changelog check in `ci.yml` compares the ref with the repository's default branch, so it remains valid after a rename. An extra copy of a reviewed line also requires review.

Run `python3 -I scripts/check-repo-name-literals.py` to check tracked files and `python3 -I scripts/check-repo-name-literals.py --self-test` to replay the planted cases. The checker reports the path of any workflow it cannot read as strict UTF-8. For other non-UTF-8 files it searches the bytes directly. Both the literal search and the stale allow-list check ignore case and treat `\.` as a dot.

## References

- Ruling `pelorus-659-checker-r8` (paraphrased, 2026-12-16) requires word matching, validation of reviewed rows and consistent handling of escaped dots.
- Source: `req` (paraphrased; ruling pelorus-659-checker-scope, 2026-12-16): require exact, counted workflow lines for reviewed uses of repository identity.
- Source: `req` (paraphrased; order pelorus-659-split-20261215, 2026-12-15): split the repository-name gate fix; read workflow files with a YAML parser and expression tokens instead of line patterns.
- Pull request #659; CodeRabbit review 6359711807.
- [ADR-0252](0252-scheduled-changelog-render-pull-request.md) covers scheduled changelog rendering.
- [ADR-0243](0243-ruff-zizmor-local-gate.md) covers local workflow linting.
