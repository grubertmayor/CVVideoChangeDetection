import unittest

from tests import WatchdogTestCase

from frame_processor import (
    BaseProcessor,
    FrameProcessor,
    GSOCFrameProcessor,
    MOG2FrameProcessor,
    SubsenseFrameProcessor,
)


class BaseProcessorTests(WatchdogTestCase):
    def test_all_processors_share_the_base_class(self):
        for processor_class in (
            FrameProcessor,
            MOG2FrameProcessor,
            GSOCFrameProcessor,
            SubsenseFrameProcessor,
        ):
            with self.subTest(processor=processor_class.__name__):
                self.assertTrue(issubclass(processor_class, BaseProcessor))

    def test_base_class_owns_post_processing_stages(self):
        for method_name in (
            '_apply_morphology',
            '_extract_blobs',
            '_filter_blobs',
            '_update_tracking',
            '_build_result',
        ):
            with self.subTest(method=method_name):
                self.assertTrue(hasattr(BaseProcessor, method_name))


if __name__ == '__main__':
    unittest.main()
