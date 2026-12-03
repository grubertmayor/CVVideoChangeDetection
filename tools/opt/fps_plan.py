"""Frame-rate plan for CDnet videos (rate not published per video).

All videos are assumed to be 30 FPS and decimated with a constant step of
2 (15 FPS), fps_assumed = True [ПРИПУЩЕННЯ].  Vehicle motion in GT is used
only to find outliers:

- speed estimate: lateral vehicles of known length (estimate_fps), then
  calibrated so that the median video is 30 FPS (the typical vehicle speed
  is unknown, so only the relative value is meaningful);
- duplicated frames: share of consecutive frames whose GT foreground is
  identical although objects are present (a low-rate camera upsampled).

A video with a calibrated estimate below OUTLIER_FPS or a duplicate share
above DUPLICATE_SHARE is not decimated (native, step 1).
"""

import numpy as np

ASSUMED_FPS = 30.0
TARGET_STEP = 2
OUTLIER_FPS = 20.0          # [ПРИПУЩЕННЯ] "clearly below ~20 FPS"
DUPLICATE_SHARE = 0.5       # [ПРИПУЩЕННЯ]


def duplicate_share(masks, first_frame, last_frame, motion=255):
    """Share of consecutive frame pairs (both with foreground) with identical GT."""
    same = pairs = 0
    previous = None
    for frame in range(first_frame, last_frame + 1):
        foreground = masks[frame - 1] == motion
        if previous is not None and previous.any() and foreground.any():
            pairs += 1
            same += int(np.array_equal(previous, foreground))
        previous = foreground
    return same / pairs if pairs else 0.0


def plan(raw_estimates, duplicate_shares):
    """{video: {step, fps, fps_assumed, fps_estimate, duplicate_share, outlier}}.

    raw_estimates: {video: fps from estimate_fps or None}.  The calibrated
    estimate of a video is raw * ASSUMED_FPS / median(raw of all videos).
    Native outliers keep the rounded calibrated estimate as fps (or
    ASSUMED_FPS for duplicated frames, whose timing is still 30 FPS).
    """
    known = [value for value in raw_estimates.values() if value]
    factor = ASSUMED_FPS / float(np.median(known)) if known else 1.0
    result = {}
    for video, raw in raw_estimates.items():
        calibrated = raw * factor if raw else None
        duplicates = duplicate_shares.get(video, 0.0)
        slow = calibrated is not None and calibrated < OUTLIER_FPS
        duplicated = duplicates > DUPLICATE_SHARE
        if duplicated:
            step, fps, reason = 1, ASSUMED_FPS, 'duplicated frames'
        elif slow:
            step, fps, reason = 1, float(round(calibrated)), 'low vehicle-motion estimate'
        else:
            step, fps, reason = TARGET_STEP, ASSUMED_FPS / TARGET_STEP, ''
        result[video] = {
            'step': step,
            'fps': fps,
            'fps_assumed': True,
            'fps_estimate': None if calibrated is None else round(calibrated, 1),
            'duplicate_share': round(duplicates, 3),
            'outlier': reason,
        }
    return result
