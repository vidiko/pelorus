<!-- markdownlint-disable MD013 -->
# Get started

Pelorus ships as patches for FFmpeg, so the first step is an FFmpeg that contains
the filters. One script builds it. It leaves your system FFmpeg alone.

## What you need

- Linux with a Vulkan driver for your GPU. For Windows, see the
  [Windows zip](usage/tester.md#windows-zip-x64).
- Git, a C compiler, Meson, Ninja, Python 3, pkg-config, and `glslc` with the
  Vulkan headers and loader. [Build](development/build.md) has the details.
- `cosign`, and the GitHub CLI signed in with `gh auth login`. The script
  verifies the signatures of the shared FFmpeg fixes before it applies them, and
  stops if it cannot.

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

Some tests need particular hardware. A test that cannot run prints `SKIP`, and
the script then stops. The comment at the top of
[the script](../ffmpeg-patches/test/build-and-run.sh) names the variable that
accepts each skip on a machine without the device.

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
  -vf "pelorus_deband_vulkan=range=15:dither=bluenoise:dynamic=1" \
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
