<!-- markdownlint-disable MD013 -->
# mc subgroup SAD gain threshold

**Date:** 2026-11-12

**Decision:** [ADR-0256](../adr/0256-mc-sad-gain-wall-time-threshold.md).

**Scope:** issue #459; the `block_sad` subgroup reduction from PR #27 / `6bedd01`, its static shape guard (#548), and the hardware replay. The device measurements below are dated 2026-11-12 and use FFmpeg n9.0.2.

## Verdict

Superseded for the check in the tree: since 2026-12-23 it compares the shipped build with a barrier-tree build ([ADR-0264](../adr/0264-mc-gain-paired-comparison.md), last section below). The verdict of 2026-11-12 was:

Use the same binary's net bsize=8 / net bsize=32 wall-time ratio and compare it with the midpoint of the recorded subgroup and tree ratios. Record NVIDIA GeForce RTX 4090 and RADV RAPHAEL_MENDOCINO. Keep Arc A380 explicitly unguarded under #602: the subgroup reduction is slower there.

## Method

The canonical shader fixes the workgroup at 32×32 (`PEL_MC_BLOCK_DIM`, specialization IDs 253/254). `bsize` only gates fetching: bsize=8 has 64 active fetch lanes, a 1024-lane reduction, and 16 times as many blocks as bsize=32. The small block is reduction-bound; bsize=32 is fetch-bound.

Use FFmpeg n9.0.2 and the same device for all arms. Generate 64 frames with `-f lavfi -i testsrc2=size=1280x720:rate=30 -frames:v 64`. The chain is `format=yuv420p,hwupload[,pelorus_mc_vulkan=bsize=B],hwdownload,format=yuv420p`, output `-f null -`, and the wall time is `rtime` from `-benchmark` (`bench: utime=Xs stime=Ys rtime=Zs`). Subtract the passthrough median separately from each mc median.

The five-arm script and its record are no longer in the tree. To reproduce this comparison, check out `7b7a795` (#603), which holds both; the script of the same name in later revisions measures the paired comparison instead. In that checkout, copy the patched FFmpeg tree, then replace only its mc reduction with the generated tree shader and rebuild that copy:

```bash
python3 -I ffmpeg-patches/test/mc-gain-smoke.py --tree-shader \
  ffmpeg-patches/files/vulkan/pelorus_mc.comp.glsl \
  /absolute/path/to/ffmpeg-tree/libavfilter/vulkan/pelorus_mc.comp.glsl
FFMPEG_BIN=/absolute/path/to/subgroup/ffmpeg \
  python3 -I ffmpeg-patches/test/mc-gain-smoke.py --make-record \
  --tree-ffmpeg /absolute/path/to/ffmpeg-tree/ffmpeg
```

The record mode interleaves passthrough, sub8, sub32, tree8 and tree32 for each enumerated device. Discard one warm-up per arm; alternate forward and reversed order for measured rounds. The default is 15 rounds, bounded to 5–50. Output is one JSON device entry per separated device whose three-decimal line passes the shared record validators; rounding that collapses the ratio gap emits no line, and no emitted entries makes the command return 1. Each entry includes `workload_sha256`, the first 16 hexadecimal digits of SHA-256 over the sorted, compact JSON workload; check mode rejects another workload, while record generation allows stale workload hashes; both modes require exactly bsize=8/32. Replace matching device entries in `mc-gain-record.json` with the emitted lines. After a workload change, replace the whole `devices` list: old entries are bound to the old workload, so merging would retain stale entries or duplicate devices. Retain the workload and unguarded list. Optional `vulkaninfo --summary` provides driver metadata with a 60 s deadline; otherwise it is `unknown`. Metadata is keyed by device name and lower-case PCI ID. The runner stops only at FFmpeg's explicit missing-index marker, or, at index zero, `No devices found: VK_SUCCESS!`, `Instance creation failure: VK_ERROR_INCOMPATIBLE_DRIVER`, or `Unable to open the libvulkan library!`; other missing device lines and exhaustion of the eight-index cap are errors (`enumerate_devices`, `mc-gain-smoke.py --self-test`). The same prefix with any other Vulkan result is an enumeration error. Shader generation refuses output that aliases its input, including symlinks and hard links (the alias self-test cases).

## Measurements

A separate interleaved A/B run on 2026-11-12 measured absolute wall times at bsize=16 and bsize=32. The bsize=16 net wall times in seconds are subgroup versus tree:

| Device | Driver | Subgroup net s | Tree net s |
| --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090, `0x2684` | NVIDIA 620.70.06 | 0.154 | 0.179 |
| AMD Ryzen 9 9950X3D 16-Core Processor (RADV RAPHAEL_MENDOCINO), `0x13c0` | radv Mesa 26.2.6-arch3.1 | 0.960 | 1.056 |
| Intel(R) Arc(tm) A380 Graphics (DG2), `0x56a5` | Mesa 26.2.6 ANV | 2.094 | 1.120 |

The 2026-11-12 `--make-record --tree-ffmpeg` run used the workload above with the default 15 rounds. Its three-decimal record values are:

| Device | Driver | Runs | Subgroup R | Tree R |
| --- | --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090, `0x2684` | NVIDIA 620.70.06 | 15 | 3.115 | 5.810 |
| AMD Ryzen 9 9950X3D 16-Core Processor (RADV RAPHAEL_MENDOCINO), `0x13c0` | radv Mesa 26.2.6-arch3.1 | 15 | 11.432 | 12.736 |

The subgroup and tree outputs were equal (SSIM 1.000000); this comparison concerns performance only.

## Why the ratio

An absolute-time midpoint has only a 9 % margin on RADV, and absolute times move with host and device speed. Host speed scales both net arms to first order. The separate interleaved A/B run on 2026-11-12 measured approximately equal net bsize=32 times across variants:

| Device | Driver | Subgroup net s | Tree net s |
| --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090, `0x2684` | NVIDIA 620.70.06 | 0.124 | 0.133 |
| AMD Ryzen 9 9950X3D 16-Core Processor (RADV RAPHAEL_MENDOCINO), `0x13c0` | radv Mesa 26.2.6-arch3.1 | 0.306 | 0.312 |

Dividing the reduction-bound arm by that reference within the same binary separates the reductions without depending on another filter's speed.

## Decision rule

For medians `p`, `m8`, `m32`, define `net8 = m8 - p`, `net32 = m32 - p`, `R = net8/net32`. Either net time at or below zero is inconclusive. For each arm use `sigma = 1.4826 × MAD`, `se(median) = 1.2533 × sigma/sqrt(n)` and propagate `se_R = sqrt(se8² + R² × se32² + (R - 1)² × sep²) / net32`.

The shared passthrough median correlates the two net times; its derivative is `(R - 1)/net32`, so its uncertainty cancels at `R = 1`. The `ratio-error-exact` and `ratio-unity` self-test cases verify this formula.

Let `mid = (ratio_subgroup + ratio_tree)/2` and `gap = ratio_tree - ratio_subgroup`. First reject `R < ratio_subgroup - gap` as stale-low; then reject `abs(R - mid) < 2 × se_R` as noisy. Otherwise `R <= mid` passes and larger ratios fail. New record entries require the strict separation `gap > 2 × se_gap`.

The record's subgroup and tree ratios also share the passthrough median. With ratios `Rs`, `Rt` and their respective net32 times `n32s`, `n32t`, the gap's passthrough derivative is `(Rt - 1)/n32t - (Rs - 1)/n32s`. Thus `se_gap² = (se8s/n32s)² + (Rs × se32s/n32s)² + (se8t/n32t)² + (Rt × se32t/n32t)² + ((Rt - 1)/n32t - (Rs - 1)/n32s)² × sep²`. The self-test pins are `separation-shared-passthrough-edge` (gap 1.5, `se_gap = 0.75`, refused), `separation-shared-passthrough` (`Rs = 0.5`, `Rt = 2.5`, both net32 times 2, `sep = 0.5`: gap 2, `se_gap = 0.5`, accepted), `separation-same-side`, `separation-net32-per-prefix`, and `separation-all-terms` (pins every variance term with all five arms noisy and distinct net32 times). The same-side and net32-per-prefix cases protect covariance cancellation and each prefix's denominator.

A failure dominates all passes (exit 1). Passes with no inconclusive guarded device return 0. Other outcomes return 77. Inconclusive skip lines appear last, preventing the CI allowance `MC_GAIN_SKIP="no guarded device"` from masking a noisy guarded-device result.

## Arc A380 inversion

On Mesa 26.2.6 ANV, the Arc A380 subgroup reduction is about 85 % slower than the barrier tree. Issue #602 tracks this inversion. Its record entry is explicitly unguarded and names that issue; default checks enumerate the device but do not time it. Record generation can measure it and must refuse an entry when there is no separated gain.

## Limits

Records apply to a specific FFmpeg device name and PCI identifier. A known current driver different from the recorded driver skips timing with `SKIP: inconclusive` and a stale-record diagnostic; unknown current metadata permits measurement (`check`, driver self-test cases). A driver change requires re-recording; stale-low catches ratios below the recorded range, including uniformly faster subgroup and tree implementations that might otherwise allow a reverted reduction to pass. The Meson `mc-gain` test runs serially to avoid sharing the GPU with other tests (`meson.build`). Concurrent external load may still cause inconclusive or failed results: rerun on an idle device. These measurements do not replace the broader GPU performance work in #167.

Check mode owns one monotonic `RUN_BUDGET_S = 540` deadline for driver metadata, enumeration, warm-ups, and measured arms. Each call is clamped to the remaining budget or its stage limit (60 s for probes, 120 s for arms), whichever is smaller. Exhaustion before a call or a clamped timeout returns 1 with elapsed seconds and the interrupted stage. The 60 s margin below Meson's 600 s timeout is pinned by `budget-below-meson-timeout`; `budget-exhausted`, `budget-clamps-timeout`, `budget-main`, `budget-check-metadata`, `budget-check-enumeration`, `budget-check-default-budget`, `budget-boundary`, and `budget-unclamped-timeout` pin the failure diagnostic and status. Meson's `--timeout-multiplier` below 1 can still undercut that margin. Manual record generation retains per-call deadlines and has no total deadline (`None`).

## Sources

- Measurements dated 2026-11-12 from the commands above and FFmpeg n9.0.2 log strings; baseline `origin/master` `5f2adde`.
- `ffmpeg-patches/files/vulkan/pelorus_mc.comp.glsl`, `scripts/check-mc-sad-reduction.py` (#548), `ffmpeg-patches/test/mc-gain-smoke.py --self-test`.
- [Bench results v0.19](../development/bench-results.md), [ADR-0189](../adr/0189-named-nvenc-smoke-skip.md), [ADR-0256](../adr/0256-mc-sad-gain-wall-time-threshold.md).

## 2026-12-23: paired comparison with a barrier-tree build

**Decision:** [ADR-0264](../adr/0264-mc-gain-paired-comparison.md), issue #693. This section describes the check in the tree; the sections above describe the method of 2026-11-12 (ADR-0256).

### Method

The shipped build and a barrier-tree build of the same stack are timed in the same rounds. Each guarded device runs one discarded warm-up per binary, then 15 rounds (bounded to 5–50). A round runs `pelorus_mc_vulkan=bsize=8:async_depth=1` once with each binary, in alternating order, on 64 frames of `testsrc2=size=1280x720:rate=30`. The statistic is the median over the rounds of `rtime(subgroup) / rtime(tree)`, with `se = 1.2533 × 1.4826 × MAD / sqrt(n)` of the per-round ratios. A device passes at or below `(1 + ratio) / 2`.

### Measurements

Taken on 2026-12-23 at a host load of mostly 21 to 33, with 48 rounds per device and two runs of each binary per round (96 pairs). FFmpeg was a local build of the stack on FFmpeg `n9.1`, not on the pinned `n9.0.2`. The resampling below uses the rounded limits. These numbers are those of the ADR-0264 tables.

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

Resampling assumes independent rounds, so these counts do not cover a load pattern that the 48 rounds did not contain.

### Acceptance runs

Five checks per device with the finished script and 15 rounds each, on 2026-12-23. The one-minute host load at the start of each was between 20 and 33. The drivers were NVIDIA 620.85.02 and radv Mesa 26.3.3-arch3.1. For the planted loss, a tree build took the place of the shipped build. The limits are those of the ratios 0.641 and 0.883 above.

| Device | Limit | Shipped build | Planted loss | False failures | False passes |
| --- | --- | --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090 | 0.8205 | 0.640 to 0.667 | 0.995 to 1.022 | 0 of 5 | 0 of 5 |
| AMD Ryzen 9 9950X3D iGPU (RADV) | 0.9415 | 0.883 to 0.886 | 1.000 to 1.002 | 0 of 5 | 0 of 5 |

The `--make-record` run that followed gave the recorded ratios 0.656 and 0.882, so the limits in use are 0.828 and 0.941. All values in the table fall on the same side of these limits. The planted loss removes the whole gain; a partial loss near the midpoint was not measured.

### Commands

`ffmpeg-patches/test/build-and-run.sh` builds both binaries and runs the check. By hand, with a second patched FFmpeg tree for the tree build:

```bash
python3 -I ffmpeg-patches/test/mc-gain-smoke.py --tree-shader \
  ffmpeg-patches/files/vulkan/pelorus_mc.comp.glsl \
  /absolute/path/to/ffmpeg-tree/libavfilter/vulkan/pelorus_mc.comp.glsl
make -C /absolute/path/to/ffmpeg-tree ffmpeg
FFMPEG_BIN=/absolute/path/to/subgroup/ffmpeg \
  TREE_FFMPEG_BIN=/absolute/path/to/ffmpeg-tree/ffmpeg \
  python3 -I ffmpeg-patches/test/mc-gain-smoke.py
FFMPEG_BIN=/absolute/path/to/subgroup/ffmpeg \
  python3 -I ffmpeg-patches/test/mc-gain-smoke.py --make-record \
  --tree-ffmpeg /absolute/path/to/ffmpeg-tree/ffmpeg
```

`--make-record` emits one entry per device with a three-decimal `ratio`. It refuses a gain within two standard errors of 1 and a ratio that rounds to 1 or more, and returns 1 when no entry remains. `mc-gain-smoke.py --self-test` covers the limit, the pairing and these refusals with a stub FFmpeg.
