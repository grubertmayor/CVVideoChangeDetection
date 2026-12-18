"""S6.10.6: «Готовність до поїздки»: a line per check with ✓ / ⚠ / ✗, on connect, at the first ARM and on R."""
import dataclasses
import json
import os
import time
from unittest import mock

from tests import WatchdogTestCase
from tests import robot_param_sets as sets
from tests.test_robot_link import wait_for


def good_facts(**changes):
    from robot import link_loss_audit as loss_audit
    from robot import vehicle_config as vc
    from robot.readiness import Facts
    from robot.tailscale import TailscalePath
    from tests.test_stand_check import direct_mapping
    audit = loss_audit.audit_config(vc.VehicleConfig('k', 'ArduRover', sets.scaled2(mask=5), (),
                                                     vc.classify(sets.scaled2(mask=5))))
    facts = Facts(link_state='CONNECTED', rtt_p95_s=0.035, loss=0.0, method='rc_override',
                  mapping=dataclasses.replace(direct_mapping(), verified=True, source='stand_test'), audit=audit,
                  battery_level='ok', battery_text='12.10 V, 80 %', receiver='немає (RC_CHANNELS: 0 каналів)',
                  receiver_count=0, joystick=True, joystick_name='TX12', tailscale=TailscalePath('direct', 35.0))
    return dataclasses.replace(facts, **changes)


def wg(state, age):
    from robot.tunnel import TunnelPath
    return TunnelPath('wireguard', state, handshake_age_s=age)


class ReadinessTest(WatchdogTestCase):
    def marks(self, facts):
        from robot.readiness import readiness
        return {line.name: (line.mark, line.text) for line in readiness(facts)}

    def test_user_functions_line(self):
        """S8.4: «додаткові функції: N налаштовано, M не перевірено» (unverified: a warning, not a block)."""
        from robot.readiness import OK, WARN
        self.assertEqual(self.marks(good_facts(aux=(2, 1)))['додаткові функції'],
                         (WARN, '2 налаштовано, 1 не перевірено: pixi run robot_aux <робот> check НАЗВА'))
        self.assertEqual(self.marks(good_facts(aux=(2, 0)))['додаткові функції'],
                         (OK, '2 налаштовано, 0 не перевірено'))
        self.assertEqual(self.marks(good_facts(aux=(0, 0)))['додаткові функції'][0], OK)

    def test_all_good(self):
        from robot.readiness import OK, readiness, text_lines
        lines = readiness(good_facts())
        self.assertEqual([x.name for x in lines], ['зв’язок', 'спосіб керування', 'мапінг RC', 'обрив зв’язку',
                                                   'батарея', 'радіоприймач', 'інша програма керування', 'пульт',
                                                   'тунель', 'додаткові функції', 'стік → мотор'])   # S8.4, S7 V1, S7 C4
        self.assertEqual({x.mark for x in lines}, {OK}, [str(x) for x in lines])
        text = text_lines(lines)
        self.assertEqual(text[0], 'Готовність до поїздки (усе гаразд):')
        self.assertIn('  ✓ зв’язок: CONNECTED, RTT p95 35 мс, втрати 0.0 %', text)
        self.assertIn('  ✓ тунель: Tailscale, TS direct 35 ms', text)

    def test_each_problem_has_a_reason(self):
        from robot import link_loss_audit as loss_audit
        from robot import vehicle_config as vc
        from robot.readiness import BAD, WARN, text_lines, readiness
        from robot.tailscale import TailscalePath
        from tests.test_stand_check import direct_mapping
        from robot.mapping_transfer import copied
        critical = loss_audit.audit_config(vc.VehicleConfig('k', 'ArduRover', sets.passthrough2(), (),
                                                            vc.classify(sets.passthrough2())))
        cases = [
            (dict(link_state='LOST'), 'зв’язок', BAD, 'LOST'),
            (dict(link_state='DEGRADED'), 'зв’язок', WARN, 'нестабільний'),
            (dict(rtt_p95_s=0.45), 'зв’язок', WARN, 'RTT p95 450 мс'),
            (dict(loss=0.12), 'зв’язок', WARN, 'втрати 12.0 %'),
            (dict(method='wait', plan_why='читаю конфігурацію робота'), 'спосіб керування', WARN, 'читаю'),
            (dict(method='blocked', plan_why='перевірка на підставці'), 'спосіб керування', BAD, 'підставці'),
            (dict(mapping=None), 'мапінг RC', BAD, 'немає'),
            (dict(mapping=copied(direct_mapping(), 'robot1')), 'мапінг RC', WARN,          # S8.0: ARM allowed
             'скопійовано з robot1, не перевірено) — дуже рекомендовано robot_setup <робот> --check'),
            (dict(audit=critical), 'обрив зв’язку', BAD, 'P у teleop або pixi run robot_audit'),
            (dict(audit=None), 'обрив зв’язку', WARN, 'ще не готовий'),
            (dict(battery_level='low', battery_text='БАТАРЕЯ НИЗЬКА: 10.35 В'), 'батарея', WARN, 'НИЗЬКА'),
            (dict(battery_level='critical', battery_text='КРИТИЧНА'), 'батарея', BAD, 'КРИТИЧНА'),
            (dict(battery_level=None, battery_text=None), 'батарея', WARN, 'немає даних'),
            (dict(receiver='є (16 каналів у RC_CHANNELS)', receiver_count=16), 'радіоприймач', WARN, 'в центрі'),
            (dict(receiver=None, receiver_count=None), 'радіоприймач', WARN, 'невідомо'),
            (dict(foreign=((255, 190, 'RC_CHANNELS_OVERRIDE'),)), 'інша програма керування', BAD,
             'sysid 255 compid 190 (RC_CHANNELS_OVERRIDE)'),
            (dict(joystick=False), 'пульт', BAD, 'не підключено'),
            (dict(arm_switch=True), 'пульт', WARN, 'SF у положенні ARM'),
            (dict(arm_needs_reset=True), 'пульт', WARN, 'спершу DISARM'),
            (dict(sticks_centred=False), 'пульт', WARN, 'стіки не в центрі'),
            (dict(tailscale=TailscalePath('relay', 120.0, region='fra')), 'тунель', WARN, 'ретранслятор DERP'),
            (dict(tailscale=TailscalePath('relay', 120.0, region='fra')), 'тунель', WARN, 'weak_link_setup.md'),
            (dict(tailscale=TailscalePath('no_reply')), 'тунель', BAD, 'немає відповіді'),
            (dict(tailscale=None), 'тунель', 'OK', 'не визначено / не перевіряється'),
            # S7 V1: any tunnel, not only Tailscale
            (dict(tailscale=None, tunnel=wg('ok', 35)), 'тунель', 'OK', 'WireGuard, handshake 35 с тому'),
            (dict(tailscale=None, tunnel=wg('stale', 400)), 'тунель', WARN, 'тунель не оновлюється'),
        ]
        for changes, name, mark, reason in cases:
            got_mark, text = self.marks(good_facts(**changes))[name]
            if mark != 'OK':
                self.assertEqual(got_mark, mark, (changes, text))
            self.assertIn(reason, text, changes)
        lines = readiness(good_facts(joystick=False, loss=0.2))
        self.assertEqual(text_lines(lines)[0], 'Готовність до поїздки (проблем 1, попереджень 1):')

    def test_arm_refused_and_ack_needed_show(self):
        from robot.readiness import BAD, WARN
        mark, text = self.marks(good_facts(arm_refused='uid плати не прочитано'))['спосіб керування']
        self.assertEqual(mark, BAD)
        self.assertIn('ARM заборонено: uid плати не прочитано', text)
        mark, text = self.marks(good_facts(ack_needed='підтвердіть примусовий ARM'))['спосіб керування']
        self.assertEqual((mark, text), (WARN, 'RC override — підтвердіть примусовий ARM'))

    def test_foreign_controllers_age_out(self):
        import types
        from unittest import mock
        from robot.link import MavLink
        from robot.settings import LinkSettings
        link = MavLink(LinkSettings(transport='udp_client', host='127.0.0.1', port=14550))
        with mock.patch('robot.link.time.perf_counter', return_value=100.0):
            link._note_foreign_control((7, 190), 'RC_CHANNELS_OVERRIDE', 'x')
            link._note_foreign_control((255, 25), 'RC_CHANNELS_OVERRIDE', 'x')      # ours: never
        with mock.patch('robot.link.time.perf_counter', return_value=120.0):
            self.assertEqual(link.foreign_controllers(30.0), ((7, 190, 'RC_CHANNELS_OVERRIDE'),))
        with mock.patch('robot.link.time.perf_counter', return_value=140.0):
            self.assertEqual(link.foreign_controllers(30.0), ())                  # closed since: not a problem
            self.assertEqual(len(link.foreign_controllers()), 1)

    def test_manual_control_robot(self):
        from robot.readiness import OK
        marks = self.marks(good_facts(method='manual_control', mapping=None))
        self.assertEqual(marks['мапінг RC'], (OK, 'не потрібен (функції ровера)'))
        self.assertEqual(marks['спосіб керування'][0], OK)


def accept_risk(rig, keys):
    """The critical-audit question comes first; a console without cursor moves holds other lines until it closes.
    S8.0: then the program's channel guess asks for «так» (no stored mapping on fake_robot)."""
    assert wait_for(lambda: 'Введіть «так» і Enter (Esc — скасувати)' in rig.text(), 20), rig.text()
    for ch in 'так\r':
        keys.script.append((0.0, ch))
    assert wait_for(lambda: 'вгадано програмою' in rig.text(), 20), rig.text()
    for ch in 'так\r':
        keys.script.append((0.0, ch))


class TeleopReadinessTest(WatchdogTestCase):
    def test_on_connect_journaled_once_and_on_r(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self, '--outputs', 'passthrough', '--no-receiver')
        keys = ScriptedKeys([])
        journal = os.path.join(rig.folder, 'j.jsonl')
        thread, result = rig.run(keys, '--no-tailscale', '--journal', journal)
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        accept_risk(rig, keys)
        self.assertTrue(wait_for(lambda: 'Готовність до поїздки' in rig.text(), 20), rig.text())
        time.sleep(0.5)
        self.assertEqual(rig.text().count('Готовність до поїздки'), 1)     # the journal entry is not shown twice
        text = rig.text()
        for name in ('зв’язок: CONNECTED', 'спосіб керування', 'мапінг RC', 'обрив зв’язку: КРИТИЧНО', 'батарея',
                     'радіоприймач', 'інша програма керування: не видно', 'пульт', 'тунель'):
            self.assertIn(name, text)
        self.assertIn('R = готовність', text)
        self.assertIn('✓ радіоприймач: немає (RC_CHANNELS: 0 каналів)', text)      # RC_CHANNELS awaited
        self.assertTrue(wait_for(lambda: 'радіоприймач' in rig.text(), 5))
        keys.script.append((0.0, 'к'))                       # the Cyrillic layout
        self.assertTrue(wait_for(lambda: rig.text().count('Готовність до поїздки') == 2, 5), rig.text()[-2000:])
        from tests.test_teleop_tool import ARM, GUID
        rig.fake.set_axis(GUID, ARM, 1.0)                    # SF: the first ARM of the run shows it again
        self.assertTrue(wait_for(lambda: 'перше ARM у цьому сеансі' in rig.text(), 5), rig.text()[-2000:])
        self.assertTrue(wait_for(lambda: rig.text().count('Готовність до поїздки') == 3, 5))
        rig.fake.set_axis(GUID, ARM, -1.0)
        time.sleep(0.3)
        rig.fake.set_axis(GUID, ARM, 1.0)                    # the second ARM: not again
        time.sleep(1.0)
        self.assertEqual(rig.text().count('Готовність до поїздки'), 3)
        keys.script.append((0.0, 'q'))
        thread.join(15)
        with open(journal, encoding='utf-8') as f:
            entries = [json.loads(line) for line in f if line.strip()]
        ready = [e for e in entries if 'Готовність до поїздки' in e.get('text', '')]
        self.assertEqual(len(ready), 1, ready)                # journaled once
        self.assertIn('✗ обрив зв’язку: КРИТИЧНО (ризик підтверджено)', ready[0]['text'])

    def test_an_error_on_r_keeps_the_keys(self):
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        rig = ToolRig(self, '--outputs', 'passthrough')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--no-tailscale')
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        accept_risk(rig, keys)
        self.assertTrue(wait_for(lambda: 'Готовність до поїздки' in rig.text(), 20), rig.text())
        with mock.patch('robot.readiness.readiness', side_effect=RuntimeError('тест')):
            keys.script.append((0.0, 'r'))
            self.assertTrue(wait_for(lambda: 'готовність не показано: тест' in rig.text(), 5))
        keys.script.append((0.0, ' '))
        self.assertTrue(wait_for(lambda: 'Space: СТОП' in rig.text(), 5))       # the keys thread is alive

    def test_facts_are_reusable(self):
        from robot.readiness import Facts
        from tests.test_teleop_tool import ScriptedKeys, ToolRig
        from tools import teleop
        tools = []

        class Recorded(teleop.TeleopTool):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                tools.append(self)
        patcher = mock.patch.object(teleop, 'TeleopTool', Recorded)
        patcher.start()
        self.addCleanup(patcher.stop)
        rig = ToolRig(self, '--outputs', 'passthrough')
        keys = ScriptedKeys([])
        thread, result = rig.run(keys, '--no-tailscale')
        self.addCleanup(lambda: (keys.script.append((0.0, 'q')), thread.join(15)))
        accept_risk(rig, keys)
        self.assertTrue(wait_for(lambda: 'Готовність до поїздки' in rig.text(), 20), rig.text())
        facts = tools[0].readiness_facts()
        self.assertIsInstance(facts, Facts)
        self.assertEqual((facts.link_state, facts.method, facts.joystick), ('CONNECTED', 'rc_override', True))
        self.assertEqual(facts.receiver_count, 16)            # fake_robot with a receiver
