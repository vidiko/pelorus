<!-- markdownlint-disable MD013 -->
# Agent guide — ffmpeg-patches/

Pelorus ships ordered patch stack against exact FFmpeg tag and peeled commit
in root `build-config.env`, applied on top of shared FFmpeg fix series pinned
there (`FFMPEG_SERIES_*`, ADR-0185). Current baseline: FFmpeg n9.0.2, series
`v0.5.0`. Parent rules in
[`../AGENTS.md`](../AGENTS.md) also apply;
[ADR-0104](../docs/adr/0104-ffmpeg-patch-stack.md) governs delivery model.

## Source and generated artifacts

Layout tree: [patch reference](../docs/development/ffmpeg-patch-invariants.md#layout).

- Edit `files/`, shader sources, hand diffs, or commit-message inputs; never
  hand-edit numbered patch.
- Regenerate with `FFMPEG_REPO=/absolute/path ./generate.sh`. Script reads
  tag and commit from `build-config.env`, verifies tag peels to pinned
  commit, uses isolated worktree, must be byte-stable on second run.
- Shared series first, everywhere: `generate.sh`, both replay scripts, tester
  Containerfile call `scripts/fetch-ffmpeg-series.sh` (sha256 pin, `cosign`,
  `gh attestation verify`, base check; fail closed; needs network, cosign,
  authenticated `gh`), `git am` its `series.txt`, then Pelorus patches.
  `generate.sh` formats range above `SERIES_TIP`; names map by position.
- Generic FFmpeg fix (stock file, no Pelorus name) -> vidiko/ffmpeg-patches,
  never this stack. Series bump = `FFMPEG_SERIES_TAG`, `_COMMIT`, `_SHA256`
  together, `--self-test`, regenerate twice, replay.
- Replay entire cumulative series with `test/build-and-run.sh`. Per-patch
  `git apply --check` = no substitute.
- New `libavfilter/*.c` files: FFmpeg LGPL-2.1 header naming Lusoris; LGPL-2.1-or-later per `REUSE.toml`. Scripts, tests outside FFmpeg tree: EUPL-1.2 SPDX header (ADR-0171).

## FFmpeg 9 Vulkan model

- Model filters on FFmpeg 9's `vf_gblur_vulkan.c` / `vf_nlmeans_vulkan.c`:
  `FFVulkanContext` first, lazy pipeline initialization, explicit descriptors,
  specialization constants, push constants matching std430, precompiled
  SPIR-V shader.
- Only shipped shader source for filter:
  `files/vulkan/pelorus_<name>.comp.glsl`. `generate.sh` copies it to
  `libavfilter/vulkan/`, registers its `.spv.o`; C filter links generated
  `ff_pelorus_<name>_comp_spv_data[]` symbol. Do not reintroduce runtime or
  inline GLSL. `libpelorus/shaders/*.comp` = standalone references compiled
  by Pelorus's fast gate, not second implementation to synchronize
  (ADR-0143).
- Compute filters use `*_filter_deps="vulkan spirv_compiler"`. `libpelorus`
  = no FFmpeg config component; must not appear in `_deps`. Filters that
  consume it use guarded `require_pkg_config` probe plus symbolic
  `*_filter_extralibs="libpelorus_extralibs"` assignment. Never add
  libpelorus to global executable extralibs: per-filter assignment also
  closes `avfilter_extralibs` and generated `libavfilter.pc` for static
  consumers. Pure transforms do not link it.
- Descriptor binding order and push-constant layout: hand-maintained across
  C and GLSL. Specialization IDs 253/254/255 reserved for workgroup size.
- Keep luma-only accesses to unsized per-plane image arrays behind explicit
  specialization constant, even when value always zero. Literal `[0]` lets
  `glslc` contract SPIR-V descriptor to one element while FFmpeg still binds
  every frame plane. C specialization list and GLSL `constant_id` = one
  contract.
- Current and reference inputs share one `AVVkFrame` -> enqueue its
  dependency, create its views, transition its image only once. Overlapping
  barriers for same image in one dependency = invalid on strict drivers.

## Rebase-sensitive invariants

Numbers stay fixed: ADRs and rebase notes cite them. Items 2, 6, 7, 9, 10,
12-17 = rule only; read their full text in [patch reference](../docs/development/ffmpeg-patch-invariants.md)
before touching that patch, header or smoke.

1. Filter registration touches `configure`, `libavfilter/Makefile`,
   `libavfilter/allfilters.c`; Vulkan filters also register shader object in
   `libavfilter/vulkan/Makefile`. Link final FFmpeg binary: object-only build
   does not prove embedded SPIR-V or `-lpelorus` wiring.
2. Logical sample domain (ADR-0147): `pelorus_vulkan_sample.h` before math, divide at
   store; `code_max` = specialization constant; denoise push block <= 128 bytes.
3. `planes` AVOption selects physical planes. Selected semi-planar chroma
   plane contains both U and V; both components must be processed. Scalar
   kernels use read-modify-write -> packed or otherwise unowned components
   preserved. Validate selected and pass-through paths on-device.
4. Any consumed `libpelorus` surface change -> its canonical consumer,
   regenerated numbered patch, docs, full-series replay in same PR. Public
   side-data ABI stays append-only.
5. GLSL reserved words = invalid identifiers. Compile every canonical shader
   before regeneration. Compilation alone does not validate descriptor order,
   component preservation, or runtime image formats.
6. NVENC and QSV ROI patches (0004/0005): hand-maintained libavcodec diffs. QSV dense
   `mfxExtMBQP` and stock `mfxExtEncoderROI`: mutually exclusive; never rescan
   `q->param.ExtParam` per frame; never share mutable map scratch (ADR-0146).
7. Other hand-maintained encoder diffs: compile each in its feature-enabled
   configuration; default FFmpeg build may omit those TUs.
8. `vf_pelorus_scenecut` = metadata-only: no Vulkan dependency or shader, but
   links libpelorus. `dehalo`, `aa`, `deblock`, `borderfix` = pure
   transforms: Vulkan/SPIR-V dependencies, no libpelorus link, no interop side
   data.
9. Number 0021 retired (ADR-0185): never reuse, never renumber 0022/0023; new
   patches append after 0023.
10. Patch 0022, NVENC `udu_sei`: one call, `pelorus_udu_carrier()`, right after
   `av_memdup()`; never edit series or upstream lines. Budget charges carrier,
   never blob. New section with maps -> `pel_sei_map_fields` +
   `PEL_SEI_STRIPPABLE`. Smokes, skip names, mc gain record: reference.
11. Every ephemeral `git am` replay supplies `Pelorus-Replay` committer
   identity, neutralizes signing, hooks, and diff ordering, and passes
   `--no-gpg-sign --no-verify`. Do not rely on workstation's global Git
   configuration; hosted runner intentionally has no identity.
12. Patch 0023, QSV `udu_sei` budget: needs 0019 and 0022; plain blob form, never
   NVENC carrier.
13. Output pools (ADR-0184): new frame-writing filter routes output pad through
   `files/pelorus_vulkan_pool.h`; never fall back to OPTIMAL when `drm`
   requested; never patch stock `vulkan_filter.c` or `hwcontext_*.c` for this.
14. vmafx-series coexistence (#160): `test/series-coexistence.sh`, both orders;
    never hide conflict with 3-way auto-resolution.
15. Input layouts (ADR-0201): new layout = allow-list entry +
    `test/vulkan-format-matrix.sh` row in same PR; never deny list.
16. Plane size (ADR-0202): shaders never call `imageSize()`; use
    `pel_plane_size()` + `pel_vk_spec_add_frame_size`.
17. Mc predictors (ADR-0260): `pelorus_mc_pred.comp.glsl` stays bit-exact with
    `pel_mc_build_predictors()`; `PelorusMcPrefix` handoff offset
    `static_assert` stays valid.
    `meta=1` (ADR-0262): submit first, wait oldest fence, publish at emit only.

## Required checks

Before calling patch-stack change complete:

1. format touched C and shell-check touched shell;
2. compile all canonical GLSL and run Pelorus fast suite;
3. regenerate twice and compare bytes;
4. replay shared series plus all 22 patches at pinned FFmpeg commit;
5. build/link/smoke relevant feature-enabled FFmpeg configuration;
6. install static FFmpeg libraries and compile/run external
   `pkg-config --static libavfilter` consumer, asserting its link flags include
   `-lpelorus`; and
7. run affected Vulkan formats and plane masks on hardware. No device
   available -> record that row as unexecuted; compile success = no runtime
   evidence.

Never insert implicit `hwdownload` between Pelorus stages: pipeline must stay
zero-copy. Never release `pel_blob_pack` allocation with `av_free`; wrap it in
`AVBufferRef` whose callback calls `pel_blob_free`.
