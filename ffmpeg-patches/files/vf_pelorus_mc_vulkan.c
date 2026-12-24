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

/**
 * @file
 * Pelorus block-matching motion estimator, Vulkan compute (zero-copy).
 *
 * Produces a per-block QUARTER-PEL motion-vector field for the CURRENT frame
 * relative to the PREVIOUS frame on the GPU. With meta=1 it attaches the
 * Pelorus PEL_SEC_MOTION section (a dense int16 (dx,dy) grid in Q2 fixed
 * point, round(pel*4), plus pixel-domain frame scalars) and confidence. The
 * integer block-match minimum is sub-pel refined by a parabolic fit of the SAD
 * surface (ADR-0130). Frame pixels pass through unchanged. The MV
 * field is a HINT a downstream encoder can feed its external motion-search
 * (e.g. NVENC NV_ENC_EXTERNAL_ME_HINT) so a fixed-function ASIC skips or
 * shortens its own search. See <pelorus/interop.h>, docs/metrics/mc.md, and
 * ADR-0115 (producer) / ADR-0113 (motion-estimation strategy) / ADR-0114 Tier 3
 * (the gated NVENC ME-hint consumer, a documented follow-up).
 *
 * ONE WORKGROUP PER BLOCK: the workgroup's invocations cooperatively SAD the
 * current block against the reference block displaced by a candidate MV, reduced
 * in shared memory. The search is a predictor-seeded diamond descent transcribed
 * from FFmpeg's libavfilter/motion_estimation.c (ff_me_search_epzs / _ds). The
 * predictors are the zero MV, the previous frame's global-motion MV, and the
 * collocated previous-frame block MV (a persistent MV SSBO updated in
 * place). Every predictor is resolved BEFORE the dispatch, so there is no
 * cross-workgroup intra-frame neighbour race. The shader emits Q2 quarter-pel
 * vectors but searches on the integer-pel grid, so a second shader, the
 * predictor pass (vulkan/pelorus_mc_pred.comp.glsl), rounds the Q2 field to
 * integer pel on the GPU and rewrites the next frame's predictors in the same
 * command buffer (ADR-0260; the unit contract and the host oracle
 * pel_mc_build_predictors() live in pelorus_mc_stats.h). With meta=0 nothing
 * is read back and there is no per-frame wait; the host still blocks in
 * ff_vk_exec_start() when it reuses an exec context whose last submission has
 * not finished, and uninit drains the pending work. Block-matching on raw pixels
 * matches grain as readily as motion (ADR-0113 found in-denoise raw-pixel MC
 * noise-limited); the sub-pel refinement (ADR-0130) sharpens the field for a
 * motion-compensated denoise consumer, which the winning-SAD per-block
 * confidence gates. A directly connected mc-enabled denoiser registers at
 * graph configuration to receive both grids from a GPU packing pass.
 *
 * The search itself lives in vulkan/pelorus_mc.comp.glsl, compiled to SPIR-V at
 * build time and linked in here. FFmpeg 9 removed the runtime GLSL builder
 * (GLSLC/GLSLD + ff_vk_shader_init), which also retires the old
 * inline-vs-reference lockstep duplication.
 */

#include "libavutil/buffer.h"
#include "libavutil/common.h"
#include "libavutil/error.h"
#include "libavutil/frame.h"
#include "libavutil/mem.h"
#include "libavutil/opt.h"
#include "libavutil/pixdesc.h"
#include "pelorus_mc_handoff.h"
#include "pelorus_mc_stats.h"
#include "pelorus_sidedata_attach.h"
#include "pelorus_vulkan_input.h"
#include "pelorus_vulkan_sample.h"
#include "vulkan_filter.h"

#include "filters.h"

#include <inttypes.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#include <pelorus/interop.h>

/* Workgroup edge: the max supported block size. The active block edge (bsize
 * AVOption, <= PEL_MC_BLOCK_DIM) gates which lanes contribute, so one pipeline
 * serves every bsize. Passed to the shader as specialization constant 0
 * (`block_dim`), which sizes its shared SAD-partial array. */
#define PEL_MC_BLOCK_DIM 32

/* Predictor-pass workgroup size. The pass runs as ONE workgroup per frame, and
 * this value is also its specialization constant 0, which sizes its shared
 * partial arrays and strides its per-block loop. */
#define PEL_MC_PRED_THREADS 256

/* Largest block grid the predictor pass reduces exactly in int32: 2^26 blocks
 * keep every per-thread partial and the divisor 4n inside int32 (bounds in the
 * shader header, proven by scripts/test-mc-pred-arith.py). The largest real
 * grid, 16384x16384 at bsize 8, has 2^22 blocks. */
#define PEL_MC_PRED_MAX_BLOCKS (1 << 26)

/* SAD fixed-point scale shared by shader writes and host reads (the SAD is
 * summed over a block in normalized [0,1] luma). Mirrors SAD_SCALE in
 * vulkan/pelorus_mc.comp.glsl. */
#define PEL_MC_SAD_SCALE 256.0

/* The search lives in vulkan/pelorus_mc.comp.glsl and is compiled to SPIR-V at
 * build time; bin2c names the blob after the shader's path basename. The block
 * dim is handed to it as specialization constant 0 (it sizes the shared
 * SAD-partial array), so PEL_MC_BLOCK_DIM stays the single definition. */
extern const unsigned char ff_pelorus_mc_comp_spv_data[];
extern const unsigned int ff_pelorus_mc_comp_spv_len;
extern const unsigned char ff_pelorus_mc_pred_comp_spv_data[];
extern const unsigned int ff_pelorus_mc_pred_comp_spv_len;
extern const unsigned char ff_pelorus_mc_pack_comp_spv_data[];
extern const unsigned int ff_pelorus_mc_pack_comp_spv_len;

/* Per-frame push constants. Mirrors the std430 push-constant block in
 * vulkan/pelorus_mc.comp.glsl, byte-for-byte. */
typedef struct PelorusMcPush {
    int32_t width;      /*  0: luma width, pixels                                  */
    int32_t height;     /*  4: luma height, pixels                                 */
    int32_t grid_cols;  /*  8: blocks per row                                      */
    int32_t grid_rows;  /* 12: blocks per column                                   */
    int32_t bsize;      /* 16: block edge, luma pixels                             */
    int32_t search;     /* 20: search radius per axis, INTEGER luma pel            */
    int32_t has_prev;   /* 24: 1 => ref image, prev_mv and gpred are valid         */
    float sample_scale; /* 28: storage UNORM -> logical sample domain              */
} PelorusMcPush;

/* Search writes mvx/mvy/sad. The optional pack pass reads all three and
 * writes the two grids in entry. Only meta=1 reads the search results back. */
typedef struct PelorusMcFrameBufs {
    AVBufferRef *mvx;
    AVBufferRef *mvy;
    AVBufferRef *sad;
    PelorusMcEntry entry;
} PelorusMcFrameBufs;

/* pel_vk_init_compute_exec creates four contexts per compute queue.
 * ff_vk_exec_get rotates through them. At this depth we wait on the
 * oldest fence before reusing its context even on a single queue. */
#define PEL_MC_MAX_ASYNC_DEPTH 4

typedef struct PelorusMcPending {
    AVFrame *frame;
    PelorusMcFrameBufs fb;
    FFVkExecContext *exec;
    int grid_cols;
    int grid_rows;
    int bsize;
    int nblocks;
} PelorusMcPending;

typedef struct PelorusMcVulkanContext {
    FFVulkanContext vkctx; /* MUST be first — generic init casts priv to this */

    PelorusMcHandoff handoff;
    uint64_t frames;
    uint64_t host_waits;
    PelorusMcPending pending[PEL_MC_MAX_ASYNC_DEPTH];
    int head;
    int count;
    int max_pending;
    int initialized;
    FFVkExecPool e;
    AVVulkanDeviceQueueFamily *qf;
    FFVulkanShader shd;      /* the block search                              */
    FFVulkanShader shd_pred; /* the predictor pass, on the same exec pool     */

    FFVulkanShader shd_pack;
    int warned_pack_alloc;

    /* AVOptions */
    int bsize;  /* block edge in luma pixels (8..32) */
    int search; /* max search radius per axis, luma pixels                   */
    int meta;   /* attach the PEL_SEC_MOTION interop section                 */
    int async_depth;

    /* Per-block MV field of one dispatch: the mv_x/mv_y pools hold its output
     * (Q2 quarter-pel luma), sad its winning SAD for confidence/scene-cut. They
     * stay host-visible so meta=1 can read them back. */
    AVBufferPool *mvx_pool;
    AVBufferPool *mvy_pool;
    AVBufferPool *sad_pool;

    /* Persistent predictor state, DEVICE_LOCAL only: the predictor pass writes
     * it and the next frame's search reads it; the host never maps it.
     * prevmv_buf is LAST frame's field rounded to INTEGER luma pel, interleaved
     * (dx,dy); gpred_buf is its mean (dx,dy), INTEGER luma pel. Every exec that
     * uses them holds its own reference, so replacing prevmv_buf on a grid
     * change never frees memory an in-flight exec still reads. */
    AVBufferPool *prevmv_pool;
    AVBufferPool *gpred_pool;
    AVBufferRef *prevmv_buf;
    AVBufferRef *gpred_buf;
    int prevmv_clear; /* prevmv_buf is fresh: zero it on the GPU before the search */

    int input_err; /* error of a dropped input, returned on the next input or its end */

    /* Causal previous frame (a clone — refcount bump, no pixel copy). */
    AVFrame *prev;

    /* Host scratch for meta=1 only, grown with av_fast_malloc() only when the
     * grid first appears or grows, so the steady-state per-frame path never
     * allocates.
     * mv_host holds this frame's Q2 field (all dx, then all dy) and sad_host its
     * winning SADs, copied out of the device-local mapped SSBOs in one
     * sequential pass (host reads of that memory are uncached, and on a
     * discrete GPU each one crosses PCIe). mag_scratch holds per-block
     * magnitudes for the p95 select. */
    int32_t *mv_host;
    unsigned int mv_host_size;
    uint32_t *sad_host;
    unsigned int sad_host_size;
    float *mag_scratch;
    unsigned int mag_scratch_size;

    int grid_cols;
    int grid_rows;
} PelorusMcVulkanContext;

static_assert(offsetof(PelorusMcVulkanContext, handoff) == offsetof(PelorusMcPrefix, handoff),
              "denoise and mc must agree on the handoff offset");

static void mc_add_descriptors(FFVulkanContext *vkctx, FFVulkanShader *shd, int planes)
{
    const char *rep = ff_vk_shader_rep_fmt(vkctx->input_format, FF_VK_REP_FLOAT);

    /* Descriptor set 0: current luma image, reference luma image, the three
     * output SSBOs (mv_x, mv_y, sad), and the read-only previous-frame MV and
     * global-predictor SSBOs. The image bindings are per-plane arrays sized
     * .elems = planes. The shader only ever reads plane 0 (luma), but
     * ff_vk_shader_update_img_array() writes one descriptor per plane
     * (dstArrayElement 0..nb_planes-1), so the array must hold every plane or
     * the chroma writes land out of bounds. Float representation, storage
     * image, GENERAL layout. */
    FFVulkanDescriptorSetBinding desc[] = {
        {.name = "cur_image", .type = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, .mem_layout = rep,
         .mem_quali = "readonly", .dimensions = 2, .elems = planes,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {.name = "ref_image", .type = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, .mem_layout = rep,
         .mem_quali = "readonly", .dimensions = 2, .elems = planes,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {/* Output, Q2 quarter-pel luma. */
         .name = "mv_x_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .stages = VK_SHADER_STAGE_COMPUTE_BIT, .buf_content = "int mv_x[];"},
        {/* Output, Q2 quarter-pel luma. */
         .name = "mv_y_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .stages = VK_SHADER_STAGE_COMPUTE_BIT, .buf_content = "int mv_y[];"},
        {.name = "sad_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .stages = VK_SHADER_STAGE_COMPUTE_BIT, .buf_content = "uint sad_out[];"},
        {/* Input, interleaved (dx,dy) in INTEGER luma pel. */
         .name = "prev_mv_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "readonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int prev_mv[];"},
        {/* Input, last frame's mean (dx,dy) in INTEGER luma pel. */
         .name = "gpred_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "readonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int gpred[];"},
    };
    ff_vk_shader_add_descriptor_set(vkctx, shd, desc, FF_ARRAY_ELEMS(desc), 0);
}

/* Descriptor set 0 of the predictor pass (vulkan/pelorus_mc_pred.comp.glsl):
 * it reads this frame's Q2 field and rewrites the predictors in place. Keep it
 * after mc_add_descriptors(): scripts/check-shader-bindings.py reads the
 * descriptor arrays of this file in order, search shader first. */
static void mc_add_pred_descriptors(FFVulkanContext *vkctx, FFVulkanShader *shd)
{
    FFVulkanDescriptorSetBinding desc[] = {
        {.name = "mv_x_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "readonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int mv_x[];"},
        {.name = "mv_y_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "readonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int mv_y[];"},
        {.name = "prev_mv_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "writeonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int prev_mv[];"},
        {.name = "gpred_buf", .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .mem_layout = "std430",
         .mem_quali = "writeonly", .stages = VK_SHADER_STAGE_COMPUTE_BIT,
         .buf_content = "int gpred[];"},
    };
    ff_vk_shader_add_descriptor_set(vkctx, shd, desc, FF_ARRAY_ELEMS(desc), 0);
}

/* Load, describe, link and register the predictor pass on the filter's exec
 * pool. Specialization constant 0 carries PEL_MC_PRED_THREADS; the workgroup
 * size rides the reserved 253/254/255 IDs that ff_vk_shader_link() appends. */
static av_cold int mc_init_pred_shader(FFVulkanContext *vkctx, FFVkExecPool *e,
                                       FFVulkanShader *shd)
{
    int err = 0;

    SPEC_LIST_CREATE(sp, 1, sizeof(uint32_t))
    SPEC_LIST_ADD(sp, 0, 32, (uint32_t)PEL_MC_PRED_THREADS);

    RET(ff_vk_shader_load(shd, VK_SHADER_STAGE_COMPUTE_BIT, sp,
                          (uint32_t[]){PEL_MC_PRED_THREADS, 1, 1}, 0));
    RET(ff_vk_shader_add_push_const(shd, 0, sizeof(int32_t), VK_SHADER_STAGE_COMPUTE_BIT));
    mc_add_pred_descriptors(vkctx, shd);

    RET(ff_vk_shader_link(vkctx, shd, (const char *)ff_pelorus_mc_pred_comp_spv_data,
                          ff_pelorus_mc_pred_comp_spv_len, "main"));
    RET(ff_vk_shader_register_exec(vkctx, e, shd));

fail:
    return err;
}

static void mc_add_pack_descriptors(FFVulkanContext *vkctx, FFVulkanShader *shd)
{
    FFVulkanDescriptorSetBinding desc[] = {
        {.name = "mv_x_buf",
         .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {.name = "mv_y_buf",
         .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {.name = "sad_buf",
         .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {.name = "mv_grid",
         .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
        {.name = "conf_grid",
         .type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
         .stages = VK_SHADER_STAGE_COMPUTE_BIT},
    };

    ff_vk_shader_add_descriptor_set(vkctx, shd, desc, FF_ARRAY_ELEMS(desc), 0);
}

static av_cold int mc_init_pack_shader(PelorusMcVulkanContext *s)
{
    FFVulkanShader *shd = &s->shd_pack;
    FFVulkanContext *vkctx = &s->vkctx;
    int err = pel_mc_pool_init(&s->handoff, vkctx);

    if (err < 0)
        return err;
    err = ff_vk_shader_load(shd, VK_SHADER_STAGE_COMPUTE_BIT, NULL, (uint32_t[]){64, 1, 1}, 0);
    if (err < 0)
        return err;
    err = ff_vk_shader_add_push_const(shd, 0, 3 * sizeof(uint32_t), VK_SHADER_STAGE_COMPUTE_BIT);
    if (err < 0)
        return err;
    mc_add_pack_descriptors(vkctx, shd);
    err = ff_vk_shader_link(vkctx, shd, (const char *)ff_pelorus_mc_pack_comp_spv_data,
                            ff_pelorus_mc_pack_comp_spv_len, "main");
    if (err < 0)
        return err;
    return ff_vk_shader_register_exec(vkctx, &s->e, shd);
}

static av_cold void mc_init_handoff(AVFilterContext *ctx)
{
    PelorusMcVulkanContext *s = ctx->priv;
    FFVulkanContext *vkctx = &s->vkctx;
    int err = mc_init_pack_shader(s);

    if (err >= 0)
        return;
    av_log(ctx, AV_LOG_WARNING,
           "Pack setup failed (%s). GPU motion handoff disabled. "
           "Denoise will use side data if available.\n",
           av_err2str(err));
    /* A slot that ff_vk_shader_register_exec() left behind stays in the exec
     * pool: it is never bound, and ff_vk_exec_pool_free() (FFmpeg n9.0.2
     * libavutil/vulkan.c:326-336) frees its descriptors without touching the
     * shader. */
    ff_vk_shader_free(vkctx, &s->shd_pack);
    memset(&s->shd_pack, 0, sizeof(s->shd_pack));
    pel_mc_handoff_uninit(&s->handoff);
    s->handoff.registered = 0;
}

static av_cold int init_filter(AVFilterContext *ctx)
{
    int err = 0;
    PelorusMcVulkanContext *s = ctx->priv;
    FFVulkanContext *vkctx = &s->vkctx;
    FFVulkanShader *shd = &s->shd;

    /* PEL_MC_BLOCK_DIM was const-folded into the generated GLSL before FFmpeg 9
     * (workgroup size + the shared SAD-partial array bound). With precompiled
     * SPIR-V the workgroup size rides the reserved 253/254/255 IDs and the array
     * bound becomes specialization constant 0. Constant 1 keeps the luma-only
     * image accesses as runtime descriptor arrays in SPIR-V; literal index 0
     * would collapse each array to one element while FFmpeg binds all planes.
     * The subgroup extensions the SAD reduction needs
     * (GL_KHR_shader_subgroup_basic / _arithmetic) are declared by the shader
     * source itself now, not passed in here. */
    SPEC_LIST_CREATE(sl, 2, 2 * sizeof(uint32_t))
    SPEC_LIST_ADD(sl, 0, 32, (uint32_t)PEL_MC_BLOCK_DIM);
    SPEC_LIST_ADD(sl, 1, 32, 0u);

    RET(ff_vk_shader_load(shd, VK_SHADER_STAGE_COMPUTE_BIT, sl,
                          (uint32_t[]){PEL_MC_BLOCK_DIM, PEL_MC_BLOCK_DIM, 1}, 0));
    RET(ff_vk_shader_add_push_const(shd, 0, sizeof(PelorusMcPush), VK_SHADER_STAGE_COMPUTE_BIT));

    mc_add_descriptors(vkctx, shd, av_pix_fmt_count_planes(vkctx->input_format));

    RET(ff_vk_shader_link(vkctx, shd, (const char *)ff_pelorus_mc_comp_spv_data,
                          ff_pelorus_mc_comp_spv_len, "main"));
    RET(ff_vk_shader_register_exec(vkctx, &s->e, shd));
    RET(mc_init_pred_shader(vkctx, &s->e, &s->shd_pred));
    if (s->handoff.registered)
        mc_init_handoff(ctx);

    s->initialized = 1;

fail:
    return err;
}

/* Entropy proxy of PEL_SEC_MOTION: the mean deviation of the block MVs (Q2) from
 * the global MV (luma pixels), normalized by the search radius + 1 (0 = rigid
 * global motion, higher = complex / independent block motion). */
static float mc_motion_entropy(const int32_t *mvx, const int32_t *mvy, int nblocks, float gx,
                               float gy, int search)
{
    double dev = 0.0;
    double norm = (double)search + 1.0;
    int i;

    for (i = 0; i < nblocks; i++) {
        double ex = mvx[i] * 0.25 - gx;
        double ey = mvy[i] * 0.25 - gy;
        dev += sqrt(ex * ex + ey * ey);
    }
    return (float)(nblocks ? (dev / nblocks) / norm : 0.0);
}

static void mc_fill_motion_section(PelorusMcVulkanContext *s, const int32_t *mvx,
                                   const int32_t *mvy, const uint32_t *sad,
                                   const PelorusMcPending *pending, PelorusMotionSection *mo)
{
    const int nblocks = pending->nblocks;
    const int bsize = pending->bsize;
    double sum_x = 0.0, sum_y = 0.0, sum_mag = 0.0;
    double mean_mag, mean_sad = 0.0;
    float *mags = s->mag_scratch; /* >= nblocks floats, sized by the caller */
    int i;

    /* Frame scalars. global_motion = mean MV; magnitude mean + p95; a crude
     * MV-field entropy proxy (mean |MV - global| normalized); scene-cut when the
     * mean block SAD is high (poor match everywhere => a cut, not motion). */
    for (i = 0; i < nblocks; i++) {
        /* The grid stores quarter-pel (Q2) MVs; the PelorusMotionSection scalars
         * are documented in luma pixels, so scale by 0.25 here. */
        double px = mvx[i] * 0.25, py = mvy[i] * 0.25;
        double mag = sqrt(px * px + py * py);
        sum_x += px;
        sum_y += py;
        sum_mag += mag;
        mean_sad += sad[i] / PEL_MC_SAD_SCALE;
    }
    mean_mag = nblocks ? sum_mag / nblocks : 0.0;
    mean_sad = nblocks ? mean_sad / nblocks : 0.0;

    for (i = 0; i < nblocks; i++)
        mags[i] = pel_mc_mv_mag_px(mvx[i], mvy[i]);

    memset(mo, 0, sizeof(*mo));
#if PELORUS_ABI_MINOR >= 4
    mo->block_size_log2 = pel_mc_bsize_log2(bsize); /* 0 = not a power of two */
#endif
    mo->global_motion_x = (float)(nblocks ? sum_x / nblocks : 0.0);
    mo->global_motion_y = (float)(nblocks ? sum_y / nblocks : 0.0);
    mo->motion_magnitude_mean = (float)mean_mag;

    /* p95 magnitude: the ceil(0.95*N)-th smallest, by an O(N) radix select
     * over the non-negative float magnitudes (a 4K/8 grid has ~130k cells). */
    mo->motion_magnitude_p95 = pel_mc_p95_nonneg(mags, nblocks);

    mo->motion_entropy = mc_motion_entropy(mvx, mvy, nblocks, mo->global_motion_x,
                                          mo->global_motion_y, s->search);

    /* Scene-cut heuristic: a high mean residual SAD means the diamond found no
     * good match anywhere — characteristic of a cut, not coherent motion. The
     * 0.08 threshold is on the per-pixel mean abs diff (mean_sad is summed over
     * a bsize^2 block, so normalize). Conservative; tune via bench. */
    {
        double per_pixel = bsize > 0 ? mean_sad / ((double)bsize * bsize) : 0.0;
        mo->has_scene_cut = (per_pixel > 0.08) ? 1 : 0;
    }
}

static uint8_t *mc_alloc_conf_grid(int bsize, const uint32_t *sad, int nblocks)
{
    /* Per-block confidence from the winning SAD: a sharp, low-residual match is
     * trustworthy (255), a high residual means the block matched noise or is
     * occluded (0). conf = 255*(1 - clamp(per-pixel SAD / CONF_SCALE)). The
     * MC->denoise warp (ADR-0113) gates its warped temporal fetch by this. */
    const double CONF_SCALE = 0.10; /* per-pixel mean-abs-diff at conf = 0 */
    uint8_t *conf_grid = av_malloc((size_t)FFMAX(nblocks, 1));
    int i;

    if (!conf_grid)
        return NULL;

    for (i = 0; i < nblocks; i++) {
        double per_pixel =
            bsize > 0 ? (sad[i] / PEL_MC_SAD_SCALE) / ((double)bsize * bsize) : 1.0;
        double c = 1.0 - per_pixel / CONF_SCALE;
        conf_grid[i] = (uint8_t)(av_clipd(c, 0.0, 1.0) * 255.0 + 0.5);
    }
    return conf_grid;
}

static void mc_write_mv_grid(uint8_t *grid_dst, const int32_t *mvx, const int32_t *mvy,
                             int nblocks)
{
    int i;
    for (i = 0; i < nblocks; i++) {
        int16_t dx = (int16_t)av_clip_int16(mvx[i]);
        int16_t dy = (int16_t)av_clip_int16(mvy[i]);
        memcpy(grid_dst + (size_t)i * 4 + 0, &dx, sizeof(int16_t));
        memcpy(grid_dst + (size_t)i * 4 + 2, &dy, sizeof(int16_t));
    }
}

static int mc_find_motion_sections(uint8_t *blob, size_t uuid,
                                   PelorusMotionSection **mo_out,
                                   PelorusMotionConfSection **conf_out)
{
    PelorusSideData *hdr = (PelorusSideData *)(blob + uuid);
    PelorusSectionDir *dir = (PelorusSectionDir *)(blob + uuid + hdr->header_size);
    int k;

    *mo_out = NULL;
    *conf_out = NULL;
    for (k = 0; k < hdr->section_count; k++) {
        if (dir[k].section_id == PEL_SEC_MOTION)
            *mo_out = (PelorusMotionSection *)(blob + uuid + dir[k].offset);
        else if (dir[k].section_id == PEL_SEC_MOTION_CONF)
            *conf_out = (PelorusMotionConfSection *)(blob + uuid + dir[k].offset);
    }
    return (*mo_out && *conf_out) ? 0 : AVERROR(EINVAL);
}

static int mc_append_grids(uint8_t **blob_ptr, size_t *len_ptr, const int32_t *mvx,
                           const int32_t *mvy, const uint8_t *conf_grid, int nblocks)
{
    /* Append the MV grid (int16 (dx,dy)/cell, quarter-pel) and the confidence
     * grid (uint8/cell) after the packed blob, patching each section's
     * *_field_offset/size to its blob-relative location (the analyze map-payload
     * convention). Sections are located by dir entry id, not position. */
    size_t mv_bytes = (size_t)nblocks * 2 * sizeof(int16_t);
    size_t conf_bytes = (size_t)nblocks;
    size_t uuid = PELORUS_SIDEDATA_UUID_LEN;
    uint8_t *blob = *blob_ptr;
    size_t len = *len_ptr;
    /* The blob is libc-calloc'd by pel_blob_pack and freed by
     * pel_blob_free()->free(); grow it with libc realloc so all three stay on
     * one allocator (av_realloc may route to _aligned_realloc on aligned-CRT
     * builds, mismatching the libc free). On NULL the original blob is
     * untouched, so the error path's pel_blob_free(blob) still frees it. */
    uint8_t *grown = realloc(blob, len + mv_bytes + conf_bytes);
    PelorusSideData *hdr;
    PelorusMotionSection *mo_in_blob = NULL;
    PelorusMotionConfSection *conf_in_blob = NULL;
    uint32_t mv_off, conf_off;

    if (!grown)
        return AVERROR(ENOMEM);
    blob = grown;
    *blob_ptr = blob;

    if (mc_find_motion_sections(blob, uuid, &mo_in_blob, &conf_in_blob) < 0)
        return AVERROR(EINVAL);

    hdr = (PelorusSideData *)(blob + uuid);

    /* MV grid at the current blob end (blob-relative offset excludes UUID). */
    mv_off = hdr->total_size;
    mc_write_mv_grid(blob + uuid + mv_off, mvx, mvy, nblocks);
    mo_in_blob->mv_field_offset = mv_off;
    mo_in_blob->mv_field_size = (uint32_t)mv_bytes;
    hdr->total_size += (uint32_t)mv_bytes;

    /* Confidence grid right after the MV grid. */
    conf_off = hdr->total_size;
    memcpy(blob + uuid + conf_off, conf_grid, conf_bytes);
    conf_in_blob->conf_field_offset = conf_off;
    conf_in_blob->conf_field_size = (uint32_t)conf_bytes;
    hdr->total_size += (uint32_t)conf_bytes;

    *len_ptr = len + mv_bytes + conf_bytes;
    return 0;
}

/* Derive the frame scalars from the read-back per-block MV field, pack the dense
 * int16 (dx,dy) grid + PEL_SEC_MOTION summary, and attach to the frame. The grid
 * lives contiguously after the section struct (the analyze attach_stats map
 * pattern). Returns 0 or a negative AVERROR. */
static int attach_motion(PelorusMcVulkanContext *s, const PelorusMcPending *pending)
{
    AVFrame *frame = pending->frame;
    const int nblocks = pending->nblocks;
    const int32_t *mvx = s->mv_host, *mvy = mvx + nblocks;
    const uint32_t *sad = s->sad_host;
    PelorusSideData meta;
    PelorusMotionSection mo;
    PelorusMotionConfSection mo_conf;
    PelorusPackSection secs[2];
    uint8_t *blob = NULL;
    uint8_t *conf_grid = NULL;
    size_t len = 0;
    int err;

    mc_fill_motion_section(s, mvx, mvy, sad, pending, &mo);

    pel_sidedata_init_meta(&meta, frame, s->vkctx.output_format, PEL_FOURCC('P', 'L', 'M', 'C'));
    meta.grid_cols = (uint16_t)pending->grid_cols;
    meta.grid_rows = (uint16_t)pending->grid_rows;

    conf_grid = mc_alloc_conf_grid(pending->bsize, sad, nblocks);
    if (!conf_grid)
        return AVERROR(ENOMEM);

    memset(&mo_conf, 0, sizeof(mo_conf));
    mo_conf.conf_metric = PEL_MOTION_CONF_SAD;

    secs[0].id = PEL_SEC_MOTION;
    secs[0].data = &mo;
    secs[0].size = (uint32_t)sizeof(mo);
    secs[1].id = PEL_SEC_MOTION_CONF;
    secs[1].data = &mo_conf;
    secs[1].size = (uint32_t)sizeof(mo_conf);

    if (pel_blob_pack(&meta, secs, 2, &blob, &len) != PEL_OK || !blob) {
        av_free(conf_grid);
        return AVERROR(ENOMEM);
    }

    err = mc_append_grids(&blob, &len, mvx, mvy, conf_grid, nblocks);
    av_free(conf_grid);
    if (err < 0) {
        pel_blob_free(blob);
        return err;
    }

    return pel_sidedata_attach_blob(frame, blob, len);
}

static int mc_alloc_dispatch_buffers(PelorusMcVulkanContext *s, int nblocks,
                                     AVBufferRef **mvx_ref, AVBufferRef **mvy_ref,
                                     AVBufferRef **sad_ref)
{
    FFVulkanContext *vkctx = &s->vkctx;
    size_t idx_bytes = (size_t)nblocks * sizeof(int32_t);
    const VkBufferUsageFlags usage =
        VK_BUFFER_USAGE_TRANSFER_DST_BIT | VK_BUFFER_USAGE_STORAGE_BUFFER_BIT;
    const VkMemoryPropertyFlagBits mem = VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT |
                                         VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT |
                                         VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    int err;

    err = ff_vk_get_pooled_buffer(vkctx, &s->mvx_pool, mvx_ref, usage, NULL, idx_bytes, mem);
    if (err < 0)
        return err;
    err = ff_vk_get_pooled_buffer(vkctx, &s->mvy_pool, mvy_ref, usage, NULL, idx_bytes, mem);
    if (err < 0)
        return err;
    return ff_vk_get_pooled_buffer(vkctx, &s->sad_pool, sad_ref, usage, NULL, idx_bytes, mem);
}

static int mc_bind_images(FFVulkanContext *vkctx, FFVkExecContext *exec, FFVulkanShader *shd,
                          AVFrame *cur, AVFrame *ref, int shared_image,
                          VkImageMemoryBarrier2 *img_bar, int *nb_img_bar)
{
    VkImageView cur_views[AV_NUM_DATA_POINTERS];
    VkImageView ref_views[AV_NUM_DATA_POINTERS];
    int err;

    err = ff_vk_exec_add_dep_frame(vkctx, exec, cur, VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT,
                                   VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT);
    if (err < 0)
        return err;
    err = ff_vk_create_imageviews(vkctx, exec, cur_views, cur, FF_VK_REP_FLOAT);
    if (err < 0)
        return err;
    if (!shared_image) {
        err = ff_vk_exec_add_dep_frame(vkctx, exec, ref, VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT,
                                       VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT);
        if (err < 0)
            return err;
        err = ff_vk_create_imageviews(vkctx, exec, ref_views, ref, FF_VK_REP_FLOAT);
        if (err < 0)
            return err;
    }

    ff_vk_shader_update_img_array(vkctx, exec, shd, cur, cur_views, 0, 0, VK_IMAGE_LAYOUT_GENERAL,
                                  VK_NULL_HANDLE);
    ff_vk_shader_update_img_array(vkctx, exec, shd, ref, shared_image ? cur_views : ref_views, 0, 1,
                                  VK_IMAGE_LAYOUT_GENERAL, VK_NULL_HANDLE);

    ff_vk_frame_barrier(vkctx, exec, cur, img_bar, nb_img_bar,
                        VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT,
                        VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT,
                        VK_IMAGE_LAYOUT_GENERAL, VK_QUEUE_FAMILY_IGNORED);
    if (!shared_image)
        ff_vk_frame_barrier(vkctx, exec, ref, img_bar, nb_img_bar,
                            VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT,
                            VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT,
                            VK_IMAGE_LAYOUT_GENERAL, VK_QUEUE_FAMILY_IGNORED);
    return 0;
}

static void mc_prepare_entry(PelorusMcVulkanContext *s, const AVFrame *cur, int nblocks,
                             PelorusMcEntry *entry)
{
    const size_t bytes = (size_t)nblocks * sizeof(uint32_t);
    int err;

    entry->frame = (const AVVkFrame *)cur->data[0];
    entry->pts = cur->pts;
    entry->grid_cols = s->grid_cols;
    entry->grid_rows = s->grid_rows;
    entry->bsize = s->bsize;
    err = pel_mc_get_buffer(&s->handoff, &entry->mv, bytes);
    if (err >= 0)
        err = pel_mc_get_buffer(&s->handoff, &entry->conf, bytes);
    if (err >= 0)
        return;

    pel_mc_entry_release(entry);
    if (!s->warned_pack_alloc) {
        av_log(&s->vkctx, AV_LOG_WARNING,
               "Grid allocation failed (%s). Skipping GPU motion handoff for this frame.\n",
               av_err2str(err));
        s->warned_pack_alloc = 1;
    }
}

static VkBufferMemoryBarrier2
mc_buf_barrier(const AVBufferRef *ref, VkPipelineStageFlags2 src_stage, VkAccessFlags2 src_access,
               VkPipelineStageFlags2 dst_stage, VkAccessFlags2 dst_access)
{
    const FFVkBuffer *vkbuf = (const FFVkBuffer *)ref->data;

    return (VkBufferMemoryBarrier2){
        .sType = VK_STRUCTURE_TYPE_BUFFER_MEMORY_BARRIER_2,
        .srcStageMask = src_stage,
        .dstStageMask = dst_stage,
        .srcAccessMask = src_access,
        .dstAccessMask = dst_access,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .buffer = vkbuf->buf,
        .size = vkbuf->size,
        .offset = 0,
    };
}

static void mc_barrier(FFVulkanFunctions *vk, FFVkExecContext *exec,
                       const VkImageMemoryBarrier2 *img_bar, int nb_img_bar,
                       const VkBufferMemoryBarrier2 *buf_bar, int nb_buf_bar)
{
    vk->CmdPipelineBarrier2(exec->buf, &(VkDependencyInfo){
                                           .sType = VK_STRUCTURE_TYPE_DEPENDENCY_INFO,
                                           .pImageMemoryBarriers = img_bar,
                                           .imageMemoryBarrierCount = nb_img_bar,
                                           .pBufferMemoryBarriers = buf_bar,
                                           .bufferMemoryBarrierCount = nb_buf_bar,
                                       });
}

/* Start of the command buffer. A fresh prev_mv (s->prevmv_clear) is zeroed on
 * the GPU here; that replaces the host memset of the old host-visible buffer.
 * Then the image barriers flush, and the predictors the PREVIOUS frame's
 * predictor pass wrote (or the fill above) become visible to this frame's
 * search. The order across submissions comes from the reference frame's
 * timeline semaphore (mc_bind_images), so no host wait is needed; this barrier
 * is the in-queue memory dependency that keeps validation clean. The per-frame
 * output SSBOs are freshly pooled and every block writes its slot, so they
 * need no pre-clear. */
static void mc_pre_dispatch_barrier(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                                    const VkImageMemoryBarrier2 *img_bar, int nb_img_bar)
{
    const VkPipelineStageFlags2 src_stage =
        VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT | VK_PIPELINE_STAGE_2_TRANSFER_BIT;
    const VkAccessFlags2 src_access =
        VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT | VK_ACCESS_2_TRANSFER_WRITE_BIT;
    FFVulkanFunctions *vk = &s->vkctx.vkfn;
    VkBufferMemoryBarrier2 buf_bar[2];

    if (s->prevmv_clear) {
        const FFVkBuffer *prevmv = (const FFVkBuffer *)s->prevmv_buf->data;
        vk->CmdFillBuffer(exec->buf, prevmv->buf, 0, VK_WHOLE_SIZE, 0);
    }
    buf_bar[0] =
        mc_buf_barrier(s->prevmv_buf, src_stage, src_access, VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT,
                       VK_ACCESS_2_SHADER_STORAGE_READ_BIT);
    buf_bar[1] =
        mc_buf_barrier(s->gpred_buf, src_stage, src_access, VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT,
                       VK_ACCESS_2_SHADER_STORAGE_READ_BIT);
    mc_barrier(vk, exec, img_bar, nb_img_bar, buf_bar, 2);
}

/* Between search and the predictor and pack passes: this frame's MV field, written by
 * the search, becomes readable, and the predictors the search just read may be
 * rewritten in place (write-after-read on prev_mv and gpred). */
static void mc_pred_barrier(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                            const PelorusMcFrameBufs *fb)
{
    const VkPipelineStageFlags2 cs = VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT;
    VkBufferMemoryBarrier2 buf_bar[5] = {
        mc_buf_barrier(fb->mvx, cs, VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT, cs,
                       VK_ACCESS_2_SHADER_STORAGE_READ_BIT),
        mc_buf_barrier(fb->mvy, cs, VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT, cs,
                       VK_ACCESS_2_SHADER_STORAGE_READ_BIT),
        mc_buf_barrier(s->prevmv_buf, cs, VK_ACCESS_2_SHADER_STORAGE_READ_BIT, cs,
                       VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT),
        mc_buf_barrier(s->gpred_buf, cs, VK_ACCESS_2_SHADER_STORAGE_READ_BIT, cs,
                       VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT),
    };

    if (fb->entry.mv)
        buf_bar[4] = mc_buf_barrier(fb->sad, cs, VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT, cs,
                                    VK_ACCESS_2_SHADER_STORAGE_READ_BIT);
    mc_barrier(&s->vkctx.vkfn, exec, NULL, 0, buf_bar, fb->entry.mv ? 5 : 4);
}

/* meta=1 only: make the MV and SAD writes visible to the host read after the
 * wait. The compute barrier does not cover the host stage. */
static void mc_post_dispatch_barrier(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                                     const PelorusMcFrameBufs *fb)
{
    const VkPipelineStageFlags2 cs = VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT;
    const VkAccessFlags2 wr = VK_ACCESS_2_SHADER_STORAGE_WRITE_BIT;
    const VkBufferMemoryBarrier2 buf_bar[3] = {
        mc_buf_barrier(fb->mvx, cs, wr, VK_PIPELINE_STAGE_2_HOST_BIT, VK_ACCESS_2_HOST_READ_BIT),
        mc_buf_barrier(fb->mvy, cs, wr, VK_PIPELINE_STAGE_2_HOST_BIT, VK_ACCESS_2_HOST_READ_BIT),
        mc_buf_barrier(fb->sad, cs, wr, VK_PIPELINE_STAGE_2_HOST_BIT, VK_ACCESS_2_HOST_READ_BIT),
    };

    mc_barrier(&s->vkctx.vkfn, exec, NULL, 0, buf_bar, 3);
}

static int mc_update_buf(FFVulkanContext *vkctx, FFVkExecContext *exec, FFVulkanShader *shd,
                         int binding, AVBufferRef *ref)
{
    FFVkBuffer *vkbuf = (FFVkBuffer *)ref->data;

    return ff_vk_shader_update_desc_buffer(vkctx, exec, shd, 0, binding, 0, vkbuf, 0, vkbuf->size,
                                           VK_FORMAT_UNDEFINED);
}

/* Bindings 2..6 of the search shader, in descriptor order. */
static int mc_bind_buffers(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                           const PelorusMcFrameBufs *fb)
{
    AVBufferRef *bufs[5] = {fb->mvx, fb->mvy, fb->sad, s->prevmv_buf, s->gpred_buf};
    int err, i;

    for (i = 0; i < 5; i++) {
        err = mc_update_buf(&s->vkctx, exec, &s->shd, 2 + i, bufs[i]);
        if (err < 0)
            return err;
    }
    return 0;
}

/* Bindings 0..3 of the predictor pass, in descriptor order. */
static int mc_bind_pred_buffers(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                                const PelorusMcFrameBufs *fb)
{
    AVBufferRef *bufs[4] = {fb->mvx, fb->mvy, s->prevmv_buf, s->gpred_buf};
    int err, i;

    for (i = 0; i < 4; i++) {
        err = mc_update_buf(&s->vkctx, exec, &s->shd_pred, i, bufs[i]);
        if (err < 0)
            return err;
    }
    return 0;
}

/* The block search: one workgroup per block. */
static int mc_record_search(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                            const PelorusMcFrameBufs *fb, PelorusMcPush *pc)
{
    int err = mc_bind_buffers(s, exec, fb);

    if (err < 0)
        return err;
    ff_vk_exec_bind_shader(&s->vkctx, exec, &s->shd);
    ff_vk_shader_update_push_const(&s->vkctx, exec, &s->shd, VK_SHADER_STAGE_COMPUTE_BIT, 0,
                                   sizeof(*pc), pc);
    s->vkctx.vkfn.CmdDispatch(exec->buf, (uint32_t)s->grid_cols, (uint32_t)s->grid_rows, 1);
    return 0;
}

/* The predictor pass: ONE workgroup reduces the whole field (the grid is
 * bounded by PEL_MC_PRED_MAX_BLOCKS), so no cross-workgroup order is needed. */
static int mc_record_predictors(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                                const PelorusMcFrameBufs *fb, int nblocks)
{
    int32_t push_nblocks = nblocks;
    int err;

    mc_pred_barrier(s, exec, fb);
    err = mc_bind_pred_buffers(s, exec, fb);
    if (err < 0)
        return err;
    ff_vk_exec_bind_shader(&s->vkctx, exec, &s->shd_pred);
    ff_vk_shader_update_push_const(&s->vkctx, exec, &s->shd_pred, VK_SHADER_STAGE_COMPUTE_BIT, 0,
                                   sizeof(push_nblocks), &push_nblocks);
    s->vkctx.vkfn.CmdDispatch(exec->buf, 1, 1, 1);
    return 0;
}

/* mc_pred_barrier made all three search results visible to both passes.
 * Each workgroup covers up to 64 consecutive cells in one block row. */
static int mc_record_pack(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                          const PelorusMcFrameBufs *fb)
{
    FFVulkanShader *shd = &s->shd_pack;
    uint32_t push[] = {s->grid_cols, s->grid_rows, s->bsize};
    AVBufferRef *bufs[] = {fb->mvx, fb->mvy, fb->sad, fb->entry.mv, fb->entry.conf};

    for (int i = 0; i < 5; i++) {
        int err = mc_update_buf(&s->vkctx, exec, shd, i, bufs[i]);
        if (err < 0)
            return err;
    }
    ff_vk_exec_bind_shader(&s->vkctx, exec, shd);
    ff_vk_shader_update_push_const(&s->vkctx, exec, shd, VK_SHADER_STAGE_COMPUTE_BIT, 0,
                                   sizeof(push), push);
    s->vkctx.vkfn.CmdDispatch(exec->buf, (push[0] + shd->lg_size[0] - 1) / shd->lg_size[0],
                              s->grid_rows, 1);
    return 0;
}

/* The exec takes its own reference to every buffer it touches (ref = 1), so
 * the caller's references stay valid for the meta=1 readback. The exec drops
 * them when its context is reused (ff_vk_exec_start waits on the fence first),
 * in ff_vk_exec_wait() or in ff_vk_exec_pool_free(). That lets meta=0 drop its
 * references without a host wait, and keeps a replaced prev_mv alive while an
 * earlier in-flight exec still reads it. */
static int mc_add_exec_deps(PelorusMcVulkanContext *s, FFVkExecContext *exec,
                            const PelorusMcFrameBufs *fb)
{
    AVBufferRef *deps[] = {fb->mvx,      fb->mvy,      fb->sad,       s->prevmv_buf,
                           s->gpred_buf, fb->entry.mv, fb->entry.conf};

    return ff_vk_exec_add_dep_buf(&s->vkctx, exec, deps, fb->entry.mv ? 7 : 5, 1);
}

/* Record images, start barrier (and prev_mv fill), search, predictors,
 * optional packing, and for meta=1 the host-read barrier. */
static int mc_record(PelorusMcVulkanContext *s, FFVkExecContext *exec, AVFrame *cur, AVFrame *ref,
                     const PelorusMcFrameBufs *fb, PelorusMcPush *pc, int nblocks)
{
    VkImageMemoryBarrier2 img_bar[16];
    int nb_img_bar = 0;
    const int shared_image = cur->data[0] == ref->data[0];
    int err;

    err = mc_add_exec_deps(s, exec, fb);
    if (err < 0)
        return err;
    err = mc_bind_images(&s->vkctx, exec, &s->shd, cur, ref, shared_image, img_bar, &nb_img_bar);
    if (err < 0)
        return err;
    mc_pre_dispatch_barrier(s, exec, img_bar, nb_img_bar);
    err = mc_record_search(s, exec, fb, pc);
    if (err < 0)
        return err;
    err = mc_record_predictors(s, exec, fb, nblocks);
    if (err < 0)
        return err;
    if (fb->entry.mv) {
        err = mc_record_pack(s, exec, fb);
        if (err < 0)
            return err;
    }
    if (s->meta)
        mc_post_dispatch_barrier(s, exec, fb);
    return 0;
}

static void mc_release_search(PelorusMcFrameBufs *fb)
{
    av_buffer_unref(&fb->mvx);
    av_buffer_unref(&fb->mvy);
    av_buffer_unref(&fb->sad);
}

/* Record and submit one frame's command buffer: the block search, then the
 * predictor pass that rolls this frame's field into next frame's prev_mv and
 * gpred on the GPU. Next frame's search is ordered after this pass by the
 * reference frame's timeline semaphore, so meta=0 adds no per-frame host wait
 * (ff_vk_exec_start() still waits when it reuses an unfinished exec context).
 * With meta=1 the FIFO keeps the exec and mapped spans until readback.
 * The caller unrefs the search buffers and publishes or releases the
 * optional packed grids. The exec holds its own references. */
static int mc_dispatch(PelorusMcVulkanContext *s, AVFrame *cur, AVFrame *ref, PelorusMcPush *pc,
                       PelorusMcPending *pending)
{
    const int nblocks = pending->nblocks;
    int err = 0;
    FFVulkanContext *vkctx = &s->vkctx;
    FFVkExecContext *exec = NULL;
    PelorusMcFrameBufs fb = {0};

    RET(mc_alloc_dispatch_buffers(s, nblocks, &fb.mvx, &fb.mvy, &fb.sad));

    if (s->handoff.registered)
        mc_prepare_entry(s, cur, nblocks, &fb.entry);

    exec = ff_vk_exec_get(vkctx, &s->e);
    RET(ff_vk_exec_start(vkctx, exec));
    RET(mc_record(s, exec, cur, ref, &fb, pc, nblocks));

    RET(ff_vk_exec_submit(vkctx, exec));
    s->prevmv_clear = 0;
    s->frames++;
    pending->exec = exec;
    pending->fb = fb;
    return 0;

fail:
    if (exec)
        ff_vk_exec_discard_deps(vkctx, exec);
    mc_release_search(&fb);
    pel_mc_entry_release(&fb.entry);
    return err;
}

/* Size the host scratch to the block grid. Only grows, so a fixed-size stream
 * allocates on its first frame and never again. meta=1 only. */
static int mc_reserve_scratch(PelorusMcVulkanContext *s, int nblocks)
{
    const size_t n = (size_t)nblocks;

    av_fast_malloc(&s->mv_host, &s->mv_host_size, 2 * n * sizeof(*s->mv_host));
    av_fast_malloc(&s->sad_host, &s->sad_host_size, n * sizeof(*s->sad_host));
    av_fast_malloc(&s->mag_scratch, &s->mag_scratch_size, n * sizeof(*s->mag_scratch));
    return (s->mv_host && s->sad_host && s->mag_scratch) ? 0 : AVERROR(ENOMEM);
}

/* Copy the dispatch's MV (Q2) and SAD spans from the mapped SSBOs into the host
 * scratch, one sequential memcpy per span (meta=1 only, after the wait). Every
 * later host pass (interop stats, p95) then reads cached memory instead of
 * issuing one uncached device read per element. */
static void mc_snapshot(PelorusMcVulkanContext *s, const AVBufferRef *mvx_ref,
                        const AVBufferRef *mvy_ref, const AVBufferRef *sad_ref, int nblocks)
{
    const size_t bytes = (size_t)nblocks * sizeof(int32_t);
    const FFVkBuffer *mvx = (const FFVkBuffer *)mvx_ref->data;
    const FFVkBuffer *mvy = (const FFVkBuffer *)mvy_ref->data;
    const FFVkBuffer *sad = (const FFVkBuffer *)sad_ref->data;

    memcpy(s->mv_host, mvx->mapped_mem, bytes);
    memcpy(s->mv_host + nblocks, mvy->mapped_mem, bytes);
    memcpy(s->sad_host, sad->mapped_mem, bytes);
}

/* A persistent DEVICE_LOCAL-only storage buffer for the predictor state: only
 * the GPU reads and writes it (ADR-0260), so it is never host-visible. */
static int mc_alloc_persistent(PelorusMcVulkanContext *s, AVBufferPool **pool, AVBufferRef **buf,
                               size_t bytes)
{
    return ff_vk_get_pooled_buffer(
        &s->vkctx, pool, buf, VK_BUFFER_USAGE_TRANSFER_DST_BIT | VK_BUFFER_USAGE_STORAGE_BUFFER_BIT,
        NULL, bytes, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
}

/* prev_mv grows with the grid; dropping our reference to the old one is safe
 * because every in-flight exec holds its own. A new prev_mv is zeroed on the
 * GPU (mc_dispatch) only when a reference frame exists: the first frame's
 * search never reads it (has_prev == 0) and its predictor pass writes the
 * whole buffer. gpred is allocated once and keeps its value across a grid
 * change. */
static int mc_ensure_predictor_state(PelorusMcVulkanContext *s, int nblocks)
{
    const size_t prev_bytes = (size_t)nblocks * 2 * sizeof(int32_t);
    const FFVkBuffer *prevmv = s->prevmv_buf ? (const FFVkBuffer *)s->prevmv_buf->data : NULL;
    int err;

    if (!prevmv || prevmv->size < prev_bytes) {
        av_buffer_unref(&s->prevmv_buf);
        err = mc_alloc_persistent(s, &s->prevmv_pool, &s->prevmv_buf, prev_bytes);
        if (err < 0)
            return err;
        s->prevmv_clear = s->prev ? 1 : 0;
    }
    if (!s->gpred_buf)
        return mc_alloc_persistent(s, &s->gpred_pool, &s->gpred_buf, 2 * sizeof(int32_t));
    return 0;
}

static int mc_prepare_frame(AVFilterContext *ctx, AVFrame *in, int *nblocks_out, PelorusMcPush *pc)
{
    PelorusMcVulkanContext *s = ctx->priv;
    FFVulkanContext *vkctx = &s->vkctx;
    int err, nblocks;

    if (!s->initialized) {
        err = init_filter(ctx);
        if (err < 0)
            return err;
    }

    s->grid_cols = (in->width + s->bsize - 1) / s->bsize;
    s->grid_rows = (in->height + s->bsize - 1) / s->bsize;
    /* The predictor pass reduces the field exactly in int32 only up to this
     * many blocks; refuse instead of clamping. */
    if ((int64_t)s->grid_cols * s->grid_rows > PEL_MC_PRED_MAX_BLOCKS) {
        av_log(ctx, AV_LOG_ERROR,
               "%dx%d block grid (bsize %d, frame %dx%d) exceeds the predictor pass limit of "
               "%d blocks\n",
               s->grid_cols, s->grid_rows, s->bsize, in->width, in->height, PEL_MC_PRED_MAX_BLOCKS);
        return AVERROR(EINVAL);
    }
    nblocks = s->grid_cols * s->grid_rows;

    err = mc_ensure_predictor_state(s, nblocks);
    if (err < 0)
        return err;

    pc->width = in->width;
    pc->height = in->height;
    pc->grid_cols = s->grid_cols;
    pc->grid_rows = s->grid_rows;
    pc->bsize = s->bsize;
    pc->search = s->search;
    pc->has_prev = s->prev ? 1 : 0;
    pc->sample_scale = pel_vk_sample_scale(vkctx->input_format);

    *nblocks_out = nblocks;
    return 0;
}

/* Take ownership of in only on successful submission. */
static int mc_submit(AVFilterContext *ctx, AVFrame *in)
{
    PelorusMcVulkanContext *s = ctx->priv;
    PelorusMcPending *pending = &s->pending[(s->head + s->count) % PEL_MC_MAX_ASYNC_DEPTH];
    AVFrame *next_ref;
    PelorusMcPush pc;
    int err = mc_prepare_frame(ctx, in, &pending->nblocks, &pc);

    if (err < 0)
        return err;

    /* Next frame's reference (clone: refcount bump on the hwframe images, no
     * pixel copy), taken before the submit: once the predictor pass is
     * submitted, the reference must advance with it, because the next exec is
     * ordered after this one only through this frame's timeline semaphore. */
    next_ref = av_frame_clone(in);
    if (!next_ref)
        return AVERROR(ENOMEM);

    /* With no reference yet (first frame), the dispatch emits a zero field but
     * we still bind a valid ref image — reuse the current frame as a harmless
     * stand-in (the shader's has_prev==0 path never reads it). */
    err = mc_dispatch(s, in, s->prev ? s->prev : in, &pc, pending);
    if (err < 0) {
        av_frame_free(&next_ref);
        return err;
    }
    av_frame_free(&s->prev);
    s->prev = next_ref;

    pending->frame = in;
    pending->grid_cols = pc.grid_cols;
    pending->grid_rows = pc.grid_rows;
    pending->bsize = pc.bsize;
    s->count++;
    s->max_pending = FFMAX(s->max_pending, s->count);
    return 0;
}

static int mc_readback(PelorusMcVulkanContext *s, const PelorusMcPending *pending)
{
    const PelorusMcFrameBufs *fb = &pending->fb;
    int err;

    ff_vk_exec_wait(&s->vkctx, pending->exec);
    s->host_waits++;
    err = mc_reserve_scratch(s, pending->nblocks);
    if (err < 0)
        return err;
    mc_snapshot(s, fb->mvx, fb->mvy, fb->sad, pending->nblocks);
    return attach_motion(s, pending);
}

static int mc_finish_oldest(AVFilterContext *ctx)
{
    PelorusMcVulkanContext *s = ctx->priv;
    PelorusMcPending *pending = &s->pending[s->head];
    AVFrame *frame = pending->frame;
    int err = s->meta ? mc_readback(s, pending) : 0;

    mc_release_search(&pending->fb);
    pending->frame = NULL;
    s->head = (s->head + 1) % PEL_MC_MAX_ASYNC_DEPTH;
    s->count--;
    if (err < 0) {
        pel_mc_entry_release(&pending->fb.entry);
        av_frame_free(&frame);
        return err;
    }

    /* Only emitted frames consume a sequence number on the denoise link. */
    if (pending->fb.entry.mv)
        pel_mc_push(&s->handoff, &pending->fb.entry);
    s->handoff.out_seq++;
    return ff_filter_frame(ctx->outputs[0], frame);
}

static int mc_finish_ready(AVFilterContext *ctx, int depth)
{
    PelorusMcVulkanContext *s = ctx->priv;

    for (int i = 0; i < PEL_MC_MAX_ASYNC_DEPTH && s->count >= depth; i++) {
        int err = mc_finish_oldest(ctx);

        if (err < 0)
            return err;
    }
    return 0;
}

/* Free an input that was refused or not submitted, and report err. The frames
 * submitted before it are good, so they go out first. The caller reads them only
 * if the push that is running succeeds: a returned error, or an error status
 * behind a filter with default activation, fails it. So err waits in input_err,
 * and inputs that came with the refused one must not trigger it: free them. */
static int mc_drop_input(AVFilterContext *ctx, AVFrame **in, int err)
{
    PelorusMcVulkanContext *s = ctx->priv;
    AVFilterLink *inlink = ctx->inputs[0];
    const size_t queued = ff_inlink_queued_frames(inlink);

    av_frame_free(in);
    if (!s->count)
        return err;
    for (size_t i = 0; i < queued && ff_inlink_consume_frame(inlink, in) > 0; i++)
        av_frame_free(in);
    s->input_err = err;
    return mc_finish_ready(ctx, 1);
}

static int mc_vulkan_activate(AVFilterContext *ctx)
{
    PelorusMcVulkanContext *s = ctx->priv;
    AVFilterLink *inlink = ctx->inputs[0];
    AVFilterLink *outlink = ctx->outputs[0];
    const int depth = s->meta ? s->async_depth : 1;
    AVFrame *in = NULL;
    int ret, status;
    int64_t pts;

    FF_FILTER_FORWARD_STATUS_BACK(outlink, inlink);

    /* The push that sent the held frames can also bring a request (split asks
     * again at once) or an input (fps repeats a frame). Fail only on both: by
     * then the caller has normally read the frames. */
    if (s->input_err) {
        if (ff_outlink_frame_wanted(outlink) &&
            (ff_inlink_queued_frames(inlink) ||
             ff_inlink_acknowledge_status(inlink, &status, &pts)))
            return s->input_err;
        FF_FILTER_FORWARD_WANTED(outlink, inlink);
        return FFERROR_NOT_READY;
    }

    ret = ff_inlink_consume_frame(inlink, &in);
    if (ret < 0)
        return ret;
    if (ret > 0) {
        ret = pel_vk_refuse_interlaced(ctx, in);
        if (ret >= 0)
            ret = mc_submit(ctx, in);
        if (ret < 0)
            return mc_drop_input(ctx, &in, ret);
        if (s->count < depth)
            ff_filter_set_ready(ctx, 100);
        return mc_finish_ready(ctx, depth);
    }

    if (ff_inlink_acknowledge_status(inlink, &status, &pts)) {
        ret = mc_finish_ready(ctx, 1); /* Flush even a clip shorter than the depth. */
        if (ret < 0)
            return ret;
        ff_outlink_set_status(outlink, status, pts);
        return 0;
    }

    FF_FILTER_FORWARD_WANTED(outlink, inlink);
    return FFERROR_NOT_READY;
}

static void mc_vulkan_uninit(AVFilterContext *avctx)
{
    PelorusMcVulkanContext *s = avctx->priv;
    FFVulkanContext *vkctx = &s->vkctx;

    av_log(avctx, AV_LOG_VERBOSE,
           "pelorus_mc_vulkan: frames=%" PRIu64 " host_waits=%" PRIu64 " max_pending=%d\n",
           s->frames, s->host_waits, s->max_pending);

    /* Free the exec pool first: it waits on every in-flight submission (a
     * meta=0 run leaves several in flight at EOF) and only then drops the
     * buffer and frame references those execs hold. */
    ff_vk_exec_pool_free(vkctx, &s->e);
    for (int i = 0; i < PEL_MC_MAX_ASYNC_DEPTH; i++) {
        PelorusMcPending *pending = &s->pending[i];

        av_frame_free(&pending->frame);
        mc_release_search(&pending->fb);
        pel_mc_entry_release(&pending->fb.entry);
    }
    av_frame_free(&s->prev);
    av_buffer_unref(&s->prevmv_buf);
    av_buffer_unref(&s->gpred_buf);
    av_freep(&s->mv_host);
    av_freep(&s->sad_host);
    av_freep(&s->mag_scratch);
    s->mv_host_size = s->sad_host_size = s->mag_scratch_size = 0;

    ff_vk_shader_free(vkctx, &s->shd);
    ff_vk_shader_free(vkctx, &s->shd_pred);
    ff_vk_shader_free(vkctx, &s->shd_pack);
    pel_mc_handoff_uninit(&s->handoff);
    av_buffer_pool_uninit(&s->mvx_pool);
    av_buffer_pool_uninit(&s->mvy_pool);
    av_buffer_pool_uninit(&s->sad_pool);
    av_buffer_pool_uninit(&s->prevmv_pool);
    av_buffer_pool_uninit(&s->gpred_pool);
    ff_vk_uninit(&s->vkctx);
    s->initialized = 0;
}

#define OFFSET(x) offsetof(PelorusMcVulkanContext, x)
#define FLAGS (AV_OPT_FLAG_FILTERING_PARAM | AV_OPT_FLAG_VIDEO_PARAM)
static const AVOption pelorus_mc_vulkan_options[] = {
    {"bsize",
     "motion-estimation block edge in luma pixels",
     OFFSET(bsize),
     AV_OPT_TYPE_INT,
     {.i64 = 16},
     8,
     PEL_MC_BLOCK_DIM,
     FLAGS},
    {"search",
     "max search radius per axis in luma pixels",
     OFFSET(search),
     AV_OPT_TYPE_INT,
     {.i64 = 24},
     1,
     256,
     FLAGS},
    {"meta",
     "read back and attach motion side data (direct GPU handoff works with either setting)",
     OFFSET(meta),
     AV_OPT_TYPE_BOOL,
     {.i64 = 1},
     0,
     1,
     FLAGS},
    {"async_depth",
     "maximum submitted frames awaiting motion readback (meta=1 only)",
     OFFSET(async_depth),
     AV_OPT_TYPE_INT,
     {.i64 = 2},
     1,
     PEL_MC_MAX_ASYNC_DEPTH,
     FLAGS},
    {NULL}};

AVFILTER_DEFINE_CLASS(pelorus_mc_vulkan);

/* Publish the exec family before denoise registers and before frame one. */
static int mc_config_output(AVFilterLink *outlink)
{
    PelorusMcVulkanContext *s = outlink->src->priv;
    int err = ff_vk_filter_config_output(outlink);

    if (err < 0)
        return err;
    err = pel_vk_init_compute_exec(outlink->src, &s->vkctx, &s->qf, &s->e);
    if (err < 0)
        return err;
    if (s->e.pool_size < PEL_MC_MAX_ASYNC_DEPTH) {
        av_log(outlink->src, AV_LOG_ERROR,
               "Motion readback requires at least %d exec contexts, got %d\n",
               PEL_MC_MAX_ASYNC_DEPTH, s->e.pool_size);
        return AVERROR_BUG;
    }
    s->handoff.queue_family = s->qf->idx;
    return 0;
}

static const AVFilterPad pelorus_mc_vulkan_inputs[] = {
    {
        .name = "default",
        .type = AVMEDIA_TYPE_VIDEO,
        .config_props = &pel_vk_config_input_yuv,
    },
};

static const AVFilterPad pelorus_mc_vulkan_outputs[] = {
    {
        .name = "default",
        .type = AVMEDIA_TYPE_VIDEO,
        .config_props = &mc_config_output,
    },
};

const FFFilter ff_vf_pelorus_mc_vulkan = {
    .p.name = "pelorus_mc_vulkan",
    .p.description = NULL_IF_CONFIG_SMALL("Pelorus motion estimator (Vulkan)"),
    .p.priv_class = &pelorus_mc_vulkan_class,
    .p.flags = AVFILTER_FLAG_HWDEVICE,
    .priv_size = sizeof(PelorusMcVulkanContext),
    .init = &ff_vk_filter_init,
    .uninit = &mc_vulkan_uninit,
    .activate = &mc_vulkan_activate,
    FILTER_INPUTS(pelorus_mc_vulkan_inputs),
    FILTER_OUTPUTS(pelorus_mc_vulkan_outputs),
    FILTER_SINGLE_PIXFMT(AV_PIX_FMT_VULKAN),
    .flags_internal = FF_FILTER_FLAG_HWFRAME_AWARE,
};
