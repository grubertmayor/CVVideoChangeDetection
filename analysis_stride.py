"""Adaptive analysis stride: analyse every Nth live frame only when the pipeline cannot keep up.

With stride N the pipeline has N frame periods per analysed frame. The stride
goes up when the p95 of the last ``window`` analysed frames exceeds N frame
periods (real overload: frames would be dropped anyway, now at a steady rate
the tracker knows), and comes back down only when that p95 is below
``down_share`` x (N - 1) frame periods: the gap between the bounds is the
hysteresis. Below one frame period every frame is analysed, even above the
per-algorithm speed budget: skipping costs detections (eval clips: 2 of 17
events missed at stride 2), so it is used only where frames are lost anyway.
"""

import numpy as np

DEFAULT_FPS = 15.0


class AnalysisStride:
    def __init__(self, max_stride, window=30, dwell=30, capture_fps=DEFAULT_FPS, down_share=0.8):
        self.max_stride = max(1, int(max_stride))
        self.window = max(1, int(window))
        self.dwell = max(1, int(dwell))
        self.down_share = float(down_share)
        self.stride = 1
        self._capture_fps = DEFAULT_FPS
        self._costs = []
        self.set_capture_fps(capture_fps)

    def set_capture_fps(self, fps):
        if fps and fps > 0:
            self._capture_fps = float(fps)

    def set_max_stride(self, max_stride):
        self.max_stride = max(1, int(max_stride))
        if self.stride > self.max_stride:
            self.stride = self.max_stride
            self._costs = []

    @property
    def frame_period_ms(self):
        return 1000.0 / self._capture_fps

    @property
    def analysis_fps(self):
        return self._capture_fps / self.stride

    def record(self, cost_ms):
        """Add one analysed frame's pipeline time; returns the (possibly new) stride."""
        self._costs.append(float(cost_ms))
        if len(self._costs) > self.window:
            del self._costs[0]
        if len(self._costs) < min(self.window, self.dwell):
            return self.stride
        p95 = float(np.percentile(self._costs, 95))
        period = self.frame_period_ms
        if p95 > period * self.stride and self.stride < self.max_stride:
            self.stride += 1
            self._costs = []
        elif self.stride > 1 and p95 < self.down_share * period * (self.stride - 1):
            self.stride -= 1
            self._costs = []
        return self.stride
