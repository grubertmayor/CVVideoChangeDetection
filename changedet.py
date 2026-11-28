import mkl_compat  # noqa: F401  (must precede numpy import)
import sys

if any(
    argument in ('-w', '--webcam') or argument.startswith('--webcam=')
    for argument in sys.argv[1:]
):
    sys.dont_write_bytecode = True

if __name__ == '__main__' and not any(
    argument in ('-nv', '--no-visual') for argument in sys.argv[1:]
):
    from app import main

    raise SystemExit(main())

import ctypes
import cv2
import numpy as np
import time

import library.utils as utils
from library.Video import Video
from library.Image import Image
from library.DynamicData import DynamicData
from library.FilePipeline import FilePipeline


def fitToSize(frame, width, height, canvas=None, resized=None):
    source_height, source_width = frame.shape[:2]
    scale = min(width / source_width, height / source_height)
    resized_width = max(1, int(source_width * scale))
    resized_height = max(1, int(source_height * scale))
    canvas_shape = (height, width, frame.shape[2])
    if canvas is None or canvas.shape != canvas_shape or canvas.dtype != frame.dtype:
        canvas = np.zeros(canvas_shape, dtype=frame.dtype)
    else:
        canvas.fill(0)
    resized_shape = (resized_height, resized_width, frame.shape[2])
    if resized is None or resized.shape != resized_shape or resized.dtype != frame.dtype:
        resized = np.empty(resized_shape, dtype=frame.dtype)
    resized = cv2.resize(
        frame,
        (resized_width, resized_height),
        dst=resized,
        interpolation=cv2.INTER_LINEAR,
    )
    x = (width - resized_width) // 2
    y = (height - resized_height) // 2
    canvas[y:y + resized_height, x:x + resized_width] = resized
    return canvas, resized


def mergeBlobsIntoBackground(bg, init_bg, frame, blobs):
    if not blobs:
        return 0

    object_mask = np.zeros(frame.data.shape, dtype=np.uint8)
    for blob in blobs:
        cv2.drawContours(object_mask, blob.contours, -1, 255, cv2.FILLED)
    object_pixels = object_mask != 0
    bg.data[object_pixels] = frame.data[object_pixels]
    init_bg.data[object_pixels] = frame.data[object_pixels]
    return len(blobs)


def composeBackground(frame_sum, median_samples, frame_count):
    mean_bg = Image((frame_sum / frame_count).astype(np.uint8))
    median_bg = Image(np.median(np.stack(median_samples, axis=0), axis=0).astype(np.uint8))
    return median_bg.blend(mean_bg, 0.5)


def drawButton(frame, label, align='left', color=(40, 120, 40)):
    height, width = frame.shape[:2]
    font = cv2.FONT_HERSHEY_SIMPLEX
    text_width = cv2.getTextSize(label, font, 1.0, 2)[0][0]
    font_scale = min(0.8, max(0.3, (width - 48) / text_width))
    text_width, text_height = cv2.getTextSize(label, font, font_scale, 2)[0]
    button_width = min(width - 20, text_width + 24)
    button_height = text_height + 20
    left = 20 if align == 'left' else width - button_width - 20
    top = max(10, height - button_height - 20)
    rect = (left, top, left + button_width, top + button_height)
    cv2.rectangle(frame, rect[:2], rect[2:], color, -1)
    cv2.putText(
        frame,
        label,
        (left + 12, top + text_height + 10),
        font,
        font_scale,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    return rect


def drawNumericField(frame, label, value, focused, has_error, error_text, left, top, width):
    height = 42
    cv2.putText(
        frame,
        label,
        (left, top - 12),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    rect = (left, top, left + width, top + height)
    color = (0, 0, 255) if has_error else (0, 200, 255) if focused else (220, 220, 220)
    cv2.rectangle(frame, rect[:2], rect[2:], color, 2)
    cv2.putText(
        frame,
        (value or 'Type an integer')[-35:],
        (left + 10, top + 29),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    if has_error:
        cv2.putText(
            frame,
            error_text,
            (left, top + height + 24),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 0, 255),
            2,
            cv2.LINE_AA,
        )
    return rect


def getCameraFrameGray(frame):
    if (
        not isinstance(frame, np.ndarray)
        or frame.dtype != np.uint8
        or frame.ndim != 3
        or frame.shape[2] != 3
        or frame.size == 0
    ):
        return None, 'invalid frame format'

    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None


def getArtifactFrameFeatures(gray):
    size = (64, 36)
    small_gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
    pixel_count = small_gray.size
    features = (
        float(np.mean(small_gray)) / 255.0,
        float(np.count_nonzero((small_gray <= 5) | (small_gray >= 250))) / pixel_count,
    )
    return small_gray, features


def getFrameJumpScore(reference_gray, reference_features, current_gray, current_features):
    difference = cv2.absdiff(reference_gray, current_gray)
    changed_fraction = float(np.mean(difference >= 32))
    mean_difference = float(np.mean(difference)) / 255.0
    brightness_change = abs(reference_features[0] - current_features[0])
    clipping_change = abs(reference_features[1] - current_features[1])
    return max(
        changed_fraction * mean_difference,
        brightness_change,
        clipping_change,
    )


args = utils.getProgramArgs()
saved_fps = args.get('fps')
webcam_index = args.get('webcam')
input_path = args.get('input')

if webcam_index is not None:
    capture = cv2.VideoCapture(webcam_index)
    if not capture.isOpened():
        raise SystemExit('Could not open webcam {}'.format(webcam_index))
    camera_fps = capture.get(cv2.CAP_PROP_FPS)
    if saved_fps is None:
        saved_fps = camera_fps if camera_fps > 0 else 30.0
elif input_path:
    target_video = Video(input_path)
    if saved_fps is None:
        saved_fps = target_video.fps
else:
    raise SystemExit('Specify an input video with -i or use a webcam with -w [camera-index]')

start_n_frames = args.get('bg_init')
if start_n_frames is None:
    start_n_frames = 100
if start_n_frames <= 0:
    raise SystemExit('Background initialization frame count must be positive')

if webcam_index is not None:
    if args.get('no_visual'):
        init_frames = []
        print('Initializing webcam background with {} frames...'.format(start_n_frames))
        while len(init_frames) < start_n_frames:
            ret, frame = capture.read()
            if not ret:
                break
            init_frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        if not init_frames:
            capture.release()
            raise SystemExit('Could not read frames from webcam {}'.format(webcam_index))
        init_sum = np.sum(np.stack(init_frames, axis=0), axis=0, dtype=np.float32)
        bg = composeBackground(init_sum, init_frames, len(init_frames))
    else:
        bg = Image(np.zeros((1, 1), dtype=np.uint8))
else:
    target_video = target_video.BGR2Gray()
    start_frames = target_video[:start_n_frames]
    bg = start_frames.median().blend(start_frames.mean(), 0.5)

init_bg = bg.copy()
data = DynamicData()
data.backgroundInitFrames = start_n_frames
blobs = []
profile_stages = {}
pipe_context = {
    'data': data,
    'bg': bg,
    'init_bg': init_bg,
    'blobs': blobs,
    'profile_stages': profile_stages,
}

change_detection_pipe = FilePipeline('pipelines/change.detection.pipe.py', pipe_context)
visual_pipe = FilePipeline('pipelines/visual.pipe.py', pipe_context)
mask_pipe = FilePipeline('pipelines/mask.pipe.py', pipe_context)
bg_pipe = FilePipeline('pipelines/background.pipe.py', pipe_context)
blob_pipe = FilePipeline('pipelines/blobs.pipe.py', pipe_context)


if webcam_index is not None:
    if args.get('no_visual'):
        data.noVisual()
    else:
        data.visual()

    merge_requested = [False]
    toggle_requested = [False]
    detection_enabled = [bool(args.get('no_visual'))]
    calibration_active = [False]
    calibration_target = [0]
    calibration_count = [0]
    calibration_sum = [None]
    calibration_samples = []
    calibration_sample_indices = set()
    button_rects = {'toggle': None, 'merge': None}
    background_field_rect = [None]
    alert_frames_field_rect = [None]
    artifact_sensitivity_field_rect = [None]
    artifact_stable_frames_field_rect = [None]
    background_frames_text = [str(data.backgroundInitFrames)]
    background_frames_focused = [False]
    background_frames_error = [False]
    alert_confirmation_frames = [10]
    alert_frames_text = [str(alert_confirmation_frames[0])]
    alert_frames_focused = [False]
    alert_frames_error = [False]
    artifact_sensitivity = [50]
    artifact_sensitivity_text = [str(artifact_sensitivity[0])]
    artifact_sensitivity_focused = [False]
    artifact_sensitivity_error = [False]
    artifact_stable_frame_count = [3]
    artifact_stable_frames_text = [str(artifact_stable_frame_count[0])]
    artifact_stable_frames_focused = [False]
    artifact_stable_frames_error = [False]
    screen_width = 1280
    screen_height = 900

    if not args.get('no_visual'):
        cv2.namedWindow('output', cv2.WINDOW_NORMAL)
        if hasattr(ctypes, 'windll'):
            screen_width = ctypes.windll.user32.GetSystemMetrics(0)
            screen_height = ctypes.windll.user32.GetSystemMetrics(1)
            cv2.resizeWindow('output', screen_width, screen_height - 80)
            cv2.moveWindow('output', 0, 0)

        def settingsTitle():
            if calibration_active[0]:
                state = 'CALIBRATING'
            else:
                state = 'ON' if detection_enabled[0] else 'OFF'
            return 'Detection {} | bg frames: {} | signal frames: {} | artifact sensitivity: {} | stable artifact frames: {} | threshold: {} | min area: {} | background: {}%'.format(
                state,
                data.backgroundInitFrames,
                alert_confirmation_frames[0],
                artifact_sensitivity[0],
                artifact_stable_frame_count[0],
                data.threshold,
                data.minBlobArea,
                int(data.backgroundAdaptation * 100),
            )

        def updateSettingsTitle():
            cv2.setWindowTitle(
                'output',
                settingsTitle(),
            )

        def setThreshold(value):
            data.threshold = value
            updateSettingsTitle()

        def setMinBlobArea(value):
            data.minBlobArea = value
            updateSettingsTitle()

        def setBackgroundAdaptation(value):
            data.backgroundAdaptation = value / 100.0
            updateSettingsTitle()

        def commitFocusedFrameCount():
            global artifact_notification_pending, artifact_detection_frames
            global consecutive_detection_frames
            if background_frames_focused[0]:
                text = background_frames_text[0]
                error = background_frames_error
                label = 'Background frame count'
                minimum = 1
                maximum = None
            elif alert_frames_focused[0]:
                text = alert_frames_text[0]
                error = alert_frames_error
                label = 'Alert frame count'
                minimum = 1
                maximum = None
            elif artifact_sensitivity_focused[0]:
                text = artifact_sensitivity_text[0]
                error = artifact_sensitivity_error
                label = 'Artifact sensitivity'
                minimum = 0
                maximum = 100
            elif artifact_stable_frames_focused[0]:
                text = artifact_stable_frames_text[0]
                error = artifact_stable_frames_error
                label = 'Stable artifact frame count'
                minimum = 1
                maximum = None
            else:
                return True

            try:
                value = int(text)
                if value < minimum or (maximum is not None and value > maximum):
                    raise ValueError
            except ValueError:
                error[0] = True
                if maximum is None:
                    requirement = 'a positive integer'
                else:
                    requirement = 'an integer from {} to {}'.format(minimum, maximum)
                print('{} must be {}.'.format(label, requirement))
                return False

            if background_frames_focused[0]:
                data.backgroundInitFrames = value
                background_frames_text[0] = str(value)
                background_frames_focused[0] = False
            elif alert_frames_focused[0]:
                alert_confirmation_frames[0] = value
                alert_frames_text[0] = str(value)
                alert_frames_focused[0] = False
            elif artifact_sensitivity_focused[0]:
                artifact_sensitivity[0] = value
                artifact_sensitivity_text[0] = str(value)
                artifact_sensitivity_focused[0] = False
            else:
                artifact_stable_frame_count[0] = value
                artifact_stable_frames_text[0] = str(value)
                artifact_stable_frames_focused[0] = False
            if label in ('Artifact sensitivity', 'Stable artifact frame count'):
                artifact_notification_pending = False
                artifact_detection_frames = 0
                consecutive_detection_frames = 0
            error[0] = False
            updateSettingsTitle()
            return True

        def focusNumericField(name):
            background_frames_focused[0] = name == 'background'
            background_frames_text[0] = (
                '' if name == 'background' else str(data.backgroundInitFrames)
            )
            background_frames_error[0] = False
            alert_frames_focused[0] = name == 'signal'
            alert_frames_text[0] = (
                '' if name == 'signal' else str(alert_confirmation_frames[0])
            )
            alert_frames_error[0] = False
            artifact_sensitivity_focused[0] = name == 'sensitivity'
            artifact_sensitivity_text[0] = (
                '' if name == 'sensitivity' else str(artifact_sensitivity[0])
            )
            artifact_sensitivity_error[0] = False
            artifact_stable_frames_focused[0] = name == 'stable'
            artifact_stable_frames_text[0] = (
                '' if name == 'stable' else str(artifact_stable_frame_count[0])
            )
            artifact_stable_frames_error[0] = False

        def onMouse(event, x, y, flags, parameter):
            if event != cv2.EVENT_LBUTTONDOWN:
                return
            fields = (
                ('background', background_field_rect[0]),
                ('signal', alert_frames_field_rect[0]),
                ('sensitivity', artifact_sensitivity_field_rect[0]),
                ('stable', artifact_stable_frames_field_rect[0]),
            )
            for name, rect in fields:
                if rect is not None and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]:
                    focusNumericField(name)
                    return
            for name, rect in button_rects.items():
                if rect is not None and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]:
                    if name == 'toggle':
                        if (
                            not detection_enabled[0]
                            and not calibration_active[0]
                            and not commitFocusedFrameCount()
                        ):
                            return
                        toggle_requested[0] = True
                    elif name == 'merge':
                        merge_requested[0] = True
                    return
            focusNumericField(None)

        cv2.createTrackbar('Threshold', 'output', data.threshold, 255, setThreshold)
        cv2.createTrackbar('Min object area', 'output', data.minBlobArea, 1000, setMinBlobArea)
        cv2.createTrackbar(
            'Background adaptation %',
            'output',
            int(data.backgroundAdaptation * 100),
            100,
            setBackgroundAdaptation,
        )
        cv2.setMouseCallback('output', onMouse)
        if hasattr(ctypes, 'windll'):
            cv2.resizeWindow('output', screen_width, screen_height - 80)
            cv2.moveWindow('output', 0, 0)
        updateSettingsTitle()
        if hasattr(ctypes, 'windll'):
            window_handle = ctypes.windll.user32.FindWindowW(None, settingsTitle())
            if window_handle:
                ctypes.windll.user32.ShowWindow(window_handle, 3)

    print('Processing webcam {} in real time (press Esc or q to stop)...'.format(webcam_index))
    profile_interval = 5.0
    profile_started = time.perf_counter()
    profile_frame_count = 0
    profile_totals = {
        'capture': 0.0,
        'preprocess': 0.0,
        'difference': 0.0,
        'background': 0.0,
        'blobs': 0.0,
        'mask': 0.0,
        'display': 0.0,
        'total': 0.0,
    }
    display_frame = None
    display_resized = None
    display_fps = 0.0
    average_frame_duration = None
    consecutive_detection_frames = 0
    alert_confirmed = False
    signal_unstable = False
    artifact_notification_pending = False
    artifact_detection_frames = 0

    def showCameraStatus(message):
        if args.get('no_visual') or display_frame is None:
            return False
        status_frame = display_frame.copy()
        width = status_frame.shape[1]
        font = cv2.FONT_HERSHEY_SIMPLEX
        text_width = cv2.getTextSize(message, font, 0.7, 2)[0][0]
        font_scale = min(0.7, max(0.3, (width - 24) / max(1, text_width)))
        cv2.rectangle(status_frame, (8, 8), (width - 8, 48), (0, 100, 180), -1)
        cv2.putText(
            status_frame,
            message,
            (12, 36),
            font,
            font_scale,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )
        cv2.imshow('output', status_frame)
        key = cv2.waitKey(1) & 0xFF
        return key in (27, ord('q'))

    try:
        while True:
            frame_started = time.perf_counter()
            stage_started = frame_started
            ret, bgr_frame = capture.read()
            profile_totals['capture'] += time.perf_counter() - stage_started
            if not ret:
                if not signal_unstable:
                    print('Camera signal lost; waiting for valid frames.')
                signal_unstable = True
                consecutive_detection_frames = 0
                alert_confirmed = False
                blobs.clear()
                data.nblobs = 0
                merge_requested[0] = False
                artifact_notification_pending = False
                artifact_detection_frames = 0
                if calibration_active[0]:
                    calibration_count[0] = 0
                    calibration_sum[0] = None
                    calibration_samples.clear()
                    calibration_sample_indices.clear()
                if showCameraStatus('CAMERA SIGNAL LOST - WAITING'):
                    break
                time.sleep(0.1)
                continue

            if toggle_requested[0]:
                toggle_requested[0] = False
                profile_totals = {name: 0.0 for name in profile_totals}
                profile_stages.clear()
                profile_frame_count = 0
                profile_started = time.perf_counter()
                if detection_enabled[0]:
                    detection_enabled[0] = False
                    blobs.clear()
                    data.nblobs = 0
                    consecutive_detection_frames = 0
                    artifact_notification_pending = False
                    artifact_detection_frames = 0
                    alert_confirmed = False
                    merge_requested[0] = False
                    print('Detection disabled')
                elif calibration_active[0]:
                    calibration_active[0] = False
                    calibration_count[0] = 0
                    calibration_sum[0] = None
                    calibration_samples.clear()
                    calibration_sample_indices.clear()
                    consecutive_detection_frames = 0
                    artifact_notification_pending = False
                    artifact_detection_frames = 0
                    alert_confirmed = False
                    print('Background setup cancelled')
                else:
                    calibration_active[0] = True
                    calibration_target[0] = data.backgroundInitFrames
                    calibration_count[0] = 0
                    calibration_sum[0] = None
                    calibration_samples.clear()
                    calibration_sample_indices.clear()
                    consecutive_detection_frames = 0
                    artifact_notification_pending = False
                    artifact_detection_frames = 0
                    alert_confirmed = False
                    sample_count = min(calibration_target[0], 100)
                    if calibration_target[0] <= np.iinfo(np.int64).max:
                        calibration_sample_indices.update(
                            np.linspace(
                                0,
                                calibration_target[0] - 1,
                                sample_count,
                                dtype=int,
                            ).tolist()
                        )
                    elif sample_count == 1:
                        calibration_sample_indices.add(0)
                    else:
                        calibration_sample_indices.update(
                            index * (calibration_target[0] - 1) // (sample_count - 1)
                            for index in range(sample_count)
                        )
                    print(
                        'Collecting {} frames for background...'.format(
                            calibration_target[0],
                        )
                    )
                updateSettingsTitle()

            stage_started = time.perf_counter()
            gray_frame, invalid_reason = getCameraFrameGray(bgr_frame)
            profile_totals['preprocess'] += time.perf_counter() - stage_started
            if invalid_reason is not None:
                if not signal_unstable:
                    print(
                        'Camera frame rejected ({}); waiting for valid frames.'.format(
                            invalid_reason,
                        )
                    )
                signal_unstable = True
                consecutive_detection_frames = 0
                alert_confirmed = False
                blobs.clear()
                data.nblobs = 0
                merge_requested[0] = False
                artifact_notification_pending = False
                artifact_detection_frames = 0
                if calibration_active[0]:
                    calibration_count[0] = 0
                    calibration_sum[0] = None
                    calibration_samples.clear()
                    calibration_sample_indices.clear()
                if showCameraStatus('INVALID CAMERA FRAME - SKIPPING'):
                    break
                continue

            if signal_unstable:
                signal_unstable = False
                print('Camera signal restored; resuming processing.')

            original = Image(gray_frame)
            if calibration_active[0]:
                if calibration_sum[0] is None:
                    calibration_sum[0] = np.zeros(original.data.shape, dtype=np.float32)
                calibration_sum[0] += original.data
                if calibration_count[0] in calibration_sample_indices:
                    calibration_samples.append(original.data.copy())
                calibration_count[0] += 1
                if calibration_count[0] >= calibration_target[0]:
                    bg = composeBackground(
                        calibration_sum[0],
                        calibration_samples,
                        calibration_count[0],
                    )
                    init_bg = bg.copy()
                    pipe_context['bg'] = bg
                    pipe_context['init_bg'] = init_bg
                    calibration_active[0] = False
                    detection_enabled[0] = True
                    consecutive_detection_frames = 0
                    artifact_notification_pending = False
                    artifact_detection_frames = 0
                    alert_confirmed = False
                    profile_totals = {name: 0.0 for name in profile_totals}
                    profile_stages.clear()
                    profile_frame_count = 0
                    profile_started = time.perf_counter()
                    print('Background ready; detection enabled.')
                    updateSettingsTitle()

            artifact_suspicious = False
            if detection_enabled[0]:
                stage_started = time.perf_counter()
                current_artifact_gray, current_artifact_features = getArtifactFrameFeatures(
                    gray_frame
                )
                background_artifact_gray, background_artifact_features = (
                    getArtifactFrameFeatures(bg.asByte().data)
                )
                jump_score = getFrameJumpScore(
                    background_artifact_gray,
                    background_artifact_features,
                    current_artifact_gray,
                    current_artifact_features,
                )
                artifact_threshold = 0.32 - artifact_sensitivity[0] * 0.0024
                artifact_suspicious = jump_score >= artifact_threshold
                profile_totals['preprocess'] += time.perf_counter() - stage_started

            if detection_enabled[0]:
                stage_started = time.perf_counter()
                changes = change_detection_pipe(original)
                profile_totals['difference'] += time.perf_counter() - stage_started
                processed = changes if data.changes else original

                stage_started = time.perf_counter()
                if not artifact_suspicious:
                    bg = bg_pipe(bg, processed, original)
                profile_totals['background'] += time.perf_counter() - stage_started
                if not artifact_suspicious:
                    pipe_context['bg'] = bg

                stage_started = time.perf_counter()
                blob_pipe(processed, original)
                profile_totals['blobs'] += time.perf_counter() - stage_started

                if merge_requested[0]:
                    merge_requested[0] = False
                    merged_count = mergeBlobsIntoBackground(bg, init_bg, original, blobs)
                    if merged_count:
                        pipe_context['bg'] = bg
                        pipe_context['init_bg'] = init_bg
                        print('Added {} detected object(s) to the background.'.format(merged_count))
                        blobs.clear()
                        data.nblobs = 0
                    else:
                        print('No detected objects to add to the background.')

                stage_started = time.perf_counter()
                masked = mask_pipe(Image(bgr_frame))
                profile_totals['mask'] += time.perf_counter() - stage_started
                detected = bool(blobs)
            else:
                merge_requested[0] = False
                blobs.clear()
                data.nblobs = 0
                stage_started = time.perf_counter()
                masked = Image(bgr_frame)
                profile_totals['mask'] += time.perf_counter() - stage_started
                detected = False

            if detected:
                if artifact_suspicious and not artifact_notification_pending:
                    artifact_notification_pending = True
                    artifact_detection_frames = 0
                    consecutive_detection_frames = 0
                if artifact_notification_pending:
                    artifact_detection_frames += 1
                    required_detection_frames = artifact_stable_frame_count[0]
                    current_detection_frames = artifact_detection_frames
                else:
                    consecutive_detection_frames += 1
                    required_detection_frames = alert_confirmation_frames[0]
                    current_detection_frames = consecutive_detection_frames
                if (
                    not alert_confirmed
                    and current_detection_frames >= required_detection_frames
                ):
                    alert_confirmed = True
                    print('Увага: виявлено зміни на сцені ({} ділянок).'.format(len(blobs)))
            else:
                consecutive_detection_frames = 0
                artifact_notification_pending = False
                artifact_detection_frames = 0
                alert_confirmed = False

            stage_started = time.perf_counter()
            if not args.get('no_visual'):
                _, _, display_width, display_height = cv2.getWindowImageRect('output')
                if display_width <= 0 or display_height <= 0:
                    display_width, display_height = screen_width, screen_height
                display_frame, display_resized = fitToSize(
                    masked.asByte().data,
                    display_width,
                    display_height,
                    display_frame,
                    display_resized,
                )
                if calibration_active[0]:
                    toggle_label = 'CANCEL BACKGROUND SETUP'
                    toggle_color = (0, 140, 180)
                elif detection_enabled[0]:
                    toggle_label = 'DISABLE DETECTION'
                    toggle_color = (120, 60, 30)
                else:
                    toggle_label = 'ENABLE DETECTION'
                    toggle_color = (40, 120, 40)
                button_rects['toggle'] = drawButton(
                    display_frame,
                    toggle_label,
                    'left',
                    toggle_color,
                )
                if detection_enabled[0] and detected:
                    button_rects['merge'] = drawButton(
                        display_frame,
                        'ADD DETECTED TO BACKGROUND',
                        'right',
                    )
                else:
                    button_rects['merge'] = None
                if calibration_active[0]:
                    progress = 'BUILDING BACKGROUND: {}/{}'.format(
                        calibration_count[0],
                        calibration_target[0],
                    )
                    cv2.putText(
                        display_frame,
                        progress,
                        (20, 45),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        1.0,
                        (255, 255, 255),
                        2,
                        cv2.LINE_AA,
                    )
                if alert_confirmed:
                    label = 'WARNING: SCENE CHANGE DETECTED'
                    font = cv2.FONT_HERSHEY_SIMPLEX
                    text_width = cv2.getTextSize(label, font, 1.0, 2)[0][0]
                    font_scale = min(1.0, max(0.3, (display_width - 24) / text_width))
                    text_height = cv2.getTextSize(label, font, font_scale, 2)[0][1]
                    cv2.rectangle(
                        display_frame,
                        (8, 8),
                        (display_width - 8, text_height + 18),
                        (0, 0, 180),
                        -1,
                    )
                    cv2.putText(
                        display_frame,
                        label,
                        (12, text_height + 12),
                        font,
                        font_scale,
                        (255, 255, 255),
                        2,
                        cv2.LINE_AA,
                    )
                field_width = min(360, display_width - 40)
                if not detection_enabled[0] and not calibration_active[0] and field_width > 80:
                    background_field_rect[0] = drawNumericField(
                        display_frame,
                        'Background frames (click, type, Enter)',
                        background_frames_text[0]
                        if background_frames_focused[0]
                        else str(data.backgroundInitFrames),
                        background_frames_focused[0],
                        background_frames_error[0],
                        'Enter a positive integer',
                        20,
                        44,
                        field_width,
                    )
                    alert_frames_field_rect[0] = drawNumericField(
                        display_frame,
                        'Signal frames (click, type, Enter)',
                        alert_frames_text[0]
                        if alert_frames_focused[0]
                        else str(alert_confirmation_frames[0]),
                        alert_frames_focused[0],
                        alert_frames_error[0],
                        'Enter a positive integer',
                        20,
                        140,
                        field_width,
                    )
                else:
                    background_field_rect[0] = None
                    alert_frames_field_rect[0] = None

                if display_width >= 700:
                    artifact_field_width = min(360, (display_width - 100) // 2)
                    artifact_field_left = 20 + artifact_field_width + 60
                    artifact_group_top = 54
                    sensitivity_field_top = 104
                    stable_field_top = 200
                    artifact_group_bottom = 270
                else:
                    artifact_field_width = min(420, display_width - 40)
                    artifact_field_left = 20
                    artifact_group_top = 236
                    sensitivity_field_top = 286
                    stable_field_top = 382
                    artifact_group_bottom = 452
                if artifact_field_width > 80:
                    cv2.rectangle(
                        display_frame,
                        (artifact_field_left - 10, artifact_group_top),
                        (
                            artifact_field_left + artifact_field_width + 10,
                            artifact_group_bottom,
                        ),
                        (120, 150, 180),
                        1,
                    )
                    cv2.putText(
                        display_frame,
                        'ARTIFACT FILTER',
                        (artifact_field_left, artifact_group_top + 24),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.7,
                        (120, 200, 255),
                        2,
                        cv2.LINE_AA,
                    )
                    artifact_sensitivity_field_rect[0] = drawNumericField(
                        display_frame,
                        'Sensitivity (0-100)',
                        artifact_sensitivity_text[0]
                        if artifact_sensitivity_focused[0]
                        else str(artifact_sensitivity[0]),
                        artifact_sensitivity_focused[0],
                        artifact_sensitivity_error[0],
                        'Enter an integer from 0 to 100',
                        artifact_field_left,
                        sensitivity_field_top,
                        artifact_field_width,
                    )
                    artifact_stable_frames_field_rect[0] = drawNumericField(
                        display_frame,
                        'Stable frames before accepting',
                        artifact_stable_frames_text[0]
                        if artifact_stable_frames_focused[0]
                        else str(artifact_stable_frame_count[0]),
                        artifact_stable_frames_focused[0],
                        artifact_stable_frames_error[0],
                        'Enter a positive integer',
                        artifact_field_left,
                        stable_field_top,
                        artifact_field_width,
                    )
                else:
                    artifact_sensitivity_field_rect[0] = None
                    artifact_stable_frames_field_rect[0] = None

                fps_label = 'FPS: {:.1f}'.format(display_fps) if display_fps else 'FPS: --'
                fps_x = max(12, display_width - 160)
                cv2.rectangle(
                    display_frame,
                    (fps_x - 8, 8),
                    (display_width - 8, 44),
                    (0, 0, 0),
                    -1,
                )
                cv2.putText(
                    display_frame,
                    fps_label,
                    (fps_x, 34),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (255, 255, 255),
                    2,
                    cv2.LINE_AA,
                )
                cv2.imshow('output', display_frame)

            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord('q')):
                break
            if not args.get('no_visual'):
                focused_text = None
                focused_error = None
                for focus, text, error in (
                    (
                        background_frames_focused,
                        background_frames_text,
                        background_frames_error,
                    ),
                    (alert_frames_focused, alert_frames_text, alert_frames_error),
                    (
                        artifact_sensitivity_focused,
                        artifact_sensitivity_text,
                        artifact_sensitivity_error,
                    ),
                    (
                        artifact_stable_frames_focused,
                        artifact_stable_frames_text,
                        artifact_stable_frames_error,
                    ),
                ):
                    if focus[0]:
                        focused_text = text
                        focused_error = error
                        break
                if focused_text is not None:
                    if key in (10, 13):
                        commitFocusedFrameCount()
                    elif key in (8, 127):
                        focused_text[0] = focused_text[0][:-1]
                        focused_error[0] = False
                    elif ord('0') <= key <= ord('9'):
                        focused_text[0] += chr(key)
                        focused_error[0] = False
                elif key == ord('n'):
                    data.toggle_background()
                elif key == 13:
                    data.toggle_changes()
                elif key == ord('b'):
                    data.toggle_blobs()
                elif key == ord('t'):
                    data.toggle_render()
                elif key == ord('f'):
                    data.toggle_filter()
                elif key == ord('r'):
                    data.toggle_rects()
                elif key == ord('a'):
                    data.add_threshold(-1)
                    cv2.setTrackbarPos('Threshold', 'output', int(data.threshold))
                elif key == ord('s'):
                    data.add_threshold(1)
                    cv2.setTrackbarPos('Threshold', 'output', int(data.threshold))

            profile_totals['display'] += time.perf_counter() - stage_started
            frame_duration = time.perf_counter() - frame_started
            profile_totals['total'] += frame_duration
            if average_frame_duration is None:
                average_frame_duration = frame_duration
            else:
                average_frame_duration = 0.9 * average_frame_duration + 0.1 * frame_duration
            display_fps = 1.0 / average_frame_duration
            profile_frame_count += 1
            report_time = time.perf_counter()
            if report_time - profile_started >= profile_interval:
                elapsed = report_time - profile_started
                averages = {
                    name: total / profile_frame_count * 1000
                    for name, total in profile_totals.items()
                }
                other = max(
                    0.0,
                    averages['total'] - sum(
                        averages[name]
                        for name in (
                            'capture',
                            'preprocess',
                            'difference',
                            'background',
                            'blobs',
                            'mask',
                            'display',
                        )
                    ),
                )
                state = 'ON' if detection_enabled[0] else 'OFF'
                print(
                    'Live performance ({}): {:.1f} FPS | {:.1f} ms/frame | '
                    'capture {:.1f}, prep {:.1f}, diff {:.1f}, background {:.1f}, '
                    'blobs {:.1f}, mask {:.1f}, UI {:.1f}, other {:.1f}'.format(
                        state,
                        profile_frame_count / elapsed,
                        averages['total'],
                        averages['capture'],
                        averages['preprocess'],
                        averages['difference'],
                        averages['background'],
                        averages['blobs'],
                        averages['mask'],
                        averages['display'],
                        other,
                    )
                )
                if profile_stages:
                    stage_averages = (
                        '{} {:.1f}'.format(name, elapsed_time / profile_frame_count * 1000)
                        for name, elapsed_time in profile_stages.items()
                    )
                    print('Change stages (ms): ' + ', '.join(stage_averages))
                profile_totals = {name: 0.0 for name in profile_totals}
                profile_stages.clear()
                profile_frame_count = 0
                profile_started = time.perf_counter()
    finally:
        capture.release()
        cv2.destroyAllWindows()

else:
    outputFrames = [None] * target_video.length

    if args.get('no_visual'):
        data.noVisual()
        print('elaborating video...')
        for nframe in range(target_video.length):
            frame = target_video.frames[nframe]
            original = frame
            frame = change_detection_pipe(frame)
            bg = bg_pipe(bg, frame, original)
            blob_pipe(frame, original)
            frame = mask_pipe(original.Gray2BGR())
            outputFrames[nframe] = frame.copy()
        print('done')
    else:
        data.visual()

        def __elaborate__(video, frame, nframe, exit):
            global bg, data
            if nframe == 0:
                blobs.clear()
            original = frame
            masked = frame.Gray2RGB()
            changes = change_detection_pipe(frame)
            if data.changes:
                frame = changes
            bg = bg_pipe(bg, frame, original)
            rbg = bg.copy()
            if not data.background:
                rbg = rbg.blankCopy()
            pipe_context['bg'] = rbg
            blob_frame = blob_pipe(frame, original)
            if data.blobs:
                frame = blob_frame
            masked = mask_pipe(masked, original)

            original.display('input')
            rbg.asByte().display('background')
            masked.display('outuput')

            outputFrames[nframe] = masked.copy()

            if not data.filter:
                frame = original
                pipe_context['bg'] = bg
            frame = visual_pipe(frame, nframe)
            data.applyTo(video)
            return frame

        def __index__(video, nframe, exit):
            if data.speed == 0:
                return nframe
            if data.speed > 0:
                return nframe + 1
            return nframe - 1

        def makeKeyLambda(fun, *args):
            return lambda v, k, e: fun(*args)

        target_video.onMouse(data.OnMouseMove)
        target_video.onElaboration(__elaborate__)
        target_video.onFrame(__index__)
        target_video.onKey('n', makeKeyLambda(data.toggle_background))
        target_video.onKey('\r', makeKeyLambda(data.toggle_changes))
        target_video.onKey(' ', makeKeyLambda(data.pause))
        target_video.onKey('v', makeKeyLambda(data.toggle_visualization))
        target_video.onKey('f', makeKeyLambda(data.toggle_filter))
        target_video.onKey('r', makeKeyLambda(data.toggle_rects))
        target_video.onKey('b', makeKeyLambda(data.toggle_blobs))
        target_video.onKey('t', makeKeyLambda(data.toggle_render))
        target_video.onKey('0', makeKeyLambda(data.reset))
        target_video.onKey('+', makeKeyLambda(data.add_speed, 1, False))
        target_video.onKey('-', makeKeyLambda(data.add_speed, -1, False))
        target_video.onKey('*', makeKeyLambda(data.add_speed, 2, True))
        target_video.onKey('/', makeKeyLambda(data.add_speed, .5, True))
        target_video.onKey('.', makeKeyLambda(data.add_speed, -1, True))
        target_video.onKey('q', makeKeyLambda(data.add_scale, -.1))
        target_video.onKey('w', makeKeyLambda(data.add_scale, .1))
        target_video.onKey('a', makeKeyLambda(data.add_threshold, -1))
        target_video.onKey('s', makeKeyLambda(data.add_threshold, 1))

        target_video.play(loop=not args.get('no_loop'), name="Visual Editor")
        Video.closeAll()


if webcam_index is None:
    print('Saving output video...')
    outputVideo = Video([frame for frame in outputFrames if frame is not None])
    outputVideo.save(args.get('output') + '.avi', fps=saved_fps)
