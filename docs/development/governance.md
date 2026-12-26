<!-- markdownlint-disable MD013 -->
# Governance

Pelorus adopts the Praetor/HISS policy
([ADR-0145](../adr/0145-praetor-governance-adoption.md)) at engine commit
`3bbde073`. The legacy baseline at adoption held 51 findings (28 HISS-01,
21 HISS-04, two HISS-07). The [README](../../README.md#standards--governance)
names the number left; the commands are [below](#checks).

Canonical agent guidance lives in `AGENTS.md`; generated vendor contexts are
checked for drift, and a locked Markdown gate lints the public documentation.
The hosted Standards and Documentation Governance workflows run both on every
pull request; Standards also fails a baseline that grows against the target
branch unless the increase carries a recorded reason. The audit also requires
every hosted Meson lane to build with `--werror` and every tracked C unit to
sit in a clang-tidy lane or a dated exception
([ADR-0168](../adr/0168-praetor-engine-492a00f.md)).

The manifest declines no adoption step: it commits Lefthook hooks (opt-in with
`make hooks-install`), a dev container, and a `master` ruleset that the
maintainer applies with `praetorctl sync --remote`
([ADR-0153](../adr/0153-praetor-full-adoption.md)).

The pinned install provides a binary named `standardsctl`; Praetor's generated
text, including the managed block in the README, calls the same program
`praetorctl`. Claude Code, Codex and Gemini CLI sessions run Praetor's pre-tool
command hook, so agent users also need a copy named `praetorctl` on `PATH`
([CONTRIBUTING.md](../../CONTRIBUTING.md#governance-and-agent-contexts)).

## Checks

`make verify-all` runs the native, documentation and context checks and the HISS
audit. It does not run `reuse lint`: the hosted REUSE workflow does, and so does
the opt-in commit hook. Each check can also run alone:

| Gate | Command | Description |
| :--- | :--- | :--- |
| **Offline native verification** | `make verify-offline` | Runs native verification steps that require no network |
| **Native verification** | `make verify-native` | Builds, tests, formats, lints, and checks changelog rendering |
| **Documentation** | `make docs-lint docs-figures` | Runs the locked Markdown and figure checks (Node.js 22.12 or newer) |
| **Context sync** | `make compile-context-verify` | Checks the generated agent files against `AGENTS.md`; `make compile-context` rewrites them |
| **Licensing** | `reuse lint` | Checks every file's copyright and licence against `REUSE.toml` (reuse 6.x) |
