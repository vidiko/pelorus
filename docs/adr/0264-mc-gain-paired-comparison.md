<!-- markdownlint-disable MD013 MD060 -->
# ADR-0264: Compare the mc subgroup build with a barrier-tree build in every replay

- **Status**: Accepted
- **Implementation**: this pull request
- **Date**: 2026-12-23
- **Deciders**: Lusoris
- **Tags**: vulkan, performance, testing

## Context

[ADR-0256](0256-mc-sad-gain-wall-time-threshold.md) guards the speed of the subgroup reduction in `pelorus_mc.comp.glsl`. It times one binary and compares `net8 / net32` with ratios stored per device and driver in `mc-gain-record.json`. Two properties make that check unusable in the FFmpeg replay on a workstation in use:

- A driver update makes the record stale, and the check stops before it measures.
- New ratios need an idle GPU. The `bsize=8`, `bsize=32` and passthrough arms react differently to load, so load does not cancel.

ADR-0256 rejected a fresh tree comparison because it "requires a second FFmpeg build per replay". That cost was not measured. In a finished replay tree, replacing the one shader and running `make -j6 ffmpeg` takes 2.6 s, because only that shader's object, the library archive and the link are redone.

## Decision

The replay builds the barrier-tree variant next to the shipped one and times both in the same rounds.

**Second binary.** After the shipped build, `build-and-run.sh` generates the tree shader with `mc-gain-smoke.py --tree-shader`, rebuilds the `ffmpeg` target, moves that binary aside and restores the shipped shader. It then rebuilds and requires the result to equal the shipped binary byte for byte, so later smokes test the shipped code. The smoke receives the second binary as `TREE_FFMPEG_BIN` and refuses two identical files.

**Statistic.** Each guarded device runs one discarded warm-up per binary and then 15 rounds. A round runs `pelorus_mc_vulkan=bsize=8:async_depth=1` once with each binary, in alternating order. The result is the median over the rounds of `rtime(subgroup) / rtime(tree)`. The passthrough and `bsize=32` arms are dropped: both runs of a round share device, driver, host load, upload and download.

**Limit.** The tree build compared with itself gives a ratio of 1. A device's limit is the midpoint between 1 and its recorded subgroup ratio, `(1 + ratio) / 2`. The check passes when the median is at or below the limit and fails otherwise. Losing exactly half of the recorded gain therefore passes, and losing more than half fails.

**Record.** `mc-gain-record.json` keeps one `ratio` per device, with the driver as information only. A driver that differs from the record prints a note and the check still measures, because the tree side is measured fresh. `--make-record` refuses an entry whose gain is not separated from 1 by more than two standard errors of the median.

**Unchanged from ADR-0256**: device enumeration and its named skips, the run budget below the Meson timeout, the workload fingerprint, the unguarded Arc A380 (#602), the tree-shader generator, and the decision on formatter suppression comments.

### Measurements

Taken on 2026-12-23 at a host load of mostly 21 to 33, with 48 rounds per device and two runs of each binary per round (96 pairs). FFmpeg was a local build of the stack on FFmpeg `n9.1`, not on the pinned `n9.0.2`. The resampling below uses the rounded limits.

| Device | Median ratio | Range of single pairs | Tree against tree | Limit, rounded to 0.01 |
| --- | --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090 | 0.641 | 0.557 to 0.869 | 0.882 to 1.134 | 0.82 |
| AMD Ryzen 9 9950X3D iGPU (RADV) | 0.883 | 0.841 to 0.935 | 0.955 to 1.047 | 0.94 |

False results at these limits, from 100,000 resampled checks per setting:

| Device | Rounds | Subgroup build fails | Tree build passes |
| --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090 | 5 | 9 | 0 |
| NVIDIA GeForce RTX 4090 | 9 | 0 | 0 |
| NVIDIA GeForce RTX 4090 | 15 | 0 | 0 |
| AMD Ryzen 9 9950X3D iGPU (RADV) | 5, 9 and 15 | 0 | 0 |

Resampling assumes independent rounds, so these counts do not cover a load pattern that the 48 rounds did not contain. On the finished implementation, five checks per device passed the shipped build every time (0 of 10 false failures) and failed the tree build in its place every time (0 of 10 false passes). The recorded ratios come from a separate `--make-record` run after those checks, 0.656 and 0.882, which give limits of 0.828 and 0.941. The [measurement digest](../research/0459-mc-gain-threshold.md) lists all runs.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Keep ADR-0256 and re-record on an idle host | No code change | Needs an idle GPU after every driver update | Several attempts found no idle window |
| One fixed limit for all devices | No record needed | Must sit above the RADV ratio of 0.883 | An RTX 4090 could lose most of its gain and still pass |
| Store reference ratios per load level | One binary | Load has no single measure, and drivers still change | The record would grow and stay stale |
| Skip the check in the replay | Nothing to maintain | Speed would be unguarded | The static guard holds the shape of the reduction, not its speed |

## Consequences

- **Positive**: the check gives a result on a busy host and after a driver update. It needs two arms per round instead of three.
- **Negative**: the replay does two short incremental builds. The check compares two variants of one shader, so a slowdown that hits both equally is not detected. ADR-0256 did not promise to detect that either: it reported such a shift as a stale record or cancelled it in the ratio.
- **Neutral / follow-ups**: running the smoke by hand needs both binaries. Without `TREE_FFMPEG_BIN` it exits 77 with a named reason.

## References

- Issue #693, issue #459, issue #602.
- Maintainer answer `pelorus-mc-gain-record-load-2`, 2026-12-23 (paraphrased): replace the ADR-0256 method with one that tolerates host load, time both builds in the same rounds, state the measured false failures and false passes, and do not weaken the guard against a real loss.
- [ADR-0256](0256-mc-sad-gain-wall-time-threshold.md), whose measurement method this ADR replaces.
- [ADR-0189](0189-named-nvenc-smoke-skip.md), named smoke skips.
- [Research digest: mc subgroup gain threshold](../research/0459-mc-gain-threshold.md).
