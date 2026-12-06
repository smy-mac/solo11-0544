import json
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from rubber_dam import handoff, simulation
from rubber_dam.exercises import Interrupted
from rubber_dam.model import Rejected
from rubber_dam.storage import connect

ROOT = Path(__file__).resolve().parents[1]


def req(scene, tick, version, key, **actions):
    return dict(scene=scene, tick=tick, version=version, key=key, **actions)


def four_tick_start(db, scene='g1'):
    simulation.start(db, dict(scene=scene, mode='joint', ticks=4, U=8, D=0,
                              gas={'A': 6, 'B': 6}, limits={'A': 20, 'B': 20}))


class HandoffTestBase(unittest.TestCase):
    transfer = handoff.IMMEDIATE

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'handoff.sqlite'

    def reject(self, code, call, *args, **kwargs):
        with self.assertRaises(Rejected) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def form(self, db, source='g1', row_id='ho-1', version=1, successor='g2', **kw):
        payload = dict(scene=source, id=row_id, version=version, successor=successor)
        if self.transfer == handoff.FIRST_TICK:
            payload['transfer'] = handoff.FIRST_TICK
        payload.update(kw)
        return handoff.handoff(db, payload)


class ImmediateAuthorityTests(HandoffTestBase):
    """默认办账规则：凭当前版本先正式交权，接班组独占下一拍。"""

    def test_form_contents_and_remaining_ticks(self):
        with connect(self.path) as db:
            four_tick_start(db)
            t1 = simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.assertEqual((t1['river']['flows']['A']['flow'], t1['river']['flows']['B']['flow']),
                             ('4/1', '4/1'))
            receipt = self.form(db)
            self.assertEqual((receipt['source'], receipt['version'], receipt['successor'],
                              receipt['state'], receipt['transfer'], receipt['remaining']),
                             ('g1', 1, 'g2', 'EFFECTIVE', 'IMMEDIATE', 3))
            self.assertEqual(receipt['base_tick'], 1)
            cfg = simulation.show(db, 'g2')['config']
            self.assertEqual((cfg['ticks'], cfg['base_tick'], cfg['handoff']), (3, 1, 'ho-1'))
            # 接班账从本地版本 0、本地拍号 0 开始
            shown = simulation.show(db, 'g2')
            self.assertEqual((shown['version'], shown['tick']), (0, 0))

    def test_due_valve_rejects_first_report_without_processing_water(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            self.reject('VENT_PENDING', simulation.step, db, req('g2', 1, 0, 'bad', valves={'A': 'HOLD'}))
            facts = simulation.show(db, 'g2')['facts']
            # 水批仍在途、阀令仍待办，没有任何接班账实绩
            self.assertTrue(all(b['arrived'] is None for b in facts['water_batches'].values()))
            self.assertEqual(facts['valve_orders']['vent:1:A']['state'], 'PENDING')
            self.assertEqual(simulation.show(db, 'g2')['version'], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM events WHERE scene=?', ('g2',)).fetchone()[0], 0)

    def test_predecessor_new_key_rejected_but_retry_returns_receipt(self):
        with connect(self.path) as db:
            four_tick_start(db)
            t1 = simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            # 原班换新键推进第 2 拍：正式交权后拒绝
            self.reject('HANDOFF_CLOSED', simulation.step, db, req('g1', 2, 1, 'grab', inflow=6))
            # 原班重试已提交报送：取回原回执
            self.assertEqual(simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'})), t1)
            # 同键换载荷仍是键冲突
            self.reject('KEY_CONFLICT', simulation.step, db,
                        req('g1', 1, 0, 't1', valves={'A': 'HOLD'}))
            # 接班组还能按原单重报并办成
            first = simulation.step(db, req('g2', 1, 0, 'go', inflow=6))
            self.assertEqual(first['reason'], 'COMMITTED')
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 2)

    def test_only_one_legal_next_tick_under_concurrency(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
        barrier = threading.Barrier(2, timeout=5)

        def write(kind):
            with connect(self.path) as db:
                barrier.wait()
                try:
                    if kind == 'old':
                        simulation.step(db, req('g1', 2, 1, 'grab', inflow=6))
                    else:
                        simulation.step(db, req('g2', 1, 0, 'take', inflow=6))
                except Rejected as exc:
                    return exc.code
                return 'COMMITTED'

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(write, ['old', 'new']))
        self.assertEqual(outcomes, ['COMMITTED', 'HANDOFF_CLOSED'])
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 2)
            self.assertTrue(simulation.audit(db, 'g1')['ok'])
            self.assertTrue(simulation.audit(db, 'g2')['ok'])


class FirstTickAuthorityTests(HandoffTestBase):
    """备选办账规则：先登记交班单，交权与接班组第一笔合法实报一起提交。"""
    transfer = handoff.FIRST_TICK

    def test_registration_keeps_authority_with_predecessor(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            receipt = self.form(db)
            self.assertEqual((receipt['state'], receipt['authority']), ('REGISTERED', 'g1'))
            self.assertIsNone(db.execute("SELECT 1 FROM scenarios WHERE scene='g2'").fetchone())
            # 接班组报错不建账、不生效
            self.reject('VENT_PENDING', simulation.step, db, req('g2', 1, 0, 'bad', valves={'A': 'HOLD'}))
            self.assertIsNone(db.execute("SELECT 1 FROM scenarios WHERE scene='g2'").fetchone())
            self.assertEqual(db.execute('SELECT state FROM handoffs').fetchone()[0], 'REGISTERED')

    def test_predecessor_grabs_tick_then_form_expires(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            grab = simulation.step(db, req('g1', 2, 1, 'grab', inflow=6))
            self.assertEqual(grab['tick'], 2)
            self.assertEqual(db.execute('SELECT state FROM handoffs').fetchone()[0], 'EXPIRED')
            # 接班组按旧单报必须退回
            self.reject('HANDOFF_EXPIRED', simulation.step, db, req('g2', 1, 0, 'late', inflow=6))
            # 旧单过期后原班可继续，也能重新领单
            simulation.step(db, req('g1', 3, 2, 't3'))
            new_form = self.form(db, row_id='ho-2', version=3, successor='g2b')
            self.assertEqual(new_form['state'], 'REGISTERED')

    def test_activation_is_atomic_with_first_legal_report(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            first = simulation.step(db, req('g2', 1, 0, 'go', inflow=6))
            self.assertEqual(first['activated_handoff'], 'ho-1')
            self.assertEqual(db.execute('SELECT state FROM handoffs').fetchone()[0], 'EFFECTIVE')
            # 生效后原班被拒，重放首拍取回原回执
            self.reject('HANDOFF_CLOSED', simulation.step, db, req('g1', 2, 1, 'late'))
            self.assertEqual(simulation.step(db, req('g2', 1, 0, 'go', inflow=6)), first)
            self.assertTrue(simulation.audit(db, 'g1')['ok'])
            self.assertTrue(simulation.audit(db, 'g2')['ok'])

    def test_concurrent_first_reports_have_unique_owner(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
        barrier = threading.Barrier(2, timeout=5)

        def write(kind):
            with connect(self.path) as db:
                barrier.wait()
                try:
                    if kind == 'old':
                        simulation.step(db, req('g1', 2, 1, 'grab', inflow=6))
                    else:
                        simulation.step(db, req('g2', 1, 0, 'take', inflow=6))
                except Rejected as exc:
                    return kind, exc.code
                return kind, 'COMMITTED'

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = dict(pool.map(lambda k: write(k), ['old', 'new']))
        self.assertEqual(sorted(outcomes.values()).count('COMMITTED'), 1)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 2)
            state = db.execute('SELECT state FROM handoffs').fetchone()[0]
            if outcomes['old'] == 'COMMITTED':
                self.assertEqual((state, outcomes['new']), ('EXPIRED', 'HANDOFF_EXPIRED'))
            else:
                self.assertEqual((state, outcomes['old']), ('EFFECTIVE', 'HANDOFF_CLOSED'))
                self.assertTrue(simulation.audit(db, 'g2')['ok'])
            self.assertTrue(simulation.audit(db, 'g1')['ok'])


class ContinuationNumbersTests(HandoffTestBase):
    """题面续做数值：两次交班、重开重送、累计账与连续演练拍号。"""

    def build_second_crew(self, db):
        four_tick_start(db)
        simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
        self.form(db)
        first = simulation.step(db, req('g2', 1, 0, 'h1', inflow=6))
        return first

    def test_successor_first_tick_settles_in_transit_and_due_order(self):
        with connect(self.path) as db:
            first = self.build_second_crew(db)
            rv, air_a = first['river'], first['air']['A']
            self.assertEqual(first['exercise_tick'], 2)
            self.assertEqual((rv['arrived'], rv['d'], rv['u']), ('8/1', '2/1', '3/1'))
            self.assertEqual((air_a['gas']['vented'], air_a['bag']['n'], air_a['bag']['height']),
                             ('3/1', '3/1', '1/1'))
            self.assertEqual((rv['flows']['A']['flow'], rv['flows']['B']['flow']), ('1/1', '2/1'))
            facts = simulation.show(db, 'g2')['facts']
            self.assertEqual(facts['water_batches']['water:1:A']['arrived'], 2)
            self.assertEqual(facts['valve_orders']['vent:1:A']['state'], 'APPLIED')

    def test_reopen_replay_and_second_handoff_to_third_crew(self):
        first_payload = req('g2', 1, 0, 'h1', inflow=6)
        with connect(self.path) as db:
            first = self.build_second_crew(db)
        # 关账重开，重送首拍取回同一回执
        with connect(self.path) as db:
            self.assertEqual(simulation.step(db, first_payload), first)
            self.form(db, source='g2', row_id='ho-2', version=1, successor='g3')
            third = simulation.step(db, req('g3', 1, 0, 'k1'))
        with connect(self.path) as db:
            rv, air_a = third['river'], third['air']['A']
            self.assertEqual(third['exercise_tick'], 3)
            # 只收到第二组发出的 3 立方米，原班两笔 4 立方米不重复交付
            self.assertEqual(rv['arrived'], '3/1')
            self.assertEqual((rv['d'], rv['u']), ('9/4', '3/2'))
            self.assertEqual(air_a['bag']['n'], '0/1')
            self.assertEqual((rv['end_u'], rv['end_d'], rv['total_out']), ('3/1', '27/4', '17/4'))
            facts = simulation.show(db, 'g3')['facts']
            arrivals = [b['arrived'] for b in facts['water_batches'].values()]
            self.assertEqual(arrivals.count(2), 2)  # 原班两笔只在第 2 拍交付一次
            self.assertEqual(sorted(id_ for id_, b in facts['water_batches'].items() if b['arrived'] == 3),
                             ['water:2:A', 'water:2:B'])
            for scene in ('g1', 'g2', 'g3'):
                self.assertTrue(simulation.audit(db, scene)['ok'], scene)
                for version in range(simulation.show(db, scene)['version'] + 1):
                    self.assertTrue(simulation.audit(db, scene, version)['ok'], (scene, version))

    def test_identity_rows_coexist_under_same_local_tick_and_key(self):
        with connect(self.path) as db:
            self.build_second_crew(db)
            # 两本账都有本地第 1 拍，同号事实行按账隔离共存
            self.assertEqual(db.execute("SELECT count(DISTINCT scene) FROM gas_ledger WHERE id='gas:1:A'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(DISTINCT scene) FROM station_ledger WHERE id='station:1'").fetchone()[0], 2)
        with connect(self.path) as db:
            # 同名报送键在两本账内各自独立，不被另一班同号分录盖掉
            r1 = simulation.step(db, req('g2', 2, 1, 'shared', inflow=0))
            self.form(db, source='g2', row_id='ho-2', version=2, successor='g3')
            r2 = simulation.step(db, req('g3', 1, 0, 'shared'))
            self.assertNotEqual(r1['scene'], r2['scene'])
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE key='shared'").fetchone()[0], 2)
            self.assertTrue(simulation.audit(db, 'g3')['ok'])


class ScriptedFourTickTests(HandoffTestBase):
    """题面四拍联合账剧本：两种交接办法在同一抢报序列下的分叉。"""

    def script(self, db, transfer):
        four_tick_start(db)
        # 原班第 1 拍：只报 A 排气，留两笔各 4 立方米在途水，A 阀令未生效
        t1 = simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
        self.assertEqual((t1['river']['flows']['A']['batch'], t1['river']['flows']['B']['batch']),
                         ('water:1:A', 'water:1:B'))
        self.assertEqual(simulation.show(db, 'g1')['facts']['valve_orders']['vent:1:A']['state'], 'PENDING')
        payload = dict(scene='g1', id='ho-1', version=1, successor='g2')
        if transfer == handoff.FIRST_TICK:
            payload['transfer'] = handoff.FIRST_TICK
        handoff.handoff(db, payload)
        # 接班首笔显式 HOLD：到期阀令拒收，水批阀令均未处理
        self.reject('VENT_PENDING', simulation.step, db, req('g2', 1, 0, 'hold', valves={'A': 'HOLD'}))

        def grab():
            return simulation.step(db, req('g1', 2, 1, 'grab', inflow=6))
        return grab

    def test_immediate_rejects_predecessor_grab_and_successor_keeps_form(self):
        with connect(self.path) as db:
            grab = self.script(db, handoff.IMMEDIATE)
            self.reject('HANDOFF_CLOSED', grab)
            # 接班组按原单重报合法首拍，独占第 2 拍实绩
            first = simulation.step(db, req('g2', 1, 0, 'go', inflow=6))
            self.assertEqual(first['exercise_tick'], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 2)
            self.assertTrue(simulation.audit(db, 'g1')['ok'])
            self.assertTrue(simulation.audit(db, 'g2')['ok'])

    def test_first_tick_accepts_predecessor_grab_and_rejects_stale_form(self):
        with connect(self.path) as db:
            grab = self.script(db, handoff.FIRST_TICK)
            committed = grab()
            self.assertEqual(committed['tick'], 2)
            self.assertEqual(db.execute('SELECT state FROM handoffs').fetchone()[0], 'EXPIRED')
            # 接班组再按旧单报必须退回，全场只有一份第 2 拍实绩
            self.reject('HANDOFF_EXPIRED', simulation.step, db, req('g2', 1, 0, 'late', inflow=6))
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 2)
            self.assertTrue(simulation.audit(db, 'g1')['ok'])


class InterruptionTests(HandoffTestBase):
    @staticmethod
    def interrupt(point):
        if point == 'before_river':
            raise Interrupted(point)

    def test_no_half_tick_after_interrupt_for_both_transfers(self):
        for transfer in (handoff.IMMEDIATE, handoff.FIRST_TICK):
            with self.subTest(transfer=transfer):
                with TemporaryDirectory() as directory:
                    path = Path(directory) / 'int.sqlite'
                    with connect(path) as db:
                        four_tick_start(db)
                        simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
                        payload = dict(scene='g1', id='h-1', version=1, successor='g2')
                        if transfer == handoff.FIRST_TICK:
                            payload['transfer'] = handoff.FIRST_TICK
                        handoff.handoff(db, payload)
                        first = req('g2', 1, 0, 'first', inflow=6)
                        with self.assertRaises(Interrupted):
                            simulation.step(db, first, fault=self.interrupt)
                    with connect(path) as db:
                        form_state = db.execute('SELECT state FROM handoffs').fetchone()[0]
                        if transfer == handoff.IMMEDIATE:
                            self.assertEqual(form_state, 'EFFECTIVE')
                            self.assertEqual(simulation.show(db, 'g2')['version'], 0)
                        else:
                            self.assertEqual(form_state, 'REGISTERED')
                            self.assertIsNone(db.execute("SELECT 1 FROM scenarios WHERE scene='g2'").fetchone())
                        # 接班账自身版本 1 无任何事实，不存在半拍实绩
                        if transfer == handoff.IMMEDIATE:
                            for table in ('gas_ledger', 'station_ledger', 'water_batches', 'valve_orders'):
                                own = db.execute(f'SELECT count(*) FROM {table} WHERE scene=? AND version=1',
                                                 ('g2',)).fetchone()[0]
                                self.assertEqual(own, 0, table)
                        done = simulation.step(db, first)
                        self.assertEqual((done['river']['arrived'], done['river']['d']), ('8/1', '2/1'))
                        self.assertEqual(simulation.step(db, first), done)
                        self.assertTrue(simulation.audit(db, 'g1')['ok'])
                        self.assertTrue(simulation.audit(db, 'g2', 0)['ok'])
                        self.assertTrue(simulation.audit(db, 'g2')['ok'])


class AuditAndRulesTests(HandoffTestBase):
    def test_audit_version_zero_for_both_ledgers(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            self.assertTrue(simulation.audit(db, 'g2', 0)['ok'])
            self.assertTrue(simulation.audit(db, 'g1', 1)['ok'])
            simulation.step(db, req('g2', 1, 0, 'h1', inflow=6))
            # 历史版本视角：原账交班点在途/待办，接班账沿原身份可查交付执行
            at_one = simulation.audit(db, 'g1', 1)
            self.assertTrue(all(b['arrived'] is None for b in at_one['water_batches'].values()))

    def test_audit_detects_opening_state_and_handoff_tampering(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
        with connect(self.path) as db:
            row = db.execute("SELECT data FROM bags WHERE scene='g2' AND id='A'").fetchone()
            data = json.loads(row[0])
            data['n'] = '1/1'
            db.execute("UPDATE bags SET data=? WHERE scene='g2' AND id='A'",
                       (json.dumps(data, sort_keys=True, separators=(',', ':')),))
            report = simulation.audit(db, 'g2', 0)
            self.assertFalse(report['ok'])
            self.assertTrue(any(d['entity'] == 'bags' and d['id'] == 'A' for d in report['differences']))
            db.execute("UPDATE handoffs SET state='EXPIRED' WHERE id='ho-1'")
            report = simulation.audit(db, 'g2', 0)
            self.assertTrue(any(d['entity'] == 'handoffs' for d in report['differences']))

    def test_handoff_validation_rules(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.reject('VERSION_CONFLICT', handoff.handoff, db,
                        dict(scene='g1', id='bad', version=0, successor='g2'))
            self.reject('SCENE_NOT_FOUND', handoff.handoff, db,
                        dict(scene='nope', id='bad', version=0, successor='g2'))
            self.reject('INVALID_INPUT', handoff.handoff, db,
                        dict(scene='g1', id='same', version=1, successor='g1'))
            self.reject('INVALID_INPUT', handoff.handoff, db,
                        dict(scene='g1', id='bad', version=1, successor='g2', transfer='OTHER'))
            self.form(db)
            self.reject('HANDOFF_DUPLICATE', handoff.handoff, db,
                        dict(scene='g1', id='ho-2', version=1, successor='g3'))
            # 非 joint 场景不能交班
            simulation.start(db, dict(scene='air1', mode='air', ticks=2))
            self.reject('MODE_MISMATCH', handoff.handoff, db,
                        dict(scene='air1', id='x', version=0, successor='air2'))
            # 拍数用尽不能交班
            simulation.start(db, dict(scene='done', mode='joint', ticks=1, U=2))
            simulation.step(db, req('done', 1, 0, 'x'))
            self.reject('SCENE_COMPLETE', handoff.handoff, db,
                        dict(scene='done', id='z', version=1, successor='nx'))

    def test_handoff_show_tracing_and_point_in_time_views(self):
        with connect(self.path) as db:
            four_tick_start(db)
            simulation.step(db, req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
            self.form(db)
            before = handoff.handoff_show(db, 'g1')['handoffs'][0]
            self.assertEqual(before['snapshot'],
                             dict(in_transit=['water:1:A', 'water:1:B'], pending_orders=['vent:1:A']))
            simulation.step(db, req('g2', 1, 0, 'h1', inflow=6))
            shown = handoff.handoff_show(db, 'g2')
            self.assertEqual(shown['authority'], 'g2')
            item = shown['handoffs'][0]
            self.assertEqual(item['delivered'], {'water:1:A': 2, 'water:1:B': 2})
            self.assertEqual(item['applied_orders'], {'vent:1:A': 'APPLIED'})
            self.assertEqual((item['successor_base_tick'], item['successor_tick']), (1, 1))
            # 原账历史视图停在交班点
            old = simulation.show(db, 'g1')
            self.assertTrue(all(b['arrived'] is None for b in old['facts']['water_batches'].values()))
            self.assertEqual(old['facts']['valve_orders']['vent:1:A']['state'], 'PENDING')

    def test_legacy_scene_keeps_original_entry_points(self):
        with connect(self.path) as db:
            # 没有交班的场景行为与基线完全一致
            simulation.start(db, dict(scene='plain', mode='joint', ticks=2, U=4))
            r = simulation.step(db, req('plain', 1, 0, 't1'))
            self.assertNotIn('exercise_tick', r)
            self.assertNotIn('handoff', r)
            self.assertTrue(simulation.audit(db, 'plain')['ok'])

    def test_cli_handoff_entries(self):
        def cli(args, obj=None, expected=0):
            command = [sys.executable or str(Path('/proc/self/exe').resolve()), '-B', '-m', 'rubber_dam',
                       '--db', str(self.path), *args]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                    input=json.dumps(obj) if obj is not None else None, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            return json.loads(result.stderr if expected else result.stdout)

        cli(['init', '-'], dict(scene='g1', mode='joint', ticks=4, U=8,
                                gas={'A': 6, 'B': 6}, limits={'A': 20, 'B': 20}))
        cli(['step', '-'], req('g1', 1, 0, 't1', valves={'A': 'VENT'}))
        form = cli(['handoff', 'step', '-'], dict(scene='g1', id='ho-1', version=1, successor='g2'))
        self.assertEqual(form['state'], 'EFFECTIVE')
        first = cli(['step', '-'], req('g2', 1, 0, 'h1', inflow=6))
        self.assertEqual((first['exercise_tick'], first['river']['d']), (2, '2/1'))
        self.assertTrue(cli(['audit', 'g2', '--version', '0'])['ok'])
        shown = cli(['handoff', 'show', 'g1'])
        self.assertEqual(shown['handoffs'][0]['delivered']['water:1:A'], 2)


if __name__ == '__main__':
    unittest.main()
