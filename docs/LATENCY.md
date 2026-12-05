# Live latency on a weak network (P1)

## Bench (`tools/latency_bench.py`)

```
python -m tools.latency_bench calibrate                      # corruption threshold + direct-read floor
python -m tools.latency_bench run --transport tcp|udp --gop 1|3 --label <label> [--scenarios a,b]
python -m tools.latency_bench report --label baseline[,new]
```

- Generator: 1280x720, 15 FPS, libx264 `veryfast`/`zerolatency`, CBR 2 Mbit/s,
  keyframe every `--gop` s, no B-frames. Each frame carries its index as 24
  black/white 24 px cells in the top-left corner (16-bit index + 8-bit check).
  Frames are written to ffmpeg at their due time; that wall time is the send
  time. ffmpeg publishes to a local mediamtx (`datasets/tools/mediamtx/`,
  v1.22.1, not committed).
- Relay (port 8555 -> 8554): delay + jitter, bandwidth cap, stall (data held,
  at most 256 KB buffered, then TCP back-pressure), link down (open
  connections closed, new ones held silent until the link is back).
- Client: the app's `CaptureWorker` (RTSP source, `LatestFrameReader`,
  reconnect logic, SuBSENSE processing with the registry defaults), polled
  like the UI (`take_display_frame` every 16 ms).
- Capture latency = reader capture time - send time. It includes the
  generator floor: ffmpeg encode + RTSP publish + mediamtx, 282.6 ms p50 /
  287.8 ms p95 when read directly with OpenCV (`calibrate`).
- Corrupted frame shown: the index does not decode, or > 2 % of a 160x90 grey
  thumbnail differs from the generated frame by > 40 levels (clean stream:
  0 % at p99, `calibrate`).
- `act` = transport actually used (UDP when the process holds RTP/RTCP UDP
  sockets). Media impairments need RTSP over TCP through the relay; with UDP
  they reach only the control connection ("not validated").
- Recover = from the end of a stall / link-down until a displayed frame is
  back under 500 ms capture latency. CPU = process CPU time (minus the probe
  thread) / wall time, % of one core.
- Not available on this PC: clumsy (UDP packet loss rows are not validated).

Scenarios (P1 before/after, TCP): clean 30 s; 2 s stall at 10 s; 5 s link
down at 10 s. `--scenarios all` adds 150 +- 100 ms jitter, a 1.5 Mbit/s cap
and five 1 s link downs in 60 s. UDP packet loss is not simulated.

## Baseline (before P1, commit 01e8a15, GUI transport TCP, GOP 1 s)

Capture latency minus the generator floor (282 ms p50), ms.

```
scenario        actual  p50-fl  p95-fl  max   drop  first_s  recover_s  bad  cpu%  stop_ms  result
clean           udp       -1       7    1771    0     2.5        -        0    23    106
stall_2s        udp        0       7    1802    1     2.9       0.0       0    23    149     stall not applied (media on UDP)
disconnect_5s   udp        1      12    1937    0     2.7      never      0    16      0     worker stopped: "Не вдалося підключитися по TCP"
```

(The full matrix, TCP/UDP x GOP 1/3 x 6 scenarios, is in
`datasets/latency_bench/report_baseline.txt`; same pattern: every session on
UDP, every link down ends the session.)

Findings:

- The GUI transport is not applied: OpenCV parses `OPENCV_FFMPEG_CAPTURE_OPTIONS`
  as `key;value|key;value`; the app wrote `key=value;key=value`, so the whole
  string was one unknown option and FFmpeg used its default (UDP). With "TCP"
  selected the session held RTP/RTCP UDP sockets (netstat). None of the
  low-delay options were applied either.
- A link down ends the session: the reconnect starts ~0.9 s after the loss,
  its open fails while the link is down, and the worker stops with
  "Не вдалося підключитися". The picture never comes back without the user.
- The max (1.6-1.9 s) is the first frames after connect (stream probing);
  steady state is within 15 ms of the floor.
- Time to first frame 2.0-2.9 s (GOP 1 s), 3.6-4.6 s (GOP 3 s).

## P1.2: FFmpeg options (set by reasoning, no parameter search)

Options now reach FFmpeg (OpenCV format `key;value|key;value`), only for the
RTSP open (the previous environment value is restored afterwards):

- `rtsp_transport` = the GUI choice, no fallback.
- `fflags=nobuffer+discardcorrupt`: no demuxer buffering; packets the
  demuxer flags corrupt are dropped (RTP rarely flags them).
- `flags=low_delay`: the decoder returns each frame as soon as possible.
- `reorder_queue_size=0`, `max_delay=200000`: no RTP reordering wait; a late
  packet costs a broken frame, never added delay.
- `buffer_size=2097152`: UDP receive buffer large enough for a 4K keyframe
  burst; no added delay because the reader drains it continuously.
- `probesize=1000000`, `analyzeduration=1000000`: start-up probing ends
  after at most 1 s (FFmpeg default 5 s); the app measures FPS itself.
- `timeout` and `CAP_PROP_READ_TIMEOUT_MSEC` = new setting
  `rtsp_stall_timeout_ms` (default 2000, guess): a blocked read returns
  instead of freezing the reader. `timeout` also caps each TCP connect at
  open. On UDP, a camera that sends nothing for longer (smart codec on a
  static scene) ends the session and reconnects. Below libavformat 59 the
  same value is sent as `stimeout`. `rw_timeout` is kept with the same value
  but RTSP ignores it (its sockets are opened without the options dict).
- One decoder thread (`CAP_PROP_N_THREADS=1`): OpenCV's default frame
  threading holds N-1 frames back; one thread decodes 1080p H.264 well
  within a 66 ms frame period (4K / HEVC not validated).
- Removed: `skip_initial_bytes` (dropped the stream start), `stimeout`
  (not in FFmpeg >= 5; libavformat here is 63), `fastseek`/`flush_packets`
  (file seek / muxer flags), `rtsp_flags=filter_src` (can only drop
  packets), `threads` in the format options (codec threads are set above).
  Option names are checked against the app's list for the libavformat
  major of this OpenCV build; a name outside it is logged once and skipped.

Check run (clean, TCP): the session now really uses TCP; capture latency
p50 85 / p95 95 / max 100 ms (baseline 282 / 289 / 1771 ms); first frame
1.8 s (GOP 1 s), 3.6 s (GOP 3 s), no open failures. The generator + decode
floor read directly with one decoder thread is 86 ms p50, so the old
282 ms was mostly OpenCV's frame-threaded decoding. The bench report now
prints raw p50/p95 (the floor is printed in its header) instead of values
minus the floor.

## P1.4: GStreamer backend (`gst_capture.py`)

Chosen by reasoning, no parameter search: rtspsrc `latency=0`,
`drop-on-latency`, no retransmission, no NTP sync, `timeout` = stall
timeout; depay + parse by the RTP caps; decoder `auto` = hardware if present
(user's choice), else avdec (`output-corrupt=false`; hardware decoders
`discard-corrupted-frames=true`); a leaky one-frame queue after the decoder
(a slow conversion drops decoded frames instead of backing up into the
network buffers); d3d11 decoders convert on the GPU (`d3d11convert` ->
BGRA -> `d3d11download`); `videoconvert` -> BGR -> appsink `drop=true
max-buffers=1 sync=false`. One copy per frame, no scaling.

Clean run, TCP, GOP 1 s (whole-process CPU, % of one core):

```
backend / decoder         p50   p95   max  first_s  bad  cpu%
FFmpeg (1 thread)          84    93    99    1.8      0    15
GStreamer d3d11h264dec     89    95   101    0.8      1    16
GStreamer avdec_h264       42    50    89    0.9      0    55
```

Without the GPU conversion and the leaky queue, d3d11h264dec reached
p50 1453 ms (a growing backlog). On this PC (Intel HD 520) the hardware
decoder adds ~47 ms against avdec; software costs ~40 % of a core more.
The "auto" default follows the instruction "hardware decoder if present";
`software` is the lower-latency choice on this PC. Not validated: NVIDIA
(nvh264dec not present), 1080p/4K, H.265 streams.

UDP refused by the camera (461): GStreamer reports "No supported stream
was found ... allow more transport protocols"; the app shows the 461 hint.
OpenCV's FFmpeg does not pass the RTSP status, so the FFmpeg path shows the
generic "try TCP" hint only.

## P1.5: weak-network resilience

- Stall watchdog: no new frame for `rtsp_stall_timeout_ms` (default 2000)
  -> reopen (was: 25 failed reads or 5 s, and a failed reopen stopped the
  worker). The UI shows "немає сигналу N с" over the last frame from the
  same timeout.
- Reopen on a helper thread: first retry at once, then 0.5 -> 1 -> 2 -> 4 s,
  capped by `rtsp_reconnect_backoff_max_s` (NEW, 4 s, guess). A failed
  attempt never ends the worker; stop during an open returns in < 1 s (test).
  Transport and backend stay the GUI's choice. Tracker state is kept while
  the signal is down and cleared when the new connection opens.
- Latency guard: lag = (arrival - PTS) minus its minimum since the open
  (the baseline creeps up 10 ms/s for clock drift and restarts when PTS goes
  back). Above `rtsp_latency_guard_ms` (NEW, 1000 ms, guess) for 0.5 s ->
  reopen at the newest frame; a short catch-up burst does not reopen (test).
  With GStreamer, rtspsrc stamps PTS from arrival, so the guard does not fire
  there (the leaky queue and appsink drop keep the backlog away); not
  validated.
- Metrics: reconnects, last time to recover, stream lag; shown under the
  source name for RTSP.

Bench, FFmpeg, TCP, GOP 1 s:

```
scenario        version    p50  p95   max   drop  first_s  recover_s  bad  cpu%
clean           baseline   282  289  1771     0     2.5       -        0    23
clean           P1.5        84   92    99     0     1.6       -        0    14
stall_2s        baseline   282  289  1802     1     2.9      0.0*      0    23
stall_2s        P1.5        86   95  2017     0     1.8      0.3       0    13
disconnect_5s   baseline   284  295  1937     0     2.7     never      0    16
disconnect_5s   P1.5        85   93   104   118     1.8      3.0       0    11
```

\* baseline ran on UDP, so the TCP relay stall did not reach the media.
recover_s = from the end of the impairment until a frame under 500 ms
latency is shown. The stall_2s max (2017 ms) is the frames TCP held during
the stall, shown once before the reader drops to the newest. No corrupted
frame was shown after any reconnect (`bad` 0), so no extra display gate
after reconnect was added for FFmpeg; GStreamer drops corrupt frames in the
decoder.

## P1.6: live display reduced off the UI thread

`DisplayScaler` (own thread) takes the newest reader frame and reduces it to
the canvas size in physical pixels with `cv2.INTER_AREA`; a frame that
already fits is passed through (never upscaled). The canvas draws the
reduced image 1:1 and maps overlays/ROI through the source frame size.
Video files keep the previous path. `python -m tools.ui_paint_bench
--canvas WxH --mode full|scaled` (offscreen render, 110 frames):

```
canvas     source   UI ms p50/p95 before   UI ms p50/p95 after   scaler thread p50/p95
960x540    720p       2.02 / 2.89            1.73 / 2.11            5.87 / 6.71
960x540    1080p      2.04 / 2.70            1.93 / 2.26            1.31 / 1.66
960x540    4K         2.57 / 3.32            1.92 / 2.27           10.38 / 15.30
1600x900   720p       5.31 / 6.80            5.22 / 6.95            0.02 / 0.03 (fits, no resize)
1600x900   1080p      6.06 / 7.53            4.04 / 4.86           10.48 / 14.51
1600x900   4K         5.97 / 7.69            3.79 / 4.84           23.73 / 29.07
```

Before, Qt reduced the frame with nearest-neighbour (aliasing on 4K); now
INTER_AREA. Cost: the resize runs on another core (up to 24 ms p50 for 4K
into 1600x900) and adds that time plus up to 4 ms polling to the
capture-to-screen delay for 4K sources. Not measured: end-to-end display
latency in a real window, display FPS on a real screen, CPU contention with
SuBSENSE at 4K, device pixel ratio other than 1.

## P1.7: adaptive analysis stride (live only)

`AnalysisStride` (analysis_stride.py): when the p95 of the whole pipeline
(30 analysed frames) exceeds N frame periods, every (N+1)-th frame is
analysed; back to N-1 only below 0.8 x (N-1) periods. The processor gets
`_capture_fps` = capture FPS / N, so the tracker and motion confirmation
scale; `max_age` stays in frames, so its time grows with N (shown in the
processing-FPS tooltip). Display is never skipped. Setting
`analysis_max_stride` (default 2, 1 = off). Legacy: no stride.

The trigger is real overload (frame period), not the speed budget: eval
clips, simple tracker, deterministic (`tools.eval_events --stride N`):

```
                 stride 1        stride 2        stride 3        stride 2, FPS not passed
                 missed / 17     missed / 17     missed / 17     (frames dropped by overload)
SuBSENSE          0               2               7               -
GSOC              0               2               7               -
MOG2              0               2               5               2
```

Missed at stride 2: vehicle_25fps, vehicle_shape_25fps (all three
algorithms); the same two are missed when overload drops every 2nd frame
without the stride. Time to alert grows with the stride (person_walk_25fps
SuBSENSE 760 -> 1920 -> 3240 ms). Skipping inside the budget would only lose
events, so it starts only when frames are lost anyway.

## P1.8: RTSP on a real relay (rtsplink.com), FFmpeg/GStreamer x TCP/UDP

Stream (ffprobe): H.264 High 3.1, 1280x720, 30 FPS, B-frames (has_b_frames=2),
GOP 30 frames (1 s), AAC audio track. Scoped to this relay, not a camera.

```
combination      before                                   cause                     after
FFmpeg TCP       first open in a process fails            relay/network (+ our 2 s  OK, 2nd attempt, open 7.1-7.3 s
                 ("Connection ... timeout=2000000 failed")  connect timeout)
FFmpeg UDP       fails, generic hint                      relay answers 461         461 hint (status via ffprobe)
GStreamer TCP    401 Unauthorized at SETUP                our code: rtspsrc drops   OK, 189-278 frames / 10 s
                                                          ?token= from the SETUP URL
GStreamer UDP    461, hint OK                             relay answers 461         461 hint "use TCP"
```

Fixes: SDP controls made absolute like FFmpeg (`<url>/trackID=0`) when the URL
has a query; FFmpeg `timeout` = open timeout (it also caps the TCP connect;
stalls still end after the stall timeout via CAP_PROP_READ_TIMEOUT_MSEC); one
more open attempt on a new connection for a user-started open unless the
server refused for good (401/403/404/461); KeyframeGate drops everything
before the first keyframe (h264parse config-interval=-1); hints for 401, 461,
no UDP packets, open timeout vs GOP, unstable link; secrets in query values
and in error texts are masked. Ruled out (no change): the audio track, user /
password with special characters, `flags=low_delay` with B-frames.

Bench (TCP unless noted; capture ms p50/p95; broken frames shown):

```
row                       clean          stall_2s       disconnect_5s   broken before -> after
FFmpeg TCP                85/103         85/104         85/101          0/0/0 -> 0/0/0
FFmpeg UDP                85/96          -              -               - -> 0
GStreamer d3d11 TCP       89/95          89/94          89/101          7/2/21 -> 0/0/0
GStreamer d3d11 UDP       89/94          -              -               - -> 0
GStreamer avdec TCP       42/51          41/49          43/51           - -> 0/0/0
```

First frame / recovery with GStreamer now wait for a keyframe: d3d11 stall
first frame 0.15 -> 0.68 s, disconnect 0.15 -> 0.82 s, recovery 0.76 -> 0.98 s.
FFmpeg disconnect recovery 2.98 -> 1.98 s. The 86 ms floor was calibrated
with FFmpeg decoding; avdec in GStreamer really decodes faster (42 ms).

B-frames (`--bframes 2`, low-latency x264): +265 ms on FFmpeg (85 -> 350) and
+264 ms on GStreamer avdec (42 -> 306), frames in order, none broken: 2 frame
periods held by the encoder + 2 by the decoder at 15 FPS.
