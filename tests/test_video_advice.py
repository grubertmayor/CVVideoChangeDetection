"""video_advice.py: what to change outside, from the stream and the link (S7 V1)."""
from tests import WatchdogTestCase

FIELD = {'codec': 'h264', 'width': 640, 'height': 480}
FIELD_PACKETS = {'gop_s': 2.0, 'gop_frames': 50, 'iframe_kb': 60.0, 'iframe_packets': 45, 'bitrate_kbps': 1400.0,
                 'fps_in': 25.0, 'b_frames': False}
GOOD = {'codec': 'h264', 'width': 640, 'height': 360}
GOOD_PACKETS = {'gop_s': 1.0, 'gop_frames': 12, 'iframe_kb': 12.0, 'iframe_packets': 9, 'bitrate_kbps': 300.0,
                'fps_in': 12.0, 'b_frames': False}


class StreamWarningsTest(WatchdogTestCase):
    def test_the_2026_12_15_stream_gets_gop_iframe_and_resolution_warnings(self):
        from video_advice import stream_warnings
        warnings = {w.code: w for w in stream_warnings(FIELD, FIELD_PACKETS)}
        self.assertEqual(set(warnings), {'gop', 'iframe', 'bitrate', 'resolution'})
        self.assertIn('45 пакетів', warnings['iframe'].text)
        self.assertIn('docs/weak_link_setup.md', warnings['iframe'].text)
        self.assertIn('розділ 1', warnings['gop'].text)
        for w in warnings.values():
            self.assertEqual(len(w.text.splitlines()), 1, w.text)

    def test_a_weak_link_stream_has_no_warning(self):
        from video_advice import stream_warnings
        self.assertEqual(stream_warnings(GOOD, GOOD_PACKETS), [])

    def test_h265_and_b_frames(self):
        from video_advice import stream_warnings
        codes = [w.code for w in stream_warnings(dict(GOOD, codec='hevc'), dict(GOOD_PACKETS, b_frames=True))]
        self.assertEqual(sorted(codes), ['bframes', 'h265'])

    def test_bitrate_against_a_measured_link(self):
        from video_advice import stream_warnings
        warnings = {w.code: w for w in stream_warnings(GOOD, dict(GOOD_PACKETS, bitrate_kbps=1400.0), link_kbps=600.0)}
        self.assertIn("відео 1.4 Мбіт/с, зв'язок тримає ≈0.6 Мбіт/с: зменшіть бітрейт до 300 кбіт/с",
                      warnings['bitrate'].text)
        self.assertNotIn('bitrate', [w.code for w in stream_warnings(GOOD, GOOD_PACKETS, link_kbps=900.0)])

    def test_a_stream_in_the_guide_range_is_not_told_to_go_lower(self):
        """Review: a 400 kbit/s stream with 3 % loss must not be told to drop below the guide's 250-500."""
        from video_advice import link_estimate_kbps, stream_warnings
        link = link_estimate_kbps(400.0, rtp_loss=0.03)
        packets = dict(GOOD_PACKETS, bitrate_kbps=400.0)
        self.assertNotIn('bitrate', [w.code for w in stream_warnings(GOOD, packets, link_kbps=link)])
        text = [w.text for w in stream_warnings(GOOD, dict(GOOD_PACKETS, bitrate_kbps=1400.0), link_kbps=600.0)]
        self.assertTrue(text)
        low = [w.text for w in stream_warnings(GOOD, dict(GOOD_PACKETS, bitrate_kbps=900.0), link_kbps=300.0)]
        self.assertIn('до 250 кбіт/с', low[0])                   # never below the guide's lower bound


class LinkEstimateTest(WatchdogTestCase):
    def test_lossy_video_shows_what_got_through(self):
        from video_advice import link_estimate_kbps
        self.assertAlmostEqual(link_estimate_kbps(1400.0, rtp_loss=0.4), 1400.0)     # received: loss counted once
        self.assertIsNone(link_estimate_kbps(1400.0, rtp_loss=0.005))          # no congestion seen: unknown
        self.assertIsNone(link_estimate_kbps(None, rtp_loss=0.4))

    def test_rtp_loss_ratio_from_counters(self):
        from video_advice import rtp_loss_ratio
        self.assertAlmostEqual(rtp_loss_ratio(missed=10, received_bytes=1400 * 90), 0.1)
        self.assertEqual(rtp_loss_ratio(missed=0, received_bytes=0), 0.0)
