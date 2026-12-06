import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rubber_dam import simulation
from rubber_dam.exercises import event, reset, seal
from rubber_dam.model import Rejected
from rubber_dam.storage import connect

ROOT = Path(__file__).resolve().parents[1]

V1_TABLES = ('bags', 'valve_orders', 'gas_ledger', 'reaches', 'water_batches',
             'station_ledger', 'anchor_sections', 'overload_records', 'repair_witnesses')


def order(scene, key='open-1', version=0, inflows=(0, 4, 0), open_=(1, 2), amount=2, quota=2):
    return dict(scene=scene, key=key, version=version, inflows=list(inflows),
                open=list(open_), amount=amount, quota=quota)


def create_v1(path):
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute('CREATE TABLE scenarios (scene TEXT PRIMARY KEY, config TEXT NOT NULL,'
                   ' version INTEGER NOT NULL, tick INTEGER NOT NULL)')
        db.execute('''CREATE TABLE events (scene TEXT NOT NULL REFERENCES scenarios,
            version INTEGER NOT NULL, tick INTEGER NOT NULL, key TEXT NOT NULL,
            request TEXT NOT NULL, receipt TEXT NOT NULL,
            PRIMARY KEY (scene, version), UNIQUE (scene, key))''')
        for table in V1_TABLES:
            db.execute(f'''CREATE TABLE {table} (scene TEXT NOT NULL REFERENCES scenarios,
                version INTEGER NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY (scene, id, version))''')
        for action in ('UPDATE', 'DELETE'):
            db.execute(f'''CREATE TRIGGER immutable_events_{action.lower()} BEFORE {action} ON events
                            BEGIN SELECT RAISE(ABORT, 'immutable event'); END''')
        db.execute('''CREATE TRIGGER immutable_config BEFORE UPDATE OF config, scene ON scenarios
                      BEGIN SELECT RAISE(ABORT, 'immutable configuration'); END''')
        db.execute('''CREATE TRIGGER immutable_scene BEFORE DELETE ON scenarios
                      BEGIN SELECT RAISE(ABORT, 'immutable configuration'); END''')
        db.execute('PRAGMA user_version=1')
    finally:
        db.close()


class Bypass(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'bypass.sqlite'

    def reject(self, code, call, *args, **kwargs):
        with self.assertRaises(Rejected) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def start(self, db, scene='cls', limits=11, ticks=3, U=4, D=8):
        simulation.start(db, dict(scene=scene, mode='joint', ticks=ticks, U=U, D=D,
                                  limits={'A': limits, 'B': limits}))

    def statuses(self, db, scene, ticks):
        ledger = simulation.show(db, scene)['facts']['station_ledger']
        return [ledger[f'station:{t}']['status'] for t in ticks]

    def test_limits_11_only_second_tick(self):
        with connect(self.path) as db:
            self.start(db, limits=11)
            opened = simulation.open_bypass(db, order('cls'))
            self.assertEqual(opened['reason'], 'OPENED')
            self.assertEqual([(p['tick'], p['bypass']) for p in opened['suggestion']['plan']],
                             [(1, 0), (2, 2), (3, 0)])
            self.assertEqual(opened['suggestion']['max_load'], '10/1')
            t1 = simulation.step(db, event('cls', 1, inflow=0, bypass=0))
            self.assertNotIn('bypass', t1['river'])
            self.assertEqual(t1['bypass'], dict(state='OPEN', delivered=0, remaining=2))
            # 第 2 拍零旁排：往后再无可用窗口，拒绝且不推进、不改账、不耗窗口
            self.reject('BYPASS_INFEASIBLE', simulation.step, db, event('cls', 2, inflow=4, bypass=0))
            state = simulation.show(db, 'cls')
            self.assertEqual((state['version'], state['tick']), (1, 1))
            query = simulation.bypass_status(db, 'cls')
            self.assertEqual(query['tick'], 1)
            self.assertEqual(query['order']['remaining'], 2)
            self.assertEqual([(p['tick'], p['bypass']) for p in query['order']['suggestion']['plan']],
                             [(2, 2), (3, 0)])
            # 同一待办拍改报 2 立方米
            t2 = simulation.step(db, dict(event('cls', 2, inflow=4), key='t2b', bypass=2))
            self.assertEqual([t2['anchors']['segments'][s]['load'] for s in 'AB'], ['10/1', '10/1'])
            self.assertEqual(t2['river']['bypass'], '2/1')
            self.assertEqual(t2['river']['end_d'], '5/2')
            self.assertEqual(t2['bypass'], dict(state='OPEN', delivered=2, remaining=0))
            self.reject('KEY_CONFLICT', simulation.step, db, dict(event('cls', 2, inflow=4), key='t2b'))
            # 观察拍省略旁排，收第 2 拍发出的 8 立方米
            t3 = simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(t3['river']['arrived'], '8/1')
            self.assertEqual(t3['river']['d'], '21/8')
            self.assertNotIn('bypass', t3['river'])
            self.assertEqual(t3['bypass'], dict(state='CLOSED', delivered=2, remaining=0))
            # 结单后同号同内容重送取回原回执，不再排一次
            self.assertEqual(simulation.step(db, event('cls', 3, inflow=0)), t3)
            query = simulation.bypass_status(db, 'cls')
            self.assertEqual(query['order']['state'], 'CLOSED')
            self.assertEqual(query['order']['delivered'], 2)
            self.assertEqual(query['order']['closed_tick'], 3)
            reaches = simulation.show(db, 'cls')['facts']['reaches']['D']
            self.assertEqual(reaches['total_bypass'], '2/1')
            self.assertEqual(reaches['total_out'], '49/8')
            self.assertTrue(simulation.audit(db, 'cls')['ok'])
            self.assertTrue(simulation.audit(db, 'cls', 1)['ok'])
            self.assertTrue(simulation.audit(db, 'cls', 2)['ok'])

    def test_limits_11_first_tick_bypass_rejected(self):
        with connect(self.path) as db:
            self.start(db, limits=11)
            simulation.open_bypass(db, order('cls'))
            # 第 1 拍先排会让第 2 拍两段试算 12 kN 塌落，试算沿改变后的水头走，拒绝
            self.reject('BYPASS_INFEASIBLE', simulation.step, db, event('cls', 1, inflow=0, bypass=2))
            state = simulation.show(db, 'cls')
            self.assertEqual((state['version'], state['tick']), (0, 0))
            query = simulation.bypass_status(db, 'cls')
            self.assertEqual(query['order']['remaining'], 2)
            self.assertEqual(query['order']['prefix'], [])
            # 单据未耗窗口，照建议排法仍能走完
            simulation.step(db, event('cls', 1, inflow=0))
            simulation.step(db, event('cls', 2, inflow=4, bypass=2))
            t3 = simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(t3['bypass']['state'], 'CLOSED')
            self.assertTrue(simulation.audit(db, 'cls')['ok'])

    def test_limits_13_anchor_margin_preference(self):
        with connect(self.path) as db:
            self.start(db, limits=13)
            opened = simulation.open_bypass(db, order('cls'))
            # 默认偏好给锚固留余量：建议第 2 拍排，最高锚载 10 kN、峰值 21/8 m
            self.assertEqual([(p['tick'], p['bypass']) for p in opened['suggestion']['plan']],
                             [(1, 0), (2, 2), (3, 0)])
            self.assertEqual(opened['suggestion']['max_load'], '10/1')
            self.assertEqual(opened['suggestion']['high'], 3)
            self.assertEqual(opened['suggestion']['peak'], '21/8')
            simulation.step(db, event('cls', 1, inflow=0))
            t2 = simulation.step(db, event('cls', 2, inflow=4, bypass=2))
            self.assertEqual([t2['anchors']['segments'][s]['load'] for s in 'AB'], ['10/1', '10/1'])
            t3 = simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(t3['river']['d'], '21/8')
            facts = simulation.show(db, 'cls')['facts']
            self.assertEqual(facts['reaches']['D']['peak'], '21/8')
            self.assertEqual(self.statuses(db, 'cls', (1, 2, 3)), ['HIGH', 'HIGH', 'HIGH'])
            self.assertTrue(simulation.audit(db, 'cls')['ok'])

    def test_limits_13_alternative_first_tick(self):
        with connect(self.path) as db:
            self.start(db, limits=13)
            simulation.open_bypass(db, order('cls'))
            # 教员照实报送另一种排法：第 1 拍排，后续仍能交足并通过观察
            t1 = simulation.step(db, event('cls', 1, inflow=0, bypass=2))
            self.assertEqual(t1['river']['bypass'], '2/1')
            self.assertEqual(t1['river']['end_d'], '4/1')
            t2 = simulation.step(db, event('cls', 2, inflow=4))
            self.assertEqual(t2['river']['d'], '1/1')
            self.assertEqual(t2['river']['status'], 'NORMAL')
            self.assertEqual([t2['anchors']['segments'][s]['load'] for s in 'AB'], ['12/1', '12/1'])
            self.assertEqual(t2['river']['sent'], '8/1')
            t3 = simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(t3['river']['d'], '11/4')
            self.assertEqual(t3['bypass']['state'], 'CLOSED')
            facts = simulation.show(db, 'cls')['facts']
            self.assertEqual(facts['reaches']['D']['peak'], '11/4')
            self.assertEqual(self.statuses(db, 'cls', (1, 2, 3)), ['HIGH', 'NORMAL', 'HIGH'])
            self.assertTrue(simulation.audit(db, 'cls')['ok'])

    def test_empty_pool_in_transit_not_available(self):
        with connect(self.path) as db:
            self.start(db, scene='pool', limits=20, U=8, D=0)
            # 只开第 1 拍：发出 8 立方米全在途中，D 里没水可取
            self.reject('BYPASS_INFEASIBLE', simulation.open_bypass, db,
                        order('pool', inflows=(0, 0, 0), open_=(1,)))
            opened = simulation.open_bypass(db, order('pool', inflows=(0, 0, 0), open_=(2,)))
            self.assertEqual([(p['tick'], p['bypass']) for p in opened['suggestion']['plan']],
                             [(1, 0), (2, 2), (3, 0)])
            t1 = simulation.step(db, event('pool', 1))
            self.assertEqual(t1['river']['sent'], '8/1')
            self.assertEqual(t1['river']['end_d'], '0/1')
            t2 = simulation.step(db, event('pool', 2, bypass=2))
            self.assertEqual(t2['river']['arrived'], '8/1')
            self.assertEqual(t2['river']['out'], '2/1')
            self.assertEqual(t2['river']['bypass'], '2/1')
            self.assertEqual(t2['river']['end_d'], '4/1')
            t3 = simulation.step(db, event('pool', 3))
            self.assertEqual(t3['bypass']['state'], 'CLOSED')
            reaches = simulation.show(db, 'pool')['facts']['reaches']['D']
            self.assertEqual((reaches['total_bypass'], reaches['total_out']), ('2/1', '3/1'))
            self.assertTrue(simulation.audit(db, 'pool')['ok'])

    def test_order_locks_and_validation(self):
        with connect(self.path) as db:
            self.start(db, limits=13)
            opened = simulation.open_bypass(db, order('cls'))
            self.assertEqual(simulation.open_bypass(db, order('cls')), opened)
            self.reject('KEY_CONFLICT', simulation.open_bypass, db, order('cls', quota=4))
            self.reject('VERSION_CONFLICT', simulation.open_bypass, db, order('cls', key='o2', version=3))
            self.reject('BYPASS_ACTIVE', simulation.open_bypass, db, order('cls', key='o2'))
            # 办理期间不收新阀令、破损、修补、复位
            self.reject('BYPASS_LOCKED', simulation.step, db, event('cls', 1, inflow=0, valves={'A': 'HOLD'}))
            self.reject('BYPASS_LOCKED', simulation.step, db, event('cls', 1, inflow=0, tear='A'))
            self.reject('BYPASS_LOCKED', simulation.step, db, event('cls', 1, inflow=0, repair=seal()))
            self.reject('BYPASS_LOCKED', simulation.step, db, event('cls', 1, inflow=0, reset=reset()))
            # 入流须与申报一致
            self.reject('BYPASS_INFLOW', simulation.step, db, event('cls', 1, inflow=1))
            # 开放拍只能排固定份量或不排
            self.reject('BYPASS_AMOUNT', simulation.step, db, event('cls', 1, inflow=0, bypass=1))
            self.reject('BYPASS_AMOUNT', simulation.step, db, event('cls', 1, inflow=0, bypass=3))
            # 第 1 拍排 2 后整单交足，再排超过余量
            simulation.step(db, event('cls', 1, inflow=0, bypass=2))
            self.reject('BYPASS_QUOTA', simulation.step, db, event('cls', 2, inflow=4, bypass=2))
            simulation.step(db, event('cls', 2, inflow=4))
            t3 = simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(t3['bypass']['state'], 'CLOSED')
            self.assertTrue(simulation.audit(db, 'cls')['ok'])
            # 未开放的拍号只能不排
            self.start(db, scene='cls2', limits=13)
            simulation.open_bypass(db, order('cls2', open_=(2,)))
            self.reject('BYPASS_CLOSED_TICK', simulation.step, db, event('cls2', 1, inflow=0, bypass=2))
            self.reject('BYPASS_CLOSED_TICK', simulation.step, db, event('cls2', 1, inflow=0, bypass=1))
            simulation.step(db, event('cls2', 1, inflow=0))
            self.reject('BYPASS_AMOUNT', simulation.step, db, event('cls2', 2, inflow=4, bypass=1))
            simulation.step(db, event('cls2', 2, inflow=4, bypass=2))
            simulation.step(db, event('cls2', 3, inflow=0))
            self.assertTrue(simulation.audit(db, 'cls2')['ok'])
            # 没有旁排单的场景不得借 step 额外取水
            self.start(db, scene='plain', ticks=2)
            self.reject('BYPASS_INACTIVE', simulation.step, db, event('plain', 1, bypass=2))
            r = simulation.step(db, event('plain', 1, bypass=0))
            self.assertNotIn('bypass', r)
            self.assertNotIn('bypass', r['river'])
            self.assertTrue(simulation.audit(db, 'plain')['ok'])
            self.assertIsNone(simulation.bypass_status(db, 'plain')['order'])

    def test_open_window_and_mode_validation(self):
        with connect(self.path) as db:
            self.start(db, scene='win', ticks=2)
            self.reject('BYPASS_WINDOW', simulation.open_bypass, db, order('win', inflows=(0, 0, 0)))
            self.start(db, scene='win2', ticks=3)
            self.reject('BYPASS_WINDOW', simulation.open_bypass, db, order('win2', open_=(3,)))
            self.reject('BYPASS_WINDOW', simulation.open_bypass, db, order('win2', open_=(4,)))
            self.reject('BYPASS_INFEASIBLE', simulation.open_bypass, db, order('win2', quota=3))
            self.reject('BYPASS_INFEASIBLE', simulation.open_bypass, db, order('win2', open_=(1,), quota=4))
            for bad in (order('win2', inflows=()), order('win2', open_=(1, 1)),
                        order('win2', amount=0), order('win2', quota=0)):
                self.reject('INVALID_INPUT', simulation.open_bypass, db, bad)
            simulation.start(db, dict(scene='aironly', mode='air', ticks=3))
            self.reject('MODE_MISMATCH', simulation.open_bypass, db, order('aironly'))
            self.assertEqual(simulation.show(db, 'win2')['version'], 0)

    def test_open_requires_segments_in_service(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='col', mode='joint', ticks=5, U=6, limits={'A': 8, 'B': 10}))
            simulation.step(db, event('col', 1))
            self.assertEqual(simulation.show(db, 'col')['facts']['anchor_sections']['A']['state'], 'COLLAPSED')
            self.reject('BYPASS_ANCHOR', simulation.open_bypass, db, order('col', version=1))

    def test_steps_continue_after_close(self):
        with connect(self.path) as db:
            self.start(db, limits=13, ticks=7)
            simulation.open_bypass(db, order('cls'))
            simulation.step(db, event('cls', 1, inflow=0))
            simulation.step(db, event('cls', 2, inflow=4, bypass=2))
            simulation.step(db, event('cls', 3, inflow=0))
            # 结单后可再办一张（同时仍只办一张）
            opened = simulation.open_bypass(db, order('cls', key='open-2', version=3,
                                                      inflows=(0, 0), open_=(4,)))
            self.assertEqual((opened['first'], opened['last']), (4, 5))
            self.reject('BYPASS_ACTIVE', simulation.open_bypass, db,
                        order('cls', key='open-3', version=3, inflows=(0, 0), open_=(4,)))
            simulation.step(db, event('cls', 4, inflow=0, bypass=2))
            t5 = simulation.step(db, event('cls', 5, inflow=0))
            self.assertEqual(t5['bypass']['state'], 'CLOSED')
            # 全部结清后阀令恢复可办，旁排字段不得再取水
            t6 = simulation.step(db, event('cls', 6, inflow=0, valves={'A': 'FILL'}))
            self.assertNotIn('bypass', t6)
            self.assertEqual(t6['air']['A']['bag']['valve'], 'FILL')
            self.reject('BYPASS_INACTIVE', simulation.step, db, event('cls', 7, inflow=0, bypass=2))
            simulation.step(db, event('cls', 7, inflow=0))
            self.assertTrue(simulation.audit(db, 'cls')['ok'])

    def test_pending_vent_evolves_during_order(self):
        with connect(self.path) as db:
            self.start(db, limits=13, ticks=4)
            simulation.step(db, event('cls', 1, inflow=0, valves={'A': 'VENT'}))
            simulation.open_bypass(db, order('cls', version=1, inflows=(0, 0, 0), open_=(2, 3)))
            t2 = simulation.step(db, event('cls', 2, inflow=0, bypass=2))
            self.assertEqual(t2['air']['A']['gas']['reason'], 'VENT_APPLIED')
            self.assertEqual(t2['air']['A']['gas']['vented'], '3/1')
            self.assertEqual(t2['river']['bypass'], '2/1')
            simulation.step(db, event('cls', 3, inflow=0))
            t4 = simulation.step(db, event('cls', 4, inflow=0))
            self.assertEqual(t4['bypass']['state'], 'CLOSED')
            self.assertTrue(simulation.audit(db, 'cls')['ok'])

    def test_audit_detects_tampered_order(self):
        with connect(self.path) as db:
            self.start(db, limits=11)
            simulation.open_bypass(db, order('cls'))
            simulation.step(db, event('cls', 1, inflow=0))
            simulation.step(db, event('cls', 2, inflow=4, bypass=2))
            simulation.step(db, event('cls', 3, inflow=0))
            self.assertTrue(simulation.audit(db, 'cls')['ok'])
            db.execute("UPDATE bypass_orders SET data='{}' WHERE id='bypass' AND version=2")
            audit = simulation.audit(db, 'cls')
            self.assertFalse(audit['ok'])
            self.assertEqual(audit['differences'][0]['entity'], 'bypass_orders')

    def test_v1_database_migrates(self):
        create_v1(self.path)
        with connect(self.path) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
            self.start(db, limits=11)
            simulation.open_bypass(db, order('cls'))
            simulation.step(db, event('cls', 1, inflow=0))
            simulation.step(db, event('cls', 2, inflow=4, bypass=2))
            simulation.step(db, event('cls', 3, inflow=0))
            self.assertEqual(simulation.bypass_status(db, 'cls')['order']['state'], 'CLOSED')
            self.assertTrue(simulation.audit(db, 'cls')['ok'])
            # 旧库里的无旁排场景复算照常
            self.start(db, scene='plain', ticks=2)
            simulation.step(db, event('plain', 1))
            simulation.step(db, event('plain', 2))
            self.assertTrue(simulation.audit(db, 'plain')['ok'])

    def test_cli_bypass_entries(self):
        def cli(args, obj=None, expected=0):
            command = [sys.executable or str(Path('/proc/self/exe').resolve()),
                       '-B', '-m', 'rubber_dam', '--db', str(self.path), *args]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                    input=json.dumps(obj) if obj is not None else None, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            return json.loads(result.stderr if expected else result.stdout)

        cli(['init', '-'], dict(scene='c', mode='joint', ticks=3, U=4, D=8, limits={'A': 11, 'B': 11}))
        opened = cli(['bypass', 'open', '-'], order('c', key='o1'))
        self.assertEqual(opened['reason'], 'OPENED')
        self.assertEqual([(p['tick'], p['bypass']) for p in opened['suggestion']['plan']],
                         [(1, 0), (2, 2), (3, 0)])
        shown = cli(['bypass', 'show', 'c'])
        self.assertEqual(shown['order']['remaining'], 2)
        cli(['step', '-'], event('c', 1, inflow=0))
        rejected = cli(['step', '-'], event('c', 2, inflow=4, bypass=0), expected=2)
        self.assertEqual(rejected['error'], 'BYPASS_INFEASIBLE')
        t2 = cli(['step', '-'], dict(event('c', 2, inflow=4), key='t2b', bypass=2))
        self.assertEqual(t2['river']['bypass'], '2/1')
        cli(['step', '-'], event('c', 3, inflow=0))
        shown = cli(['bypass', 'show', 'c'])
        self.assertEqual(shown['order']['state'], 'CLOSED')
        self.assertEqual(shown['order']['delivered'], 2)
        self.assertTrue(cli(['audit', 'c'])['ok'])
        bad = cli(['bypass', 'open', '-'], order('c', key='o2', version=3), expected=2)
        self.assertEqual(bad['error'], 'BYPASS_WINDOW')


if __name__ == '__main__':
    unittest.main()
