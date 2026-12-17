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

/* Search output -> denoise bindings 6 and 7, one invocation per block. */
#pragma shader_stage(compute)
layout (local_size_x_id = 253, local_size_y_id = 254, local_size_z_id = 255) in;

layout (push_constant, std430) uniform pushConstants {
    uint grid_cols;
    uint grid_rows;
    uint bsize;
};

layout (set = 0, binding = 0, std430) readonly buffer mv_x_buf { int mv_x[]; };
layout (set = 0, binding = 1, std430) readonly buffer mv_y_buf { int mv_y[]; };
layout (set = 0, binding = 2, std430) readonly buffer sad_buf { uint sad_out[]; };
layout (set = 0, binding = 3, std430) writeonly buffer mv_grid { uint mv[]; };
layout (set = 0, binding = 4, std430) writeonly buffer conf_grid { uint conf[]; };

uint pack_mv(int mvx, int mvy)
{
    return (uint(clamp(mvx, -32768, 32767)) & 0xFFFFu) |
           (uint(clamp(mvy, -32768, 32767)) << 16);
}

/* mc_alloc_conf_grid uses double. At per-pixel SAD 7/100 and 7/300
 * its 76.5 and 195.5 ties land just below half. Bias the numerator down
 * one unit only there. scripts/test-mc-pack-arith.py exhausts bsize 8..32.
 * Guard before multiplying SAD so even UINT32_MAX saturates safely. */
uint confidence(uint sad, uint edge)
{
    uint scale = 256u * edge * edge;
    if (sad > scale / 10u)
        return 0u;
    uint residual = scale - 10u * sad;
    uint bias = (100u * sad == 7u * scale || 300u * sad == 7u * scale) ? 1u : 0u;
    return (255u * residual + scale / 2u - bias) / scale;
}

void main()
{
    uvec2 pos = gl_GlobalInvocationID.xy;
    if (pos.x >= grid_cols || pos.y >= grid_rows)
        return;
    uint i = pos.y * grid_cols + pos.x;
    mv[i] = pack_mv(mv_x[i], mv_y[i]);
    conf[i] = confidence(sad_out[i], bsize);
}
