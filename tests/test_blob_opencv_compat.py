import unittest
from unittest import mock

import numpy as np

from tests import WatchdogTestCase

from library import Blob as blob_module
from library.Blob import extract_blobs


class FindNonZeroShapeTests(WatchdogTestCase):
    """cv2.findNonZero returns Nx1x2 in OpenCV 4 and Nx2 in OpenCV 5."""

    def _mask(self):
        mask = np.zeros((20, 30), dtype=np.uint8)
        mask[5:9, 10:16] = 255
        return mask

    def _run_with(self, shape):
        real = blob_module.cv2.findNonZero

        def fake(mask):
            points = real(mask)
            return points.reshape(shape) if points is not None else None

        with mock.patch.object(blob_module.cv2, 'findNonZero', side_effect=fake):
            return extract_blobs(self._mask(), min_distance=0, min_area=1)

    def test_two_dimensional_find_non_zero_result_is_supported(self):
        blobs = self._run_with((-1, 2))
        self.assertEqual(len(blobs), 1)
        blob = blobs[0]
        self.assertEqual((blob.minX, blob.minY, blob.maxX, blob.maxY), (10, 5, 16, 9))
        self.assertEqual(blob.area, 24)

    def test_three_dimensional_find_non_zero_result_still_works(self):
        blobs = self._run_with((-1, 1, 2))
        self.assertEqual(len(blobs), 1)
        self.assertEqual(blobs[0].area, 24)


if __name__ == '__main__':
    unittest.main()
