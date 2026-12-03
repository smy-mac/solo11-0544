from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from . import simulation
from .model import Rejected
from .storage import connect


class Interrupted(RuntimeError):
    pass


def interrupt_before_river(point):
    if point == 'before_river':
        raise Interrupted(point)


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'expected {expected!r}, got {actual!r}')


def rejected(code, call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except Rejected as exc:
        equal(exc.code, code)
    else:
        raise AssertionError(f'expected {code}')


def event(scene, tick, **actions):
    return dict(scene=scene, tick=tick, version=tick - 1, key=f't{tick}', **actions)


def seal(generation=1, witness='seal-A'):
    return dict(segment='A', generation=generation, witness=witness)


def reset(generation=1, joint=True):
    result = dict(segment='A', generation=generation, witness='anchor-A')
    if joint:
        result.update(seal_generation=0, seal_witness='seal-A')
    return result


def delayed_vent(path):
    with connect(path) as db:
        simulation.start(db, dict(scene='hold', mode='joint', ticks=3, U=4))
        for tick in (1, 2, 3):
            r = simulation.step(db, event('hold', tick))['river']
            equal((r['sent'], r['d'], r['end_u']), ('0/1', '0/1', '4/1'))
        simulation.start(db, dict(scene='delayed', mode='joint', ticks=3, U=4))
        t1 = simulation.step(db, event('delayed', 1, valves={'A': 'VENT'}))
        equal((t1['air']['A']['bag']['height'], t1['river']['sent']), ('2/1', '0/1'))
        rejected('VENT_PENDING', simulation.step, db, event('delayed', 2, valves={'A': 'HOLD'}))
    with connect(path) as db:
        state = simulation.show(db, 'delayed')
        equal(state['version'], 1)
        order = state['facts']['valve_orders']['vent:1:A']
        equal((order['due'], order['state']), (2, 'PENDING'))
        second = event('delayed', 2)
        t2 = simulation.step(db, second)
        a, r = t2['air']['A']['bag'], t2['river']
        equal((a['n'], a['height'], r['flows']['A']['flow'], r['end_u'], r['d']), ('3/1', '1/1', '2/1', '2/1', '0/1'))
        t3 = simulation.step(db, event('delayed', 3, valves={'A': 'HOLD'}))['river']
        equal((t3['d'], t3['out'], t3['end_d'], t3['sent'], t3['peak_tick']), ('1/2', '1/2', '3/2', '0/1', 3))
    with connect(path) as db:
        equal(simulation.step(db, second), t2)
        facts = simulation.show(db, 'delayed')['facts']
        equal(facts['valve_orders']['vent:1:A']['state'], 'APPLIED')
        equal(list(facts['water_batches']), ['water:2:A'])
        equal(facts['water_batches']['water:2:A']['arrived'], 3)
        equal(facts['gas_ledger']['gas:2:A']['vented'], '3/1')
        equal(simulation.audit(db, 'delayed')['ok'], True)
        return t3


def torn_bag(path):
    with connect(path) as db:
        simulation.start(db, dict(scene='intact', mode='joint', ticks=2, U=6))
        r = simulation.step(db, event('intact', 1))['river']
        equal((r['flows']['A']['flow'], r['flows']['B']['flow'], r['end_u']), ('2/1', '2/1', '2/1'))
        r = simulation.step(db, event('intact', 2))['river']
        equal((r['d'], r['status']), ('1/1', 'NORMAL'))
        simulation.start(db, dict(scene='torn', mode='joint', ticks=5, U=6))
        a = simulation.step(db, event('torn', 1, tear='A'))
        equal((a['air']['A']['gas']['leaked'], a['air']['A']['bag']['n'], a['air']['A']['bag']['height'],
               a['air']['B']['bag']['n'], a['air']['B']['bag']['height']), ('3/1', '3/1', '1/1', '6/1', '2/1'))
        r = a['river']
        equal((r['flows']['A']['flow'], r['flows']['B']['flow'], r['end_u'], r['d']), ('4/1', '2/1', '0/1', '0/1'))
        b = simulation.step(db, event('torn', 2))
        r = b['river']
        equal((b['air']['A']['gas']['leaked'], b['air']['A']['bag']['n'], r['arrived'], r['d'], r['status'], r['out'], r['end_d']),
              ('3/1', '0/1', '6/1', '3/2', 'HIGH', '3/2', '9/2'))
        rejected('STALE_WITNESS', simulation.step, db, event('torn', 3, repair=seal(0)))
    with connect(path) as db:
        equal(simulation.show(db, 'torn')['version'], 2)
        t3 = simulation.step(db, event('torn', 3, repair=seal()))
        equal((t3['anchors']['delta'], t3['air']['A']['bag']['n'], t3['river']['end_d']), ('0/1', '0/1', '27/8'))
        for tick in (4, 5):
            commands = {'valves': {'A': 'FILL'}} if tick == 4 else {}
            r = simulation.step(db, event('torn', tick, **commands))
            equal((r['air']['A']['bag']['n'], r['air']['A']['bag']['height'], r['air']['B']['bag']['n']),
                  (f'{3 * (tick - 3)}/1', f'{tick - 3}/1', '6/1'))
    with connect(path) as db:
        facts = simulation.show(db, 'torn')['facts']
        equal((facts['reaches']['D']['peak'], facts['reaches']['D']['peak_tick']), ('3/2', 2))
        equal(facts['gas_ledger']['gas:1:A']['tear_generation'], 1)
        equal(facts['gas_ledger']['gas:2:A']['leaked'], '3/1')
        equal(facts['repair_witnesses']['seal-A']['tick'], 3)
        equal(simulation.audit(db, 'torn')['ok'], True)
        return facts['reaches']['D']


def staggered_collapse(path):
    second = event('collapse', 2, inflow=10)
    with connect(path) as db:
        simulation.start(db, dict(scene='stable', mode='joint', ticks=2, U=6, limits={'A': 13, 'B': 16}))
        control = simulation.step(db, event('stable', 1))
        equal([item['load'] for item in control['anchors']['segments'].values()], ['12/1', '12/1'])
        equal((control['anchors']['selected'], control['river']['sent']), (None, '4/1'))
        simulation.start(db, dict(scene='collapse', mode='joint', ticks=5, U=6, limits={'A': 8, 'B': 10}))
        t1 = simulation.step(db, event('collapse', 1))
        a, b = (t1['anchors']['segments'][s] for s in ('A', 'B'))
        equal((a['load'], b['load'], a['utilization'], b['utilization'], a['reason'], b['reason']),
              ('12/1', '12/1', '3/2', '6/5', 'COLLAPSE', 'DEFERRED'))
        equal(t1['air']['A']['gas']['unloaded'], '6/1')
        r = t1['river']
        a, b = (r['flows'][s] for s in ('A', 'B'))
        equal((a['demand'], b['demand'], a['flow'], b['flow'], r['end_u']), ('6/1', '2/1', '9/2', '3/2', '0/1'))
        try:
            simulation.step(db, second, fault=interrupt_before_river)
        except Interrupted:
            pass
        else:
            raise AssertionError('expected interruption')
    with connect(path) as db:
        state = simulation.show(db, 'collapse')
        equal(state['version'], 1)
        facts = state['facts']
        equal([r['segment'] for r in facts['overload_records'].values() if r['reason'] == 'COLLAPSE'], ['A'])
        equal(sum(Fraction(b['volume']) for b in facts['water_batches'].values() if b['arrived'] is None), 6)
        equal(len(facts['gas_ledger']), 2)
        t2 = simulation.step(db, second)
        equal(simulation.step(db, second), t2)
        equal((t2['anchors']['selected'], t2['anchors']['segments']['B']['load']), ('B', '14/1'))
        r = t2['river']
        equal((r['arrived'], r['d'], r['u'], r['end_u'], r['end_d']), ('6/1', '3/2', '5/1', '3/1', '9/2'))
        for item in r['flows'].values():
            equal((item['height'], item['coefficient'], item['flow']), ('0/1', '1/2', '7/2'))
        rejected('COLLAPSED_CONTROL', simulation.step, db, event('collapse', 3, valves={'A': 'FILL'}))
        rejected('STALE_WITNESS', simulation.step, db, event('collapse', 3, reset=reset(0)))
        equal(simulation.show(db, 'collapse')['version'], 2)
        t3 = simulation.step(db, event('collapse', 3, reset=reset()))
        equal((t3['anchors']['delta'], t3['river']['wd'], t3['river']['d'], t3['river']['sent'], t3['river']['end_d']),
              ('0/1', '23/2', '23/8', '0/1', '69/8'))
        equal((t3['air']['A']['bag']['height'], t3['anchors']['segments']['B']['reason']), ('0/1', 'COLLAPSED'))
        for tick in (4, 5):
            r = simulation.step(db, event('collapse', tick, valves={'A': 'FILL'}))
            equal((r['air']['A']['bag']['n'], r['air']['A']['bag']['height'], r['air']['B']['bag']['height']),
                  (f'{3 * (tick - 3)}/1', f'{tick - 3}/1', '0/1'))
    with connect(path) as db:
        facts = simulation.show(db, 'collapse')['facts']
        equal(facts['anchor_sections']['A']['state'], 'IN_SERVICE')
        equal(facts['anchor_sections']['B']['state'], 'COLLAPSED')
        equal([r['id'] for r in facts['overload_records'].values() if r['reason'] == 'COLLAPSE'], ['overload:1:A', 'overload:2:B'])
        a = simulation.audit(db, 'collapse')
        equal((a['ok'], a['reaches']['D']['peak_tick'], a['reaches']['D']['peak']), (True, 3, '23/8'))
        equal(list(a['water_batches']), ['water:1:A', 'water:1:B', 'water:2:A', 'water:2:B'])
        return a['reaches']['D']


def independent_air(path):
    with connect(path) as db:
        scene, mode = 'air-only', 'air'
        simulation.start(db, dict(scene=scene, mode=mode, ticks=5, gas={'A': 0, 'B': 6}))
        t1 = simulation.step(db, event(scene, 1, valves={'A': 'FILL'}), mode)
        bag = t1['air']['A']['bag']
        equal((bag['height'], bag['capacity'], bag['pressure']), ('1/1', '3/2', '2/1'))
        t2 = simulation.step(db, event(scene, 2, valves={'A': 'VENT'}), mode)
        equal((t2['air']['A']['bag']['n'], t2['air']['A']['bag']['pressure']), ('6/1', '3/1'))
        rejected('VENT_PENDING', simulation.step, db, event(scene, 3, valves={'A': 'FILL'}), mode)
        t3 = simulation.step(db, event(scene, 3), mode)
        equal(t3['air']['A']['gas']['vented'], '3/1')
        t4 = simulation.step(db, event(scene, 4, tear='A', valves={'A': 'HOLD'}), mode)
        equal((t4['air']['A']['gas']['leaked'], t4['air']['A']['bag']['pressure']), ('3/1', '0/1'))
        rejected('STALE_WITNESS', simulation.step, db, event(scene, 5, repair=seal(0)), mode)
        simulation.step(db, event(scene, 5, repair=seal()), mode)
        a = simulation.show(db, scene, mode)['facts']
        equal(a['bags']['A']['condition'], 'INTACT')
        equal(simulation.audit(db, scene)['ok'], True)
        return a['bags']


def independent_river(path):
    with connect(path) as db:
        scene, mode = 'river-only', 'river'
        simulation.start(db, dict(scene=scene, mode=mode, ticks=2, U=8, D=4))
        r = simulation.step(db, event(scene, 1, heights={'A': 1, 'B': 1}), mode)['river']
        equal((r['flows']['A']['coefficient'], r['flows']['A']['flow'], r['share'], r['arrived']), ('1/1', '4/1', '2/3', '0/1'))
        rejected('INVALID_INPUT', simulation.step, db, event(scene, 2, heights={'A': 3, 'B': 0}), mode)
        equal(simulation.show(db, scene, mode)['version'], 1)
        r = simulation.step(db, event(scene, 2, heights={'A': 0, 'B': 0}), mode)['river']
        equal((r['arrived'], r['flows']['A']['reason'], r['sent']), ('8/1', 'DOWNSTREAM_HEAD', '0/1'))
        equal(simulation.show(db, scene, mode)['facts']['water_batches']['water:1:A']['arrived'], 2)
        equal(simulation.audit(db, scene)['ok'], True)
        return r


def independent_anchors(path):
    with connect(path) as db:
        scene, mode = 'anchor-only', 'anchors'
        simulation.start(db, dict(scene=scene, mode=mode, ticks=3, limits={'A': 8, 'B': 8}))
        heights = {'A': 2, 'B': 2}
        r = simulation.step(db, event(scene, 1, u=2, d=0, heights=heights), mode)['anchors']
        equal((r['selected'], r['segments']['A']['load'], r['segments']['B']['load'], r['segments']['B']['reason']),
              ('A', '8/1', '8/1', 'DEFERRED'))
        rejected('RESET_HEAD', simulation.step, db, event(scene, 2, u=2, d=0, heights=heights, reset=reset(joint=False)), mode)
        rejected('STALE_WITNESS', simulation.step, db, event(scene, 2, u=1, d=0, heights=heights, reset=reset(0, False)), mode)
        r = simulation.step(db, event(scene, 2, u=1, d=0, heights=heights, reset=reset(joint=False)), mode)['anchors']
        equal((r['segments']['A']['height'], r['candidates'], r['segments']['B']['reason']), ('0/1', [], 'WITHIN_LIMIT'))
        equal(simulation.show(db, scene, mode)['facts']['anchor_sections']['A']['state'], 'IN_SERVICE')
        equal(simulation.audit(db, scene)['ok'], True)
        return r


EXERCISES = (delayed_vent, torn_bag, staggered_collapse, independent_air, independent_river, independent_anchors)


def demo():
    with TemporaryDirectory(prefix='rubber-dam-') as directory:
        path = Path(directory) / 'demo.sqlite'
        return dict(ok=True, exercises={exercise.__name__: exercise(path) for exercise in EXERCISES})
