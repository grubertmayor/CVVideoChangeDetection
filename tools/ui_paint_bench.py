"""UI-thread cost of showing one live frame: VideoCanvas.set_frame + paint, per source size.

    python -m tools.ui_paint_bench [--frames 120] [--canvas 960x540] [--mode full|scaled]

full:   the UI thread wraps the full-resolution frame and scales it in paint
        (the path before P1.6; video files still use it).
scaled: DisplayScaler reduced the frame on its own thread (INTER_AREA); the UI
        thread wraps and draws it 1:1. The scaler's own time is printed apart.
Paints into an offscreen QImage (QWidget.render), so it measures the drawing
work, not the window system's presentation. Prints p50/p95/max in ms.
"""

import mkl_compat  # noqa: F401

import argparse
import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

SIZES = {'720p': (1280, 720), '1080p': (1920, 1080), '4K': (3840, 2160)}


def measure(canvas_size, frames, mode='full'):
    import app
    application = QApplication.instance() or QApplication([])  # noqa: F841
    canvas = app.VideoCanvas()
    canvas.resize(*canvas_size)
    canvas.show()
    target = QImage(canvas.size(), QImage.Format.Format_RGB32)
    rows = []
    for name, (width, height) in SIZES.items():
        rng = np.random.default_rng(0)
        pictures = [rng.integers(0, 256, (height, width, 3), dtype=np.uint8) for _ in range(4)]
        times, scaler_times = [], []
        for index in range(frames):
            frame = pictures[index % len(pictures)]
            source_size = None
            if mode == 'scaled':
                started = time.perf_counter()
                frame = app.DisplayScaler.fit(frame, (canvas.width(), canvas.height()))
                scaler_times.append((time.perf_counter() - started) * 1000.0)
                source_size = (width, height)
            started = time.perf_counter()
            canvas.set_frame(frame, overlay_boxes=[(100, 100, 300, 300)], source_size=source_size)
            canvas.render(target)
            times.append((time.perf_counter() - started) * 1000.0)
        times = np.array(times[10:])
        scaler = np.array(scaler_times[10:]) if scaler_times else np.zeros(1)
        rows.append((name, np.percentile(times, 50), np.percentile(times, 95), times.max(),
                     np.percentile(scaler, 50), np.percentile(scaler, 95)))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--frames', type=int, default=120)
    parser.add_argument('--canvas', default='960x540')
    parser.add_argument('--mode', default='full', choices=('full', 'scaled'))
    args = parser.parse_args(argv)
    size = tuple(int(v) for v in args.canvas.split('x'))
    print('canvas {}x{}, mode {}, UI-thread ms per frame (set_frame + paint); scaler thread ms'.format(
        size[0], size[1], args.mode))
    print('{:<6} {:>7} {:>7} {:>7} {:>10} {:>10}'.format('source', 'p50', 'p95', 'max', 'scaler p50', 'scaler p95'))
    for name, p50, p95, peak, s50, s95 in measure(size, args.frames, args.mode):
        print('{:<6} {:>7.2f} {:>7.2f} {:>7.2f} {:>10.2f} {:>10.2f}'.format(name, p50, p95, peak, s50, s95))


if __name__ == '__main__':
    main()
