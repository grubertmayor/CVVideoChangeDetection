# **DANIELE DOMENICHELLI - UNIBO** ![UNIBO](images/unibo_res.png)
## **COMPUTER VISION AND IMAGE PROCESSING - PROJECT:**
## *Development of a computer vision system aimed at intrusion detection*

## Index:
1. [Introduction](#1-introduction)
2. [Video Analysis](#2-video-analysis)
    1. [Background Initialization](#21-background-initialization)
    2. [Background Subtraction](#22-background-subtraction)
    3. [Image Preprocessing and Blob Detection](#23-image-preprocessing-and-blob-detection)
    4. [Blob Analysis](#24-blob-analysis)
    5. [Blob Classification](#25-blob-classification)
    6. [Background Update](#26-background-update)
3. [Software Requirements](#3-software-requirements)
4. [Software Usage](#4-software-usage)
5. [Desktop Interface](#5-desktop-interface)
6. [Technical Details](#6-technical-details)
    1. [Pipeline](#61-pipeline)
    2. [File Pipeline](#62-file-pipeline)
    3. [Real Time Computation](#63-real-time-computation)
7. [Conclusions](#7-conclusions)

## 1 Introduction:

The software detects changed regions against a background model and marks them with
rectangular outlines.
Classification as a person, a newly appeared object, or a removed object is disabled;
detected regions are treated uniformly as scene changes.

Input _(rasterized and compressed gif)_ | Output _(rasterized and compressed gif)_
-|-
![Rasterized Compressed Input](images/input.gif) | ![Rasterized Compressed Output](images/output.gif)

[Back to Index](#index)

## 2 Video Analysis

The video analysis is led by two principal steps:

- Offline elaboration _(pre-elaboration based on the video)_:
    - Retriving video informations (fps, channels, etc.)
    - `Pipelines` initialization
    - Background initialization
- Online elaboration _(real time elaboration based on `pipelines`)_:
    - Background subtraction
    - Image pre-processing and contours extraction
    - Image binarization and blob detection
    - Blob analysis
    - Blob mask and output
    - Background update

[Back to Index](#index)

### 2.1 Background Initialization

There are two kinds of techniques usefull for the background extraction from a video: blind and selective initialization. Different statistical methods are then used to retrive an extimation of the background, they can be mean, median or mode.

After many attemps, I observed these remarkable points in different methods:

method | ambient type | noise resistance | light changes | motion resistance | Image
-|-|-|-|-|-
mean | effective in static ambients | very good | good in slight changes | good only with very fast movements | ![Mean Initialization](images/2_1_mean_init.png)
mode | good in dynamic ambients | bad | bad in continuous changes | good if motions are not too much slow, otherwise really bad | ![Mode Initialization](images/2_1_mode_init.png)
median | effective in static ambients | good | very relisient to moderate changes | good if motions are not too much slow | ![Median Initialization](images/2_1_median_init.png)
max | completely static or very exposed ambients | ambient dependent | very relisient to global sudden changes | absent (very ambient dependent) | ![Max Initialization](images/2_1_max_init.png)
min | completely static ambients  | ambient dependent | very low _(maybe good just in case of light emitting objects?)_ | absent (very ambient dependent) | ![Min Initialization](images/2_1_min_init.png)

Even if apparently useless, Min and Max methods can be useful for isolate background from foreground pixels (maybe in a further analysis step).


Since the background update is performed at every frame, a selective initialization would not lead a so much better performance. Indeed, in order to mantain a good startup time, I decided to use a blind technique.

Comparing results of different methods, I tried to minimize the loss points of each method by mixing them up. I ended up with a really simple custom blind technique to initialize the background, using mean and median, the most promising blind methods:

`background = 0.5 * mean + 0.5 * median`

The mode brings to the background a bunch of noisy black pixels, expecially where the man standing for a while, on the right corner of the office. So it was excluded from the initialization.

With this initialization, the number of frame can be dropped (for the given video) to likely 60 frames, but for stability I set to 100 the default intial range.

[Back to Index](#index)

### 2.2 Background Subtraction

After being initialized, in order to detect changes, it is possible to compute the pixel wise difference of a frame with the background.

During the first stages of development, I was stacked to eliminate light changes from the difference. Some special cases were those where the man reflects the light of the lamp on the wall behind the desk, and when he leaves the camera.

Looking at the background image and inspired by the DoG detector, I had a good intuition about the background:
>It is not so important that the background and the image have the same intensity at each pixel, but at least the pixel should be similar in the same region. That is most likely a sort of local features of a little region of the background.

As we can see, the image sharpness is lightly loss while performing the background initialization, this because of the mean and median methods. So, in order to enhance the comparison between background and current frame, it is possible to blur and then compare them.

![Background Smooth](images/2_2_A_background_differences.png)

_Left: real input; Right: blurred initialized background_

After trying different filters (Gaussian first, then mean and bilateral), I have found that the best solution to skim some light changes and noise is to apply a bilateral filter to both images, before the subtraction:

`new_frame = abs(bilateral(background) - bilateral(current_frame))`

The good results can are even highlighted by applying a threshold to erase regions of little changes:

Background | Input | Subtraction | Bilateral Filter Subtraction
-|-|-|-
![Background](images/2_2_A_background.png) | ![Background](images/2_2_A_input.png) | ![Background](images/2_2_A_bg_sub_normal_res.png) | ![Background](images/2_2_A_bg_sub_bilateral_res.png)


[Back to Index](#index)

### 2.3 Image Preprocessing and Blob Detection

Once found the differences, I just apply a series of morphological operators to isolate shapes of the blobs. The chain is this:

1. Black-padding image - add a black border outside the image, prevents some operations to wrongly melt with image edges
2. Threshold - erase low changes
3. Area opening - erase contours leading shaped with little areas, which are not interesting
4. Elliptical kernel closing - closes holes in founded shapes and unites detached contours
5. Vertical kernel closing - closes vertical holes generated by figures leaving the camera
6. Elliptical kernel opening - tries to restore the original shape lost after closing
7. Cut image - restoring initial image size, removing the black padding
8. Image binarization - set every pixel different from black equal to white, to mark the pixel as "blob" or "not blob" (white = blob presence, black = blob absence)

The vertical kernel was usefull to prevent a shape to separate while very near to an image edge:

Counturs Filling | Elliptical Closing | Vertical Closing
-|-|-
![Contours Filling](images/2_3_A_fill_contours.png) | ![Elliptical Closing](images/2_3_A_first_closing.png) | ![Vertical Closing](images/2_3_A_second_closing.png)


All of these are the steps found in the `change detection pipeline`

[Back to Index](#index)

### 2.4 Blob Analysis

The lightweight pipeline retains each changed region's contours and axis-aligned
bounding rectangle for drawing and optional same-frame grouping. Shape descriptors,
moments, hulls, and ellipse fits are not calculated. Regions are independent per
frame; IDs are temporary drawing indices.

[Back to Index](#index)

### 2.5 Blob Classification (disabled)

The original implementation classified blobs as `person`, `true object` or
`false object` based on movement and contour statistics. That stage is disabled in
the current pipeline. Detected regions are outlined with uniform rectangles.

[Back to Index](#index)


### 2.6 Background Update

The last step of the video analysis is the background update. Like the initialization there are blind and selective methods to update the background after extracting the foreground mask (or the blob mask).

In the program are used three different methods to update the background each frame passed:


\# | Method | Type | Formula | Explaination
-|-|-|-|-
1 | Blob Mask Blending | Selective | `updated_bg = blend(current_bg, current_masked_frame, γ)` | blends the current background with the change mask, preserving from ghosting and foreground aperture problems
2 | Frame Blending | Blind | `upated_bg = blend(current_bg, current_frame, α)` | blends the current background with the current frame, preserving from gradual light changes problem
3 | Memory Blending | Blind | `updated_bg = blend(current_bg, initial_bg, β)` | blends the current background with the initial background, preserving from camouflage, flickering and stationary object problems

_Blending formula: `blend(im1, im2, x): blended[i, j] = x * im1[i, j] + (1 - x) * im2[i, j]`_

_Current Masked Frame formula: `current_masked_frame[i, j] = current_frame[i, j] if blob_mask[i, j] = 0 else 0`_

The current masked frame is a background extimation of the current frame, since we have diveded foreground (blobs or `objects`) from the background (the rest).

The optimal parameters _(adaptation rates)_ found are:
- `α = 0.2`
- `β = 0.95`
- `γ = 0.7`

Other parameters tuning can be effective too, but this is the most stable found until now.

[Back to Index](#index)

## 3 Software Requirements:

The desktop application requires Python 3.10+ and the packages listed in
`requirements.txt`, including PySide6, OpenCV contrib, NumPy, and SciPy. OpenCV
contrib provides the `bgsegm` module required by GSOC.

[Back to Index](#index)

## 4 Software Usage:

Create a virtual environment, install dependencies, and start the desktop
application:

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
# When updating an existing environment, remove the old base OpenCV package first.
python -m pip uninstall -y opencv-python
python -m pip install -r requirements.txt
python changedet.py
```

If you launch the app without activating the virtual environment (for example
from VS Code), run it with the project interpreter explicitly:

```powershell
.\.venv\Scripts\python.exe .\changedet.py
```

The interface can also open a source at launch:

```powershell
python changedet.py -w 0
python changedet.py -i input.avi
```

At startup, choose **Webcam**, **Video file**, or **IP camera (RTSP)**, then choose
the **CVVideoChange**, **MOG2**, or **GSOC** detection algorithm and press **Choose**. The next screen shows
the controls for that source only. For a webcam, select its index and press
**Connect webcam**; for an IP camera, enter an `rtsp://` or `rtsps://` URL and press
**Connect IP camera**. For a video file, press **Open video file** to select and
process a recording. For example:
`rtsp://username:password@192.168.1.20:554/stream1`. URL credentials are used only
for the active connection and are not saved by the application. The RTSP stream uses
OpenCV's FFmpeg backend; interrupted streams are retried automatically.
The **VIDEO OUTPUT** panel is shown only for video-file sessions. Hover over a field
to see its purpose and, for numeric settings, the allowed minimum and maximum.
Choose **Processing detail** before starting a session: **Fast** caps processing
at 320 pixels on the longer side, **Balanced** at 640 pixels, and **Full source
resolution** disables downscaling. Preview and saved video retain source dimensions,
and the minimum-region-area threshold is scaled with the processing size. Lower
processing resolutions can miss very small objects.
Floating-point settings accept a dot decimal separator and scientific notation
(for example, `0.0000001` or `1e-3`) within each parameter's displayed range. Use
**Reset parameters to defaults** to restore shared and algorithm settings; it does
not change the input URL, output path, or processing detail.
To copy multiple fields together, drag from one field label to another and release.
The whole fields between the endpoints are highlighted and copied to the clipboard
as `Label: value` lines; press Ctrl+C to copy them again.

**MOG2** uses OpenCV's Gaussian-mixture background subtractor. It is available for
webcams, RTSP streams, and video files. Unlike CVVideoChange, MOG2 does not use
**Background frames** or wait for a separate calibration phase: it starts processing
immediately and continuously learns the background using its **History** setting.
History controls the model's adaptation window, not a startup frame count. The
shared **Minimum region area** filters small detections, and **Signal frames**
controls how many consecutive detected frames are required before an alert.

MOG2's other controls include mixture count, background ratio, variance thresholds
and limits, complexity reduction, shadow detection/value/threshold, and learning
rate. Hover over each control for its description and range. A learning rate of
`-1` lets OpenCV choose automatically, `0` freezes the background model, and `1`
initializes it from the current frame. The CVVideoChange-specific artifact filter
and controls are hidden when MOG2 is selected.

**GSOC** uses OpenCV contrib's `bgsegm` implementation and is also available for
webcams, RTSP streams, and video files. It begins processing immediately and
updates its model online, so it does not use **Background frames**. Its controls
expose all GSOC constructor parameters—camera motion compensation, samples per
pixel, replacement and propagation rates, hits threshold, alpha/beta threshold
coefficients, blinking suppression, noise removal—and the per-frame learning rate.
The **Minimum region area** and **Signal frames** controls are shared with the
other algorithms.

For CVVideoChange, after connecting a live camera set **Background frames** and
**Signal frames**, then enable detection. MOG2 and GSOC begin detecting as soon as
detection is enabled and continuously learn their models. The artifact filter
remains adjustable during CVVideoChange live detection. Each frame delivered to the
processing worker is analyzed; abrupt frames are not removed from detection or the
preview, but are excluded from background adaptation. Their alert waits for the
configured stable frame count. Ordinary alerts use **Signal frames**. Threshold,
minimum region area, and background adaptation can be adjusted while processing.
Numeric fields do not respond to the mouse wheel. Type a value and press Enter to
apply it; live settings update without restarting the source. Changing **Background
frames** while detection is active starts a new background calibration.
GSOC model parameters can also be adjusted while processing; changing one recreates
the GSOC model, so its background adaptation starts again.

Live video capture runs independently of detection in a latest-frame-only reader.
If processing falls behind, stale live frames are discarded instead of building a
queue; this keeps the preview near real time and avoids accelerated catch-up when
detection is disabled. Live processing may therefore skip camera frames under load.
Video-file sessions are different: they process every frame and save an annotated
`.avi`; the output path is editable in
the interface. When a live-camera alert is confirmed, the first five frames that
confirmed it are saved as annotated PNGs in `screenshots/sessionN`. A new numbered
session folder is created at each desktop-app launch. If the detection ends before
five frames are available, the available confirming frames are saved. No CSV report
is created.

For console-only processing, the previous command-line mode remains available:

```powershell
python changedet.py -i input.avi -nv
python changedet.py -w 0 -nv
```

The GUI can still open a source directly at launch with `-w` or `-i`; those options
bypass the source-selection screen.

[Back to Index](#index)

## 5 Desktop Interface

The PySide6 desktop interface separates source selection, detection controls,
artifact filtering, processing settings, and output configuration from the live
video canvas. Frame acquisition and detection run in a worker thread; the interface
renders the newest frame available and keeps the source aspect ratio.

[Back to Index](#index)


## 6 Technical Details

The application separates frame processing from presentation. A worker thread
captures frames and runs the existing OpenCV pipelines; the PySide6 main thread
renders the newest completed frame and handles controls. File processing streams
annotated frames to an AVI writer, while webcam and RTSP modes do not create video
files.

[Back to Index](#index)

### 6.1 Pipeline
>A `pipeline` is a function composed by a serie of, usually unitary, functions

A `pipeline` is an abstraction of a function composition, where each stage passes
its output to the next stage. The detection, background, blob, and output pipelines
remain the same in the desktop interface.

In particular it uses the following `pipelines`:

1. `Background Pipeline`: adapts the background model.
2. `Change Detection Pipeline`: extracts a binary mask of changed regions.
3. `Blob Pipeline`: extracts regions and their bounding rectangles.
4. `Mask Pipeline`: draws detected regions on the source frame and creates video output.

[Back to Index](#index)

### 6.2 File Pipeline

A `file pipeline` loads its function composition from a Python file and reloads it
when the source changes, allowing pipeline edits to take effect while the
application is running.

[Back to Index](#index)

### 6.3 Real Time Computation
The structure of the program allows to instantly see the changes in the video analysis logic. This brings to a better exploration of Opencv tools potentiality, highlighting the differences of different analytical processes.

[Back to Index](#index)

## 7 Conclusions

The current pipeline focuses on detecting changed regions and outlining them.
The historical blob-classification stage is disabled; it does not identify people,
newly appeared objects, or removed objects.

Throughput depends on the camera, frame size, and hardware. Processing runs in its
own thread without a display-frame queue or an added FPS cap; when rendering falls
behind, the interface presents the newest completed frame rather than slowing
frame processing.

Further development can focus on improving change detection and its performance.

[Back to Index](#index)
