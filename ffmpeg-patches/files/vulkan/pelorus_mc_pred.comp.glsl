/*
 * Copyright 2026 Lusoris
 *
 * This file is part of FFmpeg.
 *
 * FFmpeg is free software; you can redistribute it and/or modify it under
 * the terms of the GNU Lesser General Public License as published by the
 * Free Software Foundation; either version 2.1 of the License, or (at
 * your option) any later version.
 *
 * FFmpeg is distributed in the hope that it will be useful, but WITHOUT
 * ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
 * FITNESS FOR A PARTICULAR PURPOSE. See the GNU Lesser General Public
 * License for more details.
 */

/*
 * Pelorus mc predictor pass (ADR-0260, issue #109). It runs after the block
 * search (pelorus_mc.comp.glsl) in the same command buffer and turns this
 * frame's Q2 quarter-pel field into the next frame's search predictors, so the
 * host never has to read the field back to seed the next search:
 *
 *   prev_mv[2i], prev_mv[2i+1]  per-block (dx, dy), INTEGER luma pel
 *   gpred[0], gpred[1]          mean (dx, dy) over all blocks, INTEGER luma pel
 *
 * The host oracle is pel_mc_build_predictors() in pelorus_mc_stats.h, and this
 * pass must match it bit for bit: a different predictor seeds the search
 * elsewhere and changes the next field.
 *
 * Per-block rounding: the host computes (q +/- 2) / 4 with C truncation, half
 * away from zero. GLSL leaves integer division by a negative operand to the
 * implementation, so q2_to_pel() divides magnitudes only.
 *
 * Mean rounding: the host computes lround((double)S / (4.0 * n)) for the Q2
 * sum S. The search clamps every candidate to +/-search <= 256 pel (the
 * AVOption maximum) and the sub-pel offset to +/-0.5, so |Q2| <= 1026 and
 * |S| <= 1026 * n < 2^53: S and 4n are exact doubles. A quotient exactly at
 * k + 0.5 is a representable double, so the division returns it exactly and
 * both sides round it away from zero. Any other quotient lies at least
 * 1 / (4n) from a half-integer, while the double division errs by at most
 * 256.5 * 2^-53 < 1 / (4n) for n <= 2^26, so lround() returns exactly the
 * integer rounding that round_quotient() computes below.
 *
 * int32 bounds: S itself can exceed int32 (1026 * 2^26 > 2^31), so the sum is
 * never formed. Each thread sums at most ceil(n / threads) blocks, |partial| <=
 * 2^18 * 1026 < 2^31; thread 0 then folds the partials into a quotient and a
 * remainder against d = 4n <= 2^28, with |remainder| < 2d before each fold.
 * The host refuses grids above PEL_MC_PRED_MAX_BLOCKS = 2^26 blocks; the
 * largest real grid, 16384x16384 at bsize 8, has 2^22.
 */

#pragma shader_stage(compute)

/* Workgroup-size IDs 253/254/255 are reserved by ff_vk_shader_load(); the C
 * side loads them with (PEL_MC_PRED_THREADS, 1, 1) and dispatches ONE
 * workgroup, so the whole field reduces without cross-workgroup ordering. */
layout (local_size_x_id = 253, local_size_y_id = 254, local_size_z_id = 255) in;

/* Specialized from PEL_MC_PRED_THREADS, the same value as local_size_x: sizes
 * the shared partial arrays and strides the per-block loop. */
layout (constant_id = 0) const uint threads = 256;

layout (push_constant, std430) uniform pushConstants {
    int nblocks;    /*  0: block count of this frame's grid               */
};

/* Binding order MUST match the C descriptor array in mc_add_pred_descriptors(). */
layout (set = 0, binding = 0, std430) readonly buffer mv_x_buf {
    int mv_x[];     /* [nblocks] this frame's dx, Q2 quarter-pel luma       */
};

layout (set = 0, binding = 1, std430) readonly buffer mv_y_buf {
    int mv_y[];     /* [nblocks] this frame's dy, Q2 quarter-pel luma       */
};

layout (set = 0, binding = 2, std430) writeonly buffer prev_mv_buf {
    int prev_mv[];  /* [2*nblocks] next frame's (dx,dy), INTEGER luma pel   */
};

layout (set = 0, binding = 3, std430) writeonly buffer gpred_buf {
    int gpred[];    /* [2] next frame's mean (dx,dy), INTEGER luma pel      */
};

shared int s_px[threads];
shared int s_py[threads];

/* Q2 -> integer pel, half away from zero, without a negative operand. */
int q2_to_pel(int q)
{
    return q >= 0 ? (q + 2) / 4 : -((2 - q) / 4);
}

/* Truncating quotient and remainder of a / d for d > 0, sign of a. */
int sdiv(int a, int d)
{
    return a >= 0 ? a / d : -((-a) / d);
}

int smod(int a, int d)
{
    return a >= 0 ? a % d : -((-a) % d);
}

/* qr = (quotient, remainder) of the running sum against d. Adding a keeps the
 * sum exact as quotient * d + remainder with |remainder| < d. */
ivec2 fold_add(ivec2 qr, int a, int d)
{
    int q = qr.x + sdiv(a, d);
    int r = qr.y + smod(a, d);

    return ivec2(q + sdiv(r, d), smod(r, d));
}

/* Round sum / d half away from zero. Parts of opposite sign are normalised
 * first, so q is the truncated quotient and r the remainder with the sign of
 * the sum. */
int round_quotient(ivec2 qr, int d)
{
    int q = qr.x;
    int r = qr.y;

    if (q > 0 && r < 0) {
        q -= 1;
        r += d;
    } else if (q < 0 && r > 0) {
        q += 1;
        r -= d;
    }
    if (2 * abs(r) >= d)
        q += r > 0 ? 1 : -1;
    return q;
}

void main()
{
    uint t = gl_LocalInvocationIndex;
    int px = 0;
    int py = 0;

    for (int i = int(t); i < nblocks; i += int(threads)) {
        int x = mv_x[i];
        int y = mv_y[i];
        prev_mv[2 * i]     = q2_to_pel(x);
        prev_mv[2 * i + 1] = q2_to_pel(y);
        px += x;
        py += y;
    }
    s_px[t] = px;
    s_py[t] = py;
    barrier();

    if (t != 0u)
        return;
    if (nblocks <= 0) {
        gpred[0] = 0;
        gpred[1] = 0;
        return;
    }

    /* Fixed index order: the result does not depend on thread timing. */
    int d = 4 * nblocks;
    ivec2 fx = ivec2(0);
    ivec2 fy = ivec2(0);
    for (uint i = 0u; i < threads; i++) {
        fx = fold_add(fx, s_px[i], d);
        fy = fold_add(fy, s_py[i], d);
    }
    gpred[0] = round_quotient(fx, d);
    gpred[1] = round_quotient(fy, d);
}
