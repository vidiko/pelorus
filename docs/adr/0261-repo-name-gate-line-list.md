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

[The checker](../../scripts/check-repo-name-literals.py) keeps a closed list of reviewed lines under `.github/workflows/`. Each row records the file, the exact line with surrounding whitespace stripped, the expected occurrence count and a short reason the line does not gate work on a repository name.

The checker looks for repository and owner references, event repository fields, pull request head and base repositories, whole GitHub, event or pull request objects passed to `toJSON`, and event object filters. Matching ignores case and covers both dot and index access. Every match must agree with a row exactly. A missing file, deleted line or changed count makes the row stale. A comparison such as `github.repository == 'vmafx/pelorus'` must never be listed.

## Threat model and limits

The check targets accidental repository-name gates in this repository's own workflows. It examines one physical line at a time. A name assembled from parts or split across a line continuation so that it never appears on one line is outside the model.

## Alternatives considered

- Patterns for comparisons missed reversed operands, index access, grouped expressions and variations in quoting.
- A YAML, expression and shell reader with a shell command allow-list grew to 1,127 lines. It still missed gates in interpreter arguments, here-documents, parameter expansions and object filters.

## Consequences

Review each new or edited match in context before updating the list. For example, the changelog check in `ci.yml` compares the ref with the repository's default branch, so it remains valid after a rename. An extra copy of a reviewed line also requires review.

Run `python3 -I scripts/check-repo-name-literals.py` to check tracked files and `python3 -I scripts/check-repo-name-literals.py --self-test` to replay the planted cases. The checker reports the path of any workflow it cannot read as strict UTF-8. Other tracked files that are not UTF-8, such as binary test fixtures, are searched for the forbidden literals as bytes.

## References

- Source: `req` (paraphrased; ruling pelorus-659-checker-scope, 2026-12-16): require exact, counted workflow lines for reviewed uses of repository identity.
- Source: `req` (paraphrased; order pelorus-659-split-20261215, 2026-12-15): split the repository-name gate fix; read workflow files with a YAML parser and expression tokens instead of line patterns.
- Pull request #659; CodeRabbit review 6359711807.
- [ADR-0252](0252-scheduled-changelog-render-pull-request.md) covers scheduled changelog rendering.
- [ADR-0243](0243-ruff-zizmor-local-gate.md) covers local workflow linting.
