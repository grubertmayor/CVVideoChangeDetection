import os, time, unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtWidgets import QApplication

import app
from tests import WatchdogTestCase


def _strided_frame(h=360, w=1280):
    # padded rows: non-C-contiguous, like a PyAV decoded frame can be
    frame = np.zeros((h + 2, w + 8, 3), np.uint8)[:h, :w]
    frame[..., 1] = 180
    assert not frame.flags['C_CONTIGUOUS']
    return frame


def _pyav_odd_frame(w=642, h=362):
    import av, fractions
    src = np.arange(h * w * 3, dtype=np.uint8).reshape(h, w, 3)
    frame = av.VideoFrame.from_ndarray(src, format='rgb24')
    codec = av.CodecContext.create('mpeg4', 'w')
    codec.width = w
    codec.height = h
    codec.pix_fmt = 'yuv420p'
    codec.time_base = fractions.Fraction(1, 25)
    codec.open()
    packets = list(codec.encode(frame))
    try:
        packets += list(codec.encode(None))
    except Exception:
        pass
    dec = av.CodecContext.create('mpeg4', 'r')
    for packet in packets:
        for decoded in dec.decode(packet):
            arr = decoded.to_ndarray(format='bgr24')
            assert not arr.flags['C_CONTIGUOUS']
            return arr
    raise AssertionError('no frame decoded')


class VideoCanvasStridedFrameTest(WatchdogTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_set_frame_accepts_strided_numpy_frame(self):
        canvas = app.VideoCanvas()
        frame = _strided_frame()
        canvas.set_frame(frame)   # must not raise BufferError
        self.assertEqual((canvas._image.width(), canvas._image.height()), (1280, 360))
        self.assertFalse(canvas._image.isNull())
        canvas.close()

    def test_set_frame_accepts_real_pyav_decoded_odd_frame(self):
        canvas = app.VideoCanvas()
        frame = _pyav_odd_frame()
        canvas.set_frame(frame)   # must not raise BufferError
        self.assertEqual((canvas._image.width(), canvas._image.height()), (642, 362))
        self.assertFalse(canvas._image.isNull())
        canvas.close()
