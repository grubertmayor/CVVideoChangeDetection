"""Which samples a batch gets: first a video, then a track, then a look, each with equal chance. Only numpy.

A module of train.py, nothing to run.
"""
import numpy as np


class Drawer:
    """Looks with one ``answer`` from the ``allowed`` videos."""

    def __init__(self, table, allowed, answer, where=None):
        right = np.isin(table['answer'], answer) & np.isin(table['video'], list(allowed))
        if where is not None:
            right &= where
        rows = np.flatnonzero(right)
        order = rows[np.lexsort((table['track'][rows], table['video'][rows]))]
        track, video = table['track'][order], table['video'][order]
        self.looks = order
        self.track_begin = np.flatnonzero(np.r_[True, track[1:] != track[:-1]]) if len(order) else np.zeros(0, int)
        self.track_size = np.diff(np.r_[self.track_begin, len(order)])
        of_track = video[self.track_begin] if len(order) else video
        self.video_begin = np.flatnonzero(np.r_[True, of_track[1:] != of_track[:-1]]) if len(order) else np.zeros(0, int)
        self.video_size = np.diff(np.r_[self.video_begin, len(self.track_begin)])
        self.videos = of_track[self.video_begin] if len(order) else video

    def take(self, count, rng, chance=None):
        """``chance``: weight per video in the order of ``videos``, equal when None."""
        weight = None if chance is None else np.asarray(chance, float) / np.sum(chance)
        video = rng.choice(len(self.video_begin), count, p=weight)
        track = self.video_begin[video] + (rng.random(count) * self.video_size[video]).astype(int)
        return self.looks[self.track_begin[track] + (rng.random(count) * self.track_size[track]).astype(int)]
