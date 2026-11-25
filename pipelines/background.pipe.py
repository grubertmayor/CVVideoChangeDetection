from library.Image import Image

import numpy as np


def adaptBackground(bg, original_bg, changes, frame):
    if (
        bg.data.dtype != np.float64
        or original_bg.data.dtype != np.float64
        or init_bg.data.dtype != np.float64
        or frame.data.dtype != np.uint8
    ):
        updated = bg.blend(frame.mask(changes != 0, bg[changes != 0]), 0.7)
        updated = updated.blend(frame, 0.2)
        updated = updated.blend(init_bg, 0.95)
        return original_bg.blend(updated, data.backgroundAdaptation)

    changed = changes != 0
    masked_frame = frame.data.copy()
    masked_frame[changed] = bg.data[changed]

    updated = bg.data * (1 - 0.7)
    scratch = np.empty_like(updated)
    np.multiply(masked_frame, 0.7, out=scratch)
    np.add(updated, scratch, out=updated)
    np.multiply(updated, 1 - 0.2, out=updated)
    np.multiply(frame.data, 0.2, out=scratch)
    np.add(updated, scratch, out=updated)
    np.multiply(updated, 1 - 0.95, out=updated)
    np.multiply(init_bg.data, 0.95, out=scratch)
    np.add(updated, scratch, out=updated)
    np.multiply(updated, data.backgroundAdaptation, out=updated)
    np.multiply(original_bg.data, 1 - data.backgroundAdaptation, out=scratch)
    np.add(updated, scratch, out=updated)
    return Image(updated)

pipe = [adaptBackground]