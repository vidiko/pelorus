<!-- markdownlint-disable MD013 MD060 -->
# Encoder telemetry (interop ABI 1.4)

> [!IMPORTANT]
> **Status: the layout, input contract, checks, x264 stats adapter, x265 CSV adapter, SVT-AV1
> stat-file adapter, VVenC log adapter, FFmpeg quality-stats adapter and libaom
> C-value adapter are implemented.** The section arrived with `PELORUS_ABI_MINOR` 4 in
> [`interop.h`](../../libpelorus/include/pelorus/interop.h)
> ([ADR-0174](../adr/0174-encoder-telemetry-abi-1-4.md), issue #86). The
> section, `pelorus/telemetry.h`, the registry and the parity check ship now.
> Hardware feedback, raw AV1/VP9 qindex
> normalisation and `pel_enc_telemetry_to_json()` remain future work (#86).

## In one paragraph

Each encoder reports what it did (QP, bits, picture type, block modes,
PSNR/SSIM) in its own shape and scale. ABI 1.4 adds one section,
`PEL_SEC_ENC_TELEMETRY` (bit 8), with one record per coded frame:

- the scalars in fixed units;
- the QP in its native scale plus an H.264-equivalent value, so encoders can
  be compared;
- an optional per-row or per-block map on the encoder's own grid;
- a 64-bit `present_mask` that separates "not reported" from zero.

Adapters (x264 stats, x265 CSV, FFmpeg `AV_PKT_DATA_QUALITY_STATS`, SVT-AV1 stat file,
libaom, VVenC, hardware feedback, any external caller) fill one plain-C input
struct. The same field names are the JSON keys that VMAFx's decode-side
stream metadata (VMAFx/vmafx#2271) uses for the fields both sides carry.

## Section layout

`PelorusEncTelemetrySection`, 104 bytes, 8-byte aligned (first member
`uint64_t`), no implicit padding. The layout was compiled with
`-Wpadded -Werror` under GCC and Clang
([research 0174](../research/0174-abi-1-4-telemetry-provenance.md), E1).
APPEND-ONLY after `_pad`.

| Offset | Type | Member | Unit and range | Presence |
|---:|---|---|---|---|
| 0 | `uint64_t` | `present_mask` | OR of `PEL_TLM_F_*` | always |
| 8 | `uint32_t` | `display_index` | frame; 0-based display order | bit 0 |
| 12 | `uint32_t` | `decode_index` | frame; 0-based coding order | bit 1 |
| 16 | `uint32_t` | `frame_bytes` | bytes of the coded frame, headers included, container excluded | bit 2 |
| 20 | `uint32_t` | `header_bits` | bits that are not residual (headers, modes, motion) | bit 3 |
| 24 | `uint32_t` | `residual_bits` | bits of transform coefficients | bit 4 |
| 28 | `float` | `avg_qp` | frame-mean QP in the `qp_scale` scale | bit 5 |
| 32 | `float` | `avg_qp_norm` | H.264-equivalent QP (see below) | bit 6 |
| 36 | `float` | `psnr_y` | dB, finite, >= 0 | bit 7 |
| 40 | `float` | `psnr_u` | dB | bit 8 |
| 44 | `float` | `psnr_v` | dB | bit 9 |
| 48 | `float` | `ssim_y` | linear 0..1 (not dB) | bit 10 |
| 52 | `float` | `intra_fraction` | share of luma area coded intra, 0..1 | bit 11 |
| 56 | `float` | `inter_fraction` | share coded inter (not skip), 0..1 | bit 12 |
| 60 | `float` | `skip_fraction` | share coded skip, 0..1 | bit 13 |
| 64 | `uint32_t` | `qp_map_offset` | blob-relative, 8-aligned | bit 19 |
| 68 | `uint32_t` | `qp_map_size` | `map_cols * map_rows * 2` | bit 19 |
| 72 | `uint32_t` | `bits_map_offset` | blob-relative, 8-aligned | bit 20 |
| 76 | `uint32_t` | `bits_map_size` | `map_cols * map_rows * 4` | bit 20 |
| 80 | `uint32_t` | `mode_map_offset` | blob-relative, 8-aligned | bit 21 |
| 84 | `uint32_t` | `mode_map_size` | `map_cols * map_rows` | bit 21 |
| 88 | `uint16_t` | `map_cols` | elements per row (1 for row granularity) | with any map |
| 90 | `uint16_t` | `map_rows` | element rows | with any map |
| 92 | `uint8_t` | `codec` | `enum pel_tlm_codec`, never 0 | always |
| 93 | `uint8_t` | `qp_scale` | `enum pel_qp_scale` | with bits 5, 6 or 19 |
| 94 | `uint8_t` | `picture_type` | `enum pel_picture_type` | bit 14 |
| 95 | `uint8_t` | `frame_flags` | `PEL_TLM_FRAME_*`; each flag has its own presence bit | bits 15-18 |
| 96 | `uint8_t` | `granularity` | `enum pel_tlm_granularity`, never 0 | always |
| 97 | `uint8_t` | `block_size_log2` | element edge `1 << n` luma pixels; 2..7, or 0 for frame granularity | with any map |
| 98 | `uint8_t` | `coded_bit_depth` | 8, 10 or 12: luma bit depth of the coded stream | bit 22 |
| 99 | `uint8_t` | `metric_source` | `enum pel_tlm_metric_source` | with bits 7-10 |
| 100 | `uint8_t` | `adapter` | `enum pel_tlm_adapter`, never 0 | always |
| 101 | `uint8_t[3]` | `_pad` | reserved, zero | - |

The blob header's `bit_depth`, `grid_cols` and `grid_rows` describe the
Pelorus analysis grid of a pre-encode blob. A telemetry record does not use
them. Its own `coded_bit_depth` and `map_cols`/`map_rows` apply.

## Presence bits

`#define PEL_TLM_F_<KEY> (UINT64_C(1) << nu)`, where `<KEY>` is the upper-cased
JSON key and `n` the bit (the shift count is unsigned so the defines are
clang-tidy clean). Bits are append-only and a retired bit is never reused
(R2). Bits 23..63 are free. `PEL_TLM_KNOWN_MASK` covers bits 0..22: a reader
ignores any other bit (R3), the validator rejects it.

| Bit | Constant | Bit | Constant |
|---:|---|---:|---|
| 0 | `PEL_TLM_F_DISPLAY_INDEX` | 12 | `PEL_TLM_F_INTER_FRACTION` |
| 1 | `PEL_TLM_F_DECODE_INDEX` | 13 | `PEL_TLM_F_SKIP_FRACTION` |
| 2 | `PEL_TLM_F_FRAME_BYTES` | 14 | `PEL_TLM_F_PICTURE_TYPE` |
| 3 | `PEL_TLM_F_HEADER_BITS` | 15 | `PEL_TLM_F_KEY_FRAME` |
| 4 | `PEL_TLM_F_RESIDUAL_BITS` | 16 | `PEL_TLM_F_REFERENCE` |
| 5 | `PEL_TLM_F_AVG_QP` | 17 | `PEL_TLM_F_SHOWN` |
| 6 | `PEL_TLM_F_AVG_QP_NORM` | 18 | `PEL_TLM_F_SCENE_CUT` |
| 7 | `PEL_TLM_F_PSNR_Y` | 19 | `PEL_TLM_F_QP_MAP` |
| 8 | `PEL_TLM_F_PSNR_U` | 20 | `PEL_TLM_F_BITS_MAP` |
| 9 | `PEL_TLM_F_PSNR_V` | 21 | `PEL_TLM_F_MODE_MAP` |
| 10 | `PEL_TLM_F_SSIM_Y` | 22 | `PEL_TLM_F_CODED_BIT_DEPTH` |
| 11 | `PEL_TLM_F_INTRA_FRACTION` | | |

`frame_flags` values: `PEL_TLM_FRAME_KEY` (bit 0, random-access point: IDR,
IRAP or an AV1 key frame), `PEL_TLM_FRAME_REFERENCE` (bit 1, used for
prediction), `PEL_TLM_FRAME_SHOWN` (bit 2, displayed; an AV1 hidden
alt-ref frame is 0), `PEL_TLM_FRAME_SCENE_CUT` (bit 3, the encoder detected a
cut). A flag value without its presence bit (15 to 18) is invalid.

## Enumerations

Value 0 is invalid in every enumeration below except `pel_block_mode`. JSON
writes the lower-case name.

| Enumeration | Values (JSON name) |
|---|---|
| `pel_tlm_codec` | 1 `h264`, 2 `hevc`, 3 `vvc`, 4 `av1`, 5 `vp9` (FFmpeg codec names) |
| `pel_qp_scale` | 1 `slice_qp` (H.26x `SliceQpY`: -QpBdOffsetY..51, VVC ..63), 2 `av1_qindex` (`base_q_idx` 0..255), 3 `vp9_qindex` (0..255), 4 `av1_encoder_qp` (libaom/SVT-AV1 `--qp` 0..63) |
| `pel_picture_type` | 1 `i`, 2 `p`, 3 `b`: the numeric values of FFmpeg `AVPictureType`; AV1 key and intra-only frames are `i`, other AV1 frames `p` (as `libaomenc` labels them) |
| `pel_tlm_granularity` | 1 `frame` (no maps), 2 `row`, 3 `block` |
| `pel_block_mode` (map element) | 0 not reported for this element, 1 `intra`, 2 `inter`, 3 `skip` |
| `pel_tlm_metric_source` | 1 `encoder` (the encoder compared its reconstruction with its input), 2 `adapter_sse` (the adapter derived PSNR from encoder-reported SSE, peak `2^coded_bit_depth - 1`) |
| `pel_tlm_adapter` | 1 `ffmpeg_quality_stats`, 2 `x265_csv`, 3 `svtav1_stat_file`, 4 `libaom_stats`, 5 `vvenc_log`, 6 `qsv`, 7 `nvenc`, 8 `amf`, 9 `vulkan_feedback`, 10 `external` (caller-filled) |

An adapter that reports QP with the `QpBdOffset` added (x264 high bit depth
reports `QP'`) subtracts the offset before it writes `slice_qp`.

## QP normalisation

`avg_qp_norm = 6 * log2(Qstep / 0.625)`, where `Qstep` is the frame's luma AC
step size in H.264 units at 8 bits. H.264 defines `Qstep(QP) = 0.625 *
2^(QP / 6)`, so the value is the H.264 QP with the same step size.

- `slice_qp`: identity, `avg_qp_norm == avg_qp`.
- `av1_encoder_qp`: the step size comes from libaom v3.15.2's public
  quantizer-to-qindex mapping and luma AC QTX tables. Pelorus uses
  `qstep_8bit = ac_q / (8 << (coded_bit_depth-8))`; fractional QP interpolates
  `log2(qstep_8bit)` between adjacent integer entries.
- `av1_qindex`, `vp9_qindex`: the step size comes from the
  codec's AC quantiser table at `coded_bit_depth`. The table is scaled to
  H.264 units and to 8 bits. These raw-qindex paths remain unsupported.
- An adapter writes `avg_qp_norm` only when `coded_bit_depth` is known.

`pel_qp_normalize()` implements the identity for `slice_qp` and the verified
SVT-AV1 encoder-QP conversion. It returns `PEL_ERR_UNSUPPORTED` for raw AV1
and VP9 qindex scales, so no unverified constant reaches a record.

SVT-AV1's stat-file `Average QP` is rounded mean qindex divided by four, not
an encoder-QP value. `pel_tlm_parse_svtav1_stat()` reconstructs qindex,
inversely interpolates the encoder's 64-entry QP mapping, and stores the result
as `av1_encoder_qp`. The stat file loses at most 0.5 encoder-QP through this
rounding. `Average QP: 64`, emitted at the top of the range, maps to encoder
QP 63.

The check that keeps the table honest is #86 acceptance item 2. The recorded
x265 and SVT-AV1 encodes use native QPs whose table-derived step sizes match.
Their `avg_qp_norm` values must differ by no more than 1.0. The test also
asserts that their unconverted native QPs differ by more than 1.0, so copying
the SVT-AV1 QP without conversion fails.

## Maps

A map is present only when its bit is set and `granularity` is `row` or
`block`. Elements are row-major, `map_cols` x `map_rows`. An element covers
`1 << block_size_log2` luma pixels on each side, and the last column and row
may be partial. For `row` granularity, `map_cols` is 1 and each element covers
a full row of that height.

| Map | Element | Meaning |
|---|---|---|
| `qp_map` | `int16_t` | native QP x 4 (Q2, `round(qp * 4)`); AV1 qindex 255 is 1020 |
| `bits_map` | `uint32_t` | coded bits of the element |
| `mode_map` | `uint8_t` | `enum pel_block_mode` |

Maps follow the existing map convention ([interop-abi.md](interop-abi.md)): the
producer appends them after the packed sections, raises `total_size`, and
patches the offsets. Telemetry adds the 8-byte alignment of every map offset.

**Bounds (HISS-02).** `map_cols * map_rows <= PEL_TLM_MAP_MAX_ELEMS`, where
`PEL_TLM_MAP_MAX_ELEMS` is `1u << 20` (1 048 576 elements; 8K at 8x8 is
518 400). With all three maps, the bound is 7 340 032 bytes per frame.

**Reader checks**, in this order, before any pointer is formed:

1. The map's presence bit is set and `granularity` is `row` or `block`, or
   the map is ignored.
2. `1 <= map_cols`, `1 <= map_rows`, and the product is at most the bound.
   `block_size_log2` is in 2..7.
3. `size == map_cols * map_rows * element_size`. Otherwise the result is
   `PEL_ERR_ABI`.
4. `offset % 8 == 0`. Otherwise the result is `PEL_ERR_ABI`.
5. `offset <= total_size` and `size <= total_size - offset`, with
   `total_size` no larger than the received length. Otherwise the result is
   `PEL_ERR_TRUNCATED`.

`pel_blob_map()` in `interop.c` runs checks 3 to 5 (and the blob framing
first); VMAFx gets it through the mirror. Between checks 4 and 5 it also
rejects a map that overlaps the header or the directory (`offset <
header_size + section_count * 16`, `PEL_ERR_ABI`). `pel_enc_telemetry_map()` in
`telemetry.c` runs all five for one map bit and returns `PEL_ERR_ABSENT` for
check 1 and `PEL_ERR_ABI` for check 2.

## Validation (writer and builder)

`pel_enc_telemetry_validate()` returns `PEL_ERR_INVALID` or
`PEL_ERR_RANGE`, and never builds a partial record, when:

- `codec`, `granularity` or `adapter` is 0 or out of range;
- `qp_scale` is 0 while bit 5, 6 or 19 is set, or `metric_source` is 0 while
  any of bits 7 to 10 is set;
- a value is set while its bit is clear (scalars, flags, map offsets and
  sizes);
- a float is NaN or infinite, a fraction is outside 0..1, or the three
  fractions sum above `1 + 1e-3`;
- `header_bits + residual_bits > frame_bytes * 8` when all three are present;
- `avg_qp` is outside its scale's range;
- the presence mask is not a subset of the adapter's capability mask (not
  checked for `external`);
- a map breaks the bounds above, or a map bit is set at `frame` granularity.

The implementation adds the checks the rules above imply, so a record never
says two things at once:

- `qp_scale` belongs to the codec: `slice_qp` to `h264`, `hevc` and `vvc`,
  `av1_qindex` and `av1_encoder_qp` to `av1`, `vp9_qindex` to `vp9`
  (`PEL_ERR_INVALID`);
- `row` or `block` granularity carries at least one map, and `row` has
  `map_cols == 1` (`PEL_ERR_INVALID`);
- every `mode_map` element is a `pel_block_mode` value (`PEL_ERR_INVALID`) and
  every `qp_map` element lies inside the scale's range times 4
  (`PEL_ERR_RANGE`);
- the `slice_qp` range is `-6 * (coded_bit_depth - 8)` to 51 (63 for `vvc`);
  without a reported bit depth the lower bound is -24, the 12-bit offset.

`pel_tlm_adapter_caps()` reports every defined bit for `external`, the exact
level-1 CSV fields for `x265_csv` with HEVC, and the exact stat-file fields for
`svtav1_stat_file` and `libaom_stats` with AV1, and the FFmpeg quality-stats
fields for its supported codecs. Other adapter/codec pairs return
`PEL_ERR_UNSUPPORTED` with an empty mask.

## JSON form

The JSON form is used by the field-name parity check, by VMAFx's result
document and by `pel_enc_telemetry_to_json()`, which is not implemented yet.
A stream is one object:

```json
{
  "schema": "pelorus/enc-telemetry/1",
  "codec": "hevc",
  "adapter": "x265_csv",
  "available": ["avg_qp", "avg_qp_norm", "coded_bit_depth", "decode_index", "display_index", "frame_bytes", "key_frame", "picture_type", "reference", "scene_cut", "shown"],
  "unavailable": ["bits_map", "header_bits", "inter_fraction", "intra_fraction", "mode_map", "psnr_u", "psnr_v", "psnr_y", "qp_map", "residual_bits", "skip_fraction", "ssim_y"],
  "frames": [
    {"decode_index": 0, "display_index": 0, "picture_type": "i", "key_frame": true, "reference": true, "shown": true, "scene_cut": false, "frame_bytes": 41872, "avg_qp": 27.0, "avg_qp_norm": 27.0, "coded_bit_depth": 8, "qp_scale": "slice_qp", "granularity": "frame"},
    {"decode_index": 1, "display_index": 4, "picture_type": "p", "key_frame": false, "reference": true, "shown": true, "scene_cut": false, "frame_bytes": 12034, "avg_qp": 30.0, "avg_qp_norm": 30.0, "coded_bit_depth": 8, "qp_scale": "slice_qp", "granularity": "frame"}
  ]
}
```

The values are illustrative; the `available` list is the shipped level-1 x265
CSV capability mask. The rules:

- `available` is the adapter's capability mask as keys, and `unavailable` is
  the rest of the registry's bit-carrying keys. A key in `unavailable` is
  "not available" for the whole stream, which is the named marker
  VMAFx/vmafx#2271 asks for.
- A frame omits an available key it did not report. No value stands for "not
  reported", neither `null` nor `0`.
- Enums are written as their names and flags as booleans (`key_frame`,
  `reference`, `shown`, `scene_cut`). A map is a JSON array of numbers;
  `qp_map` is written as native QP, the Q2 value divided by 4.
- This text is not digested, so floats are JSON numbers.

## Field registry and cross-walk with VMAFx stream metadata

The normative names are the keys of
[`libpelorus/schema/telemetry-fields.json`](../../libpelorus/schema/telemetry-fields.json)
(schema `pelorus/telemetry-fields/1`, 31 keys). Each row has `key`, `bit` (or
`null`), `json` type, `c` type, `unit`, `range` and `decoder`. The units are
the tokens `none`, `frame`, `byte`, `bit`, `qp_scale`, `h264_qp`, `dB`,
`linear`, `area_share`, `element` and `log2_px`. A `shared` key is one
that the VMAFx decode-side stream metadata must spell, type and unit exactly
like this, if it carries the field at all. An `encoder_only` key is one only
an encoder can know.

| Key | JSON type | Unit | `decoder` | VMAFx/vmafx#2271 term |
|---|---|---|---|---|
| `picture_type` | string enum | - | shared | frame type |
| `key_frame` | boolean | - | shared | frame type, GOP position |
| `reference` | boolean | - | shared | - |
| `shown` | boolean | - | shared | - |
| `frame_bytes` | integer | byte | shared | frame size in bytes |
| `avg_qp` | number | `qp_scale` | shared | average QP where the codec exposes it |
| `qp_scale` | string enum | - | shared | (needed to read `avg_qp`) |
| `avg_qp_norm` | number | H.264 QP | shared | - (a decoder can compute it from `avg_qp`) |
| `display_index` | integer | frame | shared | display order |
| `decode_index` | integer | frame | shared | decode order |
| `codec` | string enum | - | shared | codec parameters |
| `coded_bit_depth` | integer | bit | shared | codec parameters |
| `qp_map` | array of number | `qp_scale` | shared | - (FFmpeg exposes per-block QP for some decoders) |
| `granularity`, `map_cols`, `map_rows`, `block_size_log2` | enum, integer | -, element, element, log2 px | shared | (geometry of `qp_map`) |
| `header_bits`, `residual_bits` | integer | bit | encoder_only | - |
| `psnr_y`, `psnr_u`, `psnr_v` | number | dB | encoder_only | - |
| `ssim_y` | number | linear | encoder_only | - |
| `metric_source` | string enum | - | encoder_only | - |
| `intra_fraction`, `inter_fraction`, `skip_fraction` | number | area share | encoder_only | - |
| `scene_cut` | boolean | - | encoder_only | - |
| `bits_map`, `mode_map` | array | bit, enum | encoder_only | - |
| `adapter` | string enum | - | encoder_only | - |

"GOP position" is not stored. It is derived as the display distance from the
last `key_frame`. If VMAFx stores it, its own name (for example
`frames_since_key`) is a VMAFx-only field.

## Input for any encoder (issue #221)

The new header `pelorus/telemetry.h` includes only `pelorus/interop.h`,
`<stddef.h>` and `<stdint.h>`. It holds no FFmpeg, SDK or OS types, and a
compile test builds it without FFmpeg include paths.

```c
typedef struct PelorusEncTelemetryInput {
    PelorusEncTelemetrySection frame; /* scalars, enums, present_mask; map offsets ignored */
    const int16_t *qp_map;            /* map_cols*map_rows, Q2; NULL unless PEL_TLM_F_QP_MAP */
    const uint32_t *bits_map;         /* NULL unless PEL_TLM_F_BITS_MAP                      */
    const uint8_t *mode_map;          /* NULL unless PEL_TLM_F_MODE_MAP                      */
} PelorusEncTelemetryInput;

pel_result pel_enc_telemetry_validate(const PelorusEncTelemetryInput *in);
pel_result pel_enc_telemetry_blob_size(const PelorusEncTelemetryInput *in, size_t *out_len);
pel_result pel_enc_telemetry_pack(const PelorusSideData *meta, const PelorusEncTelemetryInput *in,
                                  uint8_t *buf, size_t cap, size_t *out_len);
pel_result pel_tlm_adapter_caps(uint8_t adapter, uint8_t codec, uint64_t *out_mask);
pel_result pel_qp_normalize(uint8_t qp_scale, uint8_t coded_bit_depth, float qp, float *out_norm);
/* reader: checks 1 to 5 for one map bit */
pel_result pel_enc_telemetry_map(const uint8_t *blob, size_t len,
                                 const PelorusEncTelemetrySection *t, size_t got, uint64_t map_bit,
                                 const void **out_ptr, uint32_t *out_elems);
pel_result pel_tlm_parse_x265_csv(const char *text, size_t len, uint8_t coded_bit_depth,
                                  PelorusEncTelemetryInput *out_frames, size_t cap,
                                  size_t *out_count);
pel_result pel_tlm_parse_svtav1_stat(const char *text, size_t len, uint8_t coded_bit_depth,
                                     PelorusEncTelemetryInput *out_frames, size_t cap,
                                     size_t *out_count);
pel_result pel_tlm_parse_x264_stats(const char *text, size_t len, uint8_t coded_bit_depth,
                                   PelorusEncTelemetryInput *out_frames, size_t cap,
                                   size_t *out_count);
pel_result pel_tlm_parse_vvenc_log(const char *text, size_t len, uint8_t coded_bit_depth,
                                   PelorusEncTelemetryInput *out_frames, size_t cap,
                                   size_t *out_count);
```

**Stability:** these functions are stable public libpelorus API. They were
appended to `telemetry.h`; their signatures do not change incompatibly. They
touch no wire layout, so adding them does not change `PELORUS_ABI_MINOR`.

The four text parsers consume one complete encoder-stat text buffer and perform no
file I/O or allocation in their record loops. They create and release one
call-local C numeric-locale handle, so the encoders' dot-decimal
fields do not depend on the process locale. `text` is borrowed and read only
for the duration of the call. `out_frames` and `out_count` are caller-owned;
every returned frame owns its scalar data and contains no pointer into `text`.
The parsers are reentrant and safe for concurrent calls whose input and output
buffers do not alias. They use no mutable global or static state.

Building the adapters requires `newlocale`, `freelocale` and `strtod_l` on
non-Windows systems, or `_create_locale`, `_free_locale` and `_strtod_l` on
Windows UCRT. Meson probes every symbol at configure time. At musl commit
`b1efda5b91735e33635376ca11c9b497a1c66e39`, musl implements
[`newlocale`](https://git.musl-libc.org/cgit/musl/tree/src/locale/newlocale.c?id=b1efda5b91735e33635376ca11c9b497a1c66e39#n62),
[`freelocale`](https://git.musl-libc.org/cgit/musl/tree/src/locale/freelocale.c?id=b1efda5b91735e33635376ca11c9b497a1c66e39#n9),
and [`strtod_l`](https://git.musl-libc.org/cgit/musl/tree/src/locale/strtod_l.c?id=b1efda5b91735e33635376ca11c9b497a1c66e39#n10);
the last is a wrapper around its locale-independent `strtod`. Non-Windows
builds also require libm, which the generated pkg-config metadata carries in
`Libs.private` for static consumers.

### Input grammar and field mapping

The adapters ignore blank lines. Their recorded inputs are fixtures under
[`libpelorus/test/fixtures/telemetry/`](../../libpelorus/test/fixtures/telemetry/).

| Input | Accepted grammar | Output mapping | Failure |
| --- | --- | --- | --- |
| x265 header | Comma-separated fields containing `Encode Order`, `Type`, `POC`, `QP`, `Bits` and `Scenecut` exactly once; other columns remain positional | Names select the fields below, independent of column order | Missing or repeated required name: `PEL_ERR_INVALID` |
| x265 `Type` | Exactly `I-SLICE`, `P-SLICE`, `B-SLICE` or `b-SLICE` | `I` -> I picture, key, reference; `P` -> P picture, reference; `B` -> B picture, reference; `b` -> B picture, non-reference; all four are shown | Any other token: `PEL_ERR_INVALID` |
| x265 scalar fields | Unsigned decimal `Encode Order`, `POC`, `Bits` and `Scenecut`; finite decimal `QP`; `Bits` must be divisible by eight | `Encode Order` -> `decode_index`; `POC` -> `display_index`; `Bits / 8` -> `frame_bytes`; `QP` -> `avg_qp` and `avg_qp_norm` | Malformed field: `PEL_ERR_INVALID`; out-of-range value: `PEL_ERR_RANGE` |
| x265 `Scenecut` | `0` or `1` | `0` clears scene-cut; `1` sets scene-cut | Any unsigned value above `1`: `PEL_ERR_RANGE` |
| SVT-AV1 record | `Picture Number: <u32> TL: <u32> QP: <u32> Average QP: <u32> [ PSNR-Y: <float> dB, PSNR-U: <float> dB, PSNR-V: <float> dB, MSE-Y: <float>, MSE-U: <float>, MSE-V: <float>, SSIM-Y: <float>, SSIM-U: <float>, SSIM-V: <float> ] <u32> bytes VBV delay: <float> s`; the full line must match, all floats must be finite, and ranges are `TL <= 5`, `QP <= 63`, `Average QP <= 64`, non-negative PSNR/MSE/VBV delay and `0 <= SSIM <= 1` | `Picture Number` -> `display_index`; inverse-mapped `Average QP` -> `avg_qp` and `avg_qp_norm`; PSNR planes -> `psnr_y/u/v`; `SSIM-Y` -> `ssim_y`; byte count -> `frame_bytes`; `TL`, `QP`, MSE, chroma SSIM and VBV delay are syntax/range checks only | Missing token: `PEL_ERR_TRUNCATED`; shifted or trailing token: `PEL_ERR_INVALID`; value outside a stated range: `PEL_ERR_RANGE` |
| SVT-AV1 stream control | A line beginning `SUMMARY` terminates successfully. Before the first record or summary, any other non-empty text is not a stat file | Records before `SUMMARY` are returned; summary fields are not parsed | Non-stat text before recognition: `PEL_ERR_ABSENT`; non-stat text after a record: `PEL_ERR_INVALID` |
| VVenC log record | Line beginning `POC <u32> TId: <u32> (<NAL>, <slice>-SLICE, QP <int>[, ...]) <u32> bits [Y <float or inf> dB U <float or inf> dB V <float or inf> dB]`; `TId` is `0..6` (`VVENC_MAX_TLAYER 7` in `include/vvenc/vvencCfg.h:81`); slice is `I`, `P`, `B` or `b` (`i`, `p`, `b` accepted); PSNR metrics are finite floats or the exact token `inf` (lossless MSE 0 in `EncGOP.cpp:2972-2974`); `bits` must be divisible by eight (`EncGOP.cpp:2884`) | `POC` -> `display_index`; emission order -> `decode_index`; `bits / 8` -> `frame_bytes`; `QP` -> `avg_qp` and `avg_qp_norm`; slice char -> `picture_type` (reference flag is not reported, `EncGOP.cpp:2932`); NAL type (`IDR_*`, `CRA`, `GDR`) -> `key_frame`; PSNR planes -> `psnr_y/u/v` (`inf` maps to 100.0 dB) | Malformed line, non-exact inf word (e.g. `nan`), or unknown slice: `PEL_ERR_INVALID`; line ends before bits or metrics: `PEL_ERR_TRUNCATED`; value outside valid range (`TId > 6`, QP outside valid range, or invalid bit depth): `PEL_ERR_RANGE` |
| VVenC stream control | Non-POC lines (headers, notices, summaries) are ignored; lines containing `-SLICE` or starting with `TId:` without `POC` are treated as malformed | Non-POC lines produce no record; parsing stops on error | Non-POC lines without error tokens: ignored (`PEL_OK`); inverted/corrupt frame tokens: `PEL_ERR_INVALID` |

### x264 pass-1 stats

`pel_tlm_parse_x264_stats()` reads the text produced by x264 `--pass 1 --stats` (also written by FFmpeg's libx264 two-pass path). The API is additive; it changes no wire layout or enum. Records use the existing `external` adapter identifier, as mapped in [research 0111](../research/0111-x264-libvpx-vp9-telemetry.md#31-field-by-field-crosswalk). Its presence mask is a subset of `pel_tlm_adapter_caps(PEL_TLM_ADAPTER_EXTERNAL, PEL_TLM_CODEC_H264)`, which permits every telemetry field rather than describing this parser's narrower output. Input/output ownership, thread safety, locale isolation, allocation and limits follow the text-parser contract above.

Each record must contain these ordered fields through the final semicolon:

```text
in:0 out:0 type:I dur:2 cpbdur:2 q:32.00 aq:29.50 tex:800 mv:80 misc:80 imb:1 pmb:0 smb:0 d:- ref:;
```

- `in` and `out` supply the unsigned 32-bit display and decode indices. Records retain input order; duplicate indices are retained, matching the VVenC parser.
- `I` and `i` mean intra, `P` means predicted, and `B`/`b` mean bidirectional. Only `I` sets key-frame; all except `b` set reference; all set shown. Other characters, including lowercase `p`, are invalid.
- `aq` supplies `avg_qp`; pre-AQ `q` is validated but has no separate output field. Both must be finite and in `0..51 + 6 * (coded_bit_depth - 8)`. Extended emergency QPs above that range cannot be represented on the current H.264 telemetry scale and return `PEL_ERR_RANGE`. The parser subtracts that bit-depth offset before storing `avg_qp` on `slice_qp`; `avg_qp_norm` is identical.
- `tex + mv + misc` supplies frame bits and must be divisible by eight; `frame_bytes` is that sum divided by eight. `tex` supplies `residual_bits`; `mv + misc` supplies non-residual `header_bits` and must fit a `uint32_t`. Wide intermediate arithmetic prevents wrap.
- `dur` and `cpbdur` are nonnegative signed-64-bit durations. Macroblock counts and reference counts are unsigned 32-bit syntax checks; `d` accepts only `-`, `s`, or `t`. Counts are not converted to area fractions. An optional `w:` tail accepts exactly 3 (luma) or 8 (luma and chroma) signed 16-bit comma-separated weights before the terminator, as emitted by the [pinned x264 writer](../research/0111-x264-libvpx-vp9-telemetry.md#131-x264-cli---pass-1---stats). These fields have no output field here.
- PSNR, SSIM, scene-cut and maps are not reported: their bits and values stay clear/zero. `metric_source` stays zero because no distortion metric is present.

Blank lines and `#options:` configuration lines are ignored. As with VVenC startup headers, the options header is optional; empty and header-only input succeed with zero records. Other nonempty lines must match the record grammar. A short record returns `PEL_ERR_TRUNCATED`; shifted fields, bad characters, nonnumeric values or trailing data return `PEL_ERR_INVALID`; numeric or buffer limits return `PEL_ERR_RANGE`. Argument, capacity and locale errors follow the result table below. Both validation and capacity checks finish before any output record is written.

This complete example parses one frame, with caller-owned storage:

```c
#include <pelorus/telemetry.h>

int main(void)
{
    const char stats[] = "in:0 out:0 type:I dur:2 cpbdur:2 q:32.00 aq:29.50 "
                         "tex:800 mv:80 misc:80 imb:1 pmb:0 smb:0 d:- ref:;\n";
    PelorusEncTelemetryInput frame;
    size_t count = 0;
    pel_result rc = pel_tlm_parse_x264_stats(stats, sizeof(stats) - 1u, 8u,
                                            &frame, 1u, &count);

    return rc == PEL_OK && count == 1u && frame.frame.avg_qp == 29.5f ? 0 : 1;
}
```

### Other text-parser details

An x265 header must contain each required column name exactly once. A repeated
required name is ambiguous and returns `PEL_ERR_INVALID`, whether the repeat
precedes or follows the other required columns. Repeated unconsumed column
names are accepted: they remain positional fields, and every data row must
still have exactly the header's field count.

SVT-AV1 4.2.0 does not print infinity for a lossless plane: its
[`get_psnr()` zero-SSE path](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.2.0/Source/App/app_process_cmd.c#L785-793)
computes a finite capped PSNR before the
[stat-file writer formats it with `%.2f`](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.2.0/Source/App/app_process_cmd.c#L1010-1031).
Consequently the adapter accepts finite decimal metrics only and rejects
`inf` and `nan` tokens as `PEL_ERR_INVALID`.

VVenC v1.14.0 emits `inf` when MSE is 0 (lossless encoding, `EncGOP.cpp:2972-2974`
formats `[Y %7s dB ...]` with `"inf"`). The adapter maps the exact token `inf` to
`100.0f` dB, matching the cap in FFmpeg quality stats telemetry. Any other
non-numeric token (such as `nan`) returns `PEL_ERR_INVALID`.

Validation completes before the output pass, so an error writes no frame.
When `out_count` is non-NULL it is set to zero before argument and content
validation. Results are:

| Result | Meaning | `out_count` |
| --- | --- | --- |
| `PEL_OK` | every record parsed; a header-only x265 CSV or SVT `SUMMARY` has zero records; x264 and VVenC also accept empty input | parsed record count, possibly zero |
| `PEL_ERR_INVALID` | NULL input/output, zero capacity, bad x265 header, or malformed/shifted field | zero |
| `PEL_ERR_ABSENT` | empty x265/SVT-AV1 input; SVT-AV1 also uses it for text that is not a stat file | zero |
| `PEL_ERR_TRUNCATED` | a row ends before all required fields | zero |
| `PEL_ERR_RANGE` | bit depth is not 8/10/12, input exceeds 1,048,576 bytes, a line exceeds 4096 bytes, an x265 row exceeds 256 fields, a number is out of range, or `cap` is too small | zero, except insufficient capacity reports the required count |
| `PEL_ERR_NOMEM` | the call's C numeric-locale handle could not be created | zero |

This complete example parses one x265 frame from an in-memory buffer:

```c
#include <stddef.h>

#include "pelorus/telemetry.h"

int main(void)
{
    static const char csv[] =
        "Layer, Encode Order, Type, POC, QP, Bits, Scenecut\n"
        "0,0,I-SLICE,0,32,15040,0\n";
    PelorusEncTelemetryInput frames[1];
    size_t count = 0;
    pel_result rc;

    rc = pel_tlm_parse_x265_csv(csv, sizeof(csv) - 1u, 8u, frames, 1u, &count);
    return rc == PEL_OK && count == 1u && frames[0].frame.avg_qp == 32.0f ? 0 : 1;
}
```

The recorded encoder fixtures and reproduction commands are under
[`libpelorus/test/fixtures/telemetry/`](../../libpelorus/test/fixtures/telemetry/).

The packer builds on `pel_blob_pack_into()` (`interop.h`), the non-allocating
form of `pel_blob_pack()`; `pel_blob_pack_into(meta, secs, nb, NULL, 0, &len)`
returns `PEL_ERR_RANGE` with the length the image needs. Leave the
`*_map_offset` and `*_map_size` members of `frame` zero: the packer computes
them, and validation rejects a non-zero one under a clear bit.

The contract for callers outside FFmpeg, that is a Pelorus-side producer
driving an encoder without FFmpeg. VMAFx's codec-adapter package
(VMAFx/vmafx#2147) fills and validates the same struct
(`pel_enc_telemetry_validate`) for its own records, but never packs a blob
under the Pelorus UUID (single-writer invariant,
[interop-abi.md](interop-abi.md#sections)):

- Fill `frame` with `adapter = external`, and set the bits for exactly the
  fields you have.
- Pass map pointers that you own. They are read during the call, never kept.
- Size `buf` once with `pel_enc_telemetry_blob_size()` for your largest
  frame. `pel_enc_telemetry_pack()` writes the UUID, header, directory,
  section and maps into it, and allocates nothing. A short `buf` returns
  `PEL_ERR_RANGE` with the needed length in `*out_len` and is left untouched.
- An out-of-range enum, an oversized grid or a bit-value mismatch returns
  `PEL_ERR_INVALID` or `PEL_ERR_RANGE`, never a partial blob.

### libaom in-process adapter

```c
pel_result pel_tlm_from_libaom(const PelTlmLibaomFrame *in,
                              uint8_t coded_bit_depth,
                              PelorusEncTelemetryInput *out);
```

**Stability:** stable public API, appended without changing the telemetry wire
layout or ABI minor. Input is borrowed read-only for this call. Output is
caller-owned and contains only copied scalars and NULL map pointers; no input
pointer is retained. The function allocates nothing, performs no I/O, and is
reentrant and thread-safe when callers provide separate output objects.

Save this complete example as `build/libaom-example.c` after configuring the
repository. It uses caller-filled values and needs no libaom headers:

```c
#include "pelorus/telemetry.h"

int main(void)
{
    const PelTlmLibaomFrame input = {
        .frame_flags = 0x1u,
        .frame_bytes = 123u,
        .quantizer_64 = 32,
        .has_psnr = 1u,
        .psnr = {40.0, 41.0, 42.0, 43.0},
        .display_index = 0u,
        .decode_index = 0u,
    };
    PelorusEncTelemetryInput output;
    const pel_result rc = pel_tlm_from_libaom(&input, 8u, &output);
    return rc == PEL_OK && output.frame.psnr_y == 41.0f ? 0 : 1;
}
```

From the repository root after building libpelorus:

```console
cc -std=c11 -Wall -Wextra -Werror -Ilibpelorus/include build/libaom-example.c -Lbuild/libpelorus -Wl,-rpath,build/libpelorus -lpelorus -lm -o build/libaom-example
build/libaom-example
```

`PelTlmLibaomFrame` in [`telemetry.h`](../../libpelorus/include/pelorus/telemetry.h)
mirrors caller-filled C API values from libaom 3.15.2. The library includes no
libaom header and acquires no libaom dependency. This implements option A in
[research 0111](../research/0111-aom-vvenc-telemetry-logs.md#43-architectural-recommendation-for-libaom-adapter);
it does not parse `aomenc` progress output.

| Input member | Caller supplies | Record mapping |
|---|---|---|
| `frame_flags` | `AOM_CODEC_CX_FRAME_PKT.data.frame.flags` | KEY sets `key_frame`; KEY or INTRAONLY gives `picture_type = i`, otherwise `p` (the ABI's generic AV1 inter type, not a P/B distinction) |
| `frame_bytes` | `data.frame.sz`, as `uint64_t` | `frame_bytes`, checked before narrowing to `uint32_t` |
| `quantizer_64` | `AOME_GET_LAST_QUANTIZER_64`, or -1 if unavailable | 0..63 gives `avg_qp` with `av1_encoder_qp` and `avg_qp_norm`; -1 leaves both bits and `qp_scale` clear |
| `has_psnr`, `psnr[4]` | 0 or 1; when 1, associated `AOM_CODEC_PSNR_PKT.data.psnr.psnr` (overall, Y, U, V) | Per-plane values, `metric_source = encoder`; overall is validated but has no wire field |
| `display_index`, `decode_index` | 0-based orders tracked by caller | Both indices always reported |

Raw `data.frame.pts` is in timebase units, so callers must derive display order;
there is no PTS slot in the telemetry section. Preserve the original PTS in the
blob header through `pel_enc_telemetry_pack()` metadata when needed. Callers must
associate the frame packet, quantizer query and optional PSNR packet correctly.
A last-quantizer query describes the last coded frame, not every packet in a
batched drain: use -1 when association cannot be established. The
[recorder](../../libpelorus/test/fixtures/telemetry/libaom-record.c) uses lag zero,
one thread, no altref, and verifies exactly one frame and one PSNR packet per input.

Accepted flag bits mirror installed libaom 3.15.2 `aom/aom_codec.h:288-299`:
KEY `0x1`, DROPPABLE `0x2`, INTRAONLY `0x10`, SWITCH `0x20`, ERROR_RESILIENT
`0x40`, DELAYED_RANDOM_ACCESS_POINT `0x80`. Unknown bits within the public range
`0x0000FFFF` return `PEL_ERR_INVALID`; encoder-private bits 16-31 are ignored
and never interpreted. In libaom v3.15.2, `aom/aom_codec.h:226-230` allocates
`0x10000` through `0x800000` to the encoder, and
`av1/av1_cx_iface.c:3279` (`get_frame_pkt_flags`) puts `lib_flags << 16` into
each packet's flags. The recorded key frame's `0x1F0011` is therefore accepted
and mapped to I + KEY from its public bits.
The reference and shown bits stay clear: the pinned evidence does not establish
DROPPABLE as a trustworthy inverse of reference status for every packet, and
these flags do not determine display status. No scene-cut or block maps are inferred.

Zero bytes is accepted and reported as zero even without DROPPABLE: this adapter
records caller values and does not certify a decodable packet. More than
`UINT32_MAX` bytes, quantizer outside -1..63, or bit depth outside 8/10/12 returns
`PEL_ERR_RANGE`. `has_psnr` outside 0..1 returns `PEL_ERR_INVALID`. With PSNR
present, any NaN or negative value (including negative infinity) in all four slots
returns `PEL_ERR_RANGE`; values above 100 dB, including positive infinity, cap at
100 dB. With PSNR absent, its array is ignored and metric fields stay zero.

NULL input/output returns `PEL_ERR_INVALID`. Every successful result passes
`pel_enc_telemetry_validate()`; every error leaves `out` byte-for-byte unchanged.
The capability mask includes only the fields above, for AV1 only. Recorded
fixture replay and positive, negative and boundary cases live in
[`telemetry_adapter_test.c`](../../libpelorus/test/telemetry_adapter_test.c).

### FFmpeg AV_PKT_DATA_QUALITY_STATS adapter

The FFmpeg adapter parses raw `AV_PKT_DATA_QUALITY_STATS` packet side-data bytes
(`libavcodec/packet.h (FFmpeg n9.0)`) into one `PelorusEncTelemetryInput` record
(`PEL_TLM_ADAPTER_FFMPEG_QUALITY_STATS`). libpelorus does not include FFmpeg
headers and performs no file I/O or allocation.

```c
pel_result pel_tlm_parse_ffmpeg_quality_stats(
    const uint8_t *buf,
    size_t len,
    uint8_t codec,
    uint8_t qp_scale,
    uint8_t coded_bit_depth,
    const uint64_t plane_samples[3],
    PelorusEncTelemetryInput *out);
```

#### Byte layout

The side-data buffer layout follows FFmpeg's `ff_encode_add_stats_side_data`:

| Offset | Type | Field | Description |
|---|---|---|---|
| 0 | `u32le` | `quality` | Quality factor in lambda units (`QP * 118`), or 0 if QP not reported |
| 4 | `u8` | `picture_type` | `AVPictureType` (`NONE=0`, `I=1`, `P=2`, `B=3`, `S=4`, `SI=5`, `SP=6`, `BI=7`) |
| 5 | `u8` | `error_count` | Number of `u64le` SSE entries following (typically 0 or 3) |
| 6 | `u16` | `reserved` | Reserved bytes; ignored (FFmpeg never writes them) |
| 8 | `u64le[error_count]` | `sse` | Sum of squared differences between encoder input and output per plane |

Total length must be at least `8 + 8 * error_count`. Trailing bytes are ignored
because FFmpeg reuses existing side-data buffers when present and only requires
`size >= 8 + 8 * count`. Reserved bytes 6..7 are ignored because FFmpeg never
writes them (`ff_encode_add_stats_side_data`); future meaning must not break the
reader. A shorter buffer (`len < 8` or `len < 8 + 8 * error_count`) returns
`PEL_ERR_TRUNCATED`. A NULL pointer or a codec/scale mismatch (such as AV1 with
`PEL_QP_SCALE_AV1_QINDEX` instead of `PEL_QP_SCALE_AV1_ENCODER_QP`) returns
`PEL_ERR_INVALID`. Causes for `PEL_ERR_RANGE`: `pict_type > 7`, QP outside scale
range, `SSE > peak^2 * samples` (negative PSNR), or unsupported bit depth
(!= 8, 10, 12); on any error, the whole call is refused and `out` is left
untouched.

#### Encoder writer mappings

FFmpeg encoders write to `AV_PKT_DATA_QUALITY_STATS` with specific semantics:

| Encoder | Caller `qp_scale` | Quality writer | Picture type | SSE error count | Field mappings |
|---|---|---|---|---|---|
| `libx264` | `PEL_QP_SCALE_SLICE_QP` | `(i_qpplus1 - 1) * 118` | `I`, `P`, `B` | 3 when PSNR enabled | `avg_qp`, `avg_qp_norm`, `picture_type`, `psnr_y/u/v` |
| `libx265` | `PEL_QP_SCALE_SLICE_QP` | `qp * 118` | `I`, `P`, `B` | 0 | `avg_qp`, `avg_qp_norm`, `picture_type` |
| `libsvtav1` | `PEL_QP_SCALE_AV1_ENCODER_QP` | `headerPtr->qp * 118` (SVT picture qp, 0..63 -> `AV1_ENCODER_QP`) | `I`, `P`, `B` | 0 | `avg_qp`, `avg_qp_norm`, `picture_type` |
| `libaomenc` | `PEL_QP_SCALE_AV1_ENCODER_QP` | `0` (not reported) | `I`, `P` | 3 when `have_sse` | `picture_type`, `psnr_y/u/v` (`avg_qp` clear) |
| `libvpxenc` | `PEL_QP_SCALE_VP9_QINDEX` | `VP8E_GET_LAST_QUANTIZER_64 * 118` (0..63 quantizer, mapped to qindex) | `I`, `P` | 3 when `have_sse` | `avg_qp` (qindex), `picture_type`, `psnr_y/u/v` (`avg_qp_norm` clear) |
| `nvenc` | `PEL_QP_SCALE_SLICE_QP` | `(frameAvgQP - 1) * 118`; parsed QP is one below NVENC `frameAvgQP` | `I`, `P`, `B` | 0 | `avg_qp`, `avg_qp_norm`, `picture_type` |
| `qsvenc` | `PEL_QP_SCALE_SLICE_QP` | `QP * 118` (H.264 only) | `I`, `P`, `B` | 0 | `avg_qp`, `avg_qp_norm`, `picture_type` |

#### Lambda rounding and QP normalization

Writer evidence: [research 0111](../research/0111-ffmpeg-quality-stats-writers.md).

Callers supply `qp_scale` for the target codec (FFmpeg side-data carries raw bytes
without codec or scale tags). For AV1, callers pass `PEL_QP_SCALE_AV1_ENCODER_QP`;
`PEL_QP_SCALE_AV1_QINDEX` is refused with `PEL_ERR_INVALID` because raw AV1 qindex
cannot be normalized. For VP9, `libvpxenc` writes a 0..63 user quantizer rather
than a standard VP9 qindex. The adapter maps it to qindex with libvpx's own
table (`4 * q` up to 60, then 244, 249 and 255 for 61..63; `quantizer_to_qindex[]`
in `vp9/encoder/vp9_quantize.c`, libvpx v1.17.0) and reports it as `avg_qp` on
`PEL_QP_SCALE_VP9_QINDEX`. VP9 qindex has no normalisation, so `avg_qp_norm`
stays clear. A VP9 `quality` that is not a multiple of 118 returns
`PEL_ERR_INVALID`, and a quantizer above 63 returns `PEL_ERR_RANGE`.
`pel_tlm_adapter_caps(PEL_TLM_ADAPTER_FFMPEG_QUALITY_STATS, PEL_TLM_CODEC_VP9)`
includes `PEL_TLM_F_AVG_QP` and excludes `PEL_TLM_F_AVG_QP_NORM`.

When `quality` is 0 (`libaomenc`), QP is considered not reported: `avg_qp` and
`avg_qp_norm` bits remain clear and their values stay 0.0f, with `qp_scale` set to 0.
A frame coded at QP 0 (lossless) also carries `quality` 0; the side data cannot
tell the two apart, so such a frame reports no QP either.

When `quality > 0` (for codecs other than VP9), `qp = (float)quality / 118.0f`.
Lambda is not integer-rounded, preserving fractional quantizers when encoders scale
sub-integer QPs by `FF_QP2LAMBDA` (= 118). Exact integer multiples of 118 map exactly
to whole-number float32 values. `pel_qp_normalize()` validates that `qp` falls
within the native scale bounds and computes `avg_qp_norm`.

#### Picture type mapping

Picture types 1..3 map to `PEL_PICTURE_I`, `PEL_PICTURE_P`, and `PEL_PICTURE_B`
with `PEL_TLM_F_PICTURE_TYPE` set. Type 0 (`AV_PICTURE_TYPE_NONE`) and types 4..7
(`S`, `SI`, `SP`, `BI`) leave `PEL_TLM_F_PICTURE_TYPE` clear and `picture_type = 0`
("not reported"). Values above 7 are rejected with `PEL_ERR_RANGE`.

#### SSE to PSNR calculation

When `plane_samples` is non-NULL, nonzero elements `plane_samples[i]` define
sample counts for plane `i` (`0 = Y`, `1 = U`, `2 = V`). For planes
`0 <= i < min(error_count, 3)`:

- `peak = (1 << coded_bit_depth) - 1`
- `mse = (double)sse / (double)plane_samples[i]`
- PSNR capped at 100 dB (when `sse == 0` or when MSE is tiny, matching libaom,
  libvpx, and SVT-AV1 convention).
- Otherwise, `psnr = 10.0 * log10((peak * peak) / mse)` clamped to `<= 100.0 dB`.
- If any PSNR plane is populated, `metric_source` is set to
  `PEL_TLM_METRIC_ADAPTER_SSE`.
- If `plane_samples` is NULL or an element is 0, PSNR for that plane is not
  computed.

## Field-name parity (issue #220)

Both repositories load the same registry file,
`libpelorus/schema/telemetry-fields.json`. Pelorus owns it, and VMAFx mirrors
it byte for byte from VMAFx/vmafx#2271 on. Each repository checks the
direction it can break:

| File | Owner | Loaded by |
|---|---|---|
| `libpelorus/schema/telemetry-fields.json` | Pelorus | Pelorus check; VMAFx check (through the mirror) |
| VMAFx stream-metadata field list (same shape, `schema` `vmafx/stream-metadata-fields/1`, each field marked `pelorus: shared` or `vmafx_only`, plus a top-level `not_carried` list) | VMAFx (#2271) | VMAFx check; Pelorus check through a pinned snapshot `libpelorus/test/fixtures/vmafx-stream-metadata-fields.json` whose `source` member names `VMAFx/vmafx@<40-hex sha>:<path>` |

The comparator
[`scripts/check-telemetry-field-parity.py`](../../scripts/check-telemetry-field-parity.py)
applies these rules and prints both names on any difference:

1. Each file parses, carries its expected `schema`, has at least one field and
   no duplicate key. An empty or malformed file is an error (exit 2), never
   a pass.
2. Every Pelorus `shared` key is either a VMAFx `shared` field with the same
   `json` type and `unit`, or listed in VMAFx's `not_carried`. Otherwise the
   check fails with "missing in vmafx: KEY".
3. Every VMAFx `shared` field exists in the registry as `shared` with the same
   type and unit. Otherwise the check fails with "missing in pelorus: KEY" or
   "type/unit differs: KEY".
4. A VMAFx-only key that equals a registry key fails: the same name must mean
   the same field.
5. Every registry key with a bit has its `PEL_TLM_F_<KEY>` define in
   `interop.h` at that bit, and `interop.h` has no other `PEL_TLM_F_*`.

`--self-test` plants one failing case for each rule (a renamed key on each
side, a one-sided key on each side, an empty file, malformed JSON, a unit
difference, a bit difference) and one matching pair that must pass. The
fast-suite test runs every rule against the pinned snapshot. Without the
snapshot it exits 77 with the reason "VMAFx field list not pinned
(VMAFx/vmafx#2271)"; Meson reports SKIP, and `scripts/check-test-skips.py`
fails it because the test is not on the declared skip list.
[`docs/metrics/encoder-telemetry.md`](../metrics/encoder-telemetry.md) names
the pinned VMAFx revision.

```bash
python3 -I scripts/check-telemetry-field-parity.py               # 0
python3 -I scripts/check-telemetry-field-parity.py --self-test   # 0
python3 -I scripts/check-telemetry-field-parity.py --vmafx FILE  # any VMAFx list
```

## How VMAFx re-vendors ABI 1.4

1. The Pelorus ABI 1.4 pull request merges, and a Pelorus release contains it.
   VMAFx ADR-1276 pins reviewed released commits only.
2. VMAFx sets `PELORUS_VENDOR_SHA` to that commit and runs
   `scripts/sync-pelorus-interop.sh --update <pelorus checkout>`. Then it runs
   the script without `--update`, which must report no drift.
3. The re-pin touches only the existing ten mirrored files: `interop.h`
   (sections i and j, the motion field, the `PEL_TLM_F_*` bits),
   `interop.c` (`section_bit_valid`, `pel_blob_pack_into`, `pel_blob_map`,
   `pel_encode_record_digest_text`),
   `libpelorus/include/pelorus/pelorus.h` (`PEL_ERR_MISMATCH`),
   `libpelorus/src/version.c` (its `pel_result_str` text) and the conformance
   fixture. No new manifest row is needed at RC4.
4. One prerequisite is already known on the VMAFx side. `render_vendor`
   expects the former 17-line BSD+Patent header, but Pelorus files now open
   with the 6-line EUPL-1.2 header (ADR-0171). The EUPL re-vendor that
   VMAFx schedules together with ABI 1.4 updates that check. Every file this
   specification adds uses the EUPL header and exactly one
   `#include "pelorus/..."`.
5. With VMAFx/vmafx#2271 (VMAFx 0.10.0), VMAFx adds a verbatim manifest row for
   `libpelorus/schema/telemetry-fields.json`. JSON has no comment syntax for
   the banner.

## Per-encoder coverage matrix (issue #263)

Each adapter parses external or engine-generated encoder logs and side data into the canonical `PelorusEncTelemetryInput` representation. A field's presence bit in `present_mask` is set only when the underlying encoder source reports that metric; absent fields remain zero with their bit clear.

| Field | x264 stats | x265 CSV | SVT-AV1 stat file |
|---|---|---|---|
| Adapter ID | `PEL_TLM_ADAPTER_EXTERNAL` | `PEL_TLM_ADAPTER_X265_CSV` | `PEL_TLM_ADAPTER_SVTAV1_STAT_FILE` |
| Native QP scale | `PEL_QP_SCALE_SLICE_QP` | `PEL_QP_SCALE_SLICE_QP` | `PEL_QP_SCALE_AV1_ENCODER_QP` |
| `display_index` | yes | yes | yes |
| `decode_index` | yes | yes | no |
| `frame_bytes` | yes | yes | yes |
| `header_bits` | yes | no | no |
| `residual_bits` | yes | no | no |
| `avg_qp` | yes | yes | yes |
| `avg_qp_norm` | yes | yes | yes |
| `psnr_y/u/v` | no | no | yes |
| `ssim_y` | no | no | yes |
| `intra/inter/skip_fraction` | no | no | no |
| `picture_type` | yes | yes | no |
| `key_frame` | yes | yes | no |
| `reference` | yes | yes | no |
| `shown` | yes | yes | no |
| `scene_cut` | no | yes | no |
| `qp_map` | no | no | no |
| `bits_map` | no | no | no |
| `mode_map` | no | no | no |
| `coded_bit_depth` | yes | yes | yes |

### Native QP scales and normalisation paths

Every adapter normalises its reported native QP to an H.264-equivalent value via `pel_qp_normalize()`:

- **x264 stats**: uses `PEL_QP_SCALE_SLICE_QP` (H.264 slice QP, valid range `-6 * (coded_bit_depth - 8)` to 51). The parser reads adaptive-quantization average QP (`aq:`) from pass-1 stats. Because H.264 slice QP is the canonical reference scale, `pel_qp_normalize()` applies identity mapping (`*out_norm = qp`).
- **x265 CSV**: uses `PEL_QP_SCALE_SLICE_QP` (HEVC slice QP, valid range `-6 * (coded_bit_depth - 8)` to 51). The parser reads the mandatory `QP` column. Because HEVC slice QP uses the same 6 dB / double-step logarithmic progression as H.264, `pel_qp_normalize()` applies identity mapping (`*out_norm = qp`).
- **SVT-AV1 stat file**: uses `PEL_QP_SCALE_AV1_ENCODER_QP` (valid range 0..63). The parser reads `Average QP:` (which SVT logs as `round(mean qindex / 4)`) and inverts SVT's `av1_encoder_qindex` mapping table to reconstruct floating-point encoder QP. `pel_qp_normalize()` maps the encoder QP through the `av1_encoder_ac_qtx` AC quantiser step lookup table with the logarithmic formula `6.0f * log2f((qtx / scale) / 0.625f)` and linear interpolation between adjacent integer points.

## Tests

| Acceptance (issue) | Test |
|---|---|
| #86 item 1 (adapters): a truncated or field-shifted stats file is an error | `telemetry_adapter_test.c` gives each parser a planted truncated and shifted row; each returns `PEL_ERR_TRUNCATED`/`PEL_ERR_INVALID` and leaves the record unchanged |
| #86 item 2 (adapters), #111 item 2: matched QP agrees within one step | the x264 QP 32, x265 QP 32 and SVT-AV1 QP 34 fixtures, recorded from one clip, produce `abs(avg_qp_norm difference) <= 1.0` for every pair; the test separately requires the native-QP difference between each H.26x encoder and SVT-AV1 to exceed 1.0, and every matched x264 frame to report QP 32 |
| #86 item 3: "not reported", not zero | `telemetry_adapter_test.c` matches each record mask to `pel_tlm_adapter_caps()` and checks absent fields remain zero; `telemetry_test.c` checks clear-bit values fail and reported zero remains valid |
| #86 item 4 and #218: layout lock and fixture | `_Static_assert` sizes 104, 48, 36 plus every member offset in `interop.h`; `libpelorus/test/interop_test.c` packs and parses every new section and reads a 1.3-sized motion section as absent by size; `ffmpeg-patches/test/mc_stats_test.c` (`bsize` 8, 16, 32 write 3, 4, 5; other edges write 0); `ffmpeg-patches/test/pelorus_sidedata_test.c` (the named edge wins, also on a 1x1 frame and on grids that inference cannot resolve) |
| #221 | `libpelorus/test/telemetry_test.c` includes `pelorus/telemetry.h` first and builds without FFmpeg include paths; a hand-filled `external` input packs and parses; an out-of-range enum and an oversized grid return `PEL_ERR_INVALID`/`PEL_ERR_RANGE` |
| #220 | the Meson tests `telemetry-field-parity` (against the pinned VMAFx list) and `telemetry-field-parity-self-test` |
| #111 (x264 adapter) | `telemetry_adapter_test.c` parses the real 30-frame x264 0.165 stats fixture, checks pre/post-AQ mapping and high-bit-depth offsets, all five frame types, empty/headerless input, capacity/bounds and atomic rejection of truncated or shifted records |
| #111 (VVenC adapter) | `telemetry_adapter_test.c` parses the real 10-frame VVenC v1.14.0 log fixture, rejects planted syntax/metrics corruptions, enforces divisible-by-8 bits, maps slice picture type, validates TId 0..6, and maps lossless PSNR inf to 100.0 dB |
| #263 (telemetry coverage) | `telemetry_adapter_test.c` covers truncated and shifted rows, `test_matched_qp` cross-adapter agreement, and absent-bit checks per adapter; `telemetry_test.c` `test_pack_map_cap` verifies the `PEL_TLM_MAP_MAX_ELEMS` boundary pack and rejection; documented in the per-encoder coverage matrix above |
