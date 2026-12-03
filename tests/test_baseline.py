import json
import sqlite3
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from rubber_dam import air, anchors, river, simulation
from rubber_dam.exercises import (Interrupted, delayed_vent, event, independent_air,
                                  independent_anchors, independent_river, reset, seal,
                                  staggered_collapse, torn_bag)
from rubber_dam.model import Rejected
from rubber_dam.storage import connect

ROOT = Path(__file__).resolve().parents[1]


class Baseline(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'exercise.sqlite'

    def reject(self, code, call, *args, **kwargs):
        with self.assertRaises(Rejected) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_repository_imports(self):
        for module in (air, river, anchors):
            actual = Path(module.__file__).resolve()
            print(actual, flush=True)
            self.assertEqual(actual.parent, ROOT / 'rubber_dam')

    def test_delayed_vent_and_arrival(self):
        delayed_vent(self.path)

    def test_torn_bag_peak_and_repair(self):
        torn_bag(self.path)

    def test_staggered_collapse_and_interruption(self):
        staggered_collapse(self.path)

    def test_air_independent(self):
        independent_air(self.path)

    def test_river_independent(self):
        independent_river(self.path)

    def test_anchors_independent(self):
        independent_anchors(self.path)

    def test_commit_without_receipt_and_conflict_precedence(self):
        request = event('r', 1, heights={'A': 0, 'B': 0})

        def lose_receipt(point):
            if point == 'after_commit':
                raise Interrupted(point)

        with connect(self.path) as db:
            simulation.start(db, dict(scene='r', mode='river', ticks=2, U=2))
            with self.assertRaises(Interrupted):
                simulation.step(db, request, 'river', fault=lose_receipt)
        with connect(self.path) as db:
            equivalent = dict(request, inflow=0, heights={'A': '0/2', 'B': '0/5'})
            replay = simulation.step(db, equivalent, 'river')
            self.assertEqual(replay['river']['sent'], '2/1')
            self.reject('KEY_CONFLICT', simulation.step, db, dict(request, inflow=1), 'river')
            self.reject('VERSION_CONFLICT', simulation.step, db, dict(request, key='different'), 'river')
            self.reject('TICK_ORDER', simulation.step, db, dict(request, key='different', version=1), 'river')
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], 1)
            batches = simulation.audit(db, 'r')['water_batches']
            self.assertEqual([b['arrived'] for b in batches.values()], [None, None])

    def test_two_connections_compete_for_same_version(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='a', mode='air', ticks=2, gas={'A': 0}))
        barrier = threading.Barrier(2, timeout=5)

        def write(key):
            with connect(self.path) as db:
                barrier.wait()
                try:
                    result = simulation.step(db, dict(event('a', 1, valves={'A': 'FILL'}), key=key), 'air')
                except Rejected as exc:
                    return exc.code
                return result['reason']

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(write, ['left', 'right']), ['COMMITTED', 'VERSION_CONFLICT'])
        with connect(self.path) as db:
            show = simulation.show(db, 'a')
            self.assertEqual((show['version'], show['facts']['bags']['A']['n']), (1, '3/1'))
            self.assertEqual(len(show['facts']['gas_ledger']), 2)

    def test_validation_limits_and_mode_isolation(self):
        with connect(self.path) as db:
            self.reject('INVALID_INPUT', simulation.start, db, dict(scene='bad', mode='joint', ticks=121))
            self.reject('INVALID_INPUT', simulation.start, db, dict(scene='bad', mode='air', ticks=1, U=0))
            simulation.start(db, dict(scene='a', mode='anchors', ticks=1))
            self.reject('MODE_MISMATCH', simulation.step, db, event('a', 1))
            base = event('a', 1, heights={'A': 0, 'B': 0}, u=12100, d='1/1000')
            for changes in ({'u': True}, {'d': '1/1001'}, {'u': 12101}, {'u': '1/0'}, {'odd': 1},
                            {'heights': {'A': 0, 'B': 0, 'C': 0}}):
                self.reject('INVALID_INPUT', simulation.step, db, dict(base, **changes), 'anchors')
            self.assertEqual(simulation.show(db, 'a')['version'], 0)
            self.assertEqual(simulation.step(db, base, 'anchors')['anchors']['delta'], '12099999/1000')
            self.reject('SCENE_COMPLETE', simulation.step, db, dict(base, key='t2', tick=2, version=1), 'anchors')

    def test_collapse_cancels_pending_then_reset_clears_tear(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='j', mode='joint', ticks=4, U=6, limits={'A': 6}))
            t1 = simulation.step(db, event('j', 1, tear='A', valves={'A': 'VENT'}))
            self.assertEqual(t1['anchors']['selected'], 'A')
            self.assertEqual(t1['air']['A']['gas']['cancelled_order'], 'vent:1:A')
            self.assertEqual(t1['air']['A']['bag']['condition'], 'TORN')
            self.reject('STALE_WITNESS', simulation.step, db, event('j', 2, reset=reset()))
            valid = dict(reset(), seal_generation=1)
            self.reject('ACTION_CONFLICT', simulation.step, db, event('j', 2, reset=valid, valves={'A': 'FILL'}))
            self.reject('WITNESS_USED', simulation.step, db, event('j', 2, reset=dict(valid, seal_witness='anchor-A')))
            r = simulation.step(db, event('j', 2, reset=valid))
            self.assertEqual((r['air']['A']['bag']['condition'], r['air']['A']['bag']['n']), ('INTACT', '0/1'))
            facts = simulation.show(db, 'j')['facts']
            self.assertEqual(facts['valve_orders']['vent:1:A']['state'], 'CANCELLED')
            self.assertEqual(len(facts['repair_witnesses']), 2)

    def test_torn_fill_and_reused_seal(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='a', mode='air', ticks=6, gas={'A': 0}))
            r = simulation.step(db, event('a', 1, tear='A', valves={'A': 'FILL'}), 'air')['air']['A']
            self.assertEqual((r['gas']['filled'], r['gas']['leaked'], r['bag']['n']), ('3/1', '3/1', '0/1'))
            self.reject('REPAIR_VALVE', simulation.step, db, event('a', 2, repair=seal()), 'air')
            self.reject('ALREADY_TORN', simulation.step, db, event('a', 2, tear='A'), 'air')
            simulation.step(db, event('a', 2, valves={'A': 'HOLD'}), 'air')
            simulation.step(db, event('a', 3, repair=seal()), 'air')
            simulation.step(db, event('a', 4, tear='A'), 'air')
            self.reject('WITNESS_USED', simulation.step, db, event('a', 5, repair=seal(2)), 'air')
            self.assertEqual(simulation.show(db, 'a')['version'], 4)
            simulation.step(db, event('a', 5, repair=seal(2, 'second')), 'air')

    def test_reset_full_height_strict_limit(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='a', mode='anchors', ticks=2, limits={'A': 4}))
            heights = {'A': 2, 'B': 0}
            simulation.step(db, event('a', 1, u=1, d=0, heights=heights), 'anchors')
            req = event('a', 2, u=1, d=0, heights=heights, reset=reset(joint=False))
            self.reject('RESET_HEAD', simulation.step, db, req, 'anchors')
            simulation.step(db, dict(req, u='999/1000'), 'anchors')

    def test_audit_historical_version_and_named_difference(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='r', mode='river', ticks=2, U=6))
            for t in (1, 2):
                simulation.step(db, event('r', t, heights={'A': 1, 'B': 1}), 'river')
            self.assertEqual(simulation.audit(db, 'r', 0)['reaches']['D']['peak'], None)
            self.assertIsNone(simulation.audit(db, 'r', 1)['water_batches']['water:1:A']['arrived'])
            self.assertEqual(simulation.audit(db, 'r', 2)['water_batches']['water:1:A']['arrived'], 2)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE events SET request='{}'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE scenarios SET config='{}'")
            db.execute("UPDATE station_ledger SET data='{}' WHERE version=2")
            self.assertTrue(simulation.audit(db, 'r', 1)['ok'])
            audit = simulation.audit(db, 'r', 2)
            self.assertFalse(audit['ok'])
            self.assertEqual(audit['differences'][0]['id'], 'station:2')

    def test_full_duration_and_first_peak_tie(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='long', mode='river', ticks=120))
            for tick in range(1, 121):
                result = simulation.step(db, event('long', tick, heights={'A': 0, 'B': 0}), 'river')
            self.assertEqual((result['version'], result['river']['peak'], result['river']['peak_tick']), (120, '0/1', 1))
            self.assertEqual(len(simulation.show(db, 'long')['facts']['station_ledger']), 120)
            self.assertTrue(simulation.audit(db, 'long', 119)['ok'])

    def test_joint_repair_frozen_head_rejects_without_spending_witness(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='j', mode='joint', ticks=2))
            simulation.step(db, event('j', 1, tear='A'))
            req = event('j', 2, repair=seal())
            self.reject('REPAIR_HEAD', simulation.step, db, dict(req, inflow=3))
            before = simulation.show(db, 'j')
            self.assertEqual(before['version'], 1)
            self.assertEqual(before['facts']['repair_witnesses'], {})
            repaired = simulation.step(db, dict(req, inflow=2))
            self.assertEqual(repaired['anchors']['delta'], '1/1')
            self.assertEqual(repaired['air']['A']['bag']['n'], '3/1')

    def test_schema_version(self):
        with connect(self.path) as db:
            db.execute('PRAGMA user_version=99')
        with self.assertRaisesRegex(Rejected, 'SCHEMA_VERSION'):
            with connect(self.path):
                self.fail('opened incompatible schema')

    def test_cli_public_entries(self):
        def cli(args, obj=None, expected=0):
            command = [sys.executable or str(Path("/proc/self/exe").resolve()), '-B', '-m', 'rubber_dam', '--db', str(self.path), *args]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                    input=json.dumps(obj) if obj is not None else None, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            return json.loads(result.stderr if expected else result.stdout)

        for mode in ('joint', 'air', 'river', 'anchors'):
            self.assertEqual(cli(['init', '-'], dict(scene=mode, mode=mode, ticks=1))['tick'], 0)
            args = [] if mode == 'joint' else [mode]
            payload = event(mode, 1)
            if mode in ('river', 'anchors'):
                payload['heights'] = {'A': 1, 'B': 1}
            if mode == 'anchors':
                payload.update(u=0, d=0)
            self.assertEqual(cli([*args, 'step', '-'], payload)['version'], 1)
            self.assertEqual(cli([*args, 'show', mode])['tick'], 1)
            self.assertTrue(cli(['audit', mode, '--version', '1'])['ok'])
        self.assertEqual(cli(['air', 'show', 'joint'])['version'], 1)
        self.assertEqual(cli(['river', 'step', '-'], event('joint', 1, heights={'A': 1, 'B': 1}), 2)['error'], 'MODE_MISMATCH')
        self.assertEqual(cli(['show', 'absent'], expected=2)['error'], 'SCENE_NOT_FOUND')


if __name__ == '__main__':
    unittest.main()
