#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Run the mc to denoise motion handoff on the host with injected faults.

``pelorus_mc_vulkan`` hands its motion grids to a direct
``pelorus_denoise_vulkan`` neighbour through a small ring (ADR-0260). The
filters only compile inside an FFmpeg build. This test extracts the shipped
ring header, the mc functions that fill it and denoise's frame scheduling,
compiles them against small FFmpeg shims and checks two contracts:

* Binding: each frame gets the grids of its own occurrence on the link, also
  when neighbours share one AVVkFrame and pts, with and without lookahead.
* Fallback: a failure of the optional pack pass (setup or grid allocation)
  never fails or drops a frame. Denoise gets no grids for it, and the
  sequence numbers of later frames stay aligned.

A failed block search still fails the frame, a full ring drops its oldest
grids, and no buffer or frame leaks.

The extracted code compiles with ``-Wall -Wextra -Werror``. ``--self-test``
plants one defect per rule, both defects found in the review of pull request
671 included, and requires the harness to reject every one.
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
MC_STRUCTS = ("PelorusMcPush", "PelorusMcVulkanContext", "PelorusMcFrameBufs")
MC_FUNCTIONS = (
    "mc_init_pack_shader mc_init_handoff init_filter mc_prepare_entry "
    "mc_dispatch mc_prepare_frame mc_run mc_vulkan_filter_frame"
).split()
ACTIVATE = "denoise_vulkan_activate"
# python3 -I drops the script directory from sys.path: load the sibling by path.
_SPEC = importlib.util.spec_from_file_location(
    "patch_harness", pathlib.Path(__file__).with_name("patch_harness.py")
)
harness = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(harness)

SHIMS = r"""
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define av_cold
#define AVERROR(e) (-(e))
#define EIO 5
#define ENOMEM 12
#define EINVAL 22
#define FFERROR_NOT_READY (-1000)
#define AV_LOG_ERROR 16
#define AV_LOG_WARNING 24
#define av_err2str(e) ((void)(e), "error")
#define RET(x) do { if ((err = (x)) < 0) goto fail; } while (0)
#define SPEC_LIST_CREATE(name, count, size)
#define SPEC_LIST_ADD(name, id, bits, val)
#define PEL_MC_PRED_MAX_BLOCKS (1 << 26)

/* Injected faults, and what the harness counts. */
enum PackStep { STEP_NONE, STEP_POOL, STEP_LOAD, STEP_PUSH, STEP_LINK, STEP_REGISTER };
static int pack_fail_step;  /* enum PackStep: this pack setup step fails */
static int search_fail;     /* the block-search shader does not link */
static int grid_fail_at;    /* the n-th grid allocation from now on fails; -1: all of them */
static int attach_fail;     /* attaching the side data fails */
static int producing;       /* index of the frame mc works on */
static int live_objects, live_pack_shaders, warnings;

#define av_log(ctx, level, ...) ((void)(ctx), warnings += (level) == AV_LOG_WARNING)

#define av_mallocz(size) calloc(1, size)
#define av_free free

/* libavutil/buffer.h. No code under test holds two references to one grid, so
 * a reference owns its data; the device reference has nothing to free. */
typedef void FreeCallback(void *opaque, uint8_t *data);
typedef struct AVBufferRef {
    uint8_t *data;
    FreeCallback *free_cb;
    void *opaque;
} AVBufferRef;
typedef AVBufferRef *AllocCallback(void *opaque, size_t size);
typedef struct AVBufferPool {
    size_t size;
    void *opaque;
    AllocCallback *alloc;
    void (*pool_free)(void *opaque);
} AVBufferPool;

static AVBufferRef *av_buffer_create(uint8_t *data, size_t size, FreeCallback *free_cb,
                                     void *opaque, int flags) {
    AVBufferRef *ref = av_mallocz(sizeof(*ref));

    *ref = (AVBufferRef){data, free_cb, opaque};
    live_objects++;
    return ref;
}

#define av_buffer_ref(src) av_buffer_create((src)->data, 0, (src)->free_cb, (src)->opaque, 0)

static void av_buffer_unref(AVBufferRef **ref) {
    if (!*ref)
        return;
    if ((*ref)->free_cb)
        (*ref)->free_cb((*ref)->opaque, (*ref)->data);
    free(*ref);
    *ref = NULL;
    live_objects--;
}

static AVBufferPool *av_buffer_pool_init2(size_t size, void *opaque, AllocCallback *alloc,
                                          void (*pool_free)(void *opaque)) {
    AVBufferPool *pool;

    if (pack_fail_step == STEP_POOL)
        return NULL;
    pool = av_mallocz(sizeof(*pool));
    *pool = (AVBufferPool){size, opaque, alloc, pool_free};
    live_objects++;
    return pool;
}

static void av_buffer_pool_uninit(AVBufferPool **pool) {
    if (*pool)
        (*pool)->pool_free((*pool)->opaque);
    live_objects -= *pool != NULL;
    free(*pool);
    *pool = NULL;
}

/* libavutil/frame.h */
typedef struct AVFrame {
    uint8_t *data[8];
    int64_t pts;
    int width, height;
} AVFrame;

static AVFrame *av_frame_clone(const AVFrame *src) {
    AVFrame *frame = av_mallocz(sizeof(*frame));

    *frame = *src;
    live_objects++;
    return frame;
}

static void av_frame_free(AVFrame **frame) {
    live_objects -= *frame != NULL;
    free(*frame);
    *frame = NULL;
}

/* libavutil/vulkan.h */
typedef int AVVkFrame, AVVulkanDeviceQueueFamily, FFVkExecPool, FFVkExecContext;
typedef struct AVHWDeviceContext { void *hwctx; } AVHWDeviceContext;
typedef struct AVHWFramesContext { AVBufferRef *device_ref; } AVHWFramesContext;
typedef struct FFVulkanContext {
    const void *class, *hwctx;
    AVHWDeviceContext *device;
    AVBufferRef *device_ref;
    AVHWFramesContext *frames;
    int vkfn, mprops, input_format;
} FFVulkanContext;
typedef struct FFVkBuffer { int frame; } FFVkBuffer; /* index of the frame it was filled for */
typedef struct FFVulkanShader { int is_pack, loaded; } FFVulkanShader;

static int shader_step(const FFVulkanShader *shd, int step) {
    if (!shd->is_pack)
        return step == STEP_LINK && search_fail ? AVERROR(EIO) : 0;
    return pack_fail_step == step ? AVERROR(EIO) : 0;
}

static int shader_load(FFVulkanShader *shd) {
    shd->loaded = 1;
    live_pack_shaders += shd->is_pack;
    return shader_step(shd, STEP_LOAD);
}

static void ff_vk_shader_free(FFVulkanContext *s, FFVulkanShader *shd) {
    live_pack_shaders -= shd->is_pack && shd->loaded;
    shd->loaded = 0;
}

#define ff_vk_shader_load(shd, ...) shader_load(shd)
#define ff_vk_shader_add_push_const(shd, offset, size, stage) shader_step(shd, STEP_PUSH)
#define ff_vk_shader_link(s, shd, spirv, len, entry) shader_step(shd, STEP_LINK)
#define ff_vk_shader_register_exec(s, e, shd) shader_step(shd, STEP_REGISTER)
static void ff_vk_free_buf(FFVulkanContext *s, FFVkBuffer *buf) {}

#define ff_vk_get_pooled_buffer(ctx, pool, buf, ...) grid_alloc(ctx, pool, buf)
static int grid_alloc(FFVulkanContext *ctx, AVBufferPool **pool, AVBufferRef **buf) {
    if (grid_fail_at < 0 || (grid_fail_at && !--grid_fail_at))
        return AVERROR(ENOMEM);
    if (!ctx || !*pool)
        exit(puts("FAIL grid requested without a pool") < 0 ? 2 : 1);
    *buf = (*pool)->alloc((*pool)->opaque, (*pool)->size);
    ((FFVkBuffer *)(*buf)->data)->frame = producing;
    return 0;
}

static FFVkExecContext exec_context;
#define ff_vk_exec_get(s, pool) (&exec_context)
#define ff_vk_exec_start(s, e) ((void)(s), 0)
#define ff_vk_exec_submit(s, e) 0
#define ff_vk_exec_wait(s, e) (void)(e)
#define ff_vk_exec_discard_deps(s, e) (void)(e)

/* libavfilter: the link from mc to denoise is a plain queue. */
typedef struct AVFilterContext AVFilterContext;
typedef struct AVFilterLink { AVFilterContext *dst; } AVFilterLink;
struct AVFilterContext {
    void *priv;
    AVFilterLink **inputs, **outputs;
};
#define QUEUE_MAX 64
static AVFrame *queue[QUEUE_MAX];
static int queue_head, queue_tail, queue_eof, out_status;

static int ff_filter_frame(AVFilterLink *link, AVFrame *frame) {
    queue[queue_tail++] = frame;
    return 0;
}

static int ff_inlink_consume_frame(AVFilterLink *link, AVFrame **frame) {
    if (queue_head == queue_tail)
        return 0;
    *frame = queue[queue_head++];
    return 1;
}

static int ff_inlink_acknowledge_status(AVFilterLink *link, int *status, int64_t *pts) {
    *status = -1;
    *pts = 0;
    return queue_eof;
}

static void ff_outlink_set_status(AVFilterLink *link, int status, int64_t pts) { out_status = 1; }
#define ff_filter_set_ready(ctx, priority) (void)(ctx)
#define pel_vk_refuse_interlaced(ctx, frame) 0
#define pel_vk_sample_scale(format) ((void)(format), 1.0f)
#define av_pix_fmt_count_planes(format) 1
#define FF_FILTER_FORWARD_STATUS_BACK(outlink, inlink) (void)(outlink)
#define FF_FILTER_FORWARD_WANTED(outlink, inlink) (void)(outlink)
"""

# mc's own helpers that touch only the GPU or the side data path.
MC_STUBS = r"""
#define mc_add_descriptors(vkctx, shd, planes) (void)(vkctx)
#define mc_add_pack_descriptors(vkctx, shd) (void)(vkctx)
#define mc_init_pred_shader(vkctx, e, shd) 0
#define mc_ensure_predictor_state(s, nblocks) 0
#define mc_reserve_scratch(s, nblocks) 0
#define mc_alloc_dispatch_buffers(s, nblocks, mvx, mvy, sad) 0
#define mc_record(s, exec, cur, ref, fb, pc, nblocks) 0
#define mc_snapshot(s, mvx, mvy, sad, nblocks) (void)(s)
#define attach_motion(s, frame, mvx, mvy, sad, nblocks) (attach_fail ? AVERROR(ENOMEM) : 0)
"""

# The fields denoise_vulkan_activate() schedules with. The processing stub
# takes the grids the way the shipped denoise_process_one() does.
DENOISE_STUBS = r"""
typedef struct PelorusDenoiseVulkanContext {
    int lookahead;
    AVFrame *held;
    uint64_t held_seq, in_seq;
    PelorusMcHandoff *handoff;
} PelorusDenoiseVulkanContext;

#define NO_GRIDS (-1)
#define BROKEN_GRIDS (-2)
static int got[QUEUE_MAX]; /* per output frame: the frame its grids were filled for */
static int nb_got;

#define filled_for(grid) ((grid) ? ((const FFVkBuffer *)(grid)->data)->frame : BROKEN_GRIDS)

static int denoise_process_one(AVFilterContext *ctx, AVFrame *cur, uint64_t seq, AVFrame *next) {
    PelorusDenoiseVulkanContext *s = ctx->priv;
    PelorusMcEntry entry = {0};

    got[nb_got] = NO_GRIDS;
    if (pel_mc_take(s->handoff, cur, seq, &entry))
        got[nb_got] = filled_for(entry.mv) == filled_for(entry.conf) ? filled_for(entry.mv)
                                                                     : BROKEN_GRIDS;
    nb_got++;
    pel_mc_entry_release(&entry);
    av_frame_free(&cur);
    return 0;
}
"""

MAIN = r"""
static struct {
    PelorusMcVulkanContext mc;
    PelorusDenoiseVulkanContext dn;
    AVFilterContext mc_ctx, dn_ctx;
    AVFilterLink in, mid, out;
    AVFilterLink *mc_out[1], *dn_in[1], *dn_out[1];
    AVHWFramesContext frames;
    AVHWDeviceContext device;
} g;
static const char *scenario;
static AVVkFrame surfaces[QUEUE_MAX];
static int32_t scratch[1024];

static void check(const char *what, long value, long want) {
    char name[160];

    snprintf(name, sizeof(name), "%s: %s", scenario, what);
    expect(name, value, want);
}

static void graph_open(const char *name, int registered, int lookahead) {
    scenario = name;
    memset(&g, 0, sizeof(g));
    live_objects = live_pack_shaders = warnings = 0;
    pack_fail_step = search_fail = grid_fail_at = attach_fail = 0;
    queue_head = queue_tail = queue_eof = out_status = nb_got = 0;
    g.frames.device_ref = av_buffer_create((uint8_t *)&g.device, 0, NULL, NULL, 0);
    g.mc.shd_pack.is_pack = 1;
    g.mc.vkctx.frames = &g.frames;
    g.mc.bsize = 16;
    g.mc.mv_host = scratch;
    g.mc.handoff.registered = registered;
    g.dn.lookahead = lookahead;
    g.dn.handoff = &g.mc.handoff;
    g.mc_out[0] = g.dn_in[0] = &g.mid;
    g.dn_out[0] = &g.out;
    g.mc_ctx = (AVFilterContext){&g.mc, NULL, g.mc_out};
    g.dn_ctx = (AVFilterContext){&g.dn, g.dn_in, g.dn_out};
    g.in.dst = &g.mc_ctx;
}

/* Send frame number index through mc. A repeated frame shares surface and pts. */
static int produce(int index, int repeated) {
    const AVFrame frame = {.data = {(uint8_t *)&surfaces[repeated ? 0 : index]},
                           .pts = repeated ? 7 : index, .width = 64, .height = 32};

    producing = index;
    return mc_vulkan_filter_frame(&g.in, av_frame_clone(&frame));
}

static void consume(void) {
    for (int i = 0; i < QUEUE_MAX && queue_head < queue_tail; i++)
        check("denoise accepts the frame", denoise_vulkan_activate(&g.dn_ctx), 0);
}

/* End the stream. Output i must have its own grids, the first ones none. */
static void finish(int frames, int without_grids) {
    char what[48];

    consume();
    queue_eof = 1;
    check("denoise ends the stream", denoise_vulkan_activate(&g.dn_ctx), 0);
    check("end of stream is forwarded", out_status, 1);
    check("frames out", nb_got, frames);
    for (int i = 0; i < nb_got; i++) {
        snprintf(what, sizeof(what), "grids of output %d", i);
        check(what, got[i], i < without_grids ? NO_GRIDS : i);
    }
}

static void graph_close(void) {
    av_frame_free(&g.mc.prev);
    pel_mc_handoff_uninit(&g.mc.handoff);
    av_buffer_unref(&g.frames.device_ref);
    check("buffers, pools and frames left", live_objects, 0);
}

/* Streams that must come out complete, whatever happens to the pack pass. */
static const struct Stream {
    const char *name;
    int stepwise, repeated, unregistered, frames;
    int fail_step, grid_fail_at; /* injected faults */
    int without_grids, warnings; /* expected */
} streams[] = {
    {"distinct frames", 1, 0, 0, 4, 0, 0, 0, 0},
    {"repeated frame, one by one", 1, 1, 0, 4, 0, 0, 0, 0},
    {"repeated frame, queued", 0, 1, 0, 4, 0, 0, 0, 0},
    {"full ring drops the oldest", 0, 1, 0, PEL_MC_HANDOFF_DEPTH + 4, 0, 0, 4, 0},
    {"no direct denoise", 0, 0, 1, 4, STEP_LOAD, 0, 4, 0},
    {"mv grid fails", 0, 1, 0, 4, 0, 1, 1, 1},
    {"confidence grid fails", 0, 1, 0, 4, 0, 2, 1, 1},
    {"every grid fails", 0, 0, 0, 4, 0, -1, 4, 1},
    {"pack pool fails", 0, 0, 0, 4, STEP_POOL, 0, 4, 1},
    {"pack load fails", 0, 0, 0, 4, STEP_LOAD, 0, 4, 1},
    {"pack push constants fail", 0, 0, 0, 4, STEP_PUSH, 0, 4, 1},
    {"pack link fails", 0, 0, 0, 4, STEP_LINK, 0, 4, 1},
    {"pack register fails", 0, 0, 0, 4, STEP_REGISTER, 0, 4, 1},
};

static void test_stream(const struct Stream *t, int lookahead) {
    const int on = !t->unregistered && !t->fail_step;

    graph_open(t->name, !t->unregistered, lookahead);
    pack_fail_step = t->fail_step;
    grid_fail_at = t->grid_fail_at;
    for (int i = 0; i < t->frames; i++) {
        check("mc status", produce(i, t->repeated), 0);
        if (t->stepwise)
            consume();
    }
    check("frames counted", (long)g.mc.handoff.out_seq, t->frames);
    check("handoff still on", g.mc.handoff.registered, on);
    check("pack shaders loaded", live_pack_shaders, on);
    finish(t->frames, t->without_grids);
    check("warnings", warnings, t->warnings);
    graph_close();
}

/* Negative: a frame that mc must fail is not sent and takes no number. */
static void test_mc_failures(void) {
    graph_open("search shader fails", 1, 0);
    search_fail = 1;
    check("mc status", produce(0, 0), AVERROR(EIO));
    check("frames sent", queue_tail, 0);
    check("frames counted", (long)g.mc.handoff.out_seq, 0);
    graph_close();

    graph_open("side data fails", 1, 0);
    g.mc.meta = 1;
    attach_fail = 1;
    check("mc status", produce(9, 1), AVERROR(ENOMEM));
    check("grids kept", g.mc.handoff.count, 0);
    attach_fail = 0;
    check("next mc status", produce(0, 1), 0);
    finish(1, 0);
    graph_close();
}

/* Denoise never asked for frame 0: its grids must not serve the repeat. */
static void test_stranded_entry(void) {
    PelorusMcEntry entry = {0};

    graph_open("stranded entry", 1, 0);
    check("mc status", produce(0, 1), 0);
    check("mc status", produce(1, 1), 0);
    check("take", pel_mc_take(&g.mc.handoff, queue[1], 1, &entry), 1);
    check("taken grids", filled_for(entry.mv), 1);
    check("entries kept", g.mc.handoff.count, 0);
    pel_mc_entry_release(&entry);
    av_frame_free(&queue[0]);
    av_frame_free(&queue[1]);
    graph_close();
}

int main(void) {
    for (size_t i = 0; i < sizeof(streams) / sizeof(streams[0]); i++) {
        test_stream(&streams[i], 0);
        test_stream(&streams[i], 1);
    }
    test_mc_failures();
    test_stranded_entry();
    if (!failures)
        puts("mc handoff fallback: all checks passed");
    return failures != 0;
}
"""

# Proves the strict flags bite: -Wall's -Wunused-variable inside extracted code.
PLANTED_WARNING = "\nstatic int planted_warning(void) { int unused_local; return 0; }\n"

# Planted defects: a name, then its indented edits, each "old ==> new".
MUTATIONS = r"""
grids matched by surface and pts only (PR 671)
    if (entry->seq > seq)\n            break; ==>
    if (entry->seq == seq && entry->frame ==> if (entry->frame
a pack setup error fails the frame (PR 671)
    registered)\n        mc_init_handoff(ctx); ==> registered)\n        RET(mc_init_pack_shader(s));
a later frame's entry is discarded
    if (entry->seq > seq)\n            break; ==>
a stranded entry serves the repeat
    if (entry->seq == seq && entry->frame ==> if (entry->frame
mc does not count its output
    s->handoff.out_seq++; ==> (void)s;
denoise asks with the newest number
    denoise_process_one(ctx, cur, cur_seq, in) ==> denoise_process_one(ctx, cur, seq, in)
    const uint64_t cur_seq = s->held_seq; ==>
denoise forgets the held number
    s->held_seq = seq; ==>
handoff stays on after a setup error
    s->handoff.registered = 0; ==>
a failed pack shader is not freed
    ff_vk_shader_free(vkctx, &s->shd_pack); ==> (void)vkctx;
the mv grid is kept without its confidence
    pel_mc_entry_release(entry);\n    if (!s->warned_pack_alloc) ==> if (!s->warned_pack_alloc)
a warning on every frame
    s->warned_pack_alloc = 1; ==>
a failed frame publishes its grids
    if (err < 0)\n        pel_mc_entry_release(&fb.entry);\n    else if (fb.entry.mv) ==> if (fb.entry.mv)
a full ring leaks the oldest grids
    pel_mc_entry_release(&h->entries[slot]); ==>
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
    parts = [re.sub(r'^#include "libavutil/.*\n', "", ring, flags=re.M)]
    parts += [extract_struct(mc, name) for name in MC_STRUCTS]
    parts.append(MC_STUBS)
    parts += [harness.extract_function(mc, name, label=MC) for name in MC_FUNCTIONS]
    parts.append(DENOISE_STUBS)
    parts.append(harness.extract_function(denoise, ACTIVATE, label=DENOISE))
    return "\n".join(parts)


def build_and_run(cc: list[str], chunk: str) -> tuple[int, str]:
    """Compile the chunk between shims and scenarios, then run it."""
    # The shims keep FFmpeg's parameter lists; most of them ignore some.
    code = SHIMS + chunk + harness.EXPECT_C + MAIN
    return harness.build_and_run(code, cc, "mc-handoff-", ("-Wno-unused-parameter",))


def mutants(chunk: str) -> dict[str, str]:
    """Return the chunk with each planted defect; an edit must match exactly once."""
    planted = {}
    for line in MUTATIONS.strip().splitlines():
        if not line.startswith(" "):
            name, planted[line] = line, chunk
            continue
        old, new = line.replace(r"\n", "\n").split(" ==>")
        if planted[name].count(old.strip()) != 1:
            raise ValueError(f"mutation '{name}' does not apply (stale)")
        planted[name] = planted[name].replace(old.strip(), new.strip())
    return planted


def self_test(cc: list[str], chunk: str) -> str:
    """Require a rejection of every planted defect; return the summary."""
    if build_and_run(cc, chunk + PLANTED_WARNING)[0] != 2:
        raise ValueError("a planted warning did not fail the strict build")
    planted = mutants(chunk)
    for name, mutant in planted.items():
        status, output = build_and_run(cc, mutant)
        if status != 1 or "FAIL " not in output:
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
