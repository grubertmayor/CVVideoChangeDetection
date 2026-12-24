# GStreamer backend setup (Windows)

The optional GStreamer capture backend (PyGObject + appsink) needs GStreamer
in the same pixi environment as pybgs and OpenCV (`bgslibrary\.pixi\envs\default`).
OpenCV's own build has no GStreamer (`cv2.getBuildInformation()`, Video I/O:
FFMPEG prebuilt, DirectShow, Media Foundation); the app does not use
`cv2.CAP_GSTREAMER`.

## Install

```powershell
powershell -ExecutionPolicy Bypass -File tools\setup_gstreamer.ps1            # install
powershell -ExecutionPolicy Bypass -File tools\setup_gstreamer.ps1 -DryRun    # solve and compare only
```

The script is idempotent: when the backend is already usable it does nothing
(`-Force` solves anyway). It:

1. copies `bgslibrary\pixi.toml` and `pixi.lock` to a temporary folder and
   adds, for `win-64` only: `gstreamer gst-plugins-base gst-plugins-good
   gst-plugins-bad gst-libav pygobject` (`pixi add --no-install`);
2. compares the new lock with the old one (`python -m tools.gst_lock_diff`):
   every package already locked must keep its version and build;
3. if the solver upgrades any of them, pins their current versions and
   solves again; if anything still changes it stops and prints the diff;
4. saves the previous two files to `datasets\gstreamer_backup\` (not
   committed; only once, so it keeps the files from before the first
   install), copies the new ones in and runs `pixi install --locked`;
5. checks the backend (`gst_support.gstreamer_status()`).

It changes only `bgslibrary\pixi.toml` and `bgslibrary\pixi.lock` (nothing is
committed in the submodule).

### What the solve did here (conda-forge, 2026-12-05)

Without pins the solver upgraded five locked packages that OpenCV, FFmpeg and
Python depend on: glib/glib-tools/libglib 2.90.1 -> 2.90.2, libexpat
2.9.0 -> 2.11.0, liblzma 5.8.3 -> 5.8.5. With these pinned to the current
versions nothing already locked changes on any platform; 22 packages are
added on win-64 (GStreamer 1.28.9, PyGObject 3.58.1, libsoup, gettext, ...).

Checked after installing:

- `cv2` Video I/O section unchanged (FFMPEG prebuilt, avformat 63.1.102);
- `import pybgs` works; on `eval_clips\person_walk_15fps.avi` (150 frames,
  320x180) MOG2 and SuBSENSE masks are byte-identical before/after; GSOC
  foreground share 0.017448 / 0.017638 in two runs before, 0.017623 after
  (GSOC differs between runs anyway);
- full test suite green; the FFmpeg backend still opens RTSP (latency bench);
- GStreamer elements: rtspsrc, rtph264depay/rtph265depay, h264parse/h265parse,
  avdec_h264/avdec_h265, videoconvert, appsink; hardware decoders on this PC
  (Intel HD 520): d3d11h264dec, d3d11h265dec, qsvh264dec (no NVIDIA).

## How the app loads it

Python started directly (`bgslibrary\.pixi\envs\default\python.exe`, no
`pixi shell`) does not have `Library\bin` on PATH, and GObject
introspection loads `gstreamer-1.0-0.dll` through the normal DLL search, so
`gst_support.py` puts `Library\bin` on PATH before importing `gi`. Without it:
`Could not locate gst_init: 'gstreamer-1.0-0.dll'`.

If something is missing, the start form disables the GStreamer choice and
names what is missing (PyGObject, or the missing elements).

## Listing elements

```powershell
bgslibrary\.pixi\envs\default\Library\bin\gst-inspect-1.0.exe rtspsrc
bgslibrary\.pixi\envs\default\Library\bin\gst-inspect-1.0.exe | Select-String "h264|h265"
```

## Which decoder, and what it costs (S13 A7)

A camera that does not write into its stream how many frames it reorders (H.264 SPS, VUI `bitstream_restriction`) makes a
decoder that follows the standard wait until its picture buffer is full. Measured on this PC with
`pixi run gst_decoder_bench`: 16 fps, P frames only, level 4.0, `pic_order_cnt_type 0`, ms from the access unit in to the
picture out:

| Decoder | 320x240 main / high | 640x480 main / high | Frames held |
|---|---|---|---|
| `avdec_h264` (software) | 17 / 13 | 26 / 27 | 0 |
| `d3d11h264dec` before S13 (`compliance` auto) | 73 / 73 | 72 / 77 | 1 |
| `d3d11h264dec` now (`compliance=flexible`) | 6 / 5 | 8 / 8 | 0 |
| `qsvh264dec` (Quick Sync) | 1145 / 1147 | 1151 / 1150 | 18 |

- «авто» is the **software** decoder. When the stream does say its order (x264 `zerolatency`), d3d11 still keeps one frame
  (64 ms) and the software decoder none (3 ms), so no hardware decoder is as fast on every stream.
- «апаратний» takes d3d11, then NVIDIA, d3d12 and Quick Sync last (no property against its delay). d3d11 / d3d12 get
  `compliance=flexible`, NVIDIA `max-display-delay=0` [not validated: no NVIDIA card on this PC].
- With real B-frames `flexible` keeps the order (0 steps back in 64 frames).
- The delay of the decoder in use is measured on the live stream and shown under the choice in Налаштування → Відео; more
  than 2 held frames, or more than 45 ms for a hardware decoder, is a warning there and one journal line.

## Undo

Copy `datasets\gstreamer_backup\pixi.toml` and `pixi.lock` back into
`bgslibrary\` (`pixi.lock` is git-ignored in the submodule) and run
`pixi install --locked` in `bgslibrary`.
