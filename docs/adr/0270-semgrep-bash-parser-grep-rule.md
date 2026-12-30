<!-- markdownlint-disable MD013 MD060 -->
# ADR-0270: The pipe-into-`grep -q` check reads scripts with Semgrep's bash parser and a regular expression

- **Status**: Accepted
- **Date**: 2026-12-30
- **Deciders**: Lusoris
- **Tags**: `ci`, `testing`, `shell`, `semgrep`
- **Related**: [ADR-0239](0239-semgrep-float-identity-rule.md)

## Context

`grep -q` leaves at the first match. A writer that still has output then dies of SIGPIPE, and under `set -o pipefail` the pipeline fails although the text was found. A Semgrep rule with a regular expression refused that construct. A regular expression cannot tell a shell comment from a `#` in quotes, so the rule reported harmless lines and missed real pipes ([#731](https://github.com/VMAFx/pelorus/issues/731)).

## Decision

1. We check with two Semgrep rules. `pelorus-shell-pipe-into-grep-q-parsed` uses the bash parser that is built into Semgrep. `pelorus-shell-pipe-into-grep-q` keeps the regular expression and reads every line, also those the parser cannot read.
2. The parser is pinned with Semgrep: the `semgrep` CI job runs in the 1.182.1 image, pinned by digest (ADR-0239, decision 4).
3. The check cannot pass without its parser in that job. `scripts/test-semgrep-pipe-grep-q.py` ends with status 77 when Semgrep is missing, which fails a CI step. Only a Meson lane without Semgrep reads 77 as a skip.
4. The two rules do not find every spelling. The rule text lists the kinds known to be missed, and the test plants each of them.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| The parsed rule alone | One rule | Semgrep 1.182.1 cannot parse some valid lines and may skip what follows them | It misses spellings the regular expression finds; the test plants them |
| The regular expression alone | One rule, reads every line | Cannot know quotes, comments and nested commands | Its gaps are the reason for issue 731 |
| A separate shell parser, such as `shfmt` or `tree-sitter-bash` | A full syntax tree | A new pinned dependency and a matcher of our own | Semgrep is already pinned and has the matcher |

## Consequences

- **Positive**: a `#` in quotes before the pipe no longer hides it, and a pipe in a trailing comment is no longer reported.
- **Negative**: two rules cover one construct, and a quiet check is no proof that a script has no such pipe.
- **Neutral / follow-ups**: a Semgrep update can change what the parser reads. The planted cases show it.

## References

- Issue: VMAFx/pelorus#731.
- Tests: `scripts/test-semgrep-pipe-grep-q.py`.
- Source: `req` (paraphrased, 2026-12-30, decision `pelorus-729-grep-rule-parser-result`): ship both rules, and state every remaining miss in the rule text and as a planted case.
