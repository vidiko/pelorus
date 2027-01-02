<!-- markdownlint-disable MD013 -->
# Tester kit: run it, read the report, file it

A tester runs one prepared kit on hardware the project does not own and sends
back one JSON report. This page covers the report program
([ADR-0173](../adr/0173-tester-programme.md)). The stage runners and their pass
rules are in [tester kit stages](../usage/tester.md). The images that bundle
the kit are described under [tester images](../usage/tester.md#tester-images):
`generic` (CPU), `nvidia` and `intel` ([ADR-0180](../adr/0180-tester-vendor-images.md));
AMD and arm64 are later children of
[#108](https://github.com/vidiko/pelorus/issues/108) (native arm64 lane in
CI: [#170](https://github.com/vidiko/pelorus/issues/170),
[ADR-0203](../adr/0203-arm64-ci-lane.md)). `libpelorus_suite` and
`registration` have built-in runners in tool 0.4.10
([#302](https://github.com/vidiko/pelorus/issues/302)).

| Platform | What runs | What does not run | Notes |
| --- | --- | --- | --- |
| Linux arm64 (`aarch64`, `ubuntu-26.04-arm`) | Fast suite (including round-trip vs x86-64 KAT fixtures), patch replay, lavapipe functional validation, format matrix, native generic tester image build | No NEON kernels exist in Pelorus; no arm64 GPU evidence; vendor tester images (amd64 only); multi-arch image publishing (follow-up) | Issue #170, [ADR-0203](../adr/0203-arm64-ci-lane.md), [ADR-0208](../adr/0208-arm64-tester-image.md). Big-endian is unsupported: interop ABI wire format is strictly little-endian ([interop ABI](../api/interop-abi.md#stability-rules-normative--see-interoph)) |

All three images set `PELORUS_SUITE_CMD=/opt/pelorus/tests/run-fast-suite.sh` and ship the native fast-test binaries, telemetry fixtures, encode-record example and comma-decimal locale; `tools/tester/build-fast-suite.py` orchestrates the kit build and `tools/tester/install-fast-suite.py` generates their arguments, environment and workdir from `meson introspect --tests` ([ADR-0248](../adr/0248-tester-kit-expected-fail.md)), while repository scripts and shader compiler checks remain build-host gates.

A tester package is evidence for one `master` commit, named
`tester-<YYYYMMDD>-<sha8>` (CPU image) or `tester-<kit>-<YYYYMMDD>-<sha8>`
(`nvidia`, `intel`). It is not a release and is never `latest`.

## 1. Run the kit

From a checkout, with Python 3 and (for the probe) `vulkaninfo`:

```bash
python3 -I tools/tester/pelorus_tester_report.py run --out pelorus-tester-report
```

Inside a tester image the same command is the entry point. Give the container
the device it should test, or the GPU stages report `no_device` and name the
option that is missing:

| Image | Container option |
| --- | --- |
| `tester-intel-...` | `--device /dev/dri` (plus `--group-add <gid of /dev/dri/renderD*>` when you add `--user`) |
| `tester-nvidia-...` | `--gpus all` (needs the NVIDIA Container Toolkit; the driver comes from the host) |
| `tester-...` (CPU) | none; it has no GPU driver and reports `no_device` |

The full `docker run` lines are under [tester images](../usage/tester.md#tester-images).

Options of `run`:

| Option | Effect |
| --- | --- |
| `--out DIR` | where `report.json`, `SHA256SUMS` and `manifest.json` go (default `pelorus-tester-report`) |
| `--require-device` | a missing hardware device ends the run with exit 100 instead of 0 |
| `--bench` | also run the opt-in bench stage (performance data, never gating) |
| `--note TEXT` | free text stored in the report (redacted like everything else) |
| `--plan FILE` | JSON that overrides stage commands, `{"stages": {"<id>": {"argv": [...], "timeout_s": 60, "expect": "regex"}}}` |

The run needs no network. It writes the report only under `--out`, keeps its
scratch files in a temporary directory that it removes, and reads fixtures from
the cache described in [tester kit stages](../usage/tester.md#fixtures).
`FFMPEG_BIN` names the patched FFmpeg; `PELORUS_VALIDATE=1` fails every GPU
stage when the Vulkan validation layer is absent.

## 2. Read the report

The program prints one line per stage and a verdict. The exit code is the
verdict:

| Exit | Verdict | Meaning |
| --- | --- | --- |
| 0 | `pass` | no stage failed; `no_device` and `not_run` stages carry a reason |
| 1 | `fail` | at least one stage failed its pass rule |
| 2 | `incomplete` | a stage timed out or could not be run, or the report was refused |
| 100 | `unavailable` | `--require-device` was given and a stage found no hardware device |

Stage statuses:

| Status | Meaning |
| --- | --- |
| `pass` | exit code 0 and, if the stage names one, the expected output matched |
| `fail` | non-zero exit code, the expected output was absent, or the stage's pass rule was not met |
| `not_run` | skipped on purpose, with the reason (opt-in stage, command not found, runner not yet part of the kit) |
| `no_device` | needs a hardware Vulkan device and none is visible; the reason names the option to add. Not a failure |
| `incomplete` | the stage timed out |
| `pass_software` | a GPU stage passed on software Vulkan (lavapipe); functional evidence, never a GPU result |

The eight stages run in this order: `probe` (`vulkaninfo --summary`),
`libpelorus_suite`, `registration`, `format_matrix`, `steering_smoke`,
`sidedata_roundtrip`, `zero_copy_chain`, `bench`. The pass rule of each stage
is listed in [tester kit stages](../usage/tester.md#stages). A software
device (lavapipe, `PHYSICAL_DEVICE_TYPE_CPU`) does not count as hardware.

`report.json` follows [`tools/tester/report.schema.json`](../../tools/tester/report.schema.json),
schema version 2. `SHA256SUMS` lists its hash and `manifest.json` lists the
hash of `SHA256SUMS`. Both give integrity only, not proof of who made the file.

### What the report contains

Tool version and tool digest, schema version, `execution_class` and
`evidence_claim` ([what they mean](../usage/tester.md#execution-class-and-evidence-claim)), UTC time, the source commit and package name (from
`PELORUS_TESTER_COMMIT` and `PELORUS_TESTER_PACKAGE`, `unknown` and
`source-checkout` outside an image), the image `kit` (from
`PELORUS_TESTER_KIT`: `generic`, `nvidia`, `intel`, or `source` outside an
image), OS, architecture, CPU count, Python version, per device name, driver,
Vulkan API version, vendor id and device type, per stage status, reason,
duration, exit code and the last 4000 characters of its output. The steering,
side-data and zero-copy stages add one entry to `legs` per tested path. Each
entry records the codec, status (`pass`, `fail` or `not_run`) and a reason for
anything but `pass`. In `zero_copy_chain`, the `encoder` field identifies the
leg so paths using the same encoder remain distinct.
The stage covers native Vulkan (`h264_vulkan`), software encoding
and raw NV12 input (`h264_nvenc`, `h264_vaapi-intel`, `h264_qsv-intel`, `h264_vaapi-amd`).
The device-input legs (`h264_vaapi-intel-vaapi-in`, `h264_vaapi-amd-vaapi-in`,
`h264_nvenc-cuda-in`) encode their own input streams before checking the
decoder, filter graph and encoder together ([ADR-0263](../adr/0263-zero-copy-device-input-legs.md)).
The first missing prerequisite determines the `not_run` prefix in order of
device (`no_device:`), encoder (`encoder_absent:`) and hardware decode method
(`hwaccel_absent:`). A host round trip or missing decoder evidence fails the
device-input leg. The `vmafx` hardware frame scoring leg is blocked on #160.

### What it excludes

Before writing, the program replaces and then re-scans for:

- host name, home directory, repository path and user name. The user name is
  matched as a whole word, so `ann` does not hit `channel`, and a generic CI or
  container account (`runner`, `root`, `ubuntu`, `vscode`, ...) is not treated
  as private, because it names nobody (tool version 0.4.1);
- Vulkan `deviceUUID`, `driverUUID` and LUID values, and any UUID;
- PCI bus ids (`0000:01:00.0`);
- `/home/<user>`, `/Users/<user>` and `C:\Users\<user>` paths.

If an identifier survives, the program writes no report and exits 2. Check the
file anyway before you send it; `--note` is your own text.

Check any report, including one you did not make:

```bash
python3 -I tools/tester/pelorus_tester_report.py validate pelorus-tester-report/report.json
python3 -I tools/tester/pelorus_tester_report.py validate report.json --forbid "$(hostname)"
```

`validate` exits 0 for a valid report. It rejects a missing field, a truncated
stage list, a schema-version mismatch, an exit code that does not follow from
the stages, a changed body (hash mismatch), a software or absent device that
claims GPU evidence, an `nvidia` or `intel` report whose `no_device` reason
names none of that kit's options, a stage that passes with a failed leg or
without a passing one, and any identifier listed above. `--kit KIT` also
requires the report to come from that kit.

`kit` and `legs` were added by tool version 0.4.0 as optional fields, so schema
version 2 is unchanged and earlier reports stay valid; a report without `kit`
counts as `source`.

## 3. File it

Open a [hardware report issue](https://github.com/vidiko/pelorus/issues/new?template=hardware_report.yml)
and attach `report.json`, or open a pull request that adds it to
[`docs/hardware-reports/`](../hardware-reports/index.md) as an intake record.
The record format, the checks, the tool hash and the credit rule (an empty
credit is listed as `anonymous`) are in
[hardware we need](../usage/hardware-we-need.md#send-a-report). Do not attach
logs from outside the kit.

## 4. Change the program

Gate for any change under `tools/tester/`:

```bash
python3 -I tools/tester/pelorus_tester_report.py --self-test
```

The self-test plants one case per rule: a CPU-only host (probe finds nothing)
must exit 0 with `no_device` stages and a valid report; a failing stage must
exit non-zero; a timeout must exit 2; `--require-device` must exit 100; and
the validator must reject each planted bad report (missing field, UUID, PCI
bus, user path, wrong exit mapping, schema-version mismatch, truncated stage
list, missing reason, malformed JSON, a forbidden literal, a software-Vulkan
report that claims GPU evidence, an NVIDIA or Intel `no_device` reason without
the kit's option, and a stage that passes with a failed leg or without a
passing one). An NVIDIA kit run whose device and Vulkan driver are present but
whose probe fails is a `fail`, never `no_device`. To prove a rule is
live, switch it off and expect the self-test to fail:

```bash
python3 -I tools/tester/pelorus_tester_report.py --self-test --disable redaction   # exits 1
```

Rule names for `--disable`: `no_device_nonfailure`, `redaction`,
`exit_mapping`, `truncation`, `schema_version`, `reason_required`,
`stage_failure`, `bench_nongating`, `execution_class_derived`,
`claim_gpu_needs_hardware`, `software_pass_status`, `pass_software_class`,
`no_device_option`, `legs_consistent`, plus the stage and fixture rules listed in
[tester kit stages](../usage/tester.md#planted-failures). Changing a report field means changing the schema, the
program, a planted case and this page in one change.

Any edit under `tools/tester/` changes the tool digest. Append the new digest to
`tools/tester/tool-hashes.json` in the same change (never edit or remove an
entry); `make docs-check` fails until you do. The digest covers every sibling
module the tester loads; the self-test case `tool_files_cover_loaded_modules`
fails when `TOOL_FILES` in `pelorus_tester_report.py` leaves one out:

```bash
python3 -I tools/tester/pelorus_tester_report.py tool-hash
```

The intake scripts have the same kind of self-test, with `--disable` rules:

```bash
python3 -I scripts/hardware-reports/check-reports.py --self-test
python3 -I scripts/hardware-reports/generate-index.py --self-test
```

`scripts/check-cochange.py` checks that a pull request changes the documents that belong to the tester files it touches. Rule `tester-usage-guide`: a change to `tools/tester/pelorus_tester_stages.py`, `tools/tester/pelorus_tester_fixtures.py` or `tools/tester/fixtures.lock.json` also changes `docs/usage/tester.md`. Rule `tester-report-schema`: a change to `tools/tester/report.schema.json` also changes `tools/tester/pelorus_tester_report.py` and this page. A change with no user-visible effect, such as a refactor or a self-test case, exempts one rule with a commit trailer of the form `Co-change-exempt: <rule_id> <reason>`; a trailer covers only its own commit and must sit in the commit's trailer block. `make docs-check` runs the check against `origin/master`, and the CI docs job runs it against the pull request base:

```bash
python3 -I scripts/check-cochange.py --self-test
python3 -I scripts/check-cochange.py
```

## Related

- Licence rules for what goes into a tester artifact:
  [ADR-0173](../adr/0173-tester-programme.md) and [licensing](../licensing.md).
- Design and the vmafx precedent: [research 0172](../research/0172-tester-programme.md).
