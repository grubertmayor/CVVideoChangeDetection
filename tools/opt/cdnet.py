"""Read CDnet 2014 videos lazily (frames, GT, ROI, temporal ROI), with an
optional constant integer frame step.

Frame numbers in a stepped sequence are 1-based: stepped frame k is native
frame 1 + (k - 1) * step.
"""

from pathlib import Path

import cv2
import numpy as np

from tools.opt.fetch_cdnet import DEFAULT_ROOT


class Video:
    def __init__(self, name, root=DEFAULT_ROOT):
        self.name = name                     # 'category/video'
        self.category, self.video = name.split('/')
        self.path = Path(root) / name
        first, last = (int(v) for v in (self.path / 'temporalROI.txt').read_text().split()[:2])
        self.roi_first, self.roi_last = first, last
        self.count = len(list((self.path / 'input').glob('in*.jpg')))
        roi = None
        for candidate in ('ROI.bmp', 'ROI.jpg'):
            image = cv2.imread(str(self.path / candidate), cv2.IMREAD_GRAYSCALE)
            if image is not None:
                roi = image > 127
                break
        if roi is None:
            raise FileNotFoundError('no ROI image in {}'.format(self.path))
        self.roi = roi
        self.shape = roi.shape

    def frame_path(self, native):
        return self.path / 'input' / 'in{:06d}.jpg'.format(native)

    def gt_path(self, native):
        return self.path / 'groundtruth' / 'gt{:06d}.png'.format(native)

    def frame(self, native):
        image = cv2.imread(str(self.frame_path(native)), cv2.IMREAD_COLOR)
        if image is None:
            raise IOError('cannot read {}'.format(self.frame_path(native)))
        return image

    def gt(self, native):
        image = cv2.imread(str(self.gt_path(native)), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise IOError('cannot read {}'.format(self.gt_path(native)))
        return image

    def stepped(self, step):
        """Native frame numbers kept with a constant integer step."""
        return list(range(1, self.count + 1, step))

    def stepped_roi(self, step):
        """(first, last) temporal ROI in stepped frame numbers."""
        kept = self.stepped(step)
        first = next(k for k, native in enumerate(kept, start=1) if native >= self.roi_first)
        last = max(k for k, native in enumerate(kept, start=1) if native <= self.roi_last)
        return first, last


class LazyMasks:
    """Sequence of GT masks for a stepped video, read on demand."""

    def __init__(self, video, step=1):
        self.video = video
        self.natives = video.stepped(step)

    def __len__(self):
        return len(self.natives)

    def __getitem__(self, index):
        return self.video.gt(self.natives[index])


def scale_to(shape, max_side):
    """The app's processing scale (prepare_processing_frame) for a frame shape."""
    longest = max(shape[0], shape[1])
    return 1.0 if max_side <= 0 or longest <= max_side else max_side / longest


def empty_like(video):
    return np.zeros(video.shape, np.uint8)
