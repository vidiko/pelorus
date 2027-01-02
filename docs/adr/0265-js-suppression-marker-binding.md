<!-- markdownlint-disable MD013 -->
# ADR-0265: Bind nosemgrep markers in JavaScript and TypeScript

- **Status**: Accepted
- **Implementation**: landed (#695)
- **Date**: 2026-12-23
- **Deciders**: Lusoris
- **Tags**: testing, security, static-analysis, ci

## Context

[ADR-0241](0241-suppression-marker-binding.md) binds suppression markers in Python and refuses them in every other language, because the check cannot read those files. The engine re-adopted in #695 ships `tools/figures/checks.mjs` with a `nosemgrep` marker that names its rule and gives a reason. The engine audit locks the bytes of that file, so the marker cannot be moved or removed here, and the check refused the tree.

## Decision

`scripts/check-suppression-markers.py` also binds `nosemgrep` markers in JavaScript and TypeScript files. A marker must:

1. open a `//` comment;
2. name full rule ids;
3. give a reason after ` - ` or ` -- `;
4. sit behind code, or on the line directly before a code line.

The check reads lines, not a JavaScript syntax tree. It refuses a marker before a blank line, a comment or the end of the file, a marker in a block comment, the `nosem` alias and a second marker word. The marker word anywhere else in such a file, in prose, a string or a documentation block, is refused too, also with a suffix (`nosemgrep_reason`), because Semgrep honours it there. Text such as `/*` in a string or `//` in a web address can cause a false refusal. The self-test plants each refused form.

ADR-0241 stays in force for Python, where a marker on the line before the code is still refused. Markers in all other languages stay refused.

## Alternatives considered

| Option | Result | Why not chosen |
| --- | --- | --- |
| Declare an exception for the engine file | No change to the check | A second JavaScript marker would need another exception, and none of them would be checked for a rule id or a reason |
| Parse JavaScript with a real parser | Exact binding to a node | Adds a Node dependency to a check that needs only Python and Git in every build lane |
| Line-based check for JavaScript and TypeScript (chosen) | Checks form and place with the tools already present | Refuses some valid places, such as a marker before a comment line |

## Consequences

- An engine update can carry a well-formed JavaScript marker without a local exception.
- Mutation evidence (2026-12-23): eleven mutants (block-comment state ignored, `/*/` read as closed, a leading `*` read as a comment, no binding, blank line accepted, comment line accepted, second marker word accepted, rule id and reason unchecked, ` -- ` refused, comment opener optional, JavaScript rule applied to every file) each fail the self-test. A twelfth (2026-12-28, marker words outside a marker comment ignored), a thirteenth (a suffixed marker word ignored) and a fourteenth (2026-12-29, a suffixed second word in an accepted comment ignored) fail it too.

## References

- [ADR-0241](0241-suppression-marker-binding.md): the rule for Python.
- [Research digest 0482](../research/0482-suppression-marker-placement.md): where Semgrep 1.182.1 honours a marker.
- Source: `req` (paraphrased, 2026-12-23, controller order `finding-repo-health-5321abdc3b-20261223-1628`): close the two open `parse5` alerts, which needs the engine re-adoption that brings this file.
