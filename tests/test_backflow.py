import json
import unittest
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory

from rubber_dam import simulation
from rubber_dam.exercises import event
from rubber_dam.model import Rejected
from rubber_dam.storage import TABLES, connect


class BackflowDrill(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'backflow.sqlite'

    def reject(self, code, call, *args, **kwargs):
        with self.assertRaises(Rejected) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_three_tick_drill_with_reset_rejection_and_flip(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='drill', mode='joint', ticks=3, backflow=True,
                                      limits={'A': 11, 'B': 20}))
            t1 = simulation.step(db, event('drill', 1, tailwater=11))
            anchors = t1['anchors']
            self.assertEqual((anchors['delta'], anchors['u'], anchors['d']), ('11/4', '0/1', '11/4'))
            a, b = (anchors['segments'][s] for s in ('A', 'B'))
            self.assertEqual((a['load'], a['limit'], a['utilization'], a['reason']), ('11/1', '11/1', '1/1', 'COLLAPSE'))
            self.assertEqual((b['load'], b['utilization'], b['reason'], b['height']), ('11/1', '11/20', 'WITHIN_LIMIT', '2/1'))
            self.assertEqual(anchors['selected'], 'A')
            r = t1['river']
            self.assertEqual((r['direction'], r['u'], r['d'], r['wu'], r['wd']), ('BACKFLOW', '0/1', '11/4', '0/1', '11/1'))
            self.assertEqual((r['tailwater'], r['inflow']), ('11/1', '0/1'))
            a, b = (r['flows'][s] for s in ('A', 'B'))
            self.assertEqual((a['demand'], a['coefficient'], a['reason']), ('11/2', '1/1', 'FREE'))
            self.assertEqual((b['demand'], b['coefficient'], b['reason']), ('3/2', '1/1', 'FREE'))
            self.assertEqual((r['out'], r['share'], r['sent'], r['returned']), ('11/4', '11/28', '0/1', '11/4'))
            self.assertEqual((a['flow'], a['batch'], b['flow'], b['batch']), ('121/56', 'back:1:A', '33/56', 'back:1:B'))
            self.assertEqual((r['end_u'], r['end_d']), ('0/1', '11/2'))
            facts = simulation.show(db, 'drill')['facts']
            self.assertEqual(facts['reaches']['U']['volume'], '0/1')
            batches = facts['water_batches']
            self.assertEqual(sorted(batches), ['back:1:A', 'back:1:B'])
            self.assertEqual([(b['arrived'], b['destination']) for b in batches.values()], [(None, 'U'), (None, 'U')])
            self.assertEqual(facts['overload_records']['overload:1:A']['reason'], 'COLLAPSE')
            audit = simulation.audit(db, 'drill', 1)
            self.assertTrue(audit['ok'])
            self.assertEqual([b['arrived'] for b in audit['water_batches'].values()], [None, None])

            attempt = dict(scene='drill', tick=2, version=1, key='t2-rejected', tailwater=8,
                           reset=dict(segment='A', generation=1, witness='anchor-A2',
                                      seal_generation=0, seal_witness='seal-A2'))
            self.reject('RESET_HEAD', simulation.step, db, attempt)
            state = simulation.show(db, 'drill')
            self.assertEqual((state['version'], state['tick']), (1, 1))
            self.assertEqual(state['facts']['repair_witnesses'], {})
            self.assertEqual([b['arrived'] for b in state['facts']['water_batches'].values()], [None, None])

            t2 = simulation.step(db, event('drill', 2, inflow=4))
            self.assertEqual(t2['anchors']['delta'], '2/1')
            self.assertEqual(t2['anchors']['segments']['A']['reason'], 'COLLAPSED')
            self.assertEqual(t2['air']['A']['bag']['height'], '0/1')
            r = t2['river']
            self.assertEqual(r['direction'], 'FORWARD')
            self.assertEqual((r['arrived'], r['arrived_u'], r['arrived_d']), ('11/4', '11/4', '0/1'))
            self.assertEqual((r['u'], r['d']), ('27/8', '11/8'))
            self.assertEqual((r['flows']['A']['flow'], r['flows']['B']['flow']), ('2/1', '11/4'))
            self.assertEqual((r['sent'], r['returned'], r['out']), ('19/4', '0/1', '11/8'))
            self.assertEqual((r['end_u'], r['end_d'], r['status']), ('2/1', '33/8', 'NORMAL'))
            batches = simulation.show(db, 'drill')['facts']['water_batches']
            self.assertEqual([(batches[k]['arrived'], batches[k]['destination']) for k in ('back:1:A', 'back:1:B')],
                             [(2, 'U'), (2, 'U')])
            self.assertEqual([(batches[k]['arrived'], batches[k]['destination']) for k in ('water:2:A', 'water:2:B')],
                             [(None, 'D'), (None, 'D')])

            t3 = simulation.step(db, event('drill', 3))
            r = t3['river']
            self.assertEqual((r['arrived'], r['arrived_d'], r['arrived_u']), ('19/4', '19/4', '0/1'))
            self.assertEqual((r['direction'], r['u'], r['d']), ('BACKFLOW', '1/1', '71/32'))
            self.assertEqual((r['flows']['A']['demand'], r['flows']['B']['demand']), ('39/32', '7/16'))
            self.assertEqual((r['out'], r['returned'], r['share']), ('71/32', '85/96', '85/159'))
            self.assertEqual((r['end_u'], r['end_d']), ('2/1', '277/48'))
            facts = simulation.show(db, 'drill')['facts']
            reaches = facts['reaches']
            self.assertEqual((reaches['U']['volume'], reaches['U']['total_in']), ('2/1', '4/1'))
            self.assertEqual((reaches['D']['volume'], reaches['D']['total_in'], reaches['D']['total_out']),
                             ('277/48', '11/1', '203/32'))
            self.assertEqual((reaches['D']['peak'], reaches['D']['peak_tick']), ('11/4', 1))
            transit = sum(F(b['volume']) for b in facts['water_batches'].values() if b['arrived'] is None)
            inventory = F(reaches['U']['volume']) + F(reaches['D']['volume']) + transit + F(reaches['D']['total_out'])
            external = F(reaches['U']['total_in']) + F(reaches['D']['total_in'])
            self.assertEqual((inventory, external), (external, 15))
            backs = [facts['water_batches'][k] for k in sorted(facts['water_batches']) if k.startswith('back:')]
            self.assertEqual([(b['source'], b['arrived'], b['destination']) for b in backs],
                             [(1, 2, 'U'), (1, 2, 'U'), (3, None, 'U'), (3, None, 'U')])
            audit = simulation.audit(db, 'drill', 3)
            self.assertTrue(audit['ok'])
            batches = audit['water_batches']
            self.assertEqual([(batches[k]['arrived'], batches[k]['destination']) for k in ('back:1:A', 'back:1:B')],
                             [(2, 'U'), (2, 'U')])
            self.assertEqual([(batches[k]['arrived'], batches[k]['destination']) for k in ('water:2:A', 'water:2:B')],
                             [(3, 'D'), (3, 'D')])
            self.assertEqual(simulation.step(db, event('drill', 1, tailwater=11)), t1)

    def test_projection_leaves_level_heads_next_tick(self):
        with connect(self.path) as db:
            simulation.start(db, dict(scene='even', mode='joint', ticks=2, backflow=True,
                                      limits={'A': 11, 'B': 20}))
            simulation.step(db, event('even', 1, tailwater=11))
            t2 = simulation.step(db, event('even', 2))['river']
            self.assertEqual((t2['u'], t2['d'], t2['direction'], t2['status']), ('11/8', '11/8', 'LEVEL', 'NORMAL'))
            self.assertEqual((t2['sent'], t2['returned']), ('0/1', '0/1'))
            self.assertTrue(simulation.audit(db, 'even')['ok'])

    def test_drill_is_opt_in_and_legacy_shapes_are_unchanged(self):
        with connect(self.path) as db:
            self.reject('INVALID_INPUT', simulation.start, db, dict(scene='x', mode='river', ticks=1, backflow=True))
            self.reject('INVALID_INPUT', simulation.start, db, dict(scene='x', mode='joint', ticks=1, backflow=1))
            simulation.start(db, dict(scene='plain', mode='joint', ticks=2, D=11, limits={'A': 11, 'B': 20}))
            self.reject('INVALID_INPUT', simulation.step, db, event('plain', 1, tailwater=11))
            self.reject('INVALID_INPUT', simulation.step, db, event('plain', 1, tailwater='11/2'))
            t1 = simulation.step(db, event('plain', 1))
            self.assertEqual(t1['anchors']['delta'], '0/1')
            self.assertEqual(t1['anchors']['selected'], None)
            self.assertEqual((t1['river']['sent'], t1['river']['out']), ('0/1', '11/4'))
            self.assertNotIn('direction', t1['river'])
            self.assertNotIn('tailwater', t1['river'])
            self.assertEqual(simulation.show(db, 'plain')['facts']['water_batches'], {})
            simulation.step(db, event('plain', 2))
            self.assertTrue(simulation.audit(db, 'plain')['ok'])

            simulation.start(db, dict(scene='template', mode='joint', ticks=2, D=11, limits={'A': 11}))
            legacy = dict(scene='legacy', mode='joint', ticks=2, gas={'A': 6, 'B': 6},
                          limits={'A': 11, 'B': 20}, U=0, D=11)
            db.execute('INSERT INTO scenarios VALUES (?,?,0,0)', ('legacy', json.dumps(legacy)))
            for table in TABLES:
                db.execute(f"INSERT INTO {table} SELECT 'legacy',version,id,data FROM {table} WHERE scene='template'")
            r = simulation.step(db, event('legacy', 1))['river']
            self.assertEqual((r['sent'], r['out']), ('0/1', '11/4'))
            self.assertNotIn('direction', r)
            simulation.step(db, event('legacy', 2))
            self.assertTrue(simulation.audit(db, 'legacy')['ok'])


if __name__ == '__main__':
    unittest.main()
