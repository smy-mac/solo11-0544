import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rubber_dam import review, simulation
from rubber_dam.model import Rejected
from rubber_dam.storage import connect

ROOT = Path(__file__).resolve().parents[1]

BEATS = [
    dict(inflow=0, combos=[{'A': 'VENT'}, {'B': 'VENT'}, {'A': 'VENT', 'B': 'VENT'}]),
    dict(combos=[{}]),
    dict(combos=[{}]),
    dict(combos=[{}]),
]

REPORTS = {
    '00': dict(id='00', tick=1, height=dict(segment='A', value=2)),
    '01': dict(id='01', tick=4, height=dict(segment='A', value=2)),
    '02': dict(id='02', tick=4, height=dict(segment='B', value=2)),
    '03': dict(id='03', tick=2, height=dict(segment='A', value=1)),
    '04': dict(id='04', tick=2, height=dict(segment='B', value=1)),
    '05': dict(id='05', tick=3, head='1/2'),
}


def make_scene(db, scene='class', ticks=4):
    simulation.start(db, dict(scene=scene, mode='joint', ticks=ticks, U=4,
                              gas={'A': 6, 'B': 6}, limits={'A': 20, 'B': 20}))


def make_paper(db, scene='class', paper='p', version=0, beats=BEATS):
    return review.create(db, dict(scene=scene, paper=paper, version=version, beats=beats))


def claimed(entry):
    claim = entry['claim']
    if 'height' in claim:
        return claim['height']['value']
    if 'head' in claim:
        return claim['head']
    return claim['status']


class Review(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'review.sqlite'

    def reject(self, code, call, *args, **kwargs):
        with self.assertRaises(Rejected) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_pairwise_pass_witnesses_and_triple_rejection(self):
        with connect(self.path) as db:
            make_scene(db)
            make_paper(db)
            expected = [
                (['03', '04'], {'A': 'VENT', 'B': 'VENT'}, ('1/1', '1/1'), '1/1'),
                (['03', '05'], {'A': 'VENT'}, ('1/1', '2/1'), '1/2'),
                (['04', '05'], {'B': 'VENT'}, ('2/1', '1/1'), '1/2'),
            ]
            for index, (ids, combo, heights, head3) in enumerate(expected):
                receipt = review.submit(db, dict(scene='class', paper='p', key=f'pair-{index}',
                                                 reports=[REPORTS[id_] for id_ in ids]))
                self.assertEqual(receipt['kind'], 'PASS')
                self.assertEqual(receipt['witness']['combos'], [combo, {}, {}, {}])
                beats = receipt['witness']['beats']
                self.assertEqual([beat['tick'] for beat in beats], [1, 2, 3, 4])
                self.assertEqual((beats[1]['heights']['A'], beats[1]['heights']['B']), heights)
                self.assertEqual(beats[2]['d'], head3)
                for id_ in ids:
                    self.assertEqual(receipt['reports'][id_]['actual'], claimed(receipt['reports'][id_]))
            station = review.submit(db, dict(scene='class', paper='p', key='station',
                                             reports=[dict(id='s', tick=3, status='NORMAL'),
                                                      dict(id='h', tick=3, head=1)]))
            self.assertEqual(station['kind'], 'PASS')
            self.assertEqual(station['witness']['combos'][0], {'A': 'VENT', 'B': 'VENT'})
            triple = review.submit(db, dict(scene='class', paper='p', key='triple',
                                            reports=[REPORTS['03'], REPORTS['04'], REPORTS['05']]))
            self.assertEqual((triple['kind'], triple['strategy']), ('REJECTED', 'earliest'))
            self.assertEqual((triple['rejected'], triple['tick']), (['03', '04', '05'], 3))
            self.assertEqual(triple['submitted'], ['03', '04', '05'])

    def test_amendment_flow_and_real_ledger_untouched(self):
        with connect(self.path) as db:
            make_scene(db)
            make_paper(db)
            reports = [REPORTS['00'], REPORTS['03'], REPORTS['04'], REPORTS['05']]
            rejected = review.submit(db, dict(scene='class', paper='p', key='s1', reports=reports))
            self.assertEqual(rejected['rejected'], ['03', '04', '05'])
            real = simulation.step(db, dict(scene='class', key='real-1', version=0, tick=1,
                                            valves={'A': 'VENT'}))
            self.assertEqual(real['air']['A']['bag']['pending'], 'vent:1:A')
            smuggled = dict(scene='class', paper='p', key='a1', slip='s1',
                            reports=[dict(id='00', tick=1, height=dict(segment='A', value=1)),
                                     dict(id='05', tick=3, head=1)])
            self.reject('AMEND_SCOPE', review.amend, db, smuggled)
            amendment = dict(scene='class', paper='p', key='a2', slip='s1',
                             reports=[dict(id='05', tick=3, head=1)])
            passed = review.amend(db, amendment)
            self.assertEqual(passed['kind'], 'PASS')
            self.assertEqual(passed['strategy'], 'earliest')
            self.assertEqual(passed['witness']['combos'], [{'A': 'VENT', 'B': 'VENT'}, {}, {}, {}])
            self.assertEqual(passed['reports']['00']['actual'], '2/1')
            self.assertEqual(passed['reports']['05']['actual'], '1/1')
            self.assertEqual(review.amend(db, amendment), passed)
            self.assertEqual(review.submit(db, dict(scene='class', paper='p', key='s1',
                                                    reports=reports)), rejected)
            self.reject('KEY_CONFLICT', review.submit, db, dict(scene='class', paper='p', key='s1',
                                                                reports=[REPORTS['03']]))
            self.reject('SLIP_SUPERSEDED', review.amend, db, dict(scene='class', paper='p', key='a3',
                                                                  slip='s1',
                                                                  reports=[dict(id='05', tick=3, head='1/2')]))
            events = {event['key']: event for event in review.show(db, 'class')['papers']['p']['events']}
            self.assertEqual(events['s1']['receipt']['kind'], 'REJECTED')
            self.assertEqual(events['s1']['successor'], 'a2')
            self.assertEqual((events['a2']['kind'], events['a2']['slip']), ('AMEND', 's1'))
            self.assertEqual(events['a2']['receipt']['kind'], 'PASS')
            state = simulation.show(db, 'class')
            self.assertEqual((state['version'], state['tick']), (1, 1))
            orders = state['facts']['valve_orders']
            self.assertEqual(list(orders), ['vent:1:A'])
            self.assertEqual((orders['vent:1:A']['state'], orders['vent:1:A']['due']), ('PENDING', 2))
            self.assertTrue(simulation.audit(db, 'class')['ok'])

    def test_invalid_paper_when_every_combination_fails(self):
        with connect(self.path) as db:
            make_scene(db)
            beats = [BEATS[0], dict(combos=[{'A': 'HOLD', 'B': 'HOLD'}]), *BEATS[2:]]
            make_paper(db, paper='blocked', beats=beats)
            receipt = review.submit(db, dict(scene='class', paper='blocked', key='s1',
                                             reports=[REPORTS['03']]))
            self.assertEqual((receipt['kind'], receipt['reason']), ('INVALID', 'NO_LEGAL_TRAJECTORY'))
            self.assertEqual(len(receipt['failures']), 3)
            self.assertEqual([f['combos'][0] for f in receipt['failures']],
                             [{'A': 'VENT'}, {'B': 'VENT'}, {'A': 'VENT', 'B': 'VENT'}])
            for failure in receipt['failures']:
                self.assertEqual((failure['tick'], failure['code']), (2, 'VENT_PENDING'))
            self.reject('SLIP_NOT_FOUND', review.amend, db,
                        dict(scene='class', paper='blocked', key='a1', slip='s1',
                             reports=[dict(id='03', tick=2, height=dict(segment='A', value=2))]))

    def test_strategy_choice_changes_rejection_scope(self):
        with connect(self.path) as db:
            make_scene(db)
            make_paper(db)
            five = [REPORTS[id_] for id_ in ('01', '02', '03', '04', '05')]
            earliest = review.submit(db, dict(scene='class', paper='p', key='default', reports=five))
            self.assertEqual((earliest['kind'], earliest['strategy']), ('REJECTED', 'earliest'))
            self.assertEqual((earliest['rejected'], earliest['tick']), (['03', '04', '05'], 3))
            fewest = review.submit(db, dict(scene='class', paper='p', key='fewest', reports=five,
                                            strategy='fewest'))
            self.assertEqual((fewest['kind'], fewest['strategy']), ('REJECTED', 'fewest'))
            self.assertEqual(fewest['rejected'], ['01', '02'])
            self.assertNotIn('tick', fewest)
            self.reject('AMEND_SCOPE', review.amend, db,
                        dict(scene='class', paper='p', key='fix-1', slip='default',
                             reports=[dict(id='01', tick=4, height=dict(segment='A', value=0))]))
            followup = review.amend(db, dict(scene='class', paper='p', key='fix-2', slip='fewest',
                                             reports=[dict(id='01', tick=4, height=dict(segment='A', value=0)),
                                                      dict(id='02', tick=4, height=dict(segment='B', value=0))]))
            self.assertEqual((followup['kind'], followup['strategy']), ('REJECTED', 'fewest'))
            # 合并后 {01,02,05} 与 {03,04,05} 同为三条的极小冲突组，按编号排序取第一组
            self.assertEqual(followup['rejected'], ['01', '02', '05'])

    def test_trajectories_continue_from_base_version_state(self):
        with connect(self.path) as db:
            make_scene(db)
            simulation.step(db, dict(scene='class', key='t1', version=0, tick=1, valves={'A': 'VENT'}))
            simulation.step(db, dict(scene='class', key='t2', version=1, tick=2))
            make_paper(db, paper='pending', version=1, beats=[dict(combos=[{}])])
            receipt = review.submit(db, dict(scene='class', paper='pending', key='s1',
                                             reports=[dict(id='a', tick=2,
                                                           height=dict(segment='A', value=1))]))
            self.assertEqual((receipt['kind'], receipt['reports']['a']['actual']), ('PASS', '1/1'))
            make_paper(db, paper='held', version=1, beats=[dict(combos=[{'A': 'HOLD'}])])
            held = review.submit(db, dict(scene='class', paper='held', key='s2',
                                          reports=[dict(id='a', tick=2,
                                                        height=dict(segment='A', value=2))]))
            self.assertEqual((held['kind'], held['failures'][0]['code']), ('INVALID', 'VENT_PENDING'))
            make_paper(db, paper='inflight', version=2, beats=[dict(combos=[{}]), dict(combos=[{}])])
            receipt = review.submit(db, dict(scene='class', paper='inflight', key='s3',
                                             reports=[dict(id='d', tick=3, head='1/2'),
                                                      dict(id='a', tick=3,
                                                           height=dict(segment='A', value=0))]))
            self.assertEqual(receipt['kind'], 'PASS')
            self.assertEqual(receipt['witness']['beats'][0]['d'], '1/2')

    def test_old_library_database_migrates_and_runs(self):
        with connect(self.path) as db:
            make_scene(db, scene='old', ticks=2)
            simulation.step(db, dict(scene='old', key='t1', version=0, tick=1))
            db.execute('DROP TABLE review_events')
            db.execute('DROP TABLE review_papers')
            db.execute('PRAGMA user_version=1')
        with connect(self.path) as db:
            receipt = simulation.step(db, dict(scene='old', key='t2', version=1, tick=2))
            self.assertEqual(receipt['version'], 2)
            self.assertTrue(simulation.audit(db, 'old')['ok'])
            make_paper(db, scene='old', paper='p', version=0, beats=[dict(combos=[{}])])
            self.assertEqual(review.submit(db, dict(scene='old', paper='p', key='s1', reports=[]))['kind'],
                             'PASS')

    def test_paper_and_report_validation(self):
        with connect(self.path) as db:
            make_scene(db)
            simulation.start(db, dict(scene='air-only', mode='air', ticks=4))
            simulation.start(db, dict(scene='short', mode='joint', ticks=2))
            base = dict(scene='class', paper='p', version=0, beats=BEATS)
            self.reject('SCENE_NOT_FOUND', review.create, db, dict(base, scene='absent'))
            self.reject('MODE_MISMATCH', review.create, db, dict(base, scene='air-only'))
            self.reject('INVALID_INPUT', review.create, db, dict(base, version=1))
            self.reject('INVALID_INPUT', review.create, db, dict(base, beats=[]))
            self.reject('INVALID_INPUT', review.create, db, dict(base, beats=BEATS * 2))
            wide = [dict(combos=[{'A': 'HOLD'}, {'A': 'FILL'}, {'A': 'VENT'}, {'B': 'HOLD'}, {'B': 'FILL'},
                                 {'B': 'VENT'}, {'A': 'HOLD', 'B': 'HOLD'}, {'A': 'FILL', 'B': 'FILL'}, {}])]
            self.reject('INVALID_INPUT', review.create, db, dict(base, beats=wide * 2))
            self.reject('INVALID_INPUT', review.create, db, dict(base, beats=[dict(combos=[{'C': 'HOLD'}])]))
            self.reject('INVALID_INPUT', review.create, db, dict(base, beats=[dict(combos=[{'A': 'OPEN'}])]))
            self.reject('INVALID_INPUT', review.create, db,
                        dict(scene='short', paper='p', version=0, beats=BEATS[:3]))
            created = make_paper(db)
            self.assertEqual(created['kind'], 'PAPER')
            self.assertEqual(make_paper(db), created)
            self.reject('PAPER_CONFLICT', review.create, db, dict(base, beats=BEATS[:3]))
            submit = dict(scene='class', paper='p', key='k', reports=[REPORTS['03']])
            self.reject('PAPER_NOT_FOUND', review.submit, db, dict(submit, paper='absent'))
            self.reject('INVALID_INPUT', review.submit, db, dict(submit, reports=[REPORTS['03']] * 2))
            self.reject('INVALID_INPUT', review.submit, db, dict(submit, reports=[REPORTS['03']] * 11))
            self.reject('INVALID_INPUT', review.submit, db, dict(submit, strategy='closest'))
            two_claims = dict(id='x', tick=2, height=dict(segment='A', value=1), head='1/2')
            self.reject('INVALID_INPUT', review.submit, db, dict(submit, reports=[two_claims]))
            self.reject('INVALID_INPUT', review.submit, db, dict(submit, reports=[dict(id='x', tick=2)]))
            self.reject('INVALID_INPUT', review.submit, db,
                        dict(submit, reports=[dict(id='x', tick=9, head=0)]))
            self.reject('INVALID_INPUT', review.submit, db,
                        dict(submit, reports=[dict(id='x', tick=3, status='LOW')]))
            self.assertEqual(review.submit(db, dict(submit, reports=[]))['kind'], 'PASS')
            self.reject('SLIP_NOT_FOUND', review.amend, db,
                        dict(scene='class', paper='p', key='a1', slip='ghost', reports=[REPORTS['03']]))
            self.reject('SLIP_NOT_FOUND', review.amend, db,
                        dict(scene='class', paper='p', key='a2', slip='k', reports=[REPORTS['03']]))

    def test_cli_review_entries(self):
        def cli(args, obj=None, expected=0):
            command = [sys.executable or str(Path('/proc/self/exe').resolve()), '-B', '-m', 'rubber_dam',
                       '--db', str(self.path), *args]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                    input=json.dumps(obj) if obj is not None else None, check=False)
            self.assertEqual(result.returncode, expected, result.stderr)
            return json.loads(result.stderr if expected else result.stdout)

        cli(['init', '-'], dict(scene='class', mode='joint', ticks=4, U=4))
        self.assertEqual(cli(['review', 'paper', '-'],
                             dict(scene='class', paper='p', version=0, beats=BEATS))['kind'], 'PAPER')
        receipt = cli(['review', 'submit', '-'],
                      dict(scene='class', paper='p', key='s1',
                           reports=[REPORTS['03'], REPORTS['04'], REPORTS['05']]))
        self.assertEqual((receipt['kind'], receipt['rejected']), ('REJECTED', ['03', '04', '05']))
        passed = cli(['review', 'amend', '-'],
                     dict(scene='class', paper='p', key='a1', slip='s1',
                          reports=[dict(id='05', tick=3, head=1)]))
        self.assertEqual(passed['kind'], 'PASS')
        shown = cli(['review', 'show', 'class'])
        events = shown['papers']['p']['events']
        self.assertEqual([event['receipt']['kind'] for event in events], ['REJECTED', 'PASS'])
        self.assertEqual(events[0]['successor'], 'a1')
        self.assertEqual(len(cli(['review', 'show', 'class', 'p'])['papers']), 1)
        error = cli(['review', 'amend', '-'],
                    dict(scene='class', paper='p', key='a2', slip='s1',
                         reports=[dict(id='05', tick=3, head=1)]), expected=2)
        self.assertEqual(error['error'], 'SLIP_SUPERSEDED')
        self.assertTrue(cli(['audit', 'class'])['ok'])


if __name__ == '__main__':
    unittest.main()
