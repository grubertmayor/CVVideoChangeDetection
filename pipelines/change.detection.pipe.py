from functools import wraps
import time

import cv2
import numpy as np

from library.Image import Image

ELLIPTICAL_CLOSE_KERNEL = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (18, 18))


def timed(name, operation):
    @wraps(operation)
    def run(*args, **kwargs):
        started = time.perf_counter()
        try:
            return operation(*args, **kwargs)
        finally:
            profile_stages[name] = profile_stages.get(name, 0.0) + time.perf_counter() - started

    return run


def ellipticalClose(frame):
    source = frame.data
    active_rows = np.flatnonzero(np.any(source, axis=1))
    if active_rows.size == 0:
        return frame
    active_columns = np.flatnonzero(np.any(source, axis=0))

    height, width = source.shape
    margin = 80
    left = max(0, int(active_columns[0]) - margin)
    top = max(0, int(active_rows[0]) - margin)
    right = min(width, int(active_columns[-1]) + margin + 1)
    bottom = min(height, int(active_rows[-1]) + margin + 1)
    if (right - left) * (bottom - top) * 10 >= source.size * 9:
        return Image(cv2.morphologyEx(
            source,
            cv2.MORPH_CLOSE,
            ELLIPTICAL_CLOSE_KERNEL,
            iterations=4,
        ))

    roi = source[top:bottom, left:right]
    closed_roi = cv2.morphologyEx(
        roi,
        cv2.MORPH_CLOSE,
        ELLIPTICAL_CLOSE_KERNEL,
        iterations=4,
    )
    result = np.zeros_like(source)
    result[top:bottom, left:right] = closed_roi
    return Image(result)


def bilateralDifference(frame):
    started = time.perf_counter()
    filtered_background = bg.bilateral(5, 75, 50)
    profile_stages['bilateral background'] = (
        profile_stages.get('bilateral background', 0.0) + time.perf_counter() - started
    )
    started = time.perf_counter()
    filtered_frame = frame.bilateral(5, 75, 50)
    profile_stages['bilateral frame'] = (
        profile_stages.get('bilateral frame', 0.0) + time.perf_counter() - started
    )
    started = time.perf_counter()
    result = filtered_background - filtered_frame
    profile_stages['subtract'] = (
        profile_stages.get('subtract', 0.0) + time.perf_counter() - started
    )
    return result


def normalizeOutput(frame):
    if data.render:
        return frame.toNormalizedByte()
    return frame


pipe = [
    bilateralDifference,
    timed('border', lambda f: f.extend(60)),
    timed('threshold', lambda f: f.threshold(data.threshold)),
    timed('contours and byte mask', lambda f: f.fillContours(minArea=data.minBlobArea, rects=False).asByte()),
    timed('elliptical close', ellipticalClose),
    timed('horizontal close', lambda f: f.closing(kernel=(50, 1))),
    timed('open', lambda f: f.opening(kernel=(5,5), shape='ellipse')),
    timed('crop', lambda f: f.implode(60)),
    timed('render mask', lambda f, o: o.mask(f==0,0) if data.render else f),
    timed('normalize', normalizeOutput)
]
