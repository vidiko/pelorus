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

#ifndef AVFILTER_PELORUS_MC_HANDOFF_H
#define AVFILTER_PELORUS_MC_HANDOFF_H

#include "libavutil/buffer.h"
#include "libavutil/frame.h"
#include "libavutil/mem.h"
#include "libavutil/refstruct.h"
#include "libavutil/vulkan.h"

#define PEL_MC_HANDOFF_DEPTH 16

typedef struct PelorusMcEntry {
    uint64_t seq;
    const AVVkFrame *frame;
    int64_t pts;
    FFVkBuffer *mv;
    FFVkBuffer *conf;
    int grid_cols;
    int grid_rows;
    int bsize;
} PelorusMcEntry;

/* Direct neighbours run serially in the filter graph. Only mc owns the ring.
 * Registration in config_output precedes the first frame. Mc's output and
 * denoise's input are the same FIFO link, so out_seq and in_seq start at
 * zero and count every frame, even when no entry is pushed. Lookahead
 * keeps the sequence with the held frame even if the next frame shares
 * its AVVkFrame and PTS.
 *
 * FFmpeg n9.1 libavutil/vulkan.c ff_vk_exec_add_dep_frame records waits at
 * sem_value and signals at sem_value + 1 for each image.
 * ff_vk_exec_submit submits both and advances sem_value.
 * mc binds the input before the search and signals after compute, including
 * pack. Denoise binds that same frame as cur and waits before compute, so
 * both SSBOs are visible without a host wait, even across compute queues.
 * The buffers use VK_SHARING_MODE_EXCLUSIVE (ff_vk_create_buf). Registration
 * requires the same queue family, so no ownership transfer is needed. */
typedef struct PelorusMcHandoff {
    uint64_t out_seq;
    int queue_family;
    int registered;
    int head;
    int count;
    PelorusMcEntry entries[PEL_MC_HANDOFF_DEPTH];
    AVRefStructPool *pool;
    FFVulkanContext *allocator; /* borrowed from pool while mc is alive */
} PelorusMcHandoff;

typedef struct PelorusMcPrefix {
    FFVulkanContext vkctx;
    PelorusMcHandoff handoff;
} PelorusMcPrefix;

/* The graph may free mc before denoise drops its last exec dependencies
 * (avfiltergraph.c:119-138). The usual pool stores the filter as the entry
 * free callback's opaque (ff_vk_get_pooled_buffer). Give both outputs one
 * private AVRefStructPool of FFVkBuffer with its own zeroed FFVulkanContext
 * instead; entries are refstructs, so exec deps hold them directly. For unmapped DEVICE_LOCAL
 * storage ff_vk_create_buf/ff_vk_alloc_mem need only logging, vkfn, hwctx
 * and mprops. The frames device ref pins hwctx and its allocation callbacks.
 * No frame, property chains or filter pointers are borrowed. refstruct.c
 * frees the pool opaque after every entry, whichever filter drains its execs
 * last. */
static inline void pel_mc_allocator_free(void *opaque)
{
    FFVulkanContext *allocator = opaque;

    av_buffer_unref(&allocator->device_ref);
    av_free(allocator);
}

static inline void pel_mc_buffer_free(AVRefStructOpaque opaque, void *obj)
{
    ff_vk_free_buf(opaque.nc, obj);
}

static inline void pel_mc_pool_free(AVRefStructOpaque opaque)
{
    pel_mc_allocator_free(opaque.nc);
}

static inline int pel_mc_pool_init(PelorusMcHandoff *h, const FFVulkanContext *src)
{
    FFVulkanContext *allocator;

    if (h->pool)
        return 0; /* Retrying shader initialization after pool creation. */
    allocator = av_mallocz(sizeof(*allocator));
    if (!allocator)
        return AVERROR(ENOMEM);
    allocator->device_ref = av_buffer_ref(src->frames->device_ref);
    if (!allocator->device_ref) {
        av_free(allocator);
        return AVERROR(ENOMEM);
    }
    allocator->class = src->class;
    allocator->device = (AVHWDeviceContext *)allocator->device_ref->data;
    allocator->hwctx = allocator->device->hwctx;
    allocator->vkfn = src->vkfn;
    allocator->mprops = src->mprops;
    h->pool = av_refstruct_pool_alloc_ext(sizeof(FFVkBuffer), 0, allocator, NULL, NULL,
                                          pel_mc_buffer_free, pel_mc_pool_free);
    if (!h->pool) {
        pel_mc_allocator_free(allocator);
        return AVERROR(ENOMEM);
    }
    h->allocator = allocator;
    return 0;
}

static inline int pel_mc_get_buffer(PelorusMcHandoff *h, FFVkBuffer **buf, size_t bytes)
{
    /* The pre-created pool supplies the wrapper. FFmpeg handles growth and
     * propagates creation failures using the same independent allocator. */
    return ff_vk_get_pooled_buffer(h->allocator, &h->pool, buf, VK_BUFFER_USAGE_STORAGE_BUFFER_BIT,
                                   NULL, bytes, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
}

static inline void pel_mc_entry_release(PelorusMcEntry *entry)
{
    av_refstruct_unref(&entry->mv);
    av_refstruct_unref(&entry->conf);
}

static inline void pel_mc_push(PelorusMcHandoff *h, PelorusMcEntry *entry)
{
    int slot = (h->head + h->count) % PEL_MC_HANDOFF_DEPTH;

    if (h->count == PEL_MC_HANDOFF_DEPTH) {
        pel_mc_entry_release(&h->entries[slot]);
        h->head = (h->head + 1) % PEL_MC_HANDOFF_DEPTH;
    } else {
        h->count++;
    }
    entry->seq = h->out_seq;
    h->entries[slot] = *entry;
    *entry = (PelorusMcEntry){0};
}

static inline int pel_mc_take(PelorusMcHandoff *h, const AVFrame *cur, uint64_t seq,
                              PelorusMcEntry *out)
{
    /* Denoise processes frames in order. Discard stranded entries and stop
     * at the first future frame, leaving the rest of the FIFO untouched. */
    for (int i = 0; i < PEL_MC_HANDOFF_DEPTH && h->count; i++) {
        PelorusMcEntry *entry = &h->entries[h->head];

        if (entry->seq > seq)
            break;
        h->head = (h->head + 1) % PEL_MC_HANDOFF_DEPTH;
        h->count--;
        if (entry->seq == seq && entry->frame == (const AVVkFrame *)cur->data[0] &&
            entry->pts == cur->pts) {
            *out = *entry;
            *entry = (PelorusMcEntry){0};
            return 1;
        }
        pel_mc_entry_release(entry);
    }
    return 0;
}

static inline void pel_mc_handoff_uninit(PelorusMcHandoff *h)
{
    for (int i = 0; i < PEL_MC_HANDOFF_DEPTH; i++)
        pel_mc_entry_release(&h->entries[i]);
    av_refstruct_pool_uninit(&h->pool);
    h->allocator = NULL;
}

#endif /* AVFILTER_PELORUS_MC_HANDOFF_H */
