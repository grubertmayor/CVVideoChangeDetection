"""Stages 4-5: event evaluation (size, short and GROUP rules), the fixed
selection rule and the unattended orchestrator's building blocks."""

import json
import logging
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tests import WatchdogTestCase

from tools.opt import event_eval, event_rule, run_stage45
from tools.opt.event_rule import Option
from tools.opt.size_spec import DONTCARE_TIER


def row(**extra):
    base = {'clip': 'c.mp4', 'fps': 15.0, 'eval_first': 1, 'eval_last': 300}
    base.update(extra)
    return base


def gt_with(objects, meta):
    return {'objects': objects, 'dontcare': {}, 'meta': meta}


def meta(tier='required', kind='person', cls='person', first=10, last=None, at_size=None, first_at_size=None):
    at_size = (last - first + 1) if at_size is None and last is not None else at_size
    return {'tier': tier, 'kind': kind, 'class': cls, 'first': first, 'last': last,
            'first_at_size': first if first_at_size is None else first_at_size, 'at_size': at_size}


def boxes(oid, first, last, x=0, size=20):
    return {str(f): [[x, 0, x + size, size, oid]] for f in range(first, last + 1)}


class EventScoreTests(WatchdogTestCase):
    def test_objects_at_size_for_fewer_than_3_frames_are_dont_care(self):
        for frames, tier in ((2, event_eval.DONTCARE_SHORT), (3, 'required'), (13, 'required')):
            with self.subTest(frames=frames):
                gt = gt_with(boxes('a', 10, 9 + frames), {'a': meta(first=10, last=9 + frames)})
                result = event_eval.score(row(), gt, [], 16)
                self.assertEqual(result['events'][0]['tier'], tier)
                self.assertEqual(result['misses_strict'], 0 if tier != 'required' else 1)

    def test_short_column_counts_required_misses_visible_3_to_13_frames(self):
        gt = gt_with(dict(boxes('a', 10, 14), **{str(f): [[100, 0, 120, 20, 'b']] for f in range(50, 90)}),
                     {'a': meta(first=10, last=14), 'b': meta(first=50, last=89)})
        summary = event_eval.summarize([event_eval.score(row(), gt, [], 16)])
        self.assertEqual((summary['misses_group'], summary['misses_short'], summary['short_total']), (2, 1, 1))

    def test_never_at_size_is_dont_care_small(self):
        gt = gt_with(boxes('a', 10, 40), {'a': meta(first=10, last=40, at_size=0, first_at_size=None)})
        gt['meta']['a']['first_at_size'] = None
        self.assertEqual(event_eval.score(row(), gt, [], 16)['events'][0]['tier'], DONTCARE_TIER)

    def test_group_rule_one_detected_member_catches_the_group(self):
        objects = {}
        for f in range(10, 40):
            objects[str(f)] = [[0, 0, 20, 20, 'a'], [25, 0, 45, 20, 'b']]
        gt = gt_with(objects, {'a': meta(first=10, last=39), 'b': meta(first=12, last=39)})
        result = event_eval.score(row(), gt, [(15, 1, (0, 0, 20, 20))], 16)
        self.assertEqual((result['misses_strict'], result['misses_group']), (1, 0))
        far = event_eval.score(row(), gt, [(15, 1, (0, 0, 20, 20))], 2)        # gap 5 > distance 2
        self.assertEqual((far['misses_strict'], far['misses_group']), (1, 1))

    def test_tta_starts_at_the_first_frame_at_size_and_duplicates_counted(self):
        gt = gt_with(boxes('a', 10, 60), {'a': meta(first=10, last=60, first_at_size=20)})
        alerts = [(5, 1, (0, 0, 20, 20)), (25, 1, (0, 0, 20, 20)), (30, 2, (0, 0, 20, 20))]
        result = event_eval.score(row(), gt, alerts, 16)
        event = result['events'][0]
        self.assertEqual((event['alert'], event['duplicates'], result['false_alarms']), (25, 1, 1))
        self.assertAlmostEqual(event['tta_ms'], 6 * 1000.0 / 15)

    def test_procedural_clip_alerts_before_the_object_are_false_alarms(self):
        r = row(first_object_frame=20, events=[{'tier': 'required', 'kind': 'person_walker', 'class': 'person',
                                               'last_frame': 100}], eval_last=100)
        gt = event_eval.procedural_gt(r)
        result = event_eval.score(r, gt, [(5, 1, (0, 0, 1, 1)), (30, 2, (0, 0, 1, 1))], 16)
        self.assertEqual((result['false_alarms'], result['events'][0]['alert']), (1, 30))
        negative = row(first_object_frame=None, events=[], negative=True)
        self.assertEqual(event_eval.score(negative, event_eval.procedural_gt(negative), [(5, 1, None)], 16)
                         ['false_alarms'], 1)

    def test_object_in_a_dont_care_zone_for_the_whole_window_is_not_required(self):
        gt = gt_with(boxes('a', 10, 40), {'a': meta(first=10, last=40)})
        gt['dontcare'] = {str(f): [[0, 0, 60, 60]] for f in range(10, 41)}
        result = event_eval.score(row(), gt, [], 16)
        self.assertEqual(result['events'][0]['tier'], event_eval.DONTCARE_ZONE)
        self.assertEqual(result['misses_group'], 0)
        partly = gt_with(boxes('a', 10, 40), {'a': meta(first=10, last=40)})
        partly['dontcare'] = {str(f): [[0, 0, 60, 60]] for f in range(10, 30)}
        self.assertEqual(event_eval.score(row(), partly, [], 16)['events'][0]['tier'], 'required')
        # CDnet marks the boundary of every object as unknown: a zone of the object's own size is not a zone
        ring = gt_with(boxes('a', 10, 40), {'a': meta(first=10, last=40)})
        ring['dontcare'] = {str(f): [[0, 0, 22, 22]] for f in range(10, 41)}
        self.assertEqual(event_eval.score(row(), ring, [], 16)['events'][0]['tier'], 'required')

    def test_object_outside_the_roi_for_the_whole_window_is_not_required(self):
        import numpy as np
        roi = np.ones((100, 100), bool)
        roi[:, :50] = False                                                  # the object (x 0..20) is outside
        gt = gt_with(boxes('a', 10, 40), {'a': meta(first=10, last=40)})
        self.assertEqual(event_eval.score(row(), gt, [], 16, roi)['events'][0]['tier'], event_eval.DONTCARE_ZONE)
        inside = gt_with(boxes('a', 10, 40, x=60), {'a': meta(first=10, last=40)})
        self.assertEqual(event_eval.score(row(), inside, [], 16, roi)['events'][0]['tier'], 'required')

    def test_an_alert_box_counts_for_every_required_object_it_covers(self):
        objects = {str(f): [[0, 0, 20, 20, 'a'], [40, 0, 60, 20, 'b'], [100, 0, 120, 20, 'c']] for f in range(10, 40)}
        gt = gt_with(objects, {k: meta(first=10, last=39) for k in 'abc'})
        # covers a fully, b's centre (50, 10) is inside, c is untouched
        result = event_eval.score(row(), gt, [(15, 1, (0, 0, 55, 20))], 0)
        detected = {e['id']: e['detected'] for e in result['events']}
        self.assertEqual(detected, {'a': True, 'b': True, 'c': False})
        self.assertEqual(result['false_alarms'], 0)
        # b overlaps the box with IoU < 0.1 and its centre outside: not credited
        thin = event_eval.score(row(), gt, [(15, 1, (0, 0, 42, 20))], 0)
        self.assertEqual({e['id']: e['detected'] for e in thin['events']}, {'a': True, 'b': False, 'c': False})

    def test_histogram_percentile(self):
        hist = event_eval.merge_histograms([event_eval.histogram([1.0] * 94 + [50.0] * 6)])
        self.assertAlmostEqual(event_eval.percentile(hist, 95), 50.05, places=2)


def summary(misses=0, desired=0, fa=0.0, dup=0.0, tta=500.0, total=50, hours=1.0):
    return {'misses_group': misses, 'required_total': total, 'desired_weighted': desired, 'fa_per_hour': fa,
            'hours': hours, 'duplicates_per_event': dup, 'tta_ms_p90': tta}


class RuleTests(WatchdogTestCase):
    def test_hard_speed_limit_discards(self):
        fast, slow = Option('fast', summary(misses=3), 39.0), Option('slow', summary(misses=0), 41.0)
        self.assertIs(event_rule.best([fast, slow], 'gsoc'), fast)
        self.assertIs(event_rule.best([Option('s', summary(), 49.9)], 'subsense').name, 's')
        self.assertIsNone(event_rule.best([Option('s', summary(), 50.1)], 'subsense'))

    def test_lexicographic_with_tolerances(self):
        a = Option('a', summary(misses=1, desired=2, fa=10.0))
        b = Option('b', summary(misses=0, desired=2, fa=20.0))        # 1 miss = tolerance -> tie, FA decides
        self.assertIs(event_rule.best([a, b], 'gsoc'), a)
        c = Option('c', summary(misses=3, fa=0.0))
        self.assertIs(event_rule.best([a, c], 'gsoc'), a)              # 2 misses beyond tolerance
        d = Option('d', summary(misses=1, desired=4, fa=30.0))
        self.assertIs(event_rule.best([a, d], 'gsoc'), d)              # birds before false alarms
        e = Option('e', summary(misses=1, desired=2, fa=10.0, dup=0.5))
        self.assertIs(event_rule.best([e, a], 'gsoc'), a)

    def test_gsoc_prefers_30_ms_on_a_full_tie(self):
        a, b = Option('a', summary(), 35.0), Option('b', summary(), 29.0)
        self.assertIs(event_rule.best([a, b], 'gsoc'), b)

    def test_beam_drop_needs_both_splits(self):
        tune = {'x': summary(misses=0), 'y': summary(misses=5)}
        self.assertEqual(event_rule.drop_beyond(tune, {'x': summary(misses=0), 'y': summary(misses=5)}), {'y'})
        self.assertEqual(event_rule.drop_beyond(tune, {'x': summary(misses=0), 'y': summary(misses=1)}), set())

    def test_improves_needs_a_difference_beyond_tolerance(self):
        self.assertFalse(run_stage45.improves(summary(misses=1), summary(misses=2)))
        self.assertTrue(run_stage45.improves(summary(misses=0), summary(misses=2)))
        self.assertTrue(run_stage45.improves(summary(fa=1.0), summary(fa=5.0)))
        self.assertFalse(run_stage45.improves(summary(), summary()))


class OrchestratorPartsTests(WatchdogTestCase):
    def runner(self, folder):
        return run_stage45.Runner(workers=1, run_dir=Path(folder) / 'run', results=Path(folder) / 'results',
                                  presets=Path(folder) / 'presets')

    def test_window_pair_and_morphology_copies(self):
        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            config = {'name': 'c', 'member': 'search', 'params': {'morph_open_size': 3, 'morph_close_size': 9}}
            changed = r.set_axis(config, 'morph_open_size', 5)
            self.assertEqual(changed['params']['morph_open_size'], 5)
            self.assertEqual(changed['params']['morph_close_size'], 9)
            self.assertNotIn('subsense_morph_open_size', changed['params'])
            window = r.set_axis(changed, 'tracker_stat_window', (4, 16))
            settings = run_stage45.settings_for('gsoc', window['params'])
            self.assertEqual((settings['tracker_stat_window_min'], settings['tracker_stat_window_max']), (4, 16))
            self.assertFalse(settings['exposure_guard_enabled'])
            self.assertEqual(r.axis_value(window, 'tracker_stat_window'), (4, 16))
            self.assertEqual(window['name'], 'c|morph_open_size=5|tracker_stat_window=[4, 16]')

    def test_edge_out_of_range_is_flagged_without_evaluation(self):
        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            config = {'name': 'c', 'member': 'search', 'params': {'alert_cooldown_s': 0.0, 'alert_dedup_iou': 0.3}}
            chosen, flags = r.extend_edges('gsoc', 'day', config, run_stage45.ALERT_AXES, run_stage45.Deadline(60))
            self.assertIs(chosen, config)
            self.assertEqual(flags, [{'config': 'c', 'axis': 'alert_cooldown_s', 'value': 0.0, 'side': 'low',
                                      'extended': 'outside the parameter range'}])

    def test_store_resumes_and_skips_damaged_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'r.jsonl'
            store = run_stage45.Store(path)
            store.add({'type': 'clip', 'key': 'k', 'split': 'tune', 'clip': 'a', 'result': {'x': 1}})
            store.add({'type': 'p95', 'key': 'k', 'p95': 12.5})
            with path.open('a', encoding='utf-8') as stream:
                stream.write('{"type": "clip", "key"')                # a crash mid-write
            with self.assertLogs('stage45', 'WARNING'):
                again = run_stage45.Store(path)
            self.assertEqual((again.clips[('k', 'tune', 'a')], again.p95['k']), ({'x': 1}, 12.5))
            first = again.started()
            self.assertEqual(run_stage45.Store(path).started(), first)       # the budget clock survives a restart

    def test_pre_optimization_reference_uses_the_current_key(self):
        settings = run_stage45.settings_for('subsense', run_stage45.pre_optimization('subsense'))
        values = json.loads(run_stage45.PRE_OPTIMIZATION.read_text(encoding='utf-8'))
        self.assertEqual(settings['min_area_px'], values['min_area'])        # eval clips are not downscaled
        self.assertEqual(settings['blob_merge_distance'], values['blob_merge_distance'])

    def test_pre_optimization_baseline_is_evaluated_per_algorithm(self):
        # pre_optimization.json has no algorithm key: a SuBSENSE baseline result must not be reused for GSOC
        clip = row(clip='a.mp4', eval_last=5, frames=5)
        calls = []

        def fake_task(task):
            calls.append(task[1])
            result = event_eval.score(clip, gt_with({}, {}), [], 16)
            result.update(track_hist=event_eval.histogram([1.0]), frame_hist=event_eval.histogram([1.0]),
                          frames=5, seconds=0.0)
            return [(key, result) for key, _ in task[6]]

        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            r.rows = lambda split, preset: [clip]
            with mock.patch.object(run_stage45, '_task', fake_task):
                for algorithm in ('subsense', 'gsoc', 'subsense'):
                    reference = r.reference_config(algorithm)
                    self.assertIn(run_stage45.config_key(reference),
                                  r.evaluate(algorithm, [reference], 'tune', 'day'))
        self.assertEqual(calls, ['subsense', 'gsoc'])

    def test_candidate_preset_keeps_app_values_of_evaluation_only_switches(self):
        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            chosen = {'name': 'f', 'member': 'search', 'params': {'morph_open_size': 5, 'tracker_type': 'ocsort'}}
            record = {'final': {'p95_ms': 30.0}}
            r.write_candidate('gsoc', 'day', chosen, record)
            from tools.presets import read_preset
            values, meta = read_preset(Path(folder) / 'presets' / 'candidate_gsoc_day.json')
            reference = json.loads(run_stage45.PRE_OPTIMIZATION.read_text(encoding='utf-8'))
            for key in ('corruption_filter_enabled', 'exposure_guard_enabled', 'wind_stabilization'):
                self.assertEqual(values[key], reference[key], key)
                self.assertNotIn(key, record['changed_vs_pre_optimization'])
            self.assertEqual((values['morph_open_size'], values['tracker_type']), (5, 'ocsort'))
            self.assertIn('min_area_px', values)
            self.assertFalse(meta['evaluated_with']['exposure_guard_enabled'])

    def test_a_change_over_the_hard_speed_limit_is_reverted(self):
        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            old = {'name': 'a', 'member': 'search', 'params': {'tracker_type': 'simple'}}
            new = r.set_axis(old, 'tracker_t_stat_min', 3.0)
            r.store.add({'type': 'p95', 'key': run_stage45.config_key(new), 'p95': 40.5})   # measured, cached
            log = []
            self.assertIs(r.within_limit('gsoc', 'day', new, old, 'confirmation', log), old)
            self.assertIn('reverted', log[0])
            self.assertIs(r.within_limit('subsense', 'day', new, old, 'confirmation', []), new)

    def test_credentials_are_masked_in_the_log(self):
        record = logging.LogRecord('stage45', logging.INFO, __file__, 1, 'open %s', ('rtsp://u:p@cam/1',), None)
        run_stage45.MaskCredentials().filter(record)
        self.assertEqual(record.getMessage(), 'open rtsp://***@cam/1')

    def test_crash_in_one_step_is_recorded_and_returns_none(self):
        with tempfile.TemporaryDirectory() as folder:
            r = self.runner(folder)
            record = {}

            def boom():
                raise ValueError('x')
            with self.assertLogs('stage45', 'ERROR'):
                self.assertIsNone(r.guard(record, 'stage 4', boom))
            self.assertEqual(record['crashes'], [{'step': 'stage 4', 'error': "ValueError('x')"}])

    def test_report_lists_every_requested_column(self):
        record = {'final': {'name': 'f', 'p95_ms': 45.0, 'budget_ms': 50.0},
                  'metrics': {'tune': summary()}, 'log': ['reduced'], 'fallback': True}
        text = run_stage45.report({'combos': {'subsense_night': record}})
        for needle in ('miss strict', 'miss group', 'miss short', 'appr. birds', 'FA/h', 'dup/event', 'TTA p90',
                       'remaining 5.0 ms', 'FALLBACK', 'note: reduced'):
            self.assertIn(needle, text)



class MaskGroundTruthTests(WatchdogTestCase):
    def test_outside_roi_region_becomes_a_pixel_roi_not_a_frame_wide_box(self):
        import numpy as np
        from tools.opt.object_masks import DONTCARE, MaskWriter
        with tempfile.TemporaryDirectory() as folder:
            writer = MaskWriter((60, 80))
            label = writer.label('s1', {'tier': 'required', 'kind': 'person', 'class': 'person'})
            for frame in range(1, 41):
                labels = np.zeros((60, 80), np.uint8)
                labels[:, 60:] = DONTCARE                  # outside the ROI on every frame
                labels[0:20, 0:60] = DONTCARE if frame == 5 else 0      # an unknown-motion zone on frame 5
                labels[30:50, frame:frame + 10] = label
                writer.add(frame, labels)
            writer.save(Path(folder) / 'c.masks.npz')
            r = row(masks='c.masks.npz', eval_last=40)
            gt = event_eval.mask_gt(r, folder, Path(folder) / 'cache')
            roi = event_eval.gt_roi(gt)
            self.assertEqual((bool(roi[10, 10]), bool(roi[10, 70])), (True, False))
            self.assertEqual(gt['dontcare'], {'5': [[0, 0, 60, 20]]})
            alerts = [(10, 1, (0, 0, 10, 10)), (11, 2, (62, 0, 78, 10)), (5, 3, (0, 0, 10, 10)),
                      (12, 4, (12, 30, 22, 50))]
            result = event_eval.score(r, gt, alerts, 16, roi)
            self.assertEqual((result['false_alarms'], result['ignored'], result['events'][0]['alert']), (1, 2, 12))
            again = event_eval.mask_gt(r, folder, Path(folder) / 'cache')       # from the cache
            self.assertTrue((event_eval.gt_roi(again) == roi).all())


if __name__ == '__main__':
    unittest.main()
