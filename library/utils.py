import argparse
import cv2
import numpy as np
import time


def getProgramArgs():
    ap = argparse.ArgumentParser()
    ap.add_argument('-i', '--input', required=False, help='path to input video file', type=str)
    ap.add_argument('-w', '--webcam', required=False, nargs='?', const=0, default=None, help='use webcam (optional camera index, default: 0)', type=int)
    ap.add_argument('-o', '--output', required=False, default='output', help='path to output video file', type=str)
    ap.add_argument('-f', '--fps', required=False, default=None, help='output video frame per seconds', type=float)
    ap.add_argument('-b', '--bg-init', required=False, default=100, help='background initialization frames', type=int)
    ap.add_argument('-nv', '--no-visual', required=False, default=False, help='disable visual editor', action="store_true")
    ap.add_argument('-nl', '--no-loop', required=False, default=False, help='play video just once', action="store_true")
    return vars(ap.parse_args())


class StageTimer:
    """Simple timer for measuring stage durations."""
    def __init__(self):
        self._start = time.perf_counter()
        self.timings = {}

    def lap(self, name):
        now = time.perf_counter()
        self.timings[name] = (now - self._start) * 1000.0  # ms
        self._start = now


def _get_morph_kernels(open_size, close_size):
    """Get elliptical morphology kernels for opening and closing."""
    if open_size % 2 == 0:
        open_size += 1
    if close_size % 2 == 0:
        close_size += 1
    open_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (open_size, open_size))
    close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_size, close_size))
    return open_kernel, close_kernel


def filter_blobs(blobs, max_area, fill_ratio):
    """Filter blobs by maximum area and fill ratio."""
    if max_area <= 0 and fill_ratio <= 0:
        return blobs
    filtered = []
    for blob in blobs:
        area = blob.width * blob.height
        if max_area > 0 and area > max_area:
            continue
        if fill_ratio > 0:
            rect_area = blob.width * blob.height
            if rect_area > 0:
                blob_area = getattr(blob, 'area', area)
                if blob_area / rect_area < fill_ratio:
                    continue
        filtered.append(blob)
    return filtered