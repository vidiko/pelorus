#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Run the mc to denoise motion handoff on the host with injected faults.

``pelorus_mc_vulkan`` hands its motion grids to a direct
``pelorus_denoise_vulkan`` neighbour through a small ring (ADR-0260). This test
extracts the shipped ring header and the handoff path of both filters, from output
configuration to uninit, compiles them against FFmpeg shims and checks four contracts:

* Binding: denoise binds the grids that the pack pass filled for the same occurrence of the
  frame on the link, also when neighbours share AVVkFrame and pts, with or without lookahead.
* Fallback: a failed pack pass (setup or grid allocation) never fails or drops a frame. Denoise
  gets no grids for it, later sequence numbers stay aligned, and it warns once for all misses.
* Ring: a full ring drops its oldest grids; closing the graph frees all, also queued grids.
* Refusal: an input that mc refuses costs none of the frames submitted before it, and its
  error waits for an output request and either new input or its end (ADR-0262).

Only bsize 16 runs, with meta 0 except for the refusal. Not covered: the init of denoise,
barriers, frame exec dependencies, exec discard, descriptors, shaders, submit faults, a readback
fault while held frames go out, an output closed by its consumer, links or grids to refuse, a ring
entry whose surface or pts differs, the content of the side data.

The extracted code compiles with ``-Wall -Wextra -Werror``. ``--self-test``
plants defects and requires the check named next to each one to reject it.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILES = ROOT / "ffmpeg-patches" / "files"
RING = "pelorus_mc_handoff.h"
MC = "vf_pelorus_mc_vulkan.c"
DENOISE = "vf_pelorus_denoise_vulkan.c"
LIMITS = (FILES / "pelorus_sidedata.h", ROOT / "libpelorus/include/pelorus/denoise.h")
DEFINES = r"PEL_(?:SLICES|DENOISE_(?:STATS|MAX_\w+)|MC_(?:PRED_MAX_BLOCKS|MAX_ASYNC_DEPTH)|SD_MC_BSIZE_\w+)"
MC_STRUCTS = (
    "PelorusMcPush",
    "PelorusMcFrameBufs",
    "PelorusMcPending",
    "PelorusMcVulkanContext",
)
MC_FUNCTIONS = (
    "mc_init_pack_shader mc_init_handoff init_filter mc_alloc_dispatch_buffers mc_prepare_entry "
    "mc_update_buf mc_bind_buffers mc_bind_pred_buffers mc_record_search mc_record_predictors "
    "mc_record_pack mc_add_exec_deps mc_record mc_release_search mc_dispatch mc_alloc_persistent "
    "mc_ensure_predictor_state mc_prepare_frame mc_submit mc_readback mc_finish_oldest "
    "mc_finish_ready mc_drop_input mc_vulkan_activate mc_vulkan_uninit mc_config_output"
).split()
DENOISE_STRUCTS = ("PelorusDenoiseBuf", "PelorusDenoiseVulkanContext")
DENOISE_FUNCTIONS = (
    "denoise_edge_fits denoise_check_motion_fit denoise_set_grid denoise_take_motion "
    "denoise_alloc_motion_buffers denoise_setup_buffers denoise_bind_descriptors "
    "denoise_finish_exec denoise_dispatch denoise_run denoise_ring_push denoise_process_one "
    "denoise_vulkan_activate denoise_vulkan_uninit pelorus_denoise_vulkan_config_output"
).split()
# python3 -I drops the script directory from sys.path: load the sibling by path.
_SPEC = importlib.util.spec_from_file_location(
    "patch_harness", pathlib.Path(__file__).with_name("patch_harness.py")
)
harness = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(harness)

HEADERS = ("errno", "inttypes", "signal", "stddef", "stdio", "stdlib", "string")
INCLUDES = "".join(f"#include <{name}.h>\n" for name in HEADERS)

SHIMS = r"""
#define av_cold
#define AVERROR(e) (-(e))
enum { FFERROR_NOT_READY = -1000 };
#define AVERROR_BUG (-1001)
#define FFMIN(a, b) ((a) < (b) ? (a) : (b))
#define FFMAX(a, b) ((a) > (b) ? (a) : (b))
enum { AV_LOG_ERROR = 16, AV_LOG_WARNING = 24, AV_LOG_VERBOSE = 40 };
#define av_err2str(e) ((void)(e), "error")
#define RET(x) do { if ((err = (x)) < 0) goto fail; } while (0)
#define SPEC_LIST_CREATE(name, count, size)
#define SPEC_LIST_ADD(name, id, bits, val)

/* Injected faults, and what the harness counts. */
enum Fault { NO_FAULT, MC_OPTION_OFF, PACK_POOL, PACK_LOAD, PACK_PUSH, PACK_LINK, PACK_REGISTER,
             INPUT_REFUSED };
static enum Fault fault;
static int grid_fail_at;    /* the n-th grid allocation from now on fails; -1: all of them */
static int producing = -1;  /* index of the frame mc works on; -1: denoise runs */
static int live_objects, live_pack_shaders, warnings;
static const char *scenario;

#define step(at) (fault == (at) ? AVERROR(EIO) : 0)

static void check(const char *what, long value, long want) {
    char name[160];

    snprintf(name, sizeof(name), "%s: %s", scenario, what);
    expect(name, value, want);
}

static void crashed(int sig) {
    check("crash", sig, 0);
    _Exit(1);
}

static int warning_cause(const char *text) {
    return strstr(text, "Pack setup failed") ? 100 : strstr(text, "Grid allocation failed") ? 10 :
           strstr(text, "handoff unavailable") ? 1 : 1000;
}
#define av_log(ctx, level, text, ...) \
    ((void)(ctx), warnings += (level) == AV_LOG_WARNING ? warning_cause(text) : 0)

static void *av_mallocz(size_t size) {
    live_objects++;
    return calloc(1, size);
}

static void av_free(void *ptr) {
    live_objects -= ptr != NULL;
    free(ptr);
}

#define av_freep(p) (av_free(*(p)), *(p) = NULL)

/* libavutil/buffer.h: only the device reference uses AVBufferRef. */
typedef struct AVBufferRef { uint8_t *data; } AVBufferRef;

static AVBufferRef *av_buffer_create(uint8_t *data, size_t size,
                                     void (*free_cb)(void *opaque, uint8_t *data),
                                     void *opaque, int flags) {
    AVBufferRef *ref = av_mallocz(sizeof(*ref));

    ref->data = data;
    return ref;
}

static AVBufferRef *av_buffer_ref(const AVBufferRef *src) {
    return av_buffer_create(src->data, 0, NULL, NULL, 0);
}

static void av_buffer_unref(AVBufferRef **ref) {
    av_freep(ref);
}

/* libavutil/refstruct.h: a pool lives until its last entry is gone. */
typedef union { void *nc; const void *c; } AVRefStructOpaque;
typedef void (*RefFreeEntry)(AVRefStructOpaque opaque, void *obj);
typedef void (*RefFreePool)(AVRefStructOpaque opaque);
typedef struct AVRefStructPool {
    size_t size;
    AVRefStructOpaque opaque;
    RefFreeEntry free_entry;
    RefFreePool free_pool;
    int refs;
} AVRefStructPool;
typedef struct RefHeader { AVRefStructPool *pool; uint64_t refs; } RefHeader;
static void *live_refs[2048];
static int nb_live_refs;

static RefHeader *ref_header(void *obj) {
    for (int i = 0; i < nb_live_refs; i++)
        if (live_refs[i] == obj)
            return (RefHeader *)obj - 1;
    raise(SIGSEGV);
    return NULL;
}

static void av_refstruct_pool_uninit(AVRefStructPool **poolp) {
    AVRefStructPool *pool = *poolp;

    *poolp = NULL;
    if (!pool || --pool->refs)
        return;
    if (pool->free_pool)
        pool->free_pool(pool->opaque);
    av_free(pool);
}

static AVRefStructPool *av_refstruct_pool_alloc_ext(
    size_t size, unsigned flags, void *opaque,
    int (*init_cb)(AVRefStructOpaque opaque, void *obj),
    void (*reset_cb)(AVRefStructOpaque opaque, void *obj),
    RefFreeEntry free_entry_cb, RefFreePool free_cb) {
    AVRefStructPool *pool;

    if (opaque && step(PACK_POOL))
        return NULL;
    pool = av_mallocz(sizeof(*pool));
    *pool = (AVRefStructPool){size, {.nc = opaque}, free_entry_cb, free_cb, 1};
    return pool;
}

static void *av_refstruct_pool_get(AVRefStructPool *pool) {
    RefHeader *hdr = av_mallocz(sizeof(*hdr) + pool->size);
    void *obj = hdr + 1;

    if (nb_live_refs == 2048)
        raise(SIGSEGV);
    *hdr = (RefHeader){pool, 1};
    pool->refs++;
    live_refs[nb_live_refs++] = obj;
    return obj;
}

static void *av_refstruct_ref(void *obj) {
    ref_header(obj)->refs++;
    return obj;
}

static void av_refstruct_unref(void *objp) {
    void *obj;
    RefHeader *hdr;

    memcpy(&obj, objp, sizeof(obj));
    if (!obj)
        return;
    memcpy(objp, &(void *){NULL}, sizeof(obj));
    hdr = ref_header(obj);
    if (--hdr->refs)
        return;
    for (int i = 0; i < nb_live_refs; i++)
        if (live_refs[i] == obj) {
            live_refs[i] = live_refs[--nb_live_refs];
            break;
        }
    if (hdr->pool->free_entry)
        hdr->pool->free_entry(hdr->pool->opaque, obj);
    av_refstruct_pool_uninit(&hdr->pool);
    av_free(hdr);
}

typedef struct AVFrame { uint8_t *data[8]; int64_t pts; int width, height; } AVFrame; /* frame.h */

static AVFrame *av_frame_clone(const AVFrame *src) {
    AVFrame *frame = av_mallocz(sizeof(*frame));

    *frame = *src;
    return frame;
}

#define av_frame_free(frame) av_freep(frame)
#define av_frame_copy_props(dst, src) 0
#define ff_get_video_buffer(link, w, h) av_frame_clone(&(AVFrame){.width = (w), .height = (h)})

/* libavutil/vulkan.h */
typedef int AVVkFrame, PelorusMotionSection, VkImageMemoryBarrier2;
typedef int VkPipelineStageFlags2, VkAccessFlags2, VkBufferUsageFlags, VkMemoryPropertyFlagBits;
typedef int DenoiseViews, PelVkPoolOpts;
typedef struct AVVulkanDeviceQueueFamily { int idx; } AVVulkanDeviceQueueFamily;
static struct AVHWDeviceContext { void *hwctx; } graph_device = {&live_objects};
typedef struct AVHWDeviceContext AVHWDeviceContext;
typedef struct AVHWFramesContext { AVBufferRef *device_ref; } AVHWFramesContext;
typedef struct { void (*CmdDispatch)(int, uint32_t, uint32_t, uint32_t); } FFVulkanFunctions;
typedef struct FFVulkanContext {
    const void *class, *hwctx;
    AVHWDeviceContext *device; /* set in the grid allocator only */
    AVBufferRef *device_ref;
    AVHWFramesContext *frames;
    FFVulkanFunctions vkfn;
    int mprops, input_format;
} FFVulkanContext;
enum Content { UNFILLED, MV_GRID, CONF_GRID };
typedef struct FFVkBuffer {
    int buf; /* unique handle, never 0 */
    size_t size;
    uint8_t *mapped_mem;
    enum Content content; /* what the pack pass wrote, and for which frame */
    int frame;
} FFVkBuffer;
typedef struct FFVulkanShader { int is_pack, loaded; uint32_t lg_size[3]; } FFVulkanShader;
typedef struct FFVkExecContext {
    int buf, nb_deps, submitted, bound_id[10];
    void *deps[32];
    FFVkBuffer *bound[10]; /* per binding */
} FFVkExecContext;
typedef struct FFVkExecPool { FFVkExecContext context; int pool_size; } FFVkExecPool;

static int shader_load(FFVulkanShader *shd) {
    static uint32_t packs;

    shd->loaded = 1;
    shd->lg_size[0] = 4 - (packs += shd->is_pack) % 2; /* 4 blocks per row: one group, or two */
    live_pack_shaders += shd->is_pack;
    return shd->is_pack ? step(PACK_LOAD) : 0;
}

/* As in FFmpeg, the handles stay set. */
static void ff_vk_shader_free(FFVulkanContext *s, FFVulkanShader *shd) {
    live_pack_shaders -= shd->is_pack && shd->loaded;
}

#define ff_vk_shader_load(shd, ...) shader_load(shd)
#define ff_vk_shader_add_push_const(shd, ...) ((shd)->is_pack ? step(PACK_PUSH) : 0)
#define ff_vk_shader_link(s, shd, ...) ((shd)->is_pack ? step(PACK_LINK) : 0)
#define ff_vk_shader_register_exec(s, e, shd) ((shd)->is_pack ? step(PACK_REGISTER) : 0)
#define ff_vk_uninit(s) (void)(s)

/* Only the grids are freed here, through the allocator that mc made for them. */
static void ff_vk_free_buf(FFVulkanContext *s, FFVkBuffer *buf) {
    check("grid freed with its device", s->device_ref && s->device == &graph_device, 1);
    live_objects -= buf->buf != 0;
}

static void host_free(AVRefStructOpaque opaque, void *obj) {
    av_free(((FFVkBuffer *)obj)->mapped_mem);
}

#define ff_vk_get_pooled_buffer pooled_buffer
static int pooled_buffer(FFVulkanContext *ctx, AVRefStructPool **pool, FFVkBuffer **buf,
                         VkBufferUsageFlags usage, void *next, size_t size,
                         VkMemoryPropertyFlagBits memory) {
    static int handles;

    check("grid allocator set up", !ctx->device || (ctx->vkfn.CmdDispatch && ctx->hwctx && ctx->mprops), 1);
    if (!*pool)
        *pool = av_refstruct_pool_alloc_ext(sizeof(FFVkBuffer), 0, NULL, NULL, NULL, host_free,
                                            NULL);
    *buf = av_refstruct_pool_get(*pool);
    if (ctx->device && (grid_fail_at < 0 || (grid_fail_at && !--grid_fail_at))) {
        av_refstruct_unref(buf);
        return AVERROR(ENOMEM);
    }
    live_objects += ctx->device != NULL; /* the VkBuffer of a grid */
    **buf = (FFVkBuffer){.buf = ++handles, .size = size};
    if (!ctx->device)
        (*buf)->mapped_mem = av_mallocz(size);
    return 0;
}

static int exec_discard(const FFVulkanContext *s, FFVkExecContext *e) {
    for (int i = 0; i < e->nb_deps; i++)
        av_refstruct_unref(&e->deps[i]);
    e->nb_deps = 0;
    memset(e->bound, 0, sizeof(e->bound));
    memset(e->bound_id, 0, sizeof(e->bound_id));
    e->submitted = 0;
    return 0;
}

static int exec_finish(const FFVulkanContext *s, FFVkExecContext *e) {
    for (int i = 0; e->submitted && i < 10; i++)
        if (e->bound[i] && (ref_header(e->bound[i]), e->bound[i]->buf != e->bound_id[i]))
            raise(SIGSEGV);
    return exec_discard(s, e);
}

static int exec_has_dep(const FFVkExecContext *e, const void *dep) {
    for (int i = 0; i < e->nb_deps; i++)
        if (e->deps[i] == dep)
            return 1;
    return 0;
}

static void exec_add_dep(FFVkExecContext *e, void *dep) { /* no NULL, no duplicate check */
    if (e->nb_deps == 32)
        raise(SIGSEGV);
    e->deps[e->nb_deps++] = av_refstruct_ref(dep);
}

static void exec_move_dep(FFVkExecContext *e, void *depp) {
    void *dep;

    memcpy(&dep, depp, sizeof(dep));
    if (exec_has_dep(e, dep)) {
        av_refstruct_unref(depp);
        return;
    }
    (void)ref_header(dep);
    if (e->nb_deps == 32)
        raise(SIGSEGV);
    memcpy(depp, &(void *){NULL}, sizeof(dep));
    e->deps[e->nb_deps++] = dep;
}

static int bind_buffer(FFVkExecContext *e, int binding, FFVkBuffer *buf) {
    e->bound[binding] = buf;
    e->bound_id[binding] = buf ? buf->buf : 0;
    return 0;
}

static struct { FFVkExecContext *exec; FFVulkanShader *shd; uint32_t push[3]; } recording;
#define ff_vk_exec_get(s, pool) (&(pool)->context)
#define ff_vk_exec_start(s, e) exec_finish(s, e)
#define ff_vk_exec_submit(s, e) ((void)(s), (e)->submitted = 1, 0)
#define ff_vk_exec_wait(s, e) exec_finish(s, e)
#define ff_vk_exec_discard(s, e) exec_discard(s, e)
#define ff_vk_exec_pool_free(s, pool) exec_finish(s, &(pool)->context)
#define ff_vk_exec_add_dep_refstruct(s, e, dep) ((void)(s), exec_add_dep(e, dep))
#define ff_vk_exec_move_dep_refstruct(s, e, depp) ((void)(s), exec_move_dep(e, depp))
#define ff_vk_exec_bind_shader(s, e, shader) (recording.exec = (e), recording.shd = (shader))
#define ff_vk_shader_update_push_const(s, e, shd, stage, offset, size, src) \
    memcpy(recording.push, src, FFMIN(size, sizeof(recording.push)))
#define ff_vk_shader_update_desc_buffer(s, e, shd, set, binding, elem, buf, ...) \
    ((void)(s), bind_buffer(e, binding, buf))
#define ff_vk_shader_update_img_array(...) (void)0

/* The GPU: only the pack pass has an effect, it fills the grids at 3 and 4. */
static void cmd_dispatch(int buf, uint32_t x, uint32_t y, uint32_t z) {
    FFVkBuffer **bound = recording.exec->bound;

    if (!recording.shd->is_pack)
        return;
    check("pack groups", x * 100 + y * 10 + z, recording.shd->lg_size[0] == 4 ? 121 : 221);
    check("pack constants", (recording.push[0] * 10 + recording.push[1]) * 100 + recording.push[2], 4216);
    for (int i = 0; i < 2; i++) {
        check("grid holds every block", (long)bound[3 + i]->size, 4 * 2 * sizeof(uint32_t));
        bound[3 + i]->content = i ? CONF_GRID : MV_GRID;
        bound[3 + i]->frame = producing;
    }
}

/* libavfilter: the link from mc to denoise is a plain queue, the one into mc holds three frames. */
typedef struct AVFilterContext AVFilterContext;
typedef struct AVFilterLink { AVFilterContext *src, *dst; int w, h; } AVFilterLink;
typedef struct AVFilter { const char *name; } AVFilter;
struct AVFilterContext { void *priv; AVFilterLink **inputs, **outputs; const AVFilter *filter; };
#define QUEUE_MAX 64
static AVFrame *queue[QUEUE_MAX], *mc_input[3];
static int queue_head, queue_tail, queue_eof, mc_eof, out_status, out_wanted, in_asked, nb_out;
static AVVulkanDeviceQueueFamily family = {3};

static int ff_filter_frame(AVFilterLink *link, AVFrame *frame) {
    if (link->dst) {
        out_wanted = 0;
        queue[queue_tail++] = frame;
    } else {
        av_frame_free(&frame);
        nb_out++;
    }
    return 0;
}

static int ff_inlink_consume_frame(AVFilterLink *link, AVFrame **frame) {
    if (!link->src) {
        *frame = mc_input[0];
        mc_input[0] = mc_input[1];
        mc_input[1] = mc_input[2];
        mc_input[2] = NULL;
        return *frame != NULL;
    }
    if (queue_head == queue_tail)
        return 0;
    *frame = queue[queue_head++];
    return 1;
}

static int ff_inlink_acknowledge_status(AVFilterLink *link, int *status, int64_t *pts) {
    *status = -1;
    *pts = 0;
    return link->src ? queue_eof : mc_eof;
}

/* Only mc asks, and only about its input. */
#define ff_inlink_queued_frames(link) \
    ((void)(link), (size_t)!!mc_input[0] + !!mc_input[1] + !!mc_input[2])

#define ff_outlink_set_status(link, status, pts) ((void)(pts), out_status = (status))
#define ff_outlink_frame_wanted(link) ((void)(link), out_wanted)
#define ff_filter_set_ready(ctx, priority) (void)(ctx)
#define FF_FILTER_FORWARD_STATUS_BACK(outlink, inlink) (void)(outlink)
#define FF_FILTER_FORWARD_WANTED(outlink, inlink) \
    do { if (ff_outlink_frame_wanted(outlink)) { in_asked++; return 0; } } while (0)
#define av_pix_fmt_count_planes(format) 1
#define pel_vk_refuse_interlaced(ctx, frame) step(INPUT_REFUSED)
#define pel_vk_sample_scale(format) ((void)(format), 1.0f)
#define pel_vk_init_compute_exec(ctx, vkctx, qf, e) (*(qf) = &family, (e)->pool_size = 4, 0)
#define pel_vk_pool_config_output(link, pool) 0
#define ff_vk_filter_config_output(link) 0
"""

# mc's own helpers that touch only images, descriptor layouts or the side data.
MC_STUBS = r"""
#define mc_add_descriptors(vkctx, shd, planes) (void)(vkctx)
#define mc_add_pack_descriptors(vkctx, shd) (void)(vkctx)
#define mc_init_pred_shader(vkctx, e, shd) 0
#define mc_bind_images(vkctx, exec, shd, cur, ref, shared, bars, count) \
    ((bars)[0] = *(count) = (shared), 0)
#define mc_pre_dispatch_barrier(s, exec, bars, count) (void)((bars)[0] + (count))
#define mc_pred_barrier(s, exec, fb) (void)(fb)
#define mc_post_dispatch_barrier(s, exec, fb) (void)(fb)
#define mc_reserve_scratch(s, nblocks) 0
#define mc_snapshot(s, mvx, mvy, sad, nblocks) (void)(mvx)
#define attach_motion(s, pending) 0
"""

# The denoise shader reads the grids at 6 and 7 when grid_cols is not 0.
DENOISE_STUBS = r"""
#define NO_GRIDS (-1)
#define BROKEN_GRIDS (-2)
static int got[QUEUE_MAX]; /* per output frame: the frame its grids were filled for */
static int nb_got;

static void denoise_cmd_dispatch(PelorusDenoiseVulkanContext *s, FFVkExecContext *exec, int width,
                                 int height) {
    const FFVkBuffer *mv = exec->bound[6], *conf = exec->bound[7];
    const int fits = s->opts.grid_cols == 4 && s->opts.grid_rows == 2 && s->opts.cell_w == 16 &&
                     s->opts.cell_h == 16 && mv->content == MV_GRID &&
                     conf->content == CONF_GRID && mv->frame == conf->frame;

    got[nb_got++] = !s->opts.grid_cols ? NO_GRIDS : fits ? mv->frame : BROKEN_GRIDS;
}

#define pelorus_mc_block_pitch(...) 0
#define denoise_parse_motion_grid(s, cur, w, h, mv, conf, gc, gr, pitch, cells) (void)(cells)
#define denoise_add_dep_frames(vkctx, exec, out, cur, prev, nb, next, bound, views) (*(views) = 0)
#define denoise_collect_barriers(vkctx, exec, out, cur, prev, nb, next, bound, bars, count) \
    (void)((bars)[0] = *(count) = 1)
#define denoise_pre_dispatch_barrier(vk, exec, buf, bars, count, meta) (void)(count)
#define denoise_post_dispatch_barrier(vk, exec, buf) (void)(vk)
#define attach_interop(s, out, acc) 0
"""

MAIN = r"""
static struct {
    PelorusMcVulkanContext mc;
    PelorusDenoiseVulkanContext dn;
    AVFilterContext mc_ctx, dn_ctx;
    AVFilterLink in, mid, out;
    AVFilterLink *mc_in[1], *mc_out[1], *dn_in[1], *dn_out[1];
    AVHWFramesContext frames;
} g;
static AVVkFrame surfaces[QUEUE_MAX];
static const AVFilter mc_filter = {"pelorus_mc_vulkan"};

static void graph_open(const char *name, int lookahead, int mc) {
    scenario = name;
    memset(&g, 0, sizeof(g));
    live_objects = live_pack_shaders = warnings = grid_fail_at = 0;
    fault = NO_FAULT;
    queue_head = queue_tail = queue_eof = mc_eof = out_status = out_wanted = in_asked = nb_out = nb_got = 0;
    g.frames.device_ref = av_buffer_create((uint8_t *)&graph_device, 0, NULL, NULL, 0);
    g.mc = (PelorusMcVulkanContext){.vkctx.mprops = 1, .shd_pack.is_pack = 1, .bsize = 16};
    g.mc.vkctx.frames = &g.frames;
    g.mc.vkctx.vkfn.CmdDispatch = cmd_dispatch;
    g.dn = (PelorusDenoiseVulkanContext){
        .initialized = 1, .mc = mc, .n_prev = 2, .lookahead = lookahead};
    g.mc_in[0] = &g.in;
    g.mc_out[0] = g.dn_in[0] = &g.mid;
    g.dn_out[0] = &g.out;
    g.mc_ctx = (AVFilterContext){&g.mc, g.mc_in, g.mc_out, &mc_filter};
    g.dn_ctx = (AVFilterContext){&g.dn, g.dn_in, g.dn_out, NULL};
    g.in = (AVFilterLink){NULL, &g.mc_ctx, 60, 31};
    g.mid = (AVFilterLink){&g.mc_ctx, &g.dn_ctx, 60, 31};
    g.out = (AVFilterLink){&g.dn_ctx, NULL, 60, 31};
    check("mc output configured", mc_config_output(&g.mid), 0);
    check("denoise output configured", pelorus_denoise_vulkan_config_output(&g.out), 0);
}

/* Send frame number index through mc. A repeated frame shares surface and pts. */
static int produce(int index, int repeated) {
    const AVFrame frame = {.data = {(uint8_t *)&surfaces[repeated ? 0 : index]},
                           .pts = repeated ? 7 : index, .width = 60, .height = 31};
    int err;

    producing = index;
    mc_input[0] = av_frame_clone(&frame);
    err = mc_vulkan_activate(&g.mc_ctx);
    producing = -1;
    return err;
}

static void consume(void) {
    for (int i = 0; i < QUEUE_MAX && queue_head < queue_tail; i++)
        check("denoise accepts the frame", denoise_vulkan_activate(&g.dn_ctx), 0);
}

/* The graph frees mc first, while the last denoise exec still holds its grids. */
static void graph_close(void) {
    mc_vulkan_uninit(&g.mc_ctx);
    denoise_vulkan_uninit(&g.dn_ctx);
    av_buffer_unref(&g.frames.device_ref);
    check("pack shaders left", live_pack_shaders, 0);
    check("allocations left", live_objects, 0);
}

/* End the stream. Output i must have its own grids, or none if its bit in bare is set. */
static void finish(int frames, unsigned bare) {
    char what[48];

    consume();
    queue_eof = 1;
    check("denoise ends the stream", denoise_vulkan_activate(&g.dn_ctx), 0);
    check("end of stream is forwarded", out_status, -1);
    check("frames out", nb_out, frames);
    check("frames denoised", nb_got, frames);
    for (int i = 0; i < nb_got; i++) {
        snprintf(what, sizeof(what), "grids of output %d", i);
        check(what, got[i], bare >> i & 1 ? NO_GRIDS : i);
    }
    graph_close();
}

/* Streams that must come out complete, whatever happens to the pack pass. */
static const struct Stream {
    const char *name;
    int stepwise, repeated, frames;
    enum Fault fault;
    int grid_fail_at;
    unsigned bare; /* expected: a bit per output without grids */
    int warnings;  /* expected: 100 per pack setup, 10 per grid allocation, 1 per denoise */
} streams[] = {
    {"distinct frames", 1, 0, 4, NO_FAULT, 0, 0, 0},
    {"repeated frame, one by one", 1, 1, 4, NO_FAULT, 0, 0, 0},
    {"repeated frame, queued", 0, 1, 4, NO_FAULT, 0, 0, 0},
    {"full ring drops the oldest", 0, 1, PEL_MC_HANDOFF_DEPTH + 4, NO_FAULT, 0, 0xF, 1},
    {"mv grid fails", 0, 1, 4, NO_FAULT, 1, 0x1, 11},
    {"confidence grid fails", 0, 1, 4, NO_FAULT, 2, 0x1, 11},
    {"later grid fails", 1, 0, 4, NO_FAULT, 3, 0x2, 11},
    {"every grid fails", 0, 0, 4, NO_FAULT, -1, 0xF, 11},
    {"mc option off", 0, 0, 4, MC_OPTION_OFF, 0, 0xF, 0},
    {"pack pool fails", 0, 0, 4, PACK_POOL, 0, 0xF, 101},
    {"pack load fails", 0, 0, 4, PACK_LOAD, 0, 0xF, 101},
    {"pack push constants fail", 0, 0, 4, PACK_PUSH, 0, 0xF, 101},
    {"pack link fails", 0, 0, 4, PACK_LINK, 0, 0xF, 101},
    {"pack register fails", 0, 0, 4, PACK_REGISTER, 0, 0xF, 101},
};

static void test_stream(const struct Stream *t, int lookahead) {
    const int on = !t->fault;

    graph_open(t->name, lookahead, t->fault != MC_OPTION_OFF);
    fault = t->fault;
    grid_fail_at = t->grid_fail_at;
    for (int i = 0; i < t->frames; i++) {
        check("mc status", produce(i, t->repeated), 0);
        if (t->stepwise)
            consume();
    }
    check("frames counted", (long)g.mc.handoff.out_seq, t->frames);
    check("handoff still on", g.mc.handoff.registered, on);
    check("handoff pool kept", g.mc.handoff.pool != NULL, on);
    check("pack shaders loaded", live_pack_shaders, on);
    finish(t->frames, t->bare);
    check("warnings", warnings, t->warnings);
}

/* Grids that denoise never asked for must not serve a repeat of their frame. The graph
 * then closes early: denoise still holds a frame, and the ring still holds grids. */
static void test_stranded_entry(void) {
    PelorusMcEntry entry = {0};

    graph_open("stranded entry", 1, 1);
    check("mc status", produce(0, 1), 0);
    check("mc status", produce(1, 1), 0);
    check("take", pel_mc_take(&g.mc.handoff, queue[1], 1, &entry), 1);
    check("taken grids", entry.mv->frame, 1);
    check("entries kept", g.mc.handoff.count, 0);
    check("discarded grids freed", g.mc.handoff.entries[0].mv == NULL, 1);
    pel_mc_entry_release(&entry);
    consume();
    check("mc status", produce(2, 1), 0);
    check("mc status", produce(3, 1), 0);
    for (; queue_head < queue_tail; queue_head++)
        av_frame_free(&queue[queue_head]);
    graph_close();
}

/* An input that mc refuses must not cost the frames submitted before it. A returned
 * error or an error status stops the reader before it sees them, so with frames held
 * mc sends them and succeeds. The error needs an output request and new input: within
 * the same push split can ask again, and fps can send a repeated frame. */
static void test_held_error(void) {
    out_wanted = 1;
    check("request without input", mc_vulkan_activate(&g.mc_ctx), 0);
    check("upstream asked", in_asked, 1);
    out_wanted = 0;
    check("input without request", produce(4, 0), FFERROR_NOT_READY);
    out_wanted = 1;
    check("request and input", mc_vulkan_activate(&g.mc_ctx), AVERROR(EIO));
    av_frame_free(&mc_input[0]);
    mc_eof = 1;
    check("request and end of input", mc_vulkan_activate(&g.mc_ctx), AVERROR(EIO));
    check("frames sent after", queue_tail, 3);
}

static void test_refused_input(const char *name, int depth) {
    const int held = depth > 1;

    graph_open(name, 0, 1);
    g.mc.meta = 1;
    g.mc.async_depth = depth;
    for (int i = 0; i < 3; i++)
        check("mc status", produce(i, 0), 0);
    check("frames sent before", queue_tail, held ? 0 : 3);
    fault = INPUT_REFUSED;
    out_wanted = 1; /* the output already waits; the held frames answer that request */
    for (int i = 1; held && i < 3; i++)
        mc_input[i] = av_frame_clone(&(AVFrame){.pts = 8 + i}); /* came in the same push */
    check("refusal returned", produce(3, 0), held ? 0 : AVERROR(EIO));
    check("frames sent", queue_tail, 3);
    for (int i = 0; i < queue_tail; i++)
        check("order", (long)queue[i]->pts, i);
    check("frames still held", g.mc.count, 0);
    check("output link status", out_status, 0);
    fault = NO_FAULT;
    check("inputs left", (long)ff_inlink_queued_frames(&g.in), 0);
    if (held)
        test_held_error();
    for (; queue_head < queue_tail; queue_head++)
        av_frame_free(&queue[queue_head]);
    graph_close();
}

int main(void) {
    signal(SIGSEGV, crashed);
    for (size_t i = 0; i < sizeof(streams) / sizeof(streams[0]); i++) {
        test_stream(&streams[i], 0);
        test_stream(&streams[i], 1);
    }
    test_stranded_entry();
    test_refused_input("refused input, nothing held", 1);
    test_refused_input("refused input, frames held", 4);
    if (!failures)
        puts("mc handoff fallback: all checks passed");
    return failures != 0;
}
"""

# Proves the strict flags bite: -Wall's -Wunused-variable inside extracted code.
PLANTED_WARNING = "\nstatic int planted_warning(void) { int unused_local; return 0; }\n"

# Planted defects: "the check that must fail | old ==> new", more edits indented.
# The first two are the defects found in the review of pull request 671.
MUTATIONS = r"""
full ring drops the oldest: grids of output | if (entry->seq == seq && entry->frame ==> if (entry->frame
    if (entry->seq > seq)\n            break; ==>
pack load fails: mc status | mc_init_handoff(ctx); ==> RET(mc_init_pack_shader(s));
later grid fails: grids of output 1 | s->opts.grid_cols = 0;\n    if (s->mc && ==> if (s->mc &&
mv grid fails: grids of output | if (entry->seq > seq)\n            break; ==>
stranded entry: taken grids | if (entry->seq == seq && entry->frame ==> if (entry->frame
frames counted | s->handoff.out_seq++; ==> (void)s;
grids of output | const uint64_t cur_seq = s->held_seq; ==> const uint64_t cur_seq = seq;
grids of output | s->held_seq = seq; ==>
grids of output | denoise_process_one(ctx, cur, s->held_seq, ==> denoise_process_one(ctx, cur, s->in_seq,
grids of output | denoise_run(ctx, out, cur, seq, ==> denoise_run(ctx, out, cur, 0,
grids of output | *mv = entry.mv; ==> *mv = entry.conf;
    *conf = entry.conf; ==> *conf = entry.mv;
grids of output | if (fb->entry.mv) {\n        err = mc_record_pack ==> if (!fb) {\n        err = mc_record_pack
mv grid fails: crash | if (fb->entry.mv) {\n        err = mc_record_pack ==> {\n        err = mc_record_pack
grids of output | (in->height + s->bsize - 1) / s->bsize ==> in->height / s->bsize
grids of output | 1 + (height - 1) / edge == gr ==> height / edge == gr
grids of output | entry->grid_cols = s->grid_cols; ==> entry->grid_cols = s->grid_rows;
grid holds every block | bytes = (size_t)nblocks * sizeof(uint32_t); ==> bytes = (size_t)nblocks;
pack pool fails: crash | s->handoff.registered = 0; ==>
pack load fails: pack shaders loaded | ff_vk_shader_free(vkctx, &s->shd_pack);\n    memset ==> (void)vkctx;\n    memset
pack load fails: handoff pool kept | pel_mc_handoff_uninit(&s->handoff);\n    s->handoff ==> s->handoff
allocations left | pel_mc_handoff_uninit(&s->handoff);\n    av_refstruct_pool_uninit ==> av_refstruct_pool_uninit
confidence grid fails: crash | pel_mc_entry_release(entry);\n    if (!s->warned ==> if (!s->warned
every grid fails: warnings | s->warned_pack_alloc = 1; ==>
full ring drops the oldest: allocations left | pel_mc_entry_release(&h->entries[slot]); ==>
crash | sizeof(FFVkBuffer), 0, allocator, ==> sizeof(FFVkBuffer), 0, NULL,
stranded entry: allocations left | i < PEL_MC_HANDOFF_DEPTH; i++ ==> i < h->count; i++
stranded entry: discarded grids freed | pel_mc_entry_release(entry);\n    }\n ==> }\n
pack load fails: pack shaders left | memset(&s->shd_pack, 0, sizeof(s->shd_pack)); ==>
allocations left | ff_vk_free_buf(opaque.nc, obj); ==> (void)opaque;
allocations left | pel_mc_allocator_free(opaque.nc); ==> (void)opaque;
allocations left | ff_vk_exec_move_dep_refstruct(vkctx, exec, mvbuf); ==> ff_vk_exec_add_dep_refstruct(vkctx, exec, *mvbuf);
allocations left | ff_vk_exec_move_dep_refstruct(vkctx, exec, confbuf); ==> ff_vk_exec_add_dep_refstruct(vkctx, exec, *confbuf);
allocations left | ff_vk_exec_move_dep_refstruct(vkctx, exec, buf); ==> ff_vk_exec_add_dep_refstruct(vkctx, exec, *buf);
crash | ff_vk_exec_move_dep_refstruct(vkctx, exec, mvbuf); ==> ff_vk_exec_move_dep_refstruct(vkctx, exec, mvbuf);\n    av_refstruct_unref(&mvbuf_vk);
crash | ff_vk_exec_move_dep_refstruct(vkctx, exec, buf); ==> *buf_out = *buf;\n    ff_vk_exec_move_dep_refstruct(vkctx, exec, buf);
crash | ff_vk_exec_add_dep_refstruct(&s->vkctx, exec, deps[i]); ==> ff_vk_exec_move_dep_refstruct(&s->vkctx, exec, &deps[i]);
crash | mc_add_exec_deps(s, exec, fb); ==>
stranded entry: crash | fb->entry.mv ? 7 : 5 ==> 5
grid allocator set up | allocator->vkfn = src->vkfn; ==>
grid freed with its device | h->allocator = allocator; ==> h->allocator = allocator;\n    av_buffer_unref(&allocator->device_ref);
allocations left | av_buffer_unref(&allocator->device_ref);\n    av_free(allocator); ==> av_buffer_unref(&allocator->device_ref);
stranded entry: allocations left | av_frame_free(&s->held); /* ==> /*
pack groups | (push[0] + shd->lg_size[0] - 1) / shd->lg_size[0] ==> push[0] / shd->lg_size[0] + 1
pack groups | (push[0] + shd->lg_size[0] - 1) / shd->lg_size[0] ==> push[0] / shd->lg_size[0]
pack constants | s->grid_rows, s->bsize}; ==> s->grid_rows, 0};
mc option off: handoff still on | if (s->mc && !strcmp ==> if (!strcmp
mc option off: pack shaders loaded | if (s->handoff.registered)\n        mc_init_handoff ==> mc_init_handoff
mv grid fails: warnings | "Grid allocation failed ==> "Pack setup failed
warnings | s->mv_fallbacks++ == 0 ==> s->mv_fallbacks++ < 99
frames held: refusal returned | return mc_drop_input(ctx, &in, ret); ==> { av_frame_free(&in); return ret; }
frames held: frames sent | s->input_err = err;\n    return mc_finish_ready(ctx, 1); ==> s->input_err = err;\n    return 0;
nothing held: refusal returned | if (!s->count)\n        return err; ==> if (!s->count)\n        return 0;
frames held: output link status | s->input_err = err; ==> s->input_err = err;\n    ff_outlink_set_status(ctx->outputs[0], err, 0);
frames held: request and input | s->input_err = err; ==>
frames held: input without request | if (ff_outlink_frame_wanted(outlink) &&\n            (ff_inlink ==> if ((ff_inlink
frames held: request without input | if (ff_outlink_frame_wanted(outlink) && ==> if (ff_outlink_frame_wanted(outlink) ||
frames held: request and input | (ff_inlink_queued_frames(inlink) || ==> (
frames held: request and end of input | (ff_inlink_queued_frames(inlink) ||\n             ff_inlink_acknowledge_status(inlink, &status, &pts)) ==> ff_inlink_queued_frames(inlink)
frames held: upstream asked | FF_FILTER_FORWARD_WANTED(outlink, inlink);\n        return FFERROR_NOT_READY; ==> return 0;
frames held: inputs left | i < queued && ==> i < queued && !queued &&
frames held: inputs left | i < queued && ==> i < queued && i < 1 &&
allocations left | av_frame_free(in);\n    if (!s->count) ==> if (!s->count)
"""


def extract_struct(source: str, name: str) -> str:
    """Return the one ``typedef struct name { ... } name;`` block of a source."""
    pattern = rf"^typedef struct {name} \{{\n.*?^\}} {name};\n"
    blocks = re.findall(pattern, source, re.M | re.S)
    if len(blocks) != 1:
        raise ValueError(f"typedef struct {name}: {len(blocks)} definitions, want 1")
    return blocks[0]


def extract_chunk() -> str:
    """Join the shipped ring, mc and denoise code with the stubs it calls."""
    ring, mc, denoise = ((FILES / n).read_text("utf-8") for n in (RING, MC, DENOISE))
    limits = "".join([mc, denoise, *(path.read_text("utf-8") for path in LIMITS)])
    parts = re.findall(rf"^#define {DEFINES} .*\n", limits, re.M)
    parts.append(re.sub(r'^#include "libavutil/.*\n', "", ring, flags=re.M))
    parts += [extract_struct(mc, name) for name in MC_STRUCTS]
    parts.append(MC_STUBS)
    parts += [harness.extract_function(mc, name, label=MC) for name in MC_FUNCTIONS]
    parts += [extract_struct(denoise, name) for name in DENOISE_STRUCTS]
    parts.append(DENOISE_STUBS)
    parts += [
        harness.extract_function(denoise, name, label=DENOISE)
        for name in DENOISE_FUNCTIONS
    ]
    chunk = "\n".join(parts)
    # The shims never look at a Vulkan flag, so any distinct values do.
    return f"enum {{ {', '.join(sorted(set(re.findall(r'VK_[A-Z0-9_]+', chunk))))} }};\n{chunk}"


def build_and_run(cc: list[str], chunk: str) -> tuple[int, str]:
    """Compile the chunk between shims and scenarios, then run it."""
    # The shims keep FFmpeg's parameter lists; most of them ignore some.
    code = INCLUDES + harness.EXPECT_C + SHIMS + chunk + MAIN
    return harness.build_and_run(code, cc, "mc-handoff-", ("-Wno-unused-parameter",))


def mutants(chunk: str) -> list[tuple[str, str, str]]:
    """List each defect with its check and chunk; an edit must match exactly once."""
    planted: list[tuple[str, str, str]] = []
    for line in MUTATIONS.strip().splitlines():
        edit = line.strip()
        if not line.startswith(" "):
            want, edit = line.split(" | ")
            planted.append((line, want, chunk))
        old, new = (part.strip() for part in edit.replace(r"\n", "\n").split(" ==>"))
        name, want, code = planted.pop()
        if code.count(old) != 1:
            raise ValueError(f"mutation '{name}' does not apply (stale)")
        planted.append((name, want, code.replace(old, new)))
    return planted


def self_test(cc: list[str], chunk: str) -> str:
    """Require the named check to reject every planted defect; return the summary."""
    if build_and_run(cc, chunk + PLANTED_WARNING)[0] != 2:
        raise ValueError("a planted warning did not fail the strict build")
    planted = mutants(chunk)
    for name, want, mutant in planted:
        status, output = build_and_run(cc, mutant)
        if status != 1 or not re.search(f"^FAIL .*{re.escape(want)}", output, re.M):
            raise ValueError(f"mutation '{name}' got status {status}\n{output}")
    return f"self-test: {len(planted)} mutations rejected, planted warning refused"


def main() -> int:
    """Run the scenarios on the shipped code, then the planted defects."""
    parser = harness.make_parser(__doc__.splitlines()[0], self_test=True)
    args = parser.parse_args()
    try:
        chunk = extract_chunk()
        status, output = build_and_run(args.cc, chunk)
        print(output, end="")
        if status != 0:
            raise ValueError(f"harness {'build' if status == 2 else 'run'} failed")
        if args.self_test:
            print(self_test(args.cc, chunk))
    except (OSError, ValueError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
