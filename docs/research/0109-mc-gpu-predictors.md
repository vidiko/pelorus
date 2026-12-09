<!-- markdownlint-disable MD013 -->
# Research 0109: GPU predictors for pelorus_mc_vulkan

## Question

Can the next-frame search predictors be computed on the GPU so the host never reads the Q2 field back, making the `meta=0` path fully zero-copy?

## Old call sites

- `mc_snapshot`: after `ff_vk_exec_wait`, one `memcpy` per span copied the Q2 quarter-pel field (and, with `meta=1`, the SAD) from the mapped storage buffers into host scratch, which the host then read element-wise to build the next frame's `prev_mv`.
- `mc_roll_predictors` and `pel_mc_build_predictors` (`ffmpeg-patches/files/pelorus_mc_stats.h`): per-block round of Q2 to integer pel half away from zero, plus the rounded mean as the global predictor `gpred`; every frame the host took a new host-visible `prev_mv` buffer from the pool, wrote the per-block values into it and the mean into two push constants.
- The `prev_mv` host `memset`: the host zeroed the buffer only when it was first allocated or grew, so the first search after a size change started from zero predictors.
- Push constants: `gpred` (2 × int32) occupied 8 bytes of the 40-byte push block passed to the search dispatch.

## FFmpeg API facts

- **Exec reference**: each exec holds its own reference to the five buffers via `ff_vk_exec_add_dep_buf` (ref 1); the reference is released when the exec context is reused, waited, or freed. This is how frame N's predictor dispatch coexists with frame N+1's search in the pool without a host-ordered release.
- **Semaphore ordering**: frame N+1 waits on the reference frame's timeline semaphore, which frame N's exec signals when it completes, after its predictor dispatch. No host wait is needed to establish this ordering.

## Bounds

- Per-block rounding: the host computes `(q ± 2) / 4` with C truncation, half away from zero. GLSL leaves integer division by a negative operand to the implementation, so `q2_to_pel()` divides magnitudes only.
- Mean rounding: the host computes `lround((double)S / (4.0 * n))` for the Q2 sum S. The search clamps every candidate to ±search ≤ 256 pel (the AVOption maximum) and the sub-pel offset to ±0.5, so |Q2| ≤ 1026 and |S| ≤ 1026·n < 2^53: S and 4n are exact doubles. A quotient exactly at k + 0.5 is a representable double, so the division returns it exactly and both sides round it away from zero. Any other quotient lies at least 1/(4n) from a half-integer, while the double division errs by at most 256.5·2^-53 < 1/(4n) for n ≤ 2^26, so `lround()` returns exactly the integer rounding that `round_quotient()` computes.
- Int32 bounds: S itself can exceed int32 (1026·2^26 > 2^31), so the sum is never formed. Each thread sums at most ceil(n/threads) blocks, |partial| ≤ 2^18·1026 < 2^31; thread 0 then folds the partials into a quotient and a remainder against d = 4n ≤ 2^28, with |remainder| < 2d before each fold. The host refuses grids above `PEL_MC_PRED_MAX_BLOCKS` = 2^26 blocks; the largest real grid, 16384×16384 at bsize 8, has 2^22.

## A/B method

`ffmpeg-patches/test/mc-predictor-ab.py`: 2 sources × 3 option sets, 48 frames, `meta=1`. Every frame's Pelorus blob (the `PEL_SEC_MOTION` stats, MV grid and confidence grid) must be byte-identical between a baseline build of master at the branch's merge base (`c9168b4`) and a build of this branch on the same device.

## Results

Pending: filled by the host session after the device runs.
