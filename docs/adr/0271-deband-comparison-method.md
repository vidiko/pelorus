<!-- markdownlint-disable MD013 MD060 -->
# ADR-0271: Debanders are compared after the encoder, at equal bitrate, from pre-rendered inputs

- **Status**: Proposed
- **Date**: 2026-12-30
- **Deciders**: Lusoris
- **Tags**: `bench`, `deband`, `testing`
- **Related**: [ADR-0111](0111-benchmark-methodology.md), [ADR-0133](0133-analyze-coarse-banding-cambi.md), [ADR-0225](0225-deband-step-gated-dither.md)

## Context

A deband gain measured before the encoder can be gone after it. Issue [#200](https://github.com/vidiko/pelorus/issues/200) asks for a comparison of `pelorus_deband_vulkan` with the libplacebo and neo_f3kdb debanders with NVENC in the loop. The three run in different hosts: a patched FFmpeg, a stock FFmpeg and a VapourSynth plugin. The bench knew one filter, in one FFmpeg.

## Decision

1. `scripts/bench/deband-compare.py` takes each debanded clip as a raw file (`--arm NAME=FILE`) with a description of the tool, version, settings and device (`--arm-info`). It does not start a debander.
2. The unfiltered source and every arm go through the same encoder, preset and CQ ladder. All are scored against the unfiltered source.
3. Arms are compared at three bitrates that every curve reaches: the quarter, half and three-quarter points of the shared range on a logarithmic scale. SSIMULACRA2 is the primary metric, VMAF and CAMBI stand beside it.
4. An arm that loses SSIMULACRA2 (`ss2-worse`) or raises CAMBI (`cambi-worse`) is flagged and stays in the record. The flags read the mean change over the three bitrates and have no tolerance: any mean change in the wrong direction sets them.
5. neo_f3kdb and libplacebo are not dependencies of this repository. Whoever runs the comparison builds or installs them; the record names the versions.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Run each debander from the script | One command for a full run | The script would need three hosts and their versions | The bench would depend on a VapourSynth plugin that few machines have |
| Add the arms to `run-bench.py` | One script | Its arms are encoder variants with one FFmpeg and one record schema | The published record schema would change for every bench |
| Report BD-rate only | One number per arm | It fails when two points have almost the same score, and it says nothing about banding | Kept as an extra column, with the reason when it is refused |
| A tolerance on the flags | Fewer flags on noise | The value would be a guess until repeated runs give a spread | A control arm with debanding off shows the offset of a tool instead |

## Consequences

- **Positive**: another debander is one more raw file and one more name in the schema.
- **Negative**: rendering the arms is a separate step, and the record trusts the stated tool versions.
- **Neutral / follow-ups**: a flag on a tiny change needs the control arm beside it before it is read as a loss.

## References

- Issue: vidiko/pelorus#200.
- Results: [research 0271](../research/0271-deband-encoder-in-loop.md).
- Source: `req` (paraphrased, 2026-12-30, order `rank-dispatch-20261230-0736-pelorus`): take the next unit of the proven-filters milestone.
