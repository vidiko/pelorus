---
hide:
  - navigation
  - toc
---

<!-- markdownlint-disable MD013 MD033 MD041 -->

<div class="vx-hero" markdown>

<div class="vx-hero__intro" markdown>

# Pelorus documentation

Pelorus is a set of FFmpeg filters that clean up video on the graphics card
before a hardware encoder compresses it. You may want it if you encode with
NVENC, QSV, VAAPI or Vulkan Video and your picture shows bands, noise, halos,
jagged lines, block edges or dirty borders. All filters are still experimental.

<div class="vx-hero__links" markdown>

[Get started](getting-started.md)
[See where it stands](status.md)

</div>

</div>

<div class="vx-hero__command" markdown>

<picture>
  <source media="(max-width: 600px)" srcset="assets/readme-phone.png">
  <img src="assets/readme.png" width="100%" alt="Pelorus. A dolphin leaps beside a compass on a pier.">
</picture>

Deband on the GPU, encode on the GPU

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk \
  -hwaccel_output_format vulkan -i input.mkv \
  -vf "pelorus_deband_vulkan=range=15:thry=0.012" \
  -c:v hevc_vulkan -pix_fmt vulkan -qp 28 out.mkv
```

</div>

</div>

## Start here

<div class="vx-steps" markdown>

1. [Get started](getting-started.md): build an FFmpeg with the filters and run
   the first encode.
2. [Pick the recipe for your encoder](usage/ffmpeg.md): each hardware encoder
   takes the frames in its own way.
3. [Choose the filters](#filters) your source needs.
4. [Check the status](status.md): every filter is still experimental.
5. Look things up in the [reference](#reference), or
   [contribute](../CONTRIBUTING.md).

</div>

Found a problem? [Open an issue](https://github.com/vidiko/pelorus/issues).
Have a GPU the project does not own? Run the [tester kit](usage/tester.md) and
[send the report](usage/hardware-we-need.md).

## How it works

The decoder writes frames into GPU memory, the filters work on them there, and
the hardware encoder takes them without a trip through system memory. What the
filters measured travels with each frame: patched encoders use it to place bits,
and [vmafx](https://github.com/vidiko/vmafx) uses it when it scores the result.

![Decoder, Pelorus filters and encoder share GPU memory; side data goes to the encoder and vmafx.](assets/pelorus-pipeline.svg)

## Filters

<div class="grid cards vx-backends" markdown>

- [Deband](metrics/deband.md)

    Smooth out colour steps

- [Denoise](metrics/denoise.md)

    Spatial and temporal

- [Dehalo](metrics/dehalo.md)

    Rings beside line art

- [Anti-aliasing](metrics/aa.md)

    Jagged line art

- [Deblock](metrics/deblock.md)

    Old codec block edges

- [Border repair](metrics/borderfix.md)

    Dirty edge lines

- [Motion compensation](metrics/mc.md)

    Motion for denoise and encoder

- [Analyze](metrics/analyze.md)

    Measure and steer bits

- [Grain estimate](metrics/grain_estimate.md)

    Film-grain parameters

- [Film grain in HEVC](usage/grain-fgs-bsf.md)

    Bitstream filter

- [Scene cut](metrics/scenecut.md)

    Keyframes at cuts

</div>

<div class="vx-topics" markdown>

## Use Pelorus

| Topic | Pages |
| --- | --- |
| Encode | [Zero-copy FFmpeg pipeline](usage/ffmpeg.md) · [Anime tune](usage/anime.md) · [Quality loop with vmafx](usage/quality-loop.md) |
| Steer the encoder | [QSV regions](backends/qsv-roi.md) · [libaom regions](backends/libaom-roi.md) · [QP feedback](metrics/qp-feedback.md) |
| Test hardware | [Tester kit](usage/tester.md) · [Hardware we need](usage/hardware-we-need.md) · [Reports](hardware-reports/index.md) |

## Reference

| Topic | Pages |
| --- | --- |
| Design | [Architecture](architecture/overview.md) · [Vulkan backend](backends/vulkan.md) · [Principles](principles.md) |
| Interfaces | [Filter options](api/control-plane.md) · [Interop ABI](api/interop-abi.md) · [Encode record](api/encode-record.md) · [Grain tables](api/grain-table.md) |
| Project | [Status](status.md) · [Roadmap](roadmap.md) · [Benchmark results](development/bench-results.md) · [Licensing](licensing.md) · [Decision records](adr/README.md) |

</div>
