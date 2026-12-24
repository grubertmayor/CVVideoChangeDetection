"""S12 N1: tools/sim/fit_link.py: link numbers from ride records and journals."""
import datetime
import json
import os
import random
import tempfile

from tests import WatchdogTestCase

BASE = datetime.datetime(2026, 12, 20, 16, 0, 0)


def record(seconds=120.0, silences=(), rx=3.0, armed=True, rtt=lambda t: 120.0):
    """Rows every 50 ms; `silences` [(start, length)] where nothing arrives (silence_ms grows, rx 0)."""
    rows, t, last_rx = [], 0.0, 0.0
    while t < seconds:
        cut = next(((s, d) for s, d in silences if s <= t < s + d), None)
        if cut is None:
            last_rx = t
        rows.append({'t': round(t, 3), 'link': 'CONNECTED', 'rtt_ms': rtt(t),
                     'silence_ms': round((t - last_rx) * 1000.0 + 10.0), 'rx': 0.0 if cut else rx, 'tx': 2.0,
                     'armed': armed, 'sending': armed})
        t += 0.05
    return rows


def journal(*items):
    """[(wall time, source, text)]: the first entry is the teleop start (t = 0)."""
    return [(BASE, 'link', "Зв'язок: DISCONNECTED → CONNECTING")] + [
        (BASE + datetime.timedelta(seconds=t), source, text) for t, source, text in items]


class FitLinkTests(WatchdogTestCase):
    def test_silences_are_the_peaks_of_the_silence_column(self):
        from tools.sim import fit_link
        out = fit_link.silences(record(60.0, silences=[(10.0, 1.2), (30.0, 14.0)]))
        self.assertEqual(len(out), 2)
        self.assertAlmostEqual(out[0][0], 10.0, delta=0.1)
        self.assertAlmostEqual(out[0][1], 1.2, delta=0.1)
        self.assertAlmostEqual(out[1][1], 14.0, delta=0.1)

    def test_radio_failsafe_marks_an_outage_both_ways(self):
        from tools.sim import fit_link
        rows = record(60.0, silences=[(10.0, 3.0), (30.0, 2.0)])
        entries = journal((13.5, 'autopilot', 'Radio Failsafe Cleared'))
        result = fit_link.analyse(rows, entries, 'synthetic')
        kinds = {round(o['start_s']): o['kind'] for o in result['outages']}
        self.assertEqual(kinds, {10: 'outage_both', 30: 'outage_no_failsafe'})
        not_driving = fit_link.analyse(record(60.0, silences=[(30.0, 2.0)], armed=False), entries, 'idle')
        self.assertEqual(not_driving['outages'][0]['kind'], 'outage_unknown')

    def test_a_journal_alone_gives_the_outages_from_lost(self):
        from tools.sim import fit_link
        entries = journal((20.0, 'link', "Зв'язок: DEGRADED → LOST"), (31.0, 'link', "Зв'язок: LOST → DEGRADED"),
                          (31.2, 'autopilot', 'Radio Failsafe Cleared'))
        result = fit_link.analyse([], entries, 'journal-only')
        self.assertEqual(result['outages'], [{'start_s': 17.0, 'length_s': 14.0, 'kind': 'outage_both'}])

    def test_the_15_s_test_finds_a_real_period_and_no_false_one(self):
        from tools.sim import fit_link
        periodic = [400.0 if int(t) % 15 == 0 else 120.0 for t in range(600)]
        self.assertTrue(fit_link.periodicity(periodic, 1.0)['repeats'])
        rng = random.Random(3)
        noise = [120.0 + rng.gauss(0, 30) for _ in range(600)]
        self.assertFalse(fit_link.periodicity(noise, 1.0)['repeats'])
        clustered = [15.0 * k + 2.0 for k in range(20)]
        self.assertLess(fit_link.rayleigh(clustered)[1], 0.01)
        spread = [rng.uniform(0, 60) for _ in range(40)]
        self.assertGreater(fit_link.rayleigh(spread)[1], 0.01)

    def test_the_usual_rate_follows_the_loss_the_journal_stated(self):
        from tools.sim import fit_link
        rates = {float(t): 27.0 for t in range(60)}
        usual, how = fit_link.usual_rate(rates, [(30.0, 0.10), (50.0, 0.10)])
        self.assertEqual(how, 'journal')
        self.assertAlmostEqual(usual, 30.0, places=6)
        windows = fit_link.loss_windows(rates, usual)
        self.assertAlmostEqual(windows[10][1], 0.10, places=6)

    def test_the_trace_holds_only_time_rtt_loss_and_episode(self):
        from tools.sim import fit_link
        rows = record(40.0, silences=[(10.0, 6.0)], rtt=lambda t: 300.0 if 20 <= t < 22 else 120.0)
        entries = journal((16.5, 'autopilot', 'Radio Failsafe Cleared'),
                          (1.0, 'link', 'Немає HEARTBEAT від робота на 10.20.30.40:14550 (UDP)'))
        result = fit_link.analyse(rows, entries, 'synthetic')
        trace = result.pop('_trace')
        outage = [s for s in trace if s[4] == 'outage_both']
        self.assertEqual(len(outage), 1)                       # one segment, not split per second
        self.assertAlmostEqual(outage[0][1], 6.0, delta=0.1)
        self.assertIn('spike', {s[4] for s in trace})
        self.assertAlmostEqual(sum(s[1] for s in trace), rows[-1]['t'] - rows[0]['t'], delta=0.01)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'trace.csv')
            fit_link.write_trace(path, trace)
            with open(path, encoding='utf-8') as f:
                text = f.read()
            self.assertEqual(text.splitlines()[0], 't_s,dur_s,rtt_ms,loss,episode')
            self.assertEqual(len(fit_link.read_trace(path)), len(trace))
        everything = text + json.dumps(result, ensure_ascii=False) + '\n'.join(fit_link.report(result))
        self.assertNotIn('10.20.30.40', everything)
        self.assertNotIn('14550', everything)


class VideoRefitTests(WatchdogTestCase):
    """S12 N4: one video_link_check --json from the robot settles whether video packets are lost as often as MAVLink
    messages: fit_link turns it into the --loss-scale of the video link."""

    def test_the_video_loss_against_the_rides_mavlink_loss_gives_the_scale(self):
        from tools.sim import fit_link
        video = {'transport': 'udp', 'logs': {'rtp_missed': 50, 'rtp_late': 3},
                 'packets': {'bytes': 950 * 1400}, 'frames': {'freezes': 2, 'longest_freeze_s': 6.5, 'frozen_s': 9.0}}
        out = fit_link.video_refit(video, mavlink_loss=0.15)
        self.assertAlmostEqual(out['rtp_loss'], 0.05, places=3)
        self.assertAlmostEqual(out['loss_scale'], 0.33, places=2)
        self.assertEqual(out['freezes'], 2)
        self.assertEqual(out['longest_freeze_s'], 6.5)
        self.assertEqual(out['rtp_late'], 3)

    def test_the_command_line_reads_the_video_json_next_to_the_journal(self):
        from tools.sim import fit_link
        folder = tempfile.mkdtemp()
        jpath = os.path.join(folder, 'j.jsonl')
        with open(jpath, 'w', encoding='utf-8') as f:
            for t, text in ((0, "Зв'язок: DISCONNECTED → CONNECTING"), (20, 'Зв\'язок поганий: HEARTBEAT 1.7 с тому, втрати 12 %'),
                            (40, 'Зв\'язок поганий: HEARTBEAT 1.7 с тому, втрати 12 %')):
                f.write(json.dumps({'time': (BASE + datetime.timedelta(seconds=t)).isoformat(), 'source': 'link',
                                    'text': text}, ensure_ascii=False) + '\n')
        vpath = os.path.join(folder, 'v.json')
        with open(vpath, 'w', encoding='utf-8') as f:
            json.dump({'logs': {'rtp_missed': 40}, 'packets': {'bytes': 960 * 1400}, 'frames': {}}, f)
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(fit_link.main(['--journal', jpath, '--video-json', vpath]), 0)
        text = buf.getvalue()
        self.assertIn('--loss-scale 0.33', text)
