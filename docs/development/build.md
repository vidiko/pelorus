<!-- markdownlint-disable MD013 -->
# Building Pelorus

## libpelorus (the core)

Meson + Ninja.

```bash
meson setup build
ninja -C build
python3 scripts/run-meson-test.py -C build --suite=fast  # interop ABI + UTF-8 paths + shader-compile checks
ninja -C build install                # install lib + headers + pkg-config
```

Every libpelorus parameter that names a file is UTF-8 on every platform
([ADR-0149](../adr/0149-windows-utf8-paths.md)); see
[docs/api/interop-abi.md](../api/interop-abi.md#x265-csv-reader-the-runnable-closed-loop-adr-0122).

Options (`meson_options.txt`):

| Option | Default | Effect |
| --- | --- | --- |
| `tests` | true | build + register the libpelorus test suite |
| `shaders` | true | compile the standalone reference `.comp` shaders to SPIR-V (needs glslang) |
| `tools` | true | build the libpelorus CLI demonstrators (`pelorus_qp_report`; not installed) |

### SEI fit tests

`ffmpeg-patches/files/pelorus_sei_fit.h` keeps the `hevc_nvenc` SEI rules
Pelorus decides with: the 1024-byte non-VCL limit with its 256-byte reserve,
FFmpeg's 512-byte payload limit, the emulation-prevention count and the
truncation rule ([ADR-0236](../adr/0236-sei-fit-merged-form.md)). The fast
suite checks them without an FFmpeg tree or the shared series. `sei-fit` must
pass. `sei-fit-planted-reserve`, `-payload`, `-epb`, `-truncated` and
`-charge` build the same test against a copy of the header with that one rule
changed (`scripts/plant-header.py`); their checks must fail, and such a
planted build exits 0 only then (1 when nothing caught the plant), so the
tester kit runs them like any fast test. The `core`, `sanitizers`
and `windows` CI jobs pass `--require` for all six to
`scripts/check-test-skips.py`, so a skip or a missing test fails the job.

### Telemetry-adapter locale probes

The encoder-telemetry text adapters parse dot-decimal numbers through a
call-local C locale. Meson checks `newlocale`, `freelocale` and `strtod_l` at
configure time on POSIX systems, and `_create_locale`, `_free_locale` and
`_strtod_l` on Windows UCRT. A missing symbol stops configuration with the
symbol and platform in the error. Linux probes define `_GNU_SOURCE`, matching
the feature-test macro used by the adapter translation unit.

Non-Windows builds link libm; Meson carries that dependency into the installed
pkg-config metadata so static consumers receive it through `Libs.private`.
The Linux `core` CI job installs locale data and generates `de_DE.UTF-8` before
the fast suite. `pelorus:enc-telemetry-adapters-locale` then changes
`LC_NUMERIC` to a comma-decimal locale and verifies that both adapters still
parse dot decimals. Local systems without `de_DE.UTF-8`, `de_DE.utf8` or
`fr_FR.UTF-8` emit the named skip recorded in
[`.config/test-skips.json`](../../.config/test-skips.json); the ordinary
`pelorus:enc-telemetry-adapters` test still runs all other adapter checks.

### Host-pipeline integration test

```bash
meson test -C build --suite=integration --print-errorlogs
```

`pelorus:host-pipeline` (`libpelorus/test/integration/`: `main` in
`host_pipeline_test.c`, one unit per stage; also in the `fast` suite) runs the
producer and the consumer side of the side-data path in one process, through
the public headers only:

1. **Encode record and film grain.** The producer builds the provenance JSON
   for an x265 option string and a deband filter, hashes it into an
   encode-record section, reads a film-grain section from
   `libpelorus/test/fixtures/grain/libaom-3.15.2-fgtest1.tbl`, packs both
   into one blob and wraps it in the SEI carrier. The consumer unwraps the
   carrier, checks the blob byte for byte and its header fields, verifies the
   JSON against the record digest and converts the grain from AV1 to H.274
   and back. The whole film-grain section, as parsed and again as unwrapped,
   must equal the values of the decoded stream below, which the test writes
   out itself instead of taking them from the parser.
2. **Encoder telemetry.** Each of the 10 frames of
   `libpelorus/test/fixtures/telemetry/x265-4.3-qp32.csv` goes through
   telemetry pack, carrier and unwrap; the unwrapped blob must equal the
   packed one byte for byte, and its telemetry section field for field the
   section the CSV parser produced.

Negative cases must fail with the named code: a flipped JSON or digest byte
(`PEL_ERR_MISMATCH`), a 0x00 byte inside the COBS stream or a carrier cut
inside its first COBS block (`PEL_ERR_ABI`), a foreign UUID, a carrier shorter
than the UUID or a header-only blob searched for an encode record
(`PEL_ERR_ABSENT`), and an 8-byte encode-record section (`PEL_ERR_INVALID`).
Carrier encode, unwrap scratch and telemetry pack each return `PEL_ERR_RANGE`
one byte below the required size and succeed at it.

The grain conversion is lossy, so the test bounds each fidelity loss at the
loss measured on this fixture times 1.2, rounded up: AV1 to H.274 below 0.117,
H.274 to AV1 below 0.136, descriptor comparison below 0.226 and luma sigma
error below 0.091. Each loss must also be finite and above zero: a NaN sigma
drops out of the loss maximum and would read as zero loss.

The table is frame 0 of `ffmpeg-patches/test/fixtures/grain-av1-fgs.ivf`
(libaom 3.15.2 with `film-grain-test=1`,
[ADR-0212](../adr/0212-grain-scoring-av1-libdav1d.md)), decoded by libdav1d
with `-export_side_data film_grain` and printed by `showinfo`. The exported
`uv_mult` and `uv_mult_luma` are converted back to coded values by adding 128,
`uv_offset` by adding 256, and `pel_grain_table_write` writes the result once
more for canonical spacing. Every field matches the decoded stream except
`limit_output_range`, which the table format does not carry.

These files are also the tracked test under `**/integration/**` that the
`native-gpu-systems` profile's integration test level needs; `praetorctl audit`
reports the level as a gap without it.

## Software Vulkan lane (Mesa lavapipe)

The `lavapipe` job of `.github/workflows/ci.yml` runs the real shaders of the
patch stack on Mesa lavapipe, so a runner without a GPU still executes all
ten filters with the Khronos validation layer on. Its result is functional
evidence on software Vulkan, never GPU evidence; the research digest has the
measurements and the reasoning
([research 0228](../research/0228-lavapipe-spike.md)). On a draft pull request
it stops on purpose, like the other hosted gates.

To reproduce it locally, with `lvp_icd.json` pointing at your lavapipe (the
replay script fetches the shared series, so it needs what
[the patch stack section](#the-shared-ffmpeg-fix-series-comes-first) lists):

```bash
FFMPEG_REPO=/absolute/path/to/ffmpeg KEEP_DIR=$PWD/kept ffmpeg-patches/test/build-and-run.sh
export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/lvp_icd.json PELORUS_VALIDATE=1 \
  LD_LIBRARY_PATH=$PWD/kept/lib FFMPEG_BIN=$PWD/kept/ffmpeg
ffmpeg-patches/test/vulkan-lavapipe-guard.sh     # device, extensions, features
ffmpeg-patches/test/vulkan-lavapipe-filters.sh   # ten filters, zero VUIDs
ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak  # 3000-frame soak, side data, leaks
ffmpeg-patches/test/vulkan-format-matrix.sh
ffmpeg-patches/test/vulkan-lavapipe-report.sh    # software_vulkan, functional
```

The `--soak` step (issue #466) runs each config of the script's `SOAK_TABLE`
twice at 320x180 under validation, 300 frames and then 3000 frames. The table
holds the nine compute filters, `pelorus_denoise_vulkan` with and without its
causal frame ring, `pelorus_mc_vulkan` with `meta=0` (the GPU predictor pass
with no per-frame host wait, [ADR-0260](../adr/0260-mc-gpu-predictors.md)), and the
`pelorus_mc_vulkan` to `pelorus_denoise_vulkan` side-data chain. The source
is cut with `trim`, so every frame drains through the graph at end of
stream. Each run needs an executable coreutils `timeout` on `PATH`. A
config fails when:

- `bench: maxrss` grows by more than `SOAK_RSS_MIB` (default 16 MiB) from the
  short to the long run. On lavapipe, device memory is host memory, so a frame
  that is never unreferenced grows RSS. The floor is
  `SOAK_RSS_MIB` × 1024 / 2700 frames, about 6 KiB per frame; a planted config
  that keeps every frame grew by 276300 KiB;
- an ffmpeg run passes `SOAK_TIMEOUT` (default 600 s; SIGKILL follows
  `SOAK_KILL_AFTER` seconds later), which is how a frame or pool leak that
  blocks the graph shows;
- the validation layer reports any VUID, including Vulkan objects still alive
  when the device is destroyed;
- `showinfo` counts a different number of frames, misses the last frame, or
  counts, on any single frame, a different number of Pelorus UUID or AV1
  film-grain side-data entries than the table states.

Each soak run passes `-nostats`. Without it, ffmpeg's main thread writes a
carriage-return progress line while the filter thread writes one showinfo
side-data line in several log calls. A progress write between those calls cuts
the line, and that frame counts no entry (CI run 42494841487). A soak run whose
output holds a carriage return fails with `progress line in ffmpeg output`. The
fast-suite test `showinfo-nostats` (`scripts/check-showinfo-nostats.py`)
refuses any tracked ffmpeg command that adds showinfo without `-nostats`, and
checks each command of a chain on its own.

Run-to-run maxrss noise on lavapipe measured up to about 8 MiB (7760 KiB),
inside the 16 MiB budget. Heap leaks below the floor need a LeakSanitizer build. The soak
is software Vulkan evidence only. The NVENC side-data path has no soak:
`ffmpeg-patches/test/nvenc-udu-sei-smoke.sh` needs an NVIDIA host, caps
`FRAMES` at 64 per case and does not run in CI. `SOAK_CONFIGS=denoise_ring,mc`
narrows a local run to the named configs. CI runs the script defaults:
`scripts/check-build-config.py` rejects any `SOAK_` setting in
`.github/workflows/ci.yml`. `--self-test` plants every
failure above in a fake ffmpeg and requires each one to fail for its own
reason.

`KEEP_DIR` must be an absolute path that does not exist yet. The guard names
every missing device extension from
`ffmpeg-patches/test/vulkan-required-extensions.txt`; FFmpeg 9 itself treats
them as optional and would fall back silently.

## Native arm64 lane (Linux aarch64)

The `arm64` job of `.github/workflows/ci.yml` runs on native `ubuntu-26.04-arm`
GitHub-hosted runners ([ADR-0203](../adr/0203-arm64-ci-lane.md), issue #170).

| Scope | Platform coverage |
| --- | --- |
| What runs | Native `meson setup --werror build && ninja -C build`, fast suite (including side-data round-trip serialization against the x86-64 known-answer test byte vectors in `libpelorus/test/interop_test.c`), FFmpeg patch stack replay, Mesa lavapipe software Vulkan validation of all ten filters, the 3000-frame filter and side-data soak under validation, format matrix, and missing-device `no_device` non-failure tester report assertion |
| What does not run | No NEON SIMD kernels exist in Pelorus; no arm64 GPU evidence (lavapipe provides software functional evidence only) |
| Architecture endianness | Big-endian architectures are unsupported. The Pelorus interop ABI wire format is strictly little-endian ([interop ABI](../api/interop-abi.md#stability-rules-normative--see-interoph), [ADR-0183](../adr/0183-sidedata-zero-free-carrier.md)) |

## Windows (MSYS2 UCRT64)

libpelorus and its fast suite build natively on Windows with the MSYS2 UCRT64
toolchain (MinGW-w64 GCC on the Universal CRT). CI runs this in the `windows`
job of `.github/workflows/ci.yml` on a pinned `windows-2025` image
([ADR-0149](../adr/0149-windows-utf8-paths.md)). To reproduce it locally, open
a UCRT64 shell (`C:\msys64\ucrt64.exe`) and run:

```bash
pacman -S --needed mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-meson \
  mingw-w64-ucrt-x86_64-ninja mingw-w64-ucrt-x86_64-python \
  mingw-w64-ucrt-x86_64-glslang mingw-w64-ucrt-x86_64-shaderc
git config --global core.autocrlf false   # build the same bytes as Linux
meson setup build && ninja -C build
meson test -C build --suite=fast --print-errorlogs
meson test -C build path-utf8 --verbose   # the UTF-8 path contract transcript
```

From PowerShell, set `$env:MSYSTEM='UCRT64'` and `$env:CHERE_INVOKING='1'`, then
run `C:\msys64\usr\bin\bash.exe -lc '<commands>'`.

CI installs with `update: false`: the packages come from the sync database
bundled in the MSYS2 base archive of the pinned `setup-msys2` release, not
from a fresh `pacman -Sy`. A local MSYS2 that is kept up to date can therefore
run newer packages than CI. The job's receipt step prints `pacman -Q` for the
six packages, so the two can be compared.

Windows-specific behavior of the suite:

- **`path-utf8`** asserts the Windows half of the UTF-8 path contract. It
  creates a directory + file named with Latin-1, CJK, and an astral emoji
  through `_wmkdir` and an exclusive `_wopen`, then reads them back through
  `pel_x265_csv_parse`'s UTF-8 path. It checks that ill-formed UTF-8 returns
  `PEL_ERR_INVALID` with `errno == EILSEQ`, that an over-long path returns
  `PEL_ERR_ABSENT` with `errno == ENAMETOOLONG`, and that a `\\?\` path past
  `MAX_PATH` opens. On POSIX the same test asserts the literal `fopen`
  pass-through instead. The test avoids the C11 `"wx"` open mode, which the
  legacy `msvcrt.dll` runtime rejects, so it also passes with a non-UCRT
  MinGW-w64 GCC; UCRT64 remains the toolchain CI tests.
- **Shader compile checks** discard their SPIR-V to `NUL`, not `/dev/null`: a
  MinGW `glslangValidator` would otherwise write a real `\dev\null` file.
- **`build-config-sync`** runs `scripts/check-build-config.py` without
  `--self-test` on Windows. The self-test's Git fixtures model the Linux-only
  FFmpeg replay; MSYS2 argument globbing and Python's CRLF text mode break them,
  and the Linux jobs run the full self-test on every PR.
- **`suppression-markers`** (the tree scan) is not registered on Windows: it
  lists files with `git ls-files`, and the MSYS2 leg has no git on `PATH`.
  `suppression-markers-self-test` runs the planted cases there.
- **`python-empty-except`** and **`python-argv`** (the tree scans) are not
  registered on Windows for the same reason: they list tracked files with
  `git ls-files`. `python-empty-except-self-test` and `python-argv-self-test`
  run their planted cases there.

## Windows (cl.exe and clang-cl)

The `windows-msvc` job of `.github/workflows/ci.yml` builds libpelorus, the
tools and the tests with cl.exe and with clang-cl under `--werror`, then runs
the fast suite ([ADR-0242](../adr/0242-msvc-clang-cl-ci-leg.md)). You need
Visual Studio 2022 with the C++ workload, LLVM on `PATH` for the clang-cl leg,
and `bash` on `PATH`: `meson.build` requires it at setup (Git for Windows
provides it). Give each compiler its own build directory, since Meson fixes the
compiler of a directory at its first setup.

From Git Bash:

```bash
python -m pip install --require-hashes -r .config/msvc-ci/requirements.txt
CC=cl meson setup --vsenv --werror build-cl -Ddefault_library=static -Dshaders=false
meson compile -C build-cl
meson test -C build-cl --suite=fast --print-errorlogs
```

From PowerShell:

```powershell
python -m pip install --require-hashes -r .config/msvc-ci/requirements.txt
$env:CC = 'cl'
meson setup --vsenv --werror build-cl -Ddefault_library=static -Dshaders=false
meson compile -C build-cl
meson test -C build-cl --suite=fast --print-errorlogs
```

For the other leg, set the compiler to `clang-cl` and use `build-clang-cl`. The library is static here: libpelorus
carries no `__declspec(dllexport)` annotations, and cl.exe and clang-cl export
no symbol from a DLL without them. The reference shaders compile in the Linux
and MSYS2 jobs. icx-cl is not in CI.

The FFmpeg patch-stack scripts below remain Linux-only.

## FFmpeg filters (the patch stack)

Requires `libpelorus` installed (visible to `pkg-config`) plus a Vulkan loader +
SPIR-V compiler, and `cosign` plus an authenticated `gh` for the shared series
below.

```bash
cd ffmpeg-patches
FFMPEG_REPO=/absolute/path/to/ffmpeg ./generate.sh           # regenerate patches
FFMPEG_REPO=/absolute/path/to/ffmpeg ./test/build-and-run.sh # apply + build + smoke
```

Both scripts read the exact tag and peeled commit from root `build-config.env`,
verify that the qualified tag resolves to that commit, and work in an isolated
run-owned Git worktree. The committed `*.patch` files are the artifact; edit
the sources under `files/` and regenerate. Patch replay supplies its own
ephemeral committer identity and neutralizes caller signing, hooks, and diff
ordering, so the same command works on a clean CI runner and a configured
developer workstation.

`build-and-run.sh` ends with five GPU smokes and one CPU smoke: the
`hevc_nvenc` SEI smoke, the NVDEC → Vulkan → NVENC hop smoke
(`test/nvenc-cuda-hop-smoke.sh`, nine filter chains on the derived Vulkan device,
[ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md)), the documented
zero-copy recipes smoke (`test/doc-recipes-smoke.py`, runs the verbatim boundary-table
recipes across CUDA, Vulkan, VAAPI and QSV, [ADR-0240](../adr/0240-doc-recipes-run-verbatim.md)),
the Vulkan forced-keyframe smoke (`test/vulkan-forced-keyframe-smoke.sh`, 60 Vulkan HEVC
encodes with `-force_key_frames 2`, a hang fails it,
[ADR-0192](../adr/0192-series-v0.2.0-forced-keyframe-smoke.md); its header
lists `INPUT`, `RUNS`, `OUTPUT_ROOT` and `--self-test`), the
`pelorus_fgs` sidedata smoke (`test/fgs-sidedata-smoke.sh`: grain estimator,
HEVC encoder with `-udu_sei 1`, then `pelorus_fgs=source=sidedata`; one FGC SEI
per access unit, the cancel after grain stops, the 10-bit refusal and the
options-mode pass-through,
[ADR-0206](../adr/0206-fgs-bsf-per-frame-bridge.md)), the grain score smoke
(`test/grain-score-smoke.sh`: grain scoring recipe verifies decoded
grain-synthesised output vs grain-free reconstruction and strips FGC SEI,
[ADR-0207](../adr/0207-grain-scoring-decoded-output.md)), and the grain score AV1 smoke
(`test/grain-score-av1-smoke.sh`: AV1 via libdav1d,
[ADR-0212](../adr/0212-grain-scoring-av1-libdav1d.md)). The first
two need an NVIDIA driver and a Vulkan device; the third needs a Vulkan device
with HEVC video decode and encode; the fourth needs a Vulkan device plus
a working `hevc_nvenc` or libx265 (GPL builds only; the filter unwraps the UUID
every libx265 since 2.1 writes in front of the user data SEI,
[ADR-0210](../adr/0210-fgs-x265-udu-wrap.md)), and it also runs a libx265 case
when the build has libx265 (`ENCODER=libx265` runs every case on it);
the fifth needs an HEVC decoder and the `psnr` filter; the sixth needs the `libdav1d` decoder and the `psnr` filter. A host that lacks one makes a smoke skip,
and the replay then fails unless `NVENC_SMOKE_SKIP` (SEI smoke),
`NVENC_HOP_SMOKE_SKIP` (hop smoke), `KEYFRAME_SMOKE_SKIP` (keyframe smoke),
`FGS_SMOKE_SKIP` (grain smoke), `GRAIN_SCORE_SMOKE_SKIP` (grain score smoke)
`GRAIN_SCORE_AV1_SMOKE_SKIP` (grain score AV1 smoke)
`DOC_RECIPES_SKIP` (documented zero-copy recipes,
[ADR-0240](../adr/0240-doc-recipes-run-verbatim.md)) and
`MC_GAIN_SKIP` (mc subgroup gain check,
[ADR-0256](../adr/0256-mc-sad-gain-wall-time-threshold.md),
[ADR-0264](../adr/0264-mc-gain-paired-comparison.md))
name the reason each smoke prints, so a GPU host whose driver or device went
missing cannot pass by accident
([ADR-0189](../adr/0189-named-nvenc-smoke-skip.md)). On a machine without an
NVIDIA driver or Vulkan video:

```bash
NVENC_SMOKE_SKIP="Cannot load libcuda.so.1" \
  NVENC_HOP_SMOKE_SKIP="Cannot load libcuda.so.1" \
  KEYFRAME_SMOKE_SKIP="no Vulkan device with HEVC video" \
  FGS_SMOKE_SKIP="no HEVC encoder" \
  GRAIN_SCORE_SMOKE_SKIP="no HEVC decoder" \
  DOC_RECIPES_SKIP="no recipe device: cannot generate input clips" \
  MC_GAIN_SKIP="no guarded device" \
  FFMPEG_REPO=/absolute/path/to/ffmpeg ./test/build-and-run.sh
```

The mc gain check times two builds of the same stack in the same rounds: the
shipped one and one whose `pelorus_mc` shader reduces through the barrier tree
([ADR-0264](../adr/0264-mc-gain-paired-comparison.md)). The replay builds the
second binary itself, then links the shipped one again and requires it to be
byte-identical. To run the check by hand, set `FFMPEG_BIN` to the shipped binary
and `TREE_FFMPEG_BIN` to the tree binary. Generate the tree shader with
`ffmpeg-patches/test/mc-gain-smoke.py --tree-shader IN OUT`. Copy the shipped
`ffmpeg` out of the patched FFmpeg tree first, because the next step overwrites
it. Then put the generated shader in place of
`libavfilter/vulkan/pelorus_mc.comp.glsl` in that tree and run `make ffmpeg`
there. On a host with a recorded device, an unset
`TREE_FFMPEG_BIN` exits 77 with its own reason, which the
`no guarded device` allowance does not cover. Two identical files are an error.

A driver that differs from the record prints a note, and the check still
measures. Run a shader change against the existing record first. If it fails,
the gain is lost: fix the shader, and never re-record to make a slowdown pass.
Re-record with `--make-record --tree-ffmpeg BIN` after a workload change. Replace matching device
entries with the emitted lines; after a workload change, replace the whole
`devices` list, because every entry carries its `workload_sha256`. The command
validates each emitted line and fails if none are emitted. The Meson `mc-gain`
test runs serially (`meson.build`) to keep other GPU tests off the device.
`ffmpeg-patches/test/mc-gain-smoke.py --self-test` covers these rules without a
GPU.

### Windows replay (MSYS2 UCRT64)

`ffmpeg-patches/test/build-and-run.sh` also runs under MSYS2 UCRT64 bash ([ADR-0213](../adr/0213-windows-replay-tester-zip.md)). Under MSYS2, the script automatically detects the environment (`$MSYSTEM == "UCRT64"`), sets `FFMPEG_EXE="$WORKTREE/ffmpeg.exe"`, prepends `$PRIVATE_PREFIX/bin` to `PATH` (for runtime resolution of `pelorus.dll`), and strips carriage returns (`\r`) from filter and BSF registration stdout checks. When `KEEP_DIR` is set on Windows, `build-and-run.sh` copies `ffmpeg.exe` and `$PRIVATE_PREFIX/bin/*.dll` directly into `$KEEP_DIR`. The dedicated path-filtered workflow `.github/workflows/windows-tester.yml` uses this mode on `windows-2025` runners to replay the patch stack and package the `pelorus-tester-windows-x64` artifact.

### The shared FFmpeg fix series comes first

Pelorus's 23 patches do not apply to stock FFmpeg. They apply on top of the
shared FFmpeg fix series, a separate release of
[vidiko/ffmpeg-patches](https://github.com/vidiko/ffmpeg-patches) that holds the
FFmpeg fixes every VMAFx project needs
([ADR-0185](../adr/0185-shared-ffmpeg-fix-series.md)). You do not download it
by hand: `generate.sh`, `test/build-and-run.sh` and
`test/qsv-roi-regression.sh` call one script, which fetches the pinned
release, verifies it and unpacks it. The tester workflow runs the same script
on the runner, and the image build checks the pin again with `--unpack`:

```bash
scripts/fetch-ffmpeg-series.sh /absolute/path/to/new-dir   # prints new-dir/series
scripts/fetch-ffmpeg-series.sh --self-test                 # the verifier refuses planted defects
scripts/fetch-ffmpeg-series.sh --unpack TARBALL NEW_DIR    # image build only: sha256 pin, then unpack
```

What you need for the first two: network access, `cosign` on `PATH`, and
`gh auth login` or a `GH_TOKEN`.

| Variable | Use |
| --- | --- |
| `GH_TOKEN` | credential of `gh attestation verify`; CI passes `github.token` |
| `FFMPEG_SERIES_FROM` | directory with the four release files, taken instead of a download and verified the same way |
| `CURL_MAX_TIME` | download deadline per attempt in seconds, default 120 |
| `CURL_STALL_TIME` | seconds without progress before aborting an attempt, default 30 |
| `CURL_RETRY_WINDOW` | retry window in seconds, default 2 * `CURL_MAX_TIME` |

The script fails, and removes its output, when any of these does not hold:

| Check | Command it runs | What it proves |
| --- | --- | --- |
| sha256 pin | `sha256sum` against `FFMPEG_SERIES_SHA256` | the tarball is the pinned one, byte for byte |
| signature | `cosign verify-blob --bundle SHA256SUMS.sigstore.json`, identity `release-build.yml@refs/tags/<tag>` | the series repository's release workflow signed the checksums |
| checksums | `sha256sum --check --strict SHA256SUMS` | the tarball is the one the signed checksums list |
| provenance | `gh attestation verify --owner <owner of FFMPEG_SERIES_REPO>`, signer workflow, source ref and commit pinned | the series repository's release workflow built the tarball from `FFMPEG_SERIES_COMMIT` at that tag on a GitHub-hosted runner |
| base | `base.env` of the tarball against `build-config.env` | the series was made for the pinned FFmpeg release |

The script also refuses a tarball whose members leave its top-level directory
or are not plain files, and a `series.txt` that lists a missing patch. The fast
test `fetch-ffmpeg-series-fail-closed` (`scripts/test-fetch-ffmpeg-series.py`)
plants those defects and the sha256 and base ones without network; the
signature and provenance defects are planted by `--self-test`, which the
`ffmpeg-stack` CI job runs.

The provenance check looks the attestation up by owner, not by repository:
once a repository moves to another owner, GitHub answers 404 for the
repository-scoped lookup (`--repo`) of attestations made before the move, while
the owner that made them still serves them (CI run 44437030385). The signer
workflow, source ref and source commit stay pinned, so an attestation from
another signer workflow, tag or commit fails. The lookup itself no longer names
the repository that asked for the attestation; the pinned sha256 of the archive
still fixes its bytes.

Apply order, wherever FFmpeg is patched: the series in its own `series.txt`
order, then `ffmpeg-patches/series.txt`. To do it by hand, in an FFmpeg
checkout of `FFMPEG_COMMIT`:

```bash
series="$(scripts/fetch-ffmpeg-series.sh "$PWD/../series-release")"
grep -Ev '^(#|$)' "$series/series.txt" | sed "s#^#$series/patches/#" | xargs git -C /path/to/ffmpeg am --3way
grep -Ev '^(#|$)' ffmpeg-patches/series.txt | sed "s#^#$PWD/ffmpeg-patches/#" | xargs git -C /path/to/ffmpeg am --3way
```

`build-config.env` holds the pin: `FFMPEG_SERIES_REPO` (the series
repository, `vidiko/ffmpeg-patches`), `FFMPEG_SERIES_TAG`, `FFMPEG_SERIES_COMMIT`
(the commit the tag names) and `FFMPEG_SERIES_SHA256` (of the tarball). To
move to another series release, change the last three together from that
release's notes, run `scripts/fetch-ffmpeg-series.sh --self-test` (it
downloads the release, so it needs the network, `cosign` and `gh` too),
regenerate twice and replay. Number 0021 of the Pelorus stack is retired: that
fix is series patch 0001 now.

### Apply order with the vmafx series

The sibling vmafx project (the VMAF extension and orchestration layer,
pronounced “vee-maf-ex”) ships another FFmpeg patch series. Check it against
the Pelorus stack before combining the projects:

```bash
FFMPEG_REPO=/absolute/path/to/ffmpeg \
VMAFX_SERIES_DIR=/absolute/path/to/vmafx/ffmpeg-patches \
ffmpeg-patches/test/series-coexistence.sh
```

The input is the `ffmpeg-patches/` directory inside a full vmafx checkout: the
checker reads patch names and numbers from its `series.txt` and compiles the
vendored interop header and source under the sibling `core/` directory. A
series-only extraction is insufficient. `VMAFX_SERIES_DIR` is an unverified,
unpinned input (unlike the pinned, checksum-verified shared series); the
checker records its commit and dirty state in its output. The checker creates
detached worktrees at the FFmpeg tag pinned by `build-config.env`, fetches and
verifies the shared series, then measures both cumulative orders:

1. shared fixes → vmafx → Pelorus (preferred candidate);
2. shared fixes → Pelorus → vmafx (reverse measurement).

`SHARED_SERIES_DIR` may name a Git checkout containing the pinned shared-series
commit to avoid fetching it again; the checker compares `base.env`,
`series.txt`, and every applied patch body against `FFMPEG_SERIES_COMMIT` before
use. `BUILD` accepts `0` (the default) or `1`. With `BUILD=1`, the checker
builds and installs a private libpelorus, configures Vulkan, all ten Pelorus
filters, and the `pelorus_fgs` bitstream filter, links FFmpeg, then checks every
registration by its exact name. `JOBS` defaults to 4 and cannot exceed 4. When
`pkg-config` cannot resolve `libvmaf`, that optional reader build is disabled
with a named `SKIP:` reason checked by `test/named-skip.sh`. ABI probes use
`CC`, which defaults to `cc`.

Every patch first passes `git apply --check` against the cumulative tree. The
checker is an overlap detector using `git apply --check` (no three-way merge); it
reports textual hunk collisions across patch series and does not replace
`test/build-and-run.sh`, which performs full three-way `git am` replay,
configure, build, link, and runtime smoke testing of the Pelorus stack. A
failure prints the current patch and its conflicting patch or cumulative-tree
predecessor, plus the file and unified-diff hunk headers, before the worktree is
removed. `--self-test`, wired into the Meson fast suite, plants a same-line
collision and a non-overlap context failure, guards the side-data call flow,
verifies that planted failing `CC=false` probes and bad `JOBS` inputs are
rejected, and also proves two non-overlapping controls.

The measurement on 2026-10-15 found neither order supported: both stop at the
`configure` hunk shared by vmafx's `vmaf_pre` registration and Pelorus's first
filter registration. Do not combine these revisions by relying on a three-way
auto-resolution. Re-run the command after either series changes; the full
fingerprints and five commonly touched files are in
[research 0160](../research/0160-series-coexistence.md).

The checker also verifies the reader contract without depending on a numbered
vmafx patch. It retains the final shared-plus-vmafx cumulative tree when the
combined order is blocked and requires that tree's applied `vf_libvmaf.c` to
pass `AV_FRAME_DATA_SEI_UNREGISTERED` to `vmaf_set_perceptual_sidedata`. Two
compiled probes compare
`PelorusSideData`, every header and directory offset, the three section layouts
the reader consumes, the magic, ABI major, UUID length, and reader-visible
section identifiers between Pelorus and vmafx. The vmafx reader's ABI minor may
be older because those raw in-filtergraph blob fields are append-only; it may
not be newer than the producer. This does not validate ABI 1.5's zero-free COBS
carrier: the ABI 1.3 vmafx reader recognizes only the raw Pelorus UUID, so the
encoded carrier path is outside this coexistence check.

## Repository verification entry points

```bash
make verify-native
make verify-offline
```

`make verify-native` is the primary product gate. It configures and builds with
Meson/Ninja, runs the fast suite, checks C formatting and clang-tidy, and checks
that `CHANGELOG.md` matches `changelog.d/`. `make verify-offline` runs the same
checks without `python-lint`, requiring no network access. Override `BUILD_DIR`
to use another Meson tree, for example `BUILD_DIR=build-asan make verify-native`.

A test that exits 77 is a skip, and `meson test` exits 0 for it. The fast suite
counts a skip as passed only when [`.config/test-skips.json`](../../.config/test-skips.json)
lists the test with the exact `SKIP:` line it prints and the issue or ADR that
keeps it ([ADR-0188](../adr/0188-named-test-skips.md)).
`scripts/check-test-skips.py <build>/meson-logs/testlog.json` checks this after
`make test` and in every CI fast-suite run. A new skip, or a changed skip message,
fails until the list names it.

`make test` and patch harnesses run tests through `scripts/run-meson-test.py`
([ADR-0246](../adr/0246-meson-testlog-credential-scrub.md)), which strips credential-bearing
keys (tokens, API keys, passwords, and PATs) from the environment before Meson executes,
preventing secrets from leaking into `meson-logs/testlog.txt` and `testlog.json`.
`scripts/check-testlog-credentials.py <build>` scans `meson-logs/testlog*.{txt,json}` for
credential-shaped values (GitHub tokens, `sk-` keys, AWS `AKIA` IDs) and fails if any exist.
The fast-suite test `meson-testlog-credentials` (`scripts/test-meson-testlog-credentials.py`)
verifies name filtering, log detection, and end-to-end environment scrubbing against a stub
Meson runner. On Windows, where the wrapper waits for Meson as a child process, a run still
going after `MESON_RUN_TIMEOUT_S` (30 minutes) is stopped and exits with status 124; Meson
times out each hung test itself. The stop, and an interrupt, end Meson together with every
test process it started, so no test keeps running after the wrapper returns
(`scripts/process_tree.py`: `TreePopen` starts the child, `stop_tree` stops it). On POSIX, Meson
leads its own process group and the stop sends `SIGKILL` to that group. On Windows, Meson starts
suspended, joins a job object of its own, and only then runs; the stop calls
`TerminateJobObject`, which ends every process in that job and in the jobs nested under it. When
`meson.exe` is the console-script launcher pip installs (distlib `PC/launcher.c`), it puts the
Python it starts in a nested job that lets that Python's children break away silently. A process
that breaks away from a nested job moves up to the nearest job that allows no breakaway, and the
wrapper's job allows none, so Meson's test processes stay in reach. The stop runs even when
Meson itself exited just after the deadline: an unreaped child keeps its pid and process group
on POSIX, and the job outlives its first process on Windows. A tree step that cannot reach the
tree (a child that leads no process group, a child that no job holds, a failed
`TerminateJobObject`) is named on stderr with a warning that test processes may still run,
instead of falling back silently. A child that cannot join its job is killed before it runs, and
the start raises. A failed `TerminateJobObject` or `CloseHandle` on that discarded job is named on stderr and does not
replace the start error.
The fast-suite test `run-meson-deadline` (`scripts/test-run-meson-deadline.py`) runs on every
platform, Windows included. It checks that a child's exit status passes through, that a child
outliving a short deadline is stopped together with a test process it started, that the tree is
stopped when Meson exits after the deadline, that a tree step that cannot reach the tree is
named, and that a reaped child is never signalled. The late-exit case sees the stand-in's exit
as end of file on a pipe only the stand-in holds, so it needs no `os.waitid` (on macOS only from
Python 3.13), and it requires the stand-in's own exit status 0 after the stop. On Windows it also checks that a test process
that broke away from a nested job is stopped, and that a child that cannot join its job is
killed. The `patch-harness` fast test requires the same stop of a stalled compiler's child on
every platform. It also requires that an interrupted capture stops and reaps the compiler before
the interrupt propagates, that a failed tree stop is named while the compiler is still killed and
reaped, and that undecodable compiler output is read with replacement characters instead of
failing the capture after the compiler was reaped, and that on Windows cleanup leaves a capture
pipe open and names it instead of closing it under a blocked reader thread.

`make test` also runs `scripts/check-tester-kit-install.py --run-kit <build>`. It runs
`meson introspect --tests` on the build directory and hands the result to
`tools/tester/install-fast-suite.py`, which installs the fast suite into a temporary directory.
With `--run-kit`, it then builds the relocatable native kit in a temporary prefix via
`tools/tester/build-fast-suite.py` and executes `tests/run-fast-suite.sh`. A fast-suite test
whose command or arguments the tester kit cannot install (such as a fixture path with `..`) or
that fails under the kit runner (such as relying on Meson `should_fail: true` or exiting 77)
fails `make test` locally before push ([ADR-0248](../adr/0248-tester-kit-expected-fail.md)).
The fast-suite test `check-tester-kit-install` (`scripts/test-check-tester-kit-install.py`)
covers installable arguments, planted `..` and outside-tree paths, followed by tiny Meson
project cases verifying positive execution, negative detection of a planted `should_fail` test,
boundary rejection of exit 77 skips, and a kit-only `--werror` build failure whose compiler
message must reach stderr. A runner that outlives its deadline makes the check exit 124 and
prints the runner's partial output, decoded, on stderr; the self-test plants a hanging runner
for that path. On Linux and macOS the self-test fails, rather than skips, when `meson`,
`ninja` or a C compiler is missing, so a lane without them cannot drop the kit cases while
reporting a pass; it skips them on Windows only, where `tests/run-fast-suite.sh` cannot run.
The tiny project declares its options in `meson_options.txt`, the file name every Meson from
the `meson_version` floor on reads.

A `# nosemgrep` or `# nosec` marker in tracked Python must sit on the start line
of the statement or expression it answers and name its rules plus a reason:
`# nosemgrep: <full rule id>[, <id>] - <reason>` and `# nosec <Bxxx> - <reason>`
([ADR-0241](../adr/0241-suppression-marker-binding.md)). The fast-suite test
`suppression-markers` runs `scripts/check-suppression-markers.py --self-test`,
which refuses a misplaced, bare or reasonless marker, plus formatter comments
(`fmt: skip/off/on`, `yapf: disable/enable`, `autopep8: off/on`), then scans the
tree; `suppression-markers-self-test` runs the planted cases alone
(`--self-test-only`) on every platform, Windows included. Each Python file is
read in its declared encoding (PEP 263), and one that does not decode is a
finding. In JavaScript and TypeScript a marker reads
`// nosemgrep: <full rule id> - <reason>` (` -- ` also separates the reason) and
sits behind the code or on the line directly before it
([ADR-0265](../adr/0265-js-suppression-marker-binding.md)). Markers in other
languages are refused.

Every Python `except` clause with a bare `pass` body must carry an explanatory
comment documenting why ignoring the exception is safe. The fast-suite test
`python-empty-except` (`scripts/check-python-empty-except.py`) scans tracked
Python files and fails when an except handler with a bare pass carries no comment;
`python-empty-except-self-test` runs the planted cases.

No Python file may import one module with both `import M` (with or without
`as`) and `from M import ...`, the class CodeQL reports as
`py/import-and-import-from`. The fast-suite test `python-dual-import`
(`scripts/check-python-dual-import.py`) scans tracked Python files with the
stdlib AST and names the plain import line, as CodeQL does.
`import M.sub as s` names the module `M.sub` and does not count.
`python-dual-import-self-test` runs the planted cases on every platform.

When a Python function returns a value on one path, use `return None` wherever
another path would reach the end of the function or use a bare `return`.
The fast-suite test `python-mixed-returns` (`scripts/check-python-mixed-returns.py`)
scans tracked Python files for CodeQL `py/mixed-returns` and reports the function
definition. It checks nested functions separately and skips generators.
A final `match` counts as fall-through even with `case _`, as on pull request 659.
Add an explicit return after the `match`.
A `with` statement counts as fall-through only when it names `contextlib.suppress`;
other context managers that swallow exceptions are not recognised.
`python-mixed-returns-self-test` runs the planted cases on every platform.

Every `steps.<id>.outputs.<name>` reference in `.github/workflows/*.{yml,yaml}`
and in any tracked `action.{yml,yaml}` must name a step defined earlier in the
same job or composite action. Job-level and composite-action `outputs:` and a
job's `environment:` are evaluated after all steps finish. An `id:` alone
produces no output (pull request 513). The fast-suite test `step-outputs`
(`scripts/check-step-outputs.py`) checks this without a YAML dependency:

- a referenced `run:` step must send `<name>=` or `<name><<` to `GITHUB_OUTPUT`.
  Accepted forms (`scripts/step_output_writes.py`) are a redirected command,
  here-document or `{ }`, `( )`, loop, `if` or `case` block, a pipe into `tee`, a file
  the step wrote before and then copies, and a repository script that opens
  `GITHUB_OUTPUT` itself or whose standard output is redirected to it. The last
  redirect of a command counts, and in nested blocks the innermost redirect.
  Names compare without regard to letter case,
  as in the Actions runner;
- a referenced local `uses: ./path` action must declare `<name>` in its
  `outputs:`. The path starts at the repository root. A path with no `action.yml`
  or `action.yaml` in this checkout, such as one in a second checkout, is reported
  as not verified.
  Remote `uses:` actions are skipped because their metadata lives outside the
  repository.

Only `echo` and `printf` count as printing their arguments, and the name must start
a line with no blank before it. Only `cat`, `tee`, `sort`, `uniq`, `head`, `tail`, `tr`, `sed`, `grep` and
`awk` count as passing on what they read, and only when they name no other input
(`echo v=1 | cat < file` does not count). What these filters change or drop is not
worked out. In Python (`scripts/python_output_writes.py`) the check starts at each
`write`, `writelines`, `write_text` and `print` that reaches the output file and
follows the text back to its strings. A `name=` string that never reaches such a
call does not count. `strip()`, `lstrip()` and `dedent()` change a whole text
as Python does, with the characters they are given, before the check looks for the
name. `dedent()` of a text with an inserted value is worked out only when the script
shows every value it can have and none has a line end; otherwise the indented name is
reported as missing. It is also reported as missing when `%` or `format()` fills the text
before `dedent()` gets it, unless the filled text goes back into the same variable: that
indented name still counts as written. A text put together from parts keeps the blanks of each part, so
`f"{x}\n".strip()` is reported as missing when `x` starts with a blank. A line end that
such a call takes off one part is not worked out. A `strip()` that can take a letter,
digit or `=` off is not followed.

The check reads text and runs nothing: a write that can never execute still counts.
So does text in a file that a later `>` overwrites before the step copies the file.
So does a `name=` text whose line an earlier write already began without ending it.
A variable in a key can have any value that a `NAME=value` in the script gives it,
before or after the use; the values of a `for` variable are not read.
Any other form, such as `jq`, `python3 -c`, a key built from the arguments of a shell
function or by a command (`$(name)=1`), a here-document inside `$( )` or a PowerShell
string, is reported as missing.
Also reported as missing are an `exec >>` for the rest of the script, a redirect at the
call of a shell function, `${GITHUB_OUTPUT:?}`, and a script named through a variable
(`"$PWD/w.py"`) or after a Python option with its own value (`-X utf8`).
A `name=` line inside a longer value (`body<<EOF`) counts as a write. The `\n` of a
plain `echo` or of a `%s` argument is no line break, as in bash.
Script paths start in the step's `working-directory`, or in the one from
`defaults.run`. From the first `cd` or `pushd` on, or when that directory is an
expression, an absolute path or a value that goes on in the next line, a script the step runs is not
read. The finding then
names the script and says that its working directory is not known. A script that runs
before the first `cd` is read. A file that the step writes and then copies must be the
same file at both places: after `cd sub`, `t.out` is another file and `../t.out` is the
same one. `name/../t.out` is never taken for `t.out`, since `name` can be a symbolic link.
When a statement of the script holds the word `ln`, `../t.out` after `cd name` is not
taken for it either; there, a link that is checked in, or that another script makes, is
not seen. With `set -P` or `set -o physical` anywhere in the script, the directory after
`cd sub/..`, or after `cd sub` and `cd ..`, counts as not known. The step's own shell has
the same effect when it is `bash -P {0}` or `bash -o physical {0}`: the check takes
`shell:` of the step, else `defaults.run.shell` of the job, else that of the workflow. The
options are read as bash reads them: the last of `-P` and `+P` counts, and options behind
the script name, as in `bash x.sh -DP=1`, do not. A shell from an expression counts as
`bash -P`. So does one whose plain value goes on in the next line, and in `defaults.run`
every value that does. The check then reports a file copied after `cd sub` and `cd ..` as
missing. A block value (`shell: >-`) of a step is joined and read like a value on one line.
The name `SHELLOPTS` counts, even in a comment, for the steps that can get the variable
and for the scripts they start: in a step for that step, in a job outside its steps for
the job, and outside the jobs for all. An earlier step of the job counts when its `run:`
text has the name and the step names `GITHUB_ENV` or `github.env`. Not seen is a variable
that an action, a script or another workflow file sets. The first line of a script
(`#!/bin/bash -P`) counts when the script is started by its own name, not after `bash`.
A here-document ends only at a line that is exactly its end word: with a blank behind
the word, the lines after it belong to the text. For `<<-` the tabs in front of the end
word are removed first.
A `cd` in a pipeline or a background job moves only that job. With `shopt -s lastpipe`
bash runs the last part of a pipeline in the script's own shell; the check does not read
that option and takes such a `cd` as not moving the script. A `cd` that never runs,
as in `true || cd sub`, is followed all the same. A path that starts with a
variable counts as absolute unless the script gives the variable a relative path;
`$PWD/t.out` is `t.out` in the current directory.
Unrecognised YAML, an `if:` or `run:` over several lines without `|` or `>`, any other
expression over several lines outside such a block, dynamic `steps[...]` forms and `steps` passed as
a whole fail closed with `file:line`. So does a workflow, an action or a local
`uses:` path that leads out of the repository through a link or `..`, whether or not a
step reads an output of that action; a file named on the command line may be anywhere.
In a `|` or `>` block an expression may run over several lines; a finding names the
line it stands on, and an expression without an end the line that opens it.
`step-outputs-self-test` runs the planted cases on every platform.

No call may name a keyword argument and also forward its function's `**kw`
unless the function removes that keyword from `kw` first. In
`def f(**kw): return g(timeout=60, **kw)`, a caller that passes `timeout` gets
`TypeError: got multiple values for keyword argument`, which an `except`
written for `g`'s own errors does not catch. The fast-suite test
`python-kwargs-collision` (`scripts/check-python-kwargs-collision.py`) scans
tracked Python files with the stdlib AST and names the call line once per
keyword at risk. A `kw.pop("timeout", ...)` or `del kw["timeout"]` placed
before the unpack, including an inline pop in an earlier argument, clears that
keyword only within the same nearest function or lambda scope. A closure's
removal cannot clear an outer call, or the reverse. Defaults, decorators and
parameter and return annotations are checked in the enclosing scope even when the
nested function binds `kw`; a removal inside an annotation never hides a collision,
except inside a lambda body, where it counts in that lambda.
String keys in `**{"timeout": 1}` and keywords in `**dict(timeout=1)` also name
keywords; unknown keys and other dictionary unpacks do not. The check does not
follow control flow or copies of `kw`, and a pop whose key is not a string
literal clears nothing. A nested function or lambda with its own parameter of
the same name is checked as its own scope.
`python-kwargs-collision-self-test` runs the planted cases on every platform.
The rule fixed `_run_git` in `scripts/tracked_python.py`: it now takes only a
keyword-only `env` and keeps its 60 s git deadline fixed.

`scripts/check-meson-windows-git.py` checks both Windows guards for Git tree
scans and timeouts for every Git-scanning Meson test, including self-tests.
Each timeout must be a positive integer literal strictly above the script's
deadline; Meson's unset default is 30 s. The AST check takes the maximum of
`tracked_python.GIT_DEADLINE_S` for importers and every `timeout=` value in the
script: a numeric literal, a module-level numeric constant, or a parameter's
bound, the largest of its numeric default and every value a call in the module
passes to it. A name some function, lambda or class body assigns or imports is
unreadable (scopes are read with Python's `symtable`), as is a reassigned parameter;
an unreassigned parameter keeps its bound. A module constant passed as a call
argument is unreadable when any function, lambda or class body binds the same name,
including a parameter name. For an attribute call with positional arguments, a plain
method's bound is unreadable unless the receiver is `self`, `super()` or an instance
made by calling a class the module defines. A `timeout=` value with no numeric
literal behind it, such as
`TIMEOUT * 2`, a parameter defaulting to `None`, a function passed as a
callback or called with `*args` or `**kw`, or a name that another
module-level statement rebinds to a non-literal, fails the test and names its
line. Module constants count only when every module-level binding is a direct
top-level assignment of a numeric literal; `**` unpacks are read for string-keyed dict literals, `dict(...)` and
forwarded `**kwargs` or `*args` only when the function uses that parameter nowhere else, with `*args` only from a `wait`/`communicate` method of the same name, and otherwise fail closed; positional `wait`/`communicate`
timeouts also count. A star import or a write through `globals()`, `vars()` or `locals()`, or any use of those names other than a direct call, makes every module constant unreadable (reads via `.get`, subscript and `in` are allowed).
A missing or rebound shared deadline fails closed. Set `timeout:` after
`workdir:` to the deadline plus 30 s, rounded up to a multiple of 30; an
existing larger timeout stays. The check's `--self-test` plants missing, equal,
dynamic and nonpositive timeouts and unreadable script deadlines alongside safe
timeouts and scripts that do not call Git.

Every tracked Python script must parse its command line with stdlib `argparse`
rather than by indexing `argv`. The fast-suite test `python-argv`
(`scripts/check-python-argv.py`) scans tracked Python files with the stdlib AST
and refuses:

- any `sys.argv` use other than `sys.argv[0]` or `sys.argv[1:]` passed straight
  to a call, such as `main(sys.argv[1:])`;
- a subscript, an `.index()` or `.pop()` call, or an `in`, `not in`, `==` or `!=`
  test on `argv` inside a function named `main` or `parse_args`, where `argparse`
  owns the command line. A name bound to `argv` or to a `list`, `tuple` or `deque`
  copy of it (`args = list(argv)`), and a parameter of a function in the same
  module that receives `sys.argv[1:]` or such a name, counts as `argv`;
  `argv is None` stays allowed;
- the same `argv` operations anywhere in a module that has a command line (it
  reads `sys.argv` or defines `main` or `parse_args`) but does not import
  `argparse`;
- `parser.parse_args()` on an `ArgumentParser` that defines at least one option
  together with a positional `nargs` shape that refuses mixed positional and
  option arguments (`FILE --opt FILE`, pull request 507): `*`, `+`, an integer
  `>= 2`, or `?` when the parser defines two or more positionals (refused by
  Python 3.10 to 3.12.3, not by 3.12.14; the other shapes by 3.10 to 3.15). Such parsers
  must go through `parse_mixed_args()` in `scripts/cli_args.py`. A direct
  `parse_intermixed_args()` is refused too: Python 3.10 to 3.12.3 read an
  option after `--` as an option, so `-- --self-test` did not check a file
  named `--self-test`. Parsers using `add_subparsers()`,
  `argparse.REMAINDER`, `argparse.PARSER`, or a positional inside
  `add_mutually_exclusive_group()` are exempt because `parse_intermixed_args()`
  raises `TypeError` on them. The check follows parser variables, including
  module-level ones used in a function, plain aliases, argument groups,
  `parents=[...]` lists, and helper functions in the same module that return a
  parser. Parsers imported from other modules, passed as parameters, stored on
  attributes or containers, or configured with non-literal flag names, dynamic
  `nargs`, or `*args`/`**kwargs`, and a method kept in a name
  (`parse = parser.parse_args`) are not followed. `parse_known_args()` is not checked.

A module without a command line, such as a test helper whose `argv` is a
recorded subprocess call, is out of scope. Two files are excepted in the script
with a reason: the Praetor-managed `.config/agent/hooks/block_evasion.py` and the
FFmpeg command-line stand-in `ffmpeg-patches/test/doc-recipes-stub-ffmpeg.py`.
`python-argv-self-test` runs the planted cases.

No branch or tag may hold a credential (HISS-12,
[ADR-0190](../adr/0190-gitleaks-every-ref.md)). The CI `docs` job installs the
gitleaks release pinned by version and sha256 in `scripts/check-gitleaks.sh`,
runs `scripts/check-gitleaks.sh --self-test`, then scans the full history of
every ref. To run it locally:

```bash
GITLEAKS="$(scripts/check-gitleaks.sh --install /absolute/new-dir)" \
  scripts/check-gitleaks.sh --self-test
GITLEAKS=/absolute/new-dir/gitleaks scripts/check-gitleaks.sh
```

A false positive is exempted by adding its fingerprint
(`commit:file:rule:line`, printed by the failing scan) to `.gitleaksignore`.
`.gitleaks.toml` may only extend the default rules and add rules; an allowlist
there is refused.

Python sources and the workflow files are linted before push
([ADR-0243](../adr/0243-ruff-zizmor-local-gate.md)). `make verify-native` runs
`scripts/check-python-lint.sh --self-test` and then the scan: Ruff 0.17.4 over
the tree with the rule set in `ruff.toml` (Codacy's Ruff patterns plus
`SIM103`, `E721` and `PGH004`, plus the explicit pycodestyle `E1xx`, `E2xx`,
`W2xx` and `W3xx` codes). `ruff.toml` enables lint preview and requires full
preview rule codes so prefixes cannot add unreviewed preview rules. Preview
also widens `S310` to flag urllib callable defaults; the HTTPS check in
`tools/tester/pelorus_tester_fixtures.py:download` justifies its suppression.
The lint self-test plants `E225` missing whitespace around an operator, the
class missed in issue 580, alongside the other rule cases. Lint preview prints
rule names instead of codes in Ruff's text output, so the self-test reads
Ruff's JSON report and matches each planted code in its `code` field. The scan also runs
zizmor 1.32.0 `--offline
--strict-collection` over the workflows, actions and Dependabot files with
`.github/zizmor.yml`, so a file zizmor cannot parse fails the scan instead of
being skipped. Both tools are pinned by hash in
`.config/python-lint/requirements.txt`; the target keeps them in
`.cache/python-lint` (`PYTHON_LINT_ENV`, outside the Meson build directory; a path with spaces works)
through `--ensure`, which reuses that environment while its tool versions match
the lock and rebuilds it after a lock bump or a half-finished install. The
first run in a new checkout, and the first after a bump, needs PyPI. The
pre-commit hook runs `make python-lint` when a Python file, a workflow or the
lint configuration is staged, and the CI `docs` job runs the same commands on
Linux. To run them by hand:

```bash
scripts/check-python-lint.sh --install /absolute/new-dir
PYTHON_LINT_BIN=/absolute/new-dir/bin scripts/check-python-lint.sh --self-test
PYTHON_LINT_BIN=/absolute/new-dir/bin scripts/check-python-lint.sh
```

A Ruff finding the code answers on purpose carries
`# noqa: <code> - <reason>`; a bare `# noqa` fails (`PGH004`). `S101`, `S603`
and `S607` are left to Bandit and its reviewed `# nosec` markers.

`make verify-native` also runs `changed-lint`: its self-test plants a cppcheck
`unreadVariable`, an unformatted Python file, and changed undocumented Python
functions before the real scan
([ADR-0258](../adr/0258-changed-code-lint-gate.md)). Install `cppcheck` from your
system packages, or point `CPPCHECK=/path/to/cppcheck` (the script's `--cppcheck`
option) at another build; Ruff comes from `make python-lint`. The scan in
`scripts/check-changed-lint.py` reads committed trees, using the merge base of
`LINT_BASE` (default `origin/master`, inherited from `AUDIT_BASE`) and `HEAD`.
It refuses new cppcheck findings in `.config/clang-tidy/lane-files.txt` units
when C, headers or that list change. Finding counts keyed by file, rule and
source text preserve existing debt through line moves. The FFmpeg-tree lane
is outside this scan; Codacy remains its cppcheck barrier. For Python, new
files, and files renamed to `.py` or `.pyi` from another suffix, must be formatted;
other files are checked only on added lines with
`ruff format --check --range`, respecting `ruff.toml` exclusions. Every
top-level Python function or class method whose text, decorators included,
differs from the function of the same name in the base must carry a non-empty
docstring (`path:line: function NAME changed without a docstring`). Exempt are
bodies of at most three statements (nested statements counted), `__*__` names,
`@overload` signatures, functions nested inside another function, and functions
that only moved within the file or with a renamed Python file.

The checker exits 0 for clean changes, 1 for findings and 2 for tool or Git
errors. Fix format findings with the printed `ruff format --range START-END
FILE` command (END is exclusive); restructure C code for cppcheck findings.
There is no cppcheck suppression marker path. To run by hand after installing
the tools:

```bash
PYTHON_LINT_ENV=.cache/python-lint python3 -I scripts/check-changed-lint.py --self-test
PYTHON_LINT_ENV=.cache/python-lint python3 -I scripts/check-changed-lint.py --base origin/master
```

The governance targets and the Lefthook jobs run the Praetor engine pinned at
`PRAETOR_REF` in `.github/workflows/standards-gate.yml`, whatever `praetorctl`
or `standardsctl` is first on `PATH`. The engine's own launcher,
`.config/lefthook/engine.sh`, resolves it: it installs the pinned commit with
`go install` into `${XDG_CACHE_HOME:-$HOME/.cache}/praetor/engine/<PRAETOR_REF>/`
on first use (at most `PRAETOR_ENGINE_INSTALL_TIMEOUT` seconds, default 300) and
runs it from there. `make` reaches the same launcher through
`.config/praetor/engine.mk`, which the `Makefile` includes. Both files are
written by `praetorctl adopt`; do not edit them
([ADR-0187](../adr/0187-praetor-engine-7cf9cbb-engine-launcher.md)). The launcher
fails closed, with one line on stderr that names the pin, the cache directory
and the command that fixes it, when the pin is unreadable or declared twice with
different values, or when the cache is empty and Go is missing or the install
fails. It never falls back to `PATH`. Every worktree and every adopted
repository on the machine that pins the same commit shares one cache directory.
The launcher does not compare the cached binary's `version` with the pin; the
hosted `Standards` job does.

To refresh the engine after a pin bump (`PRAETOR_REF` changes), run
`sh .config/lefthook/engine.sh version`: the new pin gets a new directory. To
reinstall a damaged cache, delete that pin's directory and rerun.
`sh .config/lefthook/engine.sh --print-path` prints the resolved binary, and so
does `make praetor-engine-path`. Call the engine through the launcher for
direct commands too (`sh .config/lefthook/engine.sh audit`): a `praetorctl` on
`PATH` may be another commit and then judges the tree by other rules.

`PRAETORCTL=/absolute/path/to/engine` overrides the choice for `make` only; the
hooks always run the pin. The override is not version-checked and prints
nothing. Agent hooks (`.claude/settings.json`) still call `praetorctl` by name from
`PATH`. The PATH coupling is reported upstream as
[cordanaLLM/praetor#906](https://github.com/cordanaLLM/praetor/issues/906).
The documentation targets need Node.js 22.12 or newer; the gate installs its own
locked `markdownlint-cli2` 0.23.2 dependency tree into a temporary directory.

| Target | Composition and purpose |
| --- | --- |
| `make compile-context` | Regenerate cross-tool context and persona projections from their canonical sources |
| `make compile-context-verify` | Fail if a generated projection has drifted |
| `make audit` | Verify the pinned manifest/lock, enforce the <!-- gen:baseline-count -->0<!-- /gen:baseline-count -->-finding HISS baseline ratchet in the hosted Standards mode (`--base`, touched-debt delta; `AUDIT_BASE` overrides the base), and run the engine's policy checks (build warnings, clang-tidy coverage, supply chain, Paperclip pair, hooks, dev container, ruleset). `AUDIT_FLAGS=--offline` skips the forge reads, as the pre-commit hook does |
| `make docs-lint` | Lint public Markdown with the locked Praetor configuration and reject links into private scratch directories |
| `make docs-figures` | Check figure specs and sources; skips with a reason while `docs/figures/` has none |
| `make verify-all` | Run context verification, the audit, `verify-native`, then `docs-lint` and `docs-figures` |
| `make hooks-install` | Install the tracked Lefthook hooks into the shared Git hooks directory; see [Git hooks](#git-hooks-opt-in-per-clone) |

The baseline accepts <!-- gen:baseline-count -->0<!-- /gen:baseline-count --> existing findings in the scanner's supported-file scope
(C, headers, Python, shell, JavaScript/TypeScript, and workflow files);
`scripts/docs/render-counts.py` renders that number from
`.standards-baseline.json`. It is a non-regression ceiling, not a claim of zero debt or whole-tree
source coverage. Fingerprints are keyed by file and line
([Praetor issue 29](https://github.com/cordanaLLM/praetor/issues/29)), so
moving a legacy function can surface it as new.

The local target and the hosted job apply that ceiling differently:

| Where | Command | Fails when |
| --- | --- | --- |
| `standardsctl audit` (plain) | `standardsctl audit` | a finding's fingerprint is not in the baseline; the total exceeds the baseline; any finding, baselined or not, sits in a file with uncommitted changes (Praetor's touched-file rule) |
| `make audit` | `standardsctl audit --base "$(AUDIT_BASE)" --touched-debt-delta-reason "$(AUDIT_DEBT_REASON)"`, base `origin/master` unless `AUDIT_BASE` is set | as hosted step 1 |
| Hosted, step 1 | `standardsctl audit --base <target> --touched-debt-delta-reason <reason>` | the committed baseline records more findings than the baseline on the target (growth guard); a file the branch touches has more findings of some rule than the committed baseline records; a finding in an untouched file is not in the baseline; the total exceeds the baseline |
| Hosted, step 2 | `standardsctl baseline --verify` | a current finding is not recorded at its current line; the total exceeds the baseline |

The target is `origin/<base branch>` for a pull request and the replaced
commit for a push to `master`. Without the debt-delta reason, `--base` would
revoke every baselined finding in a touched file; that zero-debt mode stays
deferred by ADR-0145. Step 1 accepts a touched file whose findings only moved
lines, so step 2 makes the branch re-record the baseline for them. A stale
fingerprint on `master` would otherwise fail the next pull request that does
not touch that file.

Existing findings may shrink. A deliberate increase recorded with
`standardsctl baseline --record --allow-increase --reason=<why>` passes the
growth guard with a `[WARN]` line that prints the reason, so the increase stays
visible in the job log and in the baseline diff. Any change to the baseline
total also changes the managed README block, which the audit compares with the
baseline; refresh it with the adoption command in the ADR. To run the hosted
steps locally:

```bash
CI=true standardsctl audit --base origin/master \
  --touched-debt-delta-reason "local run of the hosted ratchet"
standardsctl baseline --verify
```

Two hosted workflows run on every pull request. `Standards` installs Praetor at
the commit in [ADR-0168](../adr/0168-praetor-engine-492a00f.md), prints
the module version Go recorded for it, verifies generated contexts, and runs
the two ratchet steps above. The ruleset on `master` requires 16
checks ([Branch ruleset](#branch-ruleset)). `Praetor Documentation Governance` is Praetor's locked
workflow for the `docs:seo-portal` facet: it runs the same Markdown and figure
checks as `make docs-lint docs-figures`. On a draft pull request its first
step, `Stop on a draft pull request`, fails on purpose and the checks do not
run; they run once the pull request is marked ready for review. `praetorctl
audit` compares that
workflow, `tools/markdownlint/`, `tools/figures/`, the documentation block in
the `Makefile`, and the managed block at the end of `.gitattributes` byte for
byte with the pinned engine's assets. Refresh them only with the adoption
command in the ADR, never by hand.

### Checks in a merge queue

A GitHub merge queue tests each group of pull requests on a temporary branch and
merges only when every required check reports there. Each workflow that carries a
required check therefore also has the `merge_group` trigger.

| Kind of check | In a merge group |
| --- | --- |
| Builds, tests, scans, documentation and lint | Run on the merged content; diffs start at the group's base commit, and the Markdown check covers every file |
| Commit messages, DCO sign-off, co-change rules, 20 h changelog render limit | Decided on the pull request; a step in the same job says so |

`overrides.branch_protection.merge_queue: true` in `.standards.yaml` makes
`make audit` derive the required checks from the workflows with that trigger and
compare them with `.github/rulesets/main.json`. A workflow that loses the trigger
then fails the audit in the standards gate, and in the commit and push hooks where
they are installed. The message starts with:

```text
[FAIL] Documentation required status context is not reconciled in the branch ruleset: ruleset differs from declared branch protection policy
```

For `praetor-docs.yml` the message instead says that the file differs from the locked
Praetor asset.

The audit does not report a new workflow that lacks the trigger and is missing from
`main.json`. `scripts/check-merge-group-triggers.py`, part of the fast test suite,
does: it fails for every workflow that has the `pull_request` trigger without a
`paths:` filter and no `merge_group` trigger. A filter counts only when it is sure to
leave paths out: every pattern names a file or begins with a fixed directory name, as in
`'src/**'`. Names use ASCII letters, digits, `_`, `-` and `.`. The script does not work
out what other lists match, such as `'**.md'` or one with a `'!'` exclusion; a workflow
with such a list needs the trigger. From the top of the file to the end of the triggers
the script accepts only YAML forms that are complete on one line, and fails for any
other.
`pull_request_target` is not covered; no workflow here uses it.

The audit step of `standards-gate.yml` passes the job token as `GITHUB_TOKEN`. The audit reads a shared Renovate preset from GitHub, and without a token that read counts against the runner's address, so the gate failed with HTTP 403 whenever other jobs had used up the anonymous limit. `scripts/check-standards-gate-token.py` (fast-suite test `standards-gate-token`) fails when a workflow step runs the audit without that token, when a job or a whole workflow sets it instead of the step, or when that step or its job has an `if:`, which may skip the audit while the gate passes.

With the token, the audit also compares the live branch protection and the repository visibility with `.standards.yaml`. It fails when it reads that GitHub enforces less than declared, or that the visibility differs; stricter branch protection passes. A setting changed on GitHub can therefore turn the gate red on a pull request that did not touch it.

The comparison is partial, so a green gate proves only what its `[PASS]` lines name. These cases do not fail it:

- **Failed read**: when GitHub refuses or does not answer a read, for example with a rate limit, HTTP 403 or a server error, the audit prints a `[SKIP]` line for that comparison and passes.
- **Classic branch protection rule**: the audit judges branch protection from the rulesets alone. Its `[PASS]` line says so.
- **Merge queue**: a declared queue that is missing on GitHub gives `[SKIP]` lines while the audit cannot tell whether a merge group reports every required check. When GitHub requires a name that no job of the checkout has, other than the old name of the one rename below, the audit can tell: it fails with `Merge queue: declared required, live not enforced`.
- **Auto-merge and the squash commit message**: each gives a `[SKIP]` line.
- **Up-to-date branches, bypass actors and the Copilot review rule**: the audit does not compare them, and prints nothing about them.
- **A required check in a new workflow file**: the audit leaves the check out while the file has no completed run on `master`, and says `not compared yet` in an `[INFO]` line. Sync from `master` once the change is merged: after the first run there, the gate compares the check, and fails until GitHub requires it.
- **One renamed required check**: for a job that keeps its ID, the audit accepts the old name on GitHub, and names both in an `[INFO]` line as a `pending required status check rename`.

Any other change to the names fails the gate until the ruleset on GitHub matches: a new job in a workflow that already runs on `master`, a second renamed check in the same pull request, a rename that also changes the job ID, or a removed check. The steps by hand under [Branch ruleset](#branch-ruleset) say how to land such a change.

When you add a required check to `.github/rulesets/main.json`, or change a job that
carries one:

- give its workflow the `merge_group` trigger, which the audit checks;
- set no `if:` on the job that can skip it, because GitHub counts a skipped job as
  passed; the audit does not count such a job as a check and fails the same way,
  except for the two conditions it knows: the repository guard and the one that skips
  Renovate's pull requests;
- set no `needs:` on it, for the same reason (the audit does not check this);
- take a diff base from `github.event.merge_group.base_sha`, because
  `github.base_ref` and the pull request fields are empty in a merge group (the audit
  does not check this either).

After the queue rule is switched on, look at one merge group and compare its check
names with the ruleset.

To go back to merging without a queue, remove the queue rule on GitHub first;
otherwise the queue waits for checks that never report. Pull requests then merge
directly, and the triggers do no harm. Next, in one pull request:

1. delete `merge_queue: true` from `.standards.yaml`. With it, the next
   `sync --remote` switches the queue on again. The audit also derives the required
   checks only from workflows with the trigger then, so `.github/rulesets/main.json`
   stops matching as soon as one of them loses it, whether a queue is active or not;
2. to remove the triggers too, first delete `scripts/check-merge-group-triggers.py`
   and its two tests in `meson.build`, which otherwise fail for each workflow without
   a path filter;
3. remove the `merge_group` triggers, except the one in `praetor-docs.yml`: that file
   must stay equal to the locked Praetor asset;
4. run `make audit`. It compares the required checks with
   `.github/rulesets/main.json` again; that file needs no change.

A changelog render pull request can pass on its own and fail in the queue, when a
pull request ahead of it brings a new fragment. The rendered `CHANGELOG.md` then
lacks that fragment, so the failure is correct. Once the fragment has landed, the
hourly render workflow refreshes its pull request and arms auto-merge again as
soon as a render is due; a render made by hand needs a new render on the current
`master`.

### CodeQL code scanning

The repository scans C/C++, Python, and GitHub Actions workflows with CodeQL
([ADR-0220](../adr/0220-codeql-code-scanning.md)). The workflow
[`.github/workflows/codeql.yml`](../../.github/workflows/codeql.yml) runs on pull
requests, pushes to `master`, and a weekly cron schedule. For C/C++, it
configures Meson (`meson setup --werror`) before initialization so that compiler
probe checks are excluded from the database, then builds with Ninja after
initialization.

`scripts/check-codeql-workflow.py` verifies the workflow contract (exact action
SHA pinning with `# v` comments, draft PR gates, trigger matrix, and
least-privilege permissions). The fast test suite runs its `--self-test`
battery on all platforms.

`scripts/check-local-action-order.py` covers every workflow. A job may use an
action from this repository (`uses: ./...`) only after its checkout step, and
each draft gate must be the first step with the agreed text. A draft pull
request therefore fails with the notice "Gate not run on a draft" and nothing
else.

Since [ADR-0153](../adr/0153-praetor-full-adoption.md) the manifest declines
no adoption step. A local audit therefore also needs two things:

- **An installed pre-commit hook.** The audit requires Lefthook's
  `pre-commit` hook in the Git hooks directory that every linked worktree
  shares; run `make hooks-install` once ([Git hooks](#git-hooks-opt-in-per-clone)).
  CI installs no hooks, and the audit skips that check when `CI` is set.
- **Live branch protection that matches the declared policy.** With a forge token
  (`GITHUB_TOKEN`, `GH_TOKEN`, or a `gh` login) and an `origin` that names
  `vidiko/pelorus`, the audit compares the protection GitHub enforces on
  `master` with the policy in `.standards.yaml` and the checks the workflows
  report, and fails when GitHub enforces less
  ([Branch ruleset](#branch-ruleset)). A read that GitHub refuses gives a
  `[SKIP]` line and no failure. The hosted job makes the same
  comparison with its job token.
  `AUDIT_FLAGS=--offline` (or `--offline`) skips it locally.

Do not create a placeholder hook file, weaken the manifest, or run remote sync
to get past a failing check.

Two audit checks read lists that ordinary code changes can break:

- **Build warnings (HISS-10).** Every `meson setup` in `.github/workflows/`
  passes `--werror`. The audit reads only the command line, not the
  `werror=true` in `meson.build`'s `default_options`, so a hosted lane without
  the flag fails even though Meson would build it with warnings as errors.
  `scripts/check-build-config.py` also pins the Windows job's
  `meson setup --werror build && ninja -C build`.
- **clang-tidy coverage.** `.standards.yaml` declares two clang-tidy lanes:
  `libpelorus` (`.config/clang-tidy/lane-files.txt`), covering every C file the
  Meson build compiles (`libpelorus/src`, `libpelorus/test`, `tools`, and the
  `ffmpeg-patches/test` programs Meson builds against stub headers), and
  `ffmpeg-tree` (`.config/clang-tidy/ffmpeg-tree-files.txt`), covering the 16 C
  units under `ffmpeg-patches/files`, `ffmpeg-patches/test`, and the
  `scripts/encode-options/avoption-probe.c` table generator probe that build
  against a configured FFmpeg tree or installed static prefix
  ([ADR-0224](../adr/0224-ffmpeg-tree-tidy-lane.md),
  [ADR-0233](../adr/0233-probe-ffmpeg-tree-tidy-lane.md)).
  `make tidy` and the `core` job's clang-tidy step read `lane-files.txt`, while
  `ffmpeg-patches/test/build-and-run.sh` runs `ffmpeg-patches/test/tidy-ffmpeg-tree.sh`
  over `ffmpeg-tree-files.txt` with `.config/clang-tidy/ffmpeg-tree.yaml`, so
  the lanes the audit judges are the lanes that run. A tracked C unit that no
  lane reads fails the audit unless the top-level `exceptions` list names it
  with a reason and an expiry at most 90 days ahead. Add a new Meson unit to
  `lane-files.txt` or a new FFmpeg-tree unit to `ffmpeg-tree-files.txt` in the
  same change.

Triage failures by boundary:

- A `verify-native` failure belongs to Pelorus and must be fixed here.
- Context drift means a canonical source changed without regeneration. Edit
  `AGENTS.md` or `.agents/agents/*.md`, then run `make compile-context`; never
  patch a generated projection directly.
- A `docs-lint` diagnostic names a file, line, and markdownlint rule. Fix the
  Markdown; the rule set is locked by the engine.
- Any audit failure is a governance regression in this repository. Fix it,
  or, where the check allows one, declare a dated entry in the `exceptions`
  list of `.standards.yaml` in a reviewed change.

Canonical context sources are `AGENTS.md` and `.agents/agents/*.md`. Generated
files that `compile-context` owns include root `CLAUDE.md`,
`.cursor/rules/hiss-invariants.mdc`, `.github/copilot-instructions.md`,
`.windsurfrules`, `.gemini/GEMINI.md`, `.codex/rules.md`,
and the Markdown persona projections under `.claude/`, `.codex/`, `.github/`,
and `.gemini/`. Direct edits to those projections are overwritten or rejected
by verification. The text register block between the
`<!-- praetor:register:start -->` markers in `AGENTS.md` is rendered from the
manifest by `compile-context`; do not edit it by hand.

The engine installs three text-register skills (`caveman`, `social-text`,
`adhd-format`) under `.agents/skills/`; `compile-context` copies them to
`.claude/skills/`. `compile-context --verify` and the audit also lint the
nested `ffmpeg-patches/AGENTS.md`, `libpelorus/AGENTS.md`, and
`tools/AGENTS.md` in the Caveman register: at most 2.0 articles per 100 prose
words and at most 30 words per sentence. Check one file with
`praetorctl caveman check --kind=context <file>`.

`.paperclip/harness.json` and `.paperclip/rules.md` are a separate generated
pair from `standardsctl paperclip harness`; `compile-context` does not own them.
Regenerating that pair requires an explicit consumer review because the pinned
generator does not yet honor every Pelorus branch, language, and policy choice
(Praetor issue 321). The audit lints the harness's operating-contract and
invariant strings in the internal (Caveman) register. `register.sources` in
`.standards.yaml` records how many strings it read and their digest, so an
edited string also needs new pins. Since the ADR-0168 pin the audit also fails
when `rules.md` is not the engine's rendering of `harness.json`. `adopt` refuses to re-bind that drift, even
with `--force`. Stage the edit, run
`standardsctl caveman check --configured-sources --root=.`, and copy the
`actual` digest (and count, if it changed) that it reports into
`register.sources`.

### Declared policy that no gate runs

The profile and facets in `.standards.yaml` declare more controls than Pelorus
executes. The audit verifies the lock, the baseline, generated surfaces, the
documentation gate, build warnings, clang-tidy coverage, and the release
provenance, signature, and SBOM ([Release](#release)). It does not check the
controls below, and no workflow implements them; they are declared only
([ADR-0145](../adr/0145-praetor-governance-adoption.md)). Signed commits, review
rules and required checks are not in the table: GitHub enforces them, and the
audit compares them ([Branch ruleset](#branch-ruleset)).

| Declared by | Control | Current state |
| --- | --- | --- |
| `native-gpu-systems` | `semgrep`, `cppcheck`, `clippy` | `semgrep` runs in CI (`semgrep` job) and via the fast suite (`scripts/test-semgrep-float-identity.py`, ADR-0239); `cppcheck` compares finding deltas in declared C units through `make changed-lint` ([ADR-0258](../adr/0258-changed-code-lint-gate.md)); Pelorus has no Rust for `clippy` |
| `security:high` | `gitleaks`, `trivy` | Not run; `.gitleaks.toml` only configures a manual `gitleaks` run |
| `api:public-contract` | `buf`, `spectral`, OpenAPI drift, `Migration:` footer check | Not run; Pelorus has no protobuf or OpenAPI surface. The append-only C ABI is guarded by the interop conformance fixture and review |
| `docs:seo-portal` | Schema.org JSON-LD, sitemap, `robots.txt`, Core Web Vitals | The [documentation site](#documentation-site) has a sitemap; it has no JSON-LD and no `robots.txt`, and nothing measures its Web Vitals. The facet's locked Markdown and figure gate does run |
| `native-gpu-systems` | No per-frame dynamic allocation | HISS-03, by C review only |

The declared linters that do run are `semgrep` (the `semgrep` CI job and
`semgrep-float-identity` test, ADR-0239), `clang-tidy` (the `core` job and
`make verify-native`, over the units in `.config/clang-tidy/lane-files.txt`)
and `markdownlint` (the documentation gate). HISS-04
complexity is split the same way. For C the audit ratchets only the 60-line
function cap. Its cyclomatic, cognitive, and statement measurement covers Go
sources only, so the effective limits of 10, 12, and 40 are not machine-checked
here. The `.clang-tidy` function-size thresholds (75 lines, 120 statements, 20
branches) are advisory and cover the clang-tidy lane only. Those limits are reviewer
checks.

### Agent hooks are registered

The manifest no longer declines `agent-hooks`
([ADR-0145](../adr/0145-praetor-governance-adoption.md)). Adoption registers
the engine's pre-tool interceptor in each agent client's tracked hook file,
beside Pelorus's own hooks:

| File | Client event and matcher | Command | Timeout |
| --- | --- | --- | --- |
| `.claude/settings.json` | `PreToolUse`, `Bash` (the group that also runs `block-unsafe-bash.sh`) | `praetorctl hook claude pre-tool` | 15 s |
| `.codex/hooks.json` | `PreToolUse`, `Bash` (same group as the Codex `block-unsafe-bash.sh`) | `praetorctl hook codex pre-tool` | 15 s |
| `.gemini/settings.json` | `BeforeTool`, `^run_shell_command$` | `praetorctl hook gemini pre-tool` | 15000 ms |

The hook reads the client's JSON payload on stdin, finds the repository from
the payload's `cwd` (or its own working directory), and judges only the shell
command. It denies with exit 2 and a `[BLOCKED BY HISS] ...` line on stderr
when the command skips Git hooks (`--no-verify` and its abbreviations, `-n` on
`git commit` or `git am`), disables Lefthook, sets `core.hooksPath`, writes
into `.git/hooks`, or runs `lefthook uninstall`. Any other command passes with
exit 0 and no output. Outside a checkout that holds `.standards.yaml` it skips
with exit 0 and a reason on stderr. Praetor's `docs/guides/agent-hooks.md` at
the pinned commit lists every rule. The hook judges agent tool calls only;
commands you type in your own terminal never pass through it.

Everyone who runs Claude Code, Codex, or Gemini CLI in this repository needs
an executable named `praetorctl` on `PATH`. The engine pin is `PRAETOR_REF` in
`.github/workflows/standards-gate.yml`, which `.config/lefthook/engine.sh`
also reads (ADR-0187). The pinned `go install` builds `standardsctl`, so copy it under the name the hooks call,
then check it with a sample payload from the repository root:

```bash
ref=$(sed -n 's/^[[:space:]]*PRAETOR_REF:[[:space:]]*//p' .github/workflows/standards-gate.yml)
go install "github.com/cordanaLLM/praetor/cmd/standardsctl@${ref}"
cp "$(go env GOPATH)/bin/standardsctl" "$(go env GOPATH)/bin/praetorctl"   # Windows: standardsctl.exe to praetorctl.exe
printf '%s' '{"tool_name":"Bash","tool_input":{"command":"ls"},"hook_event_name":"PreToolUse"}' \
  | praetorctl hook claude pre-tool; echo "exit=$?"                          # expect exit=0, no output
```

When `praetorctl` is missing, the shell answers 127 (bash) or 1 (`cmd` and
PowerShell). Claude Code and Gemini CLI treat every exit other than 2 as a
non-blocking error: they show it and run the command without the Praetor
policy. Codex documents only exit 0 and exit 2, so its handling of 127 is
unverified. Pelorus's own `block-unsafe-bash` hook runs either way. Install the
engine before starting an agent session rather than relying on that fallback.

On Windows, Claude Code runs hook commands through Git Bash, which the
`.claude/hooks/*.sh` scripts need anyway; Gemini CLI runs them through
PowerShell and appends `exit $LASTEXITCODE` itself. The exit codes above hold
under Git Bash, `cmd /c`, a direct PowerShell call, and Gemini's PowerShell
form ([research digest 0145](../research/0145-praetor-adoption-measurements.md)).
A wrapper that ends with the hook as the last statement of
`powershell -Command` without `exit $LASTEXITCODE` would turn a deny (2) into
1, which the clients do not block on.

Adoption owns the three registrations. It adds a missing row and leaves a file
that already has one byte for byte as it is, so re-running the adoption command
in the ADR is how to restore a row. Keep Pelorus's own hook entries where they
are; the merge preserves them.

### Git hooks (opt-in per clone)

The manifest adopts `git-hooks`
([ADR-0153](../adr/0153-praetor-full-adoption.md)). `lefthook.yml` holds the
jobs the pinned engine renders plus six Pelorus jobs, and
`.config/lefthook/` and `.config/agent/` hold the checkpoint scripts, the
checkpoint policy, and the agent interceptor that come with them. Install the
hooks once per clone, in your own terminal:

```bash
make hooks-install   # runs `lefthook install`
```

| Hook | Jobs |
| --- | --- |
| pre-commit | `reuse-lint` (`reuse lint`; skipped where reuse is not installed, fails on a reuse other than 6.x), `context-check` (`compile-context --verify`), `hiss-audit` (`audit --offline`), `pelorus-audit` (`make audit AUDIT_FLAGS=--offline`), `python-lint` (`make python-lint` when a Python file, a workflow or the lint configuration is staged) |
| commit-msg | `message-policy` (`forge check-message`: Conventional Commits subject, `Migration:` footer on a breaking change), `dco-signoff` (`Signed-off-by` trailer) |
| post-commit | `state-sync`, `dedupe-cadence` (governance bookkeeping in the git-ignored `.workingdir/`) |
| pre-push | `pushed-head` (the pushed commit is the checked-out `HEAD`), `flavor-audit`, `audit` (reads the forge), `gate` (`gate run --admit-unsupported`), `verify-all` (`make verify-all`) |

`pelorus-audit`, `python-lint`, `message-policy`, `dco-signoff`, `pushed-head`
and `verify-all` are the Pelorus additions. The pre-push
`gate` job needs a clean working tree, and admits a Meson repository without
signing a receipt. The pre-push `audit` and `verify-all` read the forge, so
they fail while live `master` protection differs from the declared policy
([Branch ruleset](#branch-ruleset)). Installed hooks need `praetorctl` (or
`standardsctl`), `lefthook` 2.1.14 or newer, `make`, Python 3.10 or newer, and,
for a push, the native and documentation toolchains of `make verify-all`.

The later pre-push jobs verify the checked-out tree, so `pushed-head` runs
first and refuses a pushed branch or tag whose commit is not the checked-out
`HEAD`. To push such a branch, check it out and push again. Deletions pass, and
an annotated tag is compared through the commit it points at. The local field may
hold a revision expression with spaces, so the three trailing fields are split
from the right. The pre-push jobs
run `piped`, so the first failure stops the jobs after it.
[`scripts/check-prepush-head.py`](../../scripts/check-prepush-head.py) holds the
check and its self-test (issue #615), which the fast suite runs as
`prepush-head-self-test` and `prepush-head-selftest-isolation`.

#### Commit policy

Every commit needs a Conventional Commits subject, a `Signed-off-by` trailer
(`git commit -s`), and, when breaking (`!` in the subject), a `Migration:`
footer with before/after snippets (HISS-14). The hooks are opt-in, so CI is the
authority: the `Standards` workflow runs `standardsctl forge check-commits`
and a DCO check over every commit of a pull request, from the base branch to
the pull request head.

| Where | Check | Command |
| --- | --- | --- |
| `commit-msg` hook | subject + `Migration:` footer | `praetorctl forge check-message <file>` |
| `commit-msg` hook | DCO trailer | `grep` for `Signed-off-by: Name <email>` in the message |
| `standards-gate.yml`, pull requests | subject + `Migration:` footer | `standardsctl forge check-commits --base origin/<base> --head <pr head>` |
| `standards-gate.yml`, pull requests | DCO trailer | `python3 -I scripts/check-dco.py --base origin/<base> --head <pr head>` |

Check a range locally with `praetorctl forge check-commits --base origin/master`
or `python3 -I scripts/check-dco.py --base origin/master --head HEAD`.

The DCO check (`scripts/check-dco.py`) verifies that every non-merge commit
in the pull request range carries a valid `Signed-off-by` trailer matching
the Developer Certificate of Origin 1.1 format (`Signed-off-by: Full Name <email@example.org>`).
The message is split into lines on LF only, as git does, so a trailer
after a carriage return or another Unicode line separator does not count.
Renovate bot commits are exempt when authored by Renovate in a
Renovate-opened pull request. CI passes the pull request author with
`--pr-author`; to check a Renovate branch locally, add
`--pr-author 'renovate[bot]'`, since without it Renovate's unsigned commits fail.
Before git runs, the script exits 2 for a base or head with a space or any of
`\ : ? * [` or another character outside printable ASCII, a leading `-`, or a
`..`. It does not check the rest of git's ref-name rules: a revision such as
`origin/master/` passes this check, reaches git and fails as an unusable range.
git itself is resolved to an absolute path on `PATH`. Run its self-test battery with
`python3 -I scripts/check-dco.py --self-test`.

`lefthook.yml` sets `no_auto_install: true`. Without it, `lefthook run`
re-installs the hooks whenever the file differs from the one installed, from
whichever worktree commits first. Run `make hooks-install` again after
`lefthook.yml` changes. Because adoption installs hooks only for an unedited
rendering, it does not install them here either.

Linked worktrees share the repository's Git hooks directory, so installing or
removing hooks is repository-wide. Remove them with Lefthook's verified
removal command, typed in your own terminal (the agent hook denies it to
agents):

```bash
lefthook uninstall
```

### Branch ruleset

`.github/rulesets/main.json` is the ruleset `praetor-main-protection` that the
engine renders for `master` and `lts-*`. `.standards.yaml` declares
`overrides.branch_protection.review_mode: single_maintainer` (Praetor's
`docs/guides/review-policy.md`), so the file contains these rules. GitHub
differs from it in the points named below the table:

| Rule | Value |
| --- | --- |
| Pull request | 0 approving reviews, no code-owner review, stale reviews dismissed, review threads resolved |
| Required status checks (strict) | the nine `ci.yml` jobs (the `semgrep` job included; `windows-msvc` reports one check per compiler, so ten contexts), the three `CodeQL` legs, `Documentation Governance`, `REUSE lint`, `Standards & Invariant Verification Gate` |
| History | signed commits, linear history, no force push, no deletion |
| Bypass | repository admin role, pull requests only |

On 2026-12-31 the live ruleset had no bypass actor, so nobody could merge past
it. It did not require a branch to be up to date with `master` (the "strict"
setting), and it covered `master` only; `praetor-lts-protection` covers `lts-*`.
The audit reports none of these differences.

The engine derives the checks from the workflows: a job is required when every
pull request reports it. The `Dev container image` workflow is path-filtered,
so it adds none. The audit re-renders the file and fails on any drift; never
edit it by hand. A change to a job name or a trigger changes the rendering, so
regenerate the file with the adoption command in ADR-0153 in the same change.

The ruleset is active on GitHub. After a change to the file lands, the
maintainer applies it again from an up-to-date `master`:

```bash
praetorctl plan --remote    # preview; reads GITHUB_TOKEN or GH_TOKEN
praetorctl sync --remote    # writes to GitHub
```

Never sync from a pull request branch. Both commands take the required checks
from the workflows of the checkout they run in, so jobs that only the branch has
would block every other pull request until someone removes them by hand.

**After each sync, take `lts-*` out of `praetor-main-protection` again.** The sync
adds `refs/heads/lts-*` to that ruleset, next to `master`. A patch branch would then
need every check of `master` as well as those of `praetor-lts-protection`. On
2026-12-31 `lts-0.4` had no job for seven of the 16: `arm64`, `semgrep`, the two
`windows-msvc` checks and the three `CodeQL` legs. No pull request into it could
merge. In the ruleset settings on GitHub, remove the target `lts-*` from
`praetor-main-protection` and leave `praetor-lts-protection` as it is. Then read the
result back; it must name `refs/heads/master` only:

```bash
gh api repos/vidiko/pelorus/rulesets/24738112 --jq .conditions.ref_name.include
```

`sync --remote` writes more than the ruleset. It switches on the merge queue that
`.standards.yaml` declares, if GitHub offers one, and allows auto-merge. In the
ruleset it requires branches to be up to date again, but it keeps the live bypass
actors, so it does not add the admin role. It also
writes two things that `plan --remote` does not preview, so review them first:

- the labels in `.config/labels.yaml`;
- the repository description, homepage and topics in `.standards.yaml`, when set.
  All three are empty today.

The sync keeps every check it finds in `praetor-main-protection`, and each run
prints a review setting it lowers.

Four changes therefore need a step by hand in the ruleset settings on GitHub:

- **A stricter policy**, such as `review_mode: independent`. The Standards gate
  fails the pull request while GitHub enforces less than the change declares.
  Raise the setting on GitHub first: the gate accepts a live setting that is
  stricter than the declared one. Then merge, and sync from `master`.
- **A new required check in an existing workflow.** Add its name to the ruleset.
- **A renamed required check.** Replace the old name with the new one in the
  ruleset. GitHub still requires the old name, which no job of the pull request
  reports any more.
- **A removed required check.** Remove its name from the ruleset, for the same
  reason.

For the last three, follow this order:

1. Wait until every other check of the pull request is green, the new or renamed
   one included. The Standards gate stays red until step 3, except for a single
   rename that keeps the job ID.
2. Edit the ruleset.
3. Run the Standards gate again. It now passes.
4. Merge at once.

Between steps 2 and 4 the Standards gate fails on every other pull request, because
the names there no longer match the ruleset. After the merge, each of them needs
`master` merged in. The same holds after the first sync that adds a check from a new
workflow file.

The classic `master` rule is gone. The repository merges by squash only; GitHub
signs a squash commit made in the web interface, which the signed-commit rule
needs. When GitHub enforces less than the declared policy, an audit with a forge
token fails like this:

```text
[FAIL] Live branch protection of master on GitHub does not match the declared policy (protected by ruleset "praetor-main-protection" #<id>):
  Dismiss stale reviews: declared required, live not enforced
  Signed commits: declared required, live not enforced
  Required status checks: declared 16, live 15 of 16 required; missing: ...
```

### Dev container

`.devcontainer/` holds the bundle the pinned engine renders:
`devcontainer.json`, `Dockerfile.praetor`, and six `praetor-source.*.b64`
parts that build `praetorctl` into the image. The audit compares them with the
rendering byte for byte; regenerate them with
`praetorctl devcontainer --source-root <Praetor checkout at the pin> --force`,
never by hand. The rendered image is the Pelorus toolchain base (below) plus
`praetorctl` and the catalog's `common-utils`, `nix`, and `rust` features, so
its `postCreateCommand` (`make verify-all`) finds Meson, Ninja, clang, glslc,
Vulkan headers, and Node.js.

`.devcontainer/base/Containerfile` is that toolchain base. It starts from the
plain `ubuntu:26.04` image, pinned by digest ([ADR-0179](../adr/0179-dev-image-licence-record.md)),
not from Microsoft's devcontainers base, which ships a source-built GPL `git`.
It adds the `vscode` user with `sudo`, the packages the CI jobs install (git is
Ubuntu's package), locales (comma-decimal test), python3-venv, Node.js 24,
actionlint, and Lefthook, each download checked against its published
SHA-256. The `Dev container image` workflow
(`.github/workflows/devcontainer-image.yml`) handles it:

| Trigger | Job | Result |
| --- | --- | --- |
| Pull request touching `.devcontainer/base/**`, the licence gate, `scripts/check-devcontainer-image.py`, the `Makefile`, or the workflow | `build` | builds and loads the image, runs `make verify-offline` offline inside it, pushes nothing; on a draft its first step fails by design |
| Push to `master` touching the same paths, or manual dispatch | `publish` | builds and loads the image, runs `make verify-offline` offline inside it, pushes `ghcr.io/vidiko/pelorus-dev` by digest without a tag, requires the pushed digest to equal the loaded one, attests SLSA build provenance for that digest, and only then points the commit SHA and `latest` tags at it |

To run the same smoke check locally:

```bash
docker build -f .devcontainer/base/Containerfile -t pelorus-dev:local .
docker run --rm --network none -v "$PWD:/src:ro" pelorus-dev:local python3 -I /src/scripts/check-devcontainer-image.py --source /src
```

Only `publish` holds `packages: write`, with `id-token`, `attestations`, and
`artifact-metadata` for the attestation. Check a published digest with:

```bash
gh attestation verify oci://ghcr.io/vidiko/pelorus-dev@sha256:<digest> --owner vidiko \
  --signer-workflow vidiko/pelorus/.github/workflows/devcontainer-image.yml
```

The owner is the one that published the digest, and `--signer-workflow` accepts
only an attestation made by the image workflow of this repository. The
repository moved from `VMAFx` to `vidiko`, and GitHub answers 404 for `--repo`
on attestations made before the move. Check an image published before it, such
as the pinned base image below, with the old names:

```bash
gh attestation verify oci://ghcr.io/vmafx/pelorus-dev@sha256:<digest> --owner VMAFx \
  --signer-workflow VMAFx/pelorus/.github/workflows/devcontainer-image.yml
```

A failed gate, digest comparison or attestation stops `publish` before any tag
moves. Its per-tag check in `Promote tags` runs after both tags are written and
stops at the first tag that fails, the commit SHA tag before `latest`, so either
tag may name another digest and the second may be unchecked. The error names
the gated digest; confirm it with the `gh attestation verify` line above. The
commit SHA tag belongs to the failed run's commit alone: point it back at the
gated digest and check that it prints that digest:

```bash
docker buildx imagetools create --prefer-index=false --tag ghcr.io/vidiko/pelorus-dev:<commit-sha> ghcr.io/vidiko/pelorus-dev@sha256:<digest>
docker buildx imagetools inspect --format '{{.Manifest.Digest}}' ghcr.io/vidiko/pelorus-dev:<commit-sha>
```

Every publish moves `latest`, so a later run may own it by now. List the
publishing runs, pushes to `master` and manual dispatches:

```bash
gh run list --repo vidiko/pelorus --workflow devcontainer-image.yml --event push --json databaseId,headSha,status,conclusion,updatedAt
gh run list --repo vidiko/pelorus --workflow devcontainer-image.yml --event workflow_dispatch --json databaseId,headSha,status,conclusion,updatedAt
```

While one of them is queued or in progress, wait for it. If a run updated after
the failed one succeeded, or failed in its own `Promote tags`, `latest` is that
run's tag: leave it, and repair it from that run if it failed. Only when the
failed run is the last one to reach `Promote tags`, point `latest` back too and
check it:

```bash
docker buildx imagetools create --prefer-index=false --tag ghcr.io/vidiko/pelorus-dev:latest ghcr.io/vidiko/pelorus-dev@sha256:<digest>
docker buildx imagetools inspect --format '{{.Manifest.Digest}}' ghcr.io/vidiko/pelorus-dev:latest
```

The bundle builds on that image. `.devcontainer/Dockerfile.praetor` and the
`baseImage` field in `devcontainer.json` name
`ghcr.io/vmafx/pelorus-dev@sha256:92599aa475c90ef9609d28979f6ee56d85fd995f52ca0af94c27dd4205040498`,
the image `publish` built from `8e6a41e`, the last commit to change
`.devcontainer/base/Containerfile`. The reference is a digest, never a tag; the
renderer rejects a tag-only `--base-image`, and the audit's `DevContainer
bundle` check fails on any drift from the rendering. The package is public: the
digest resolves without a login.

Refresh the pin whenever `.devcontainer/base/Containerfile` changes:

1. Merge the Containerfile change to `master`; wait for `publish` to push.
2. Read the new digest from the `publish` run summary, or from
   `gh api 'orgs/vidiko/packages/container/pelorus-dev/versions?per_page=5'`
   (the version tagged with the commit SHA).
3. Verify it: `gh attestation verify oci://ghcr.io/vidiko/pelorus-dev@sha256:<digest> --owner vidiko --signer-workflow vidiko/pelorus/.github/workflows/devcontainer-image.yml`.
4. Re-render, never hand-edit:
   `praetorctl devcontainer --force --source-root <Praetor checkout at the pin>
   --base-image ghcr.io/vidiko/pelorus-dev@sha256:<digest>`.
   The digest must resolve without a login: GHCR creates a package as private,
   so the first pin to `ghcr.io/vidiko/pelorus-dev` needs its visibility set to
   public in the package settings first.
5. Run `praetorctl audit --offline` and confirm `DevContainer bundle` reports in sync.

#### Licence record and notices

The image is public, so it carries the same licence record as the tester image.
`.devcontainer/base/licensing.json` lists every component outside the Ubuntu
packages (Node.js, actionlint, Lefthook, Canonical's `pebble`, the gate itself)
with its SPDX licence, paths, source and licence texts. Ubuntu files are recorded
by package ownership, and each package needs a copyright file and an archive
component of `main` or `universe`. The `licence` stage of the Containerfile runs
`tools/tester/licensing.py` on the finished tree and fails the build on a file
that no package, component or expiring ignore rule owns, an unknown or
non-redistributable licence, or a missing licence text. A tool added under
`/usr/local` without a record entry therefore fails the pull request build.

Inside the image:

| Path | Content |
| --- | --- |
| `/usr/share/licenses/pelorus-dev/THIRD_PARTY_NOTICES.txt` | generated notices: repository and commit, every component with its licence, every Ubuntu package with its version |
| `/usr/local/share/licenses/{node,actionlint,lefthook}/` | licence text of each tool installed outside the package system |
| `/usr/local/share/pelorus-dev/licensing.{py,json}` | the gate and the record; run `python3 -I -B licensing.py check --root / --record licensing.json --commit <40-digit commit>` to repeat the build check |

The image sets no `org.opencontainers.image.licenses` label; the label
`dev.vmafx.pelorus.notices` names the notices file. After a change to what the
image installs, edit `licensing.json` in the same commit and check it without
an image: `python3 -I -B tools/tester/licensing.py record --record .devcontainer/base/licensing.json`.

To try the toolchain base without the registry, build it locally from the
repository root (the licence gate lives in `tools/tester/`):

```bash
docker build --file .devcontainer/base/Containerfile \
  --build-arg PELORUS_COMMIT="$(git rev-parse HEAD)" --tag pelorus-dev .
```

Neither image passes a GPU through: the Vulkan shaders compile, the GPU tests
do not run.

## Documentation site

`docs/` is published at <https://vidiko.github.io/pelorus/>
([ADR-0267](../adr/0267-docs-site.md)). To build it and read it locally:

```bash
make docs-site
.cache/docs-venv/bin/mkdocs serve
```

`make docs-site` installs the locked generator into `.cache/docs-venv`
(`DOCS_VENV`) and builds into `build-docs/site`. The lock is made for Python 3.12
and later. Each dead link, each missing anchor, each font that differs from its
`vendor.json` and each script, style, font or picture that the HTML or CSS of a
page loads from another host fails the build. `make verify-native` and the docs job of `ci.yml`
run the same target; `docs-site.yml` publishes `master`, and its "Run workflow"
button publishes again without a new commit.

- **Links.** Write them as the forge needs them, relative to the page. A link to
  a file outside `docs/` goes to the default branch of the repository on the
  site; `scripts/docs/site_hook.py` does that while the site builds. The build
  does not check a link written as an HTML tag. Write a web address as
  `<https://...>`; a bare one is a link on the forge only.
- **Lists and alerts.** Write them as the forge needs them; the same script
  fits them to the generator while the site builds. `scripts/docs/page_shape_hook.py`
  then renders the source of each page as CommonMark too and compares the whole
  text, headings, lists with their numbers, table cells, code, emphasis, alerts,
  links and pictures. The first difference on a page fails the build and is quoted in
  the message. A link into this repository is compared by its text and anchor
  only. Attributes in braces (`{ .class }`) are text on the forge, so the site
  reads them as text too.
- **Not on the site.** The forge draws these, the site shows their source, and
  nothing warns about it: a bare web address, the box of a task item (`- [x]`),
  a footnote (`[^1]`), text struck with a single tilde, an emoji code
  (`:warning:`), and code blocks in the languages `math` and `mermaid`. Write a formula as `$...$` or `$$...$$`, and a
  diagram as a `figure` block.
- **New pages.** Add a line to `nav` in `mkdocs.yml`. Decision records and
  research digests need none.
- **Fonts and colours.** `docs/stylesheets/site.css`; the fonts lie in
  `docs/assets/fonts/`.

A fork turns on Pages with "GitHub Actions" as the source in its repository
settings and changes `site_url` and `repo_url` in `mkdocs.yml`.

## Dependency updates (Renovate)

`renovate.json` drives two kinds of machine updates, and the build-config
checker (`meson test -C build --suite=fast`, test `build-config-sync`) fails if
either would leave a copied value behind:

- **FFmpeg pin** — one regex manager updates `FFMPEG_TAG` and `FFMPEG_COMMIT`
  in `build-config.env` together
  ([ADR-0144](../adr/0144-ffmpeg-pin-and-ci-runner-policy.md)). The shared
  series pin below it (`FFMPEG_SERIES_*`) is bumped by hand: Renovate cannot
  derive the tarball sha256 or the tagged commit, and
  `scripts/fetch-ffmpeg-series.sh` refuses a series made for another FFmpeg
  release, so an FFmpeg bump needs a series release on the new base first
  ([ADR-0185](../adr/0185-shared-ffmpeg-fix-series.md)).
- **actionlint Go toolchain** — the docs job's `actions/setup-go` step
  (`go-version: '<major>.<minor>.x'`) is bumped by Renovate's built-in
  github-actions handling as dependency `go` (datasource `github-releases`,
  package `actions/go-versions`, `npm` versioning). The checker's own expectation,
  `ACTIONLINT_GO_VERSION` in `scripts/check-build-config.py`, is covered by a
  second regex manager with exactly those templates, so both edits share one
  `renovate/go-<major>.x` branch and PR. The checker verifies that manager's
  templates and that its `matchStrings` entry captures the literal exactly
  once. Removing or breaking that manager fails the fast suite. The checker
  does not evaluate other `renovate.json` settings (`ignorePaths`,
  `enabledManagers`, `packageRules`, `extends` presets); if one of them splits
  or drops the bump, the Renovate PR that edits only one site fails
  `build-config-sync`, and that red PR is the detection point
  ([ADR-0152](../adr/0152-renovate-guard-enforcement-scope.md)). The step name
  carries no version for the same reason
  ([ADR-0151](../adr/0151-renovate-mirrors-checker-toolchain-pins.md)).

No script holds a copy of a moving pin either. `build-config-sync` refuses any
`.py`, `.sh` or `.bash` file under `scripts/`, `tools/` or `ffmpeg-patches/`
that spells `KEY=<current value>`, including quoted and spaced assignments such
as `KEY = "value"`, for `FFMPEG_TAG`, `FFMPEG_COMMIT`, `FFMPEG_SERIES_TAG`,
`FFMPEG_SERIES_COMMIT`, `FFMPEG_SERIES_SHA256` or `GO_VERSION`. The match covers
the whole key and whole value: it ignores a key that is the tail of a longer
name (`CARGO_VERSION`, `MIN_GO_VERSION`), and with `GO_VERSION=1.27.4` pinned,
`GO_VERSION=1.27.40` is another pin and passes, as does
`FFMPEG_SERIES_TAG=v1.2.3-rc.1` against `v1.2.3`. A self-test fixture holding
that literal stops matching on the next bump and turns the bump PR red for the
wrong reason ([#609](https://github.com/VMAFx/pelorus/pull/609)). Fixtures that
edit `build-config.env` read the pin from it (`go_pin_literal()` in
`scripts/check-build-config.py` returns the Go line); fixtures on a synthetic
pin map keep key and value as separate strings so the synthetic value never
reads as a live pin. The self-test also replays the Renovate fixtures against a
copy of `build-config.env` with `GO_VERSION` bumped, the edit a Renovate Go PR
makes, replays the script scan at the next patch, minor and major value of each
version pin (`next_pin_versions()`, including `-rc.1` candidates for
`FFMPEG_SERIES_TAG` and `-rc.N+1` plus the release for a release candidate), and
fails when any version pin has no next value. A literal that a bump would make
live therefore fails `python3 scripts/check-build-config.py --self-test` today,
before the bump PR opens.

GitHub Actions commit digests follow the same rule. `read_live_action_pins()`
reads every 40-hex digest pinned by a `uses: <owner>/<repo>[/<path>]@<40-hex>`
line across `.github/workflows/*.{yml,yaml}` and
`.github/actions/*/action.{yml,yaml}`, with or without a `# vX.Y.Z` release
comment, reporting any unreadable file through `read_scanned_text()`. Quoted
keys (`"uses":`, `'uses':`) and blanks before the colon (`uses :`) count as
`uses:` lines (`LIVE_ACTION_PIN_RE`); a value must open and close with the same
quote. `_flow_step_action_pins()` counts a single-line flow step item
(`- { ... }`) whose top-level `uses` member holds the pin, with nested
mappings, sequences or quoted values before it; a quote opens a quoted scalar
only at the start of a key or value (`_opens_flow_quote()`), with a YAML
anchor, tag or explicit-key `?` indicator between the boundary and the quote
keeping it a boundary (`_skip_flow_node_prefix()`), so an apostrophe or quote
inside plain text (`Don't cache`) does not hide a later `uses` member, and a
node property (`&name`, `!!str`, verbatim `!<uri>`) before the step mapping,
before `uses` or before its value (or an explicit-key `?` before a flow `uses`
key) is still read as a pin. The three property forms (verbatim `!<uri>`, a tag
shorthand whose `!` is not followed by `<`, and an `&name` anchor) are matched
by disjoint alternatives (`ACTION_PIN_PROP_PATTERN`), so a line of many
properties without a pin is scanned in linear time.
Braces inside `run:` text, nested `uses` inputs (`with: { uses: ... }`),
members after an unquoted `#` comment and flow step mappings spanning lines do
not count, unless `uses:` stands on its own line without `,` or `}`.
`validate_script_pin_literals()` (via `validate_script_content_action_pins()`)
refuses any `.py`, `.sh` or `.bash` file under `scripts/`, `tools/` or
`ffmpeg-patches/` that contains one of those standalone digests, while allowing
40-hex values that no workflow pins and longer hex runs (41+ hex characters).
Workflow self-tests take each step from the workflow text under test with
`_step_block()` instead of spelling action digests, and `RENDER_PR_STEP_TEXT`
writes `@<pin>` placeholders. `bump_action_pins()` rewrites every
`@<40-hex> # vX.Y.Z` pin to a distinct digest and the next major version, and
`go_pin_regressions()`, `windows_tester_regressions()`,
`render_pr_workflow_regressions()` (`_run_with_bumped_pins()`) and
`scripts/check-codeql-workflow.py`'s `run_self_test()` replay their workflow
mutation checks on the bumped text so a pin-anchored self-test fails before a
Renovate action bump opens.

The two `actions/setup-python` floor pins test the declared Python minimum
named in [Git hooks](#git-hooks-opt-in-per-clone): `floor-py` covers the Meson
floor and `floor-py-scripts` covers the script floor. `renovate.json` disables
Renovate's `python` update in `.github/workflows/ci.yml` for the value that
matches its `matchCurrentValue`, the minimum. The checker
fails when either pin, or the script floor step name, differs from the
documented minimum, so a Renovate PR that bumps a floor goes red: the
[ADR-0152 detection point](../adr/0152-renovate-guard-enforcement-scope.md).
Raising the minimum takes one PR changing the minimum sentence, both pins,
the script floor step name and the rule's `matchCurrentValue`.

The Windows job's `msys2/setup-msys2` action is bumped by Renovate's
github-actions manager like every other action (digest plus `# vX.Y.Z`
comment). The checker holds no copy of that pin. It checks only its shape:
exactly one `uses: msys2/setup-msys2@<40-hex digest> # vX.Y.Z` line, before
the first MSYS2 step. So such a bump changes `ci.yml` alone and stays green
([ADR-0149](../adr/0149-windows-utf8-paths.md)).

The checker decides which managers cover a file the way Renovate does, through
`managerFilePatterns` (see
[research digest 0151](../research/0151-renovate-setup-go-mirroring.md)). An
entry is either a `/regex/` or `/regex/i`, optionally negated with `!`, or a
minimatch glob with `dot` and `nocase`. Globs may use `*`, `?`, whole-segment
`**`, `{a,b}` and a leading `!`. The checker reports any other glob syntax as an
error rather than guess at it: character classes, extglobs, escapes, ranges,
and braces that span `/`. Use a `/regex/` entry for anything more specific.

The docs job's `actions/setup-go` pin and the actionlint release follow the same
rule as setup-msys2: the checker holds no copy of either value and checks only
the shape. The job needs exactly one
`uses: actions/setup-go@<40-hex digest> # vX.Y.Z` line and exactly one
`run: go run github.com/rhysd/actionlint/cmd/actionlint@vX.Y.Z` line, with no
floating tag or branch ref. Renovate's github-actions manager bumps the
setup-go digest. A third regex manager in `renovate.json` covers only
`.github/workflows/ci.yml`, reads the actionlint tag as `currentValue`, and
looks it up as dependency `github.com/rhysd/actionlint` in the `go` datasource.
The checker requires exactly one regex manager for `ci.yml`, with those two
templates and a `matchStrings` entry that matches `ci.yml` once. The manager
for the checker file stays the Go-toolchain one above
([ADR-0170](../adr/0170-renovate-shape-guards.md),
[research digest 0170](../research/0170-renovate-actionlint-manager.md)).

When bumping by hand, change the `go-version` in `.github/workflows/ci.yml` and
`ACTIONLINT_GO_VERSION` together, then run
`python3 scripts/check-build-config.py --self-test` and
`go run github.com/rhysd/actionlint/cmd/actionlint@<the tag in ci.yml>`.

## Release

SemVer tags `v<major>.<minor>.<patch>` and release candidates
`v<major>.<minor>.<patch>-rc.<N>` ([procedure](release.md)). The interop ABI is append-only from
v0.1.0 (`PELORUS_ABI_MINOR` bumps on additions). The shared conformance fixture
must pass in both Pelorus and vmafx before a release that touches the ABI.

The `Release` workflow (`.github/workflows/release.yml`) runs four jobs in
order ([ADR-0169](../adr/0169-release-provenance-slsa3.md),
[ADR-0266](../adr/0266-release-tag-identity.md)):

1. `tag-identity` asks GitHub for the tag and refuses it unless the tag is
   annotated, verified, points at the commit of the run and names the tagger
   declared in `scripts/release/release-tagger.json`. On a branch the job passes
   without this check.
2. `ci` (`needs: tag-identity`) calls the whole `CI` workflow (`uses: ./.github/workflows/ci.yml`:
   core, FFmpeg patch-stack regenerate, replay, link and smoke, the lavapipe
   lane, sanitizers, Windows, docs), so a tagged commit with a broken stack never builds a
   release. The call runs with the caller's `github` context, and `ci.yml`
   keys its concurrency group on the workflow name so it cannot cancel a push
   or pull-request run.
3. `build` (`needs: ci`) calls the reusable `.github/workflows/release-build.yml`,
   whose only trigger is `workflow_call`. Its one job configures with
   `meson setup --werror build`, builds with `make build`, runs the fast suite,
   checks the rendered changelog, extracts the release notes from the
   `## [X.Y.Z]` section for the meson version
   (`scripts/release/extract-release-notes.sh`; a missing or empty section
   fails the build), and packages
   `pelorus-ffmpeg-patches-<tag>.tar.gz` (`series.txt`, the README, the
   numbered patches, `files/`, the LGPL-2.1-or-later and EUPL-1.2 texts
   from `LICENSES/`, and a generated `NOTICE`, [licensing](../licensing.md)).
   The release notes extractor unwraps paragraphs and list items, orders
   `### Highlights` first and `### Maintenance` last, and rewrites root-relative
   documentation links and reference definitions into absolute GitHub blob
   URLs pinned to `v<VERSION>` at `<server>/<owner>/<repo>/blob/<tag>/<path>`
   (via `--repo` or `$GITHUB_REPOSITORY`, with `$GITHUB_SERVER_URL` defaulting
   to `https://github.com`), refusing link targets that escape the repository root (`../`).
   The `NOTICE` names
   the shared FFmpeg fix series release the stack needs first (tag, commit,
   tarball sha256); the archive does not contain that series. It then writes an SPDX JSON SBOM of that
   archive, writes `SHA256SUMS` over the archive and the SBOM, attests SLSA v1.0
   build provenance for both with `actions/attest-build-provenance`, signs
   `SHA256SUMS` keyless with cosign into `SHA256SUMS.sigstore.json`, verifies
   that signature against its own workflow identity, and uploads the files as
   one workflow artefact. No step downloads an artefact or restores a cache
   before the attestation, so the attestation covers only what this job built.
   GitHub signs it with the reusable workflow's identity, isolated from the
   caller: SLSA Build Level 3, which `praetorctl audit` measures (HISS-11).
4. `publish` (`needs: build`) runs only on a `v*` tag push. It downloads the
   artefact, re-checks `SHA256SUMS`, and runs `gh release create` with the
   archive, the SBOM, the provenance bundle, `SHA256SUMS`, and
   `SHA256SUMS.sigstore.json`. It is the only job with `contents: write`.

On a tag push, `build` first checks the tag shape and the rc numbering
(`scripts/release/verify-release.py tag`, [release candidates](release.md)),
then asserts that `${GITHUB_REF_NAME#v}` equals the version meson
reports (`meson introspect --projectinfo build`; meson already fails
configuration if `pelorus.h` disagrees), that `pelorus.h` carries the same
number for number, and fails with an `::error::` line on a mismatch. A
`vX.Y.Z-rc.N` tag additionally runs the candidate legs check and publishes a
prerelease that is never `latest`. A manual `workflow_dispatch` is a **non-publishing rehearsal**: it
runs `ci` and `build`, including the attestation and the signature, skips
the tag assertion, and never runs `publish`. Dispatched on a branch, it also
skips the tag identity check. Dispatched on a tag, it runs that check first, and
neither `ci` nor `build` starts when the check refuses the tag or cannot read it.
The workflow file comes from the tag, so tags cut before ADR-0266 (up to
`v0.4.2`) have no such job ([rehearse](release.md#rehearse)). Review the tag and the
`## [X.Y.Z]` notes before pushing a tag: a manual dispatch is not a
substitute for the tag event and never publishes on its own.

`scripts/check-build-config.py` enforces this shape: the CI call and the
`needs` chain, `workflow_call` as the only trigger of `release-build.yml`, the
tag step, the build-before-attestation step order, no artefact download or
cache in the release build, the SBOM action's upload switches, the signer
identity of the verification, the tag-only `publish` job, its asset list, and
`contents: write` on `publish` alone. Its self-test rejects a mutation of each.

### Verifying a release

Each release carries five files besides the notes. Verify them with the GitHub
CLI, cosign v3 or newer, and `sha256sum`:

```bash
TAG=v0.4.1
# the owner that made the release: VMAFx up to v0.4.1, vidiko from v0.4.2 on
OWNER=VMAFx
gh release download "$TAG" --repo vidiko/pelorus
# SLSA provenance: signed by the reusable release build, built from the tag
gh attestation verify "pelorus-ffmpeg-patches-$TAG.tar.gz" --owner "$OWNER" \
  --signer-workflow "$OWNER/pelorus/.github/workflows/release-build.yml" \
  --source-ref "refs/tags/$TAG"
# cosign signature over the checksums
cosign verify-blob \
  --certificate-identity "https://github.com/$OWNER/pelorus/.github/workflows/release-build.yml@refs/tags/$TAG" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --bundle SHA256SUMS.sigstore.json \
  SHA256SUMS
# the archive and the SBOM match the signed checksums
sha256sum -c SHA256SUMS
```

A release candidate carries a sixth file, `CANDIDATE_LEGS.json`, which
`SHA256SUMS` covers like the SBOM.

`gh attestation verify` fetches the attestation from GitHub; pass
`--bundle "pelorus-ffmpeg-patches-$TAG.provenance.sigstore.json"` to verify
against the bundle attached to the release instead. Because a reusable
workflow signs the attestation, `--signer-workflow` names
`release-build.yml`, not `release.yml`. The SBOM,
`pelorus-ffmpeg-patches-<tag>.spdx.json`, has no signature of its own:
`SHA256SUMS` covers it, and the provenance names it as a subject.
