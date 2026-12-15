<!-- markdownlint-disable MD013 -->
# ADR-0261: Parse workflow YAML and tokenize repository-name gates

- **Status**: Proposed
- **Implementation**: pending (#659)
- **Date**: 2026-12-15
- **Deciders**: lusoris
- **Tags**: `ci`, `build`

## Context

A workflow that checks a typed repository name can silently skip a job after a rename. The scheduled changelog render job in [ADR-0252](0252-scheduled-changelog-render-pull-request.md) exposed this failure. A check on the setting that enables the job survives a move.

Three review rounds on #659 found gaps in matching workflow text. The first missed reversed operands and index access. The second missed grouped and folded conditions and string functions. The third missed YAML doubled quotes and treated a shell variable as a literal. The comparison recorded in the source order also found that neither `zizmor 1.32.0 --offline --persona=auditor` nor `actionlint 1.7.12` reported a comparison of `github.repository` with a typed name.

## Decision

Use PyYAML's `yaml.compose` with a `SafeLoader` subclass in [the checker](../../scripts/check-repo-name-literals.py) to retain source positions, decode scalars and preserve leading negation in `if` conditions. Tokenize job and step conditions and explicit Actions expressions in all scalars. Normalize grouping and string-literal property access, and allow only known functions. Allow repository identities and computed indexes on `github`, `vars`, `env` or `inputs` in `==` and `!=` comparisons between context paths. Reject other computed indexes on those contexts as `unreadable-expression computed index`. Allow bare identity interpolations and arguments to `format`, `join` or `toJSON` when the result is never tested. In `jobs.<id>.steps[n].run` only, split shell commands at unquoted, unescaped boundaries. Permit repository variables and identity interpolations only in assignment values, arguments to commands listed in `SHELL_COMMANDS`, and here-document bodies. Report other identity uses as `repository-name gate`, invalid YAML as `unreadable-yaml` and unsupported expressions as `unreadable-expression`.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Standard-library text patterns | No new dependency | Mix YAML quoting, expression syntax and shell syntax | All three review rounds exposed missed gates or false positives |
| Hand-written YAML subset reader | Direct control of offsets | Duplicates an established parser | We would have to maintain folding, quoting and alias handling |
| `ruamel.yaml` | Provides YAML parsing and source positions | Also adds a dependency | Debian and Ubuntu package PyYAML as `python3-yaml`, and developer machines already have it |
| Upstream linter rule | Reuses existing workflow checks | Neither measured linter flagged the planted comparison | No matching rule was available in the tested versions |

## Consequences

- Install `python3-yaml` for the non-Windows Meson fast suite. A missing import stops the checker with exit code 2.
- A new Actions function needs an allow-list entry and a fixture. The checker still accepts comparisons between two contexts.
- A new shell command that takes a repository identity needs a `SHELL_COMMANDS` entry and a fixture. The checker does not follow a value through a shell variable, so `R=$GITHUB_REPOSITORY; [ "$R" = a/b ]` passes.
- Run `python3 -I scripts/check-repo-name-literals.py --self-test` to replay the review cases and `python3 -I scripts/check-repo-name-literals.py` to check tracked files.

## References

- Source: `req` (paraphrased; order pelorus-659-split-20261215, 2026-12-15): split the repository-name gate fix; read workflow files with a YAML parser and expression tokens instead of line patterns.
- Pull request #659; CodeRabbit review 6359711807.
- [ADR-0252](0252-scheduled-changelog-render-pull-request.md) covers scheduled changelog rendering.
- [ADR-0243](0243-ruff-zizmor-local-gate.md) covers local workflow linting.
