<!-- markdownlint-disable MD013 -->
# Get started

Pelorus ships as patches for FFmpeg, so the first step is an FFmpeg that contains
the filters. One script builds it. It leaves your system FFmpeg alone.

## What you need

- Linux with a Vulkan driver for your GPU. For Windows, see the
  [Windows zip](usage/tester.md#windows-zip-x64).
- Git, a C compiler, `make`, Meson, Ninja, Python 3, pkg-config, and `nasm` on an x86
  computer. [Build](development/build.md) has the details.
- The Vulkan headers and loader, and two shader compilers: `glslc` and
  `glslangValidator`.
- `curl`, `cosign`, and the GitHub CLI signed in with `gh auth login`. The script
  verifies the signatures of the shared FFmpeg fixes before it applies them, and
  stops if it cannot.
- The development packages of the encoders you want to use: `ffnvcodec`
  (nv-codec-headers) for NVENC, `libva` and `libdrm` for VAAPI, those two and
  oneVPL (`vpl`) for QSV, `aom` for libaom, `SvtAv1Enc` for SVT-AV1. The script
  leaves out an encoder whose package it does not find. Vulkan Video needs none.
- For the tests that run after the build: `clang-tidy` and the development
  packages of oneVPL (`vpl`) and dav1d. Without them you have to accept the
  skipped tests, as described below.

## Build FFmpeg with the filters

```bash
git clone https://github.com/FFmpeg/FFmpeg.git ffmpeg
git clone https://github.com/vidiko/pelorus.git
cd pelorus
FFMPEG_REPO="$PWD/../ffmpeg" KEEP_DIR="$PWD/../pelorus-ffmpeg" \
  ffmpeg-patches/test/build-and-run.sh
```

The script builds `libpelorus`, applies both patch series to the pinned FFmpeg
commit in a separate worktree, links FFmpeg and tests the result. `KEEP_DIR`
must not exist yet; it receives the finished `ffmpeg` and its library.

Some tests need a certain device or program. A test that cannot run prints
`SKIP:` and its reason, and the script then stops with an error that names a
variable. To accept that skip, set the variable to a part of the reason and start
the script again. Leave out paths: they change with every run. Without dav1d, for
example:

```bash
export GRAIN_SCORE_AV1_SMOKE_SKIP="no libdav1d decoder"
```

The comment at the top of
[the script](../ffmpeg-patches/test/build-and-run.sh) has an example for each test.

Check that the filters are there:

```bash
export LD_LIBRARY_PATH="$PWD/../pelorus-ffmpeg/lib"
../pelorus-ffmpeg/ffmpeg -hide_banner -filters | grep pelorus
```

## Run the first encode

This decodes, debands and encodes on one GPU with Vulkan Video:

```bash
../pelorus-ffmpeg/ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk \
  -hwaccel_output_format vulkan -i input.mkv \
  -vf "pelorus_deband_vulkan=range=15:thry=0.012" \
  -c:v hevc_vulkan -pix_fmt vulkan -qp 28 out.mkv
```

It needs a GPU and driver with Vulkan Video decode for your input and HEVC
encode. If yours has none, use the recipe for
[NVENC](usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc) or for
[VAAPI and QSV](usage/ffmpeg.md#zero-copy-into-vaapi-and-qsv-encoders-linux).

## Next steps

- Animation: the [anime tune](usage/anime.md) chains the filters in the
  recommended order.
- Several filters in one graph: [chaining stages](usage/ffmpeg.md#chaining-stages).
- Compare before and after: the [quality loop with vmafx](usage/quality-loop.md).
- No time to build, but a GPU to test on: the
  [tester images](usage/tester.md#tester-images) run in a container.
