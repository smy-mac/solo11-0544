from fractions import Fraction as F
from itertools import combinations

from . import air, anchors, river
from .model import (SEGMENTS, Rejected, bypass_order, config, dump, integer,
                    load, request, require, wire)
from .storage import DOMAINS, TABLES, Facts, connect, transaction


def start(db, obj):
    cfg = config(obj)
    scene = cfg['scene']
    with transaction(db, write=True):
        require(not db.execute('SELECT 1 FROM scenarios WHERE scene=?', (scene,)).fetchone(), 'SCENE_EXISTS', scene)
        db.execute('INSERT INTO scenarios VALUES (?,?,0,0)', (scene, dump(cfg)))
        facts = Facts(db, scene, 0)
        if 'gas' in cfg:
            air.initial(facts, cfg['gas'])
        if 'limits' in cfg:
            anchors.initial(facts, cfg['limits'])
        if 'U' in cfg:
            river.initial(facts, cfg)
    return dict(scene=scene, mode=cfg['mode'], version=0, tick=0)


def scenario(db, scene):
    row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (scene,)).fetchone()
    require(row is not None, 'SCENE_NOT_FOUND', scene)
    return load(row[0]), row[1], row[2]


def witness(facts, id_, kind, segment, generation, tick):
    require(facts.get('repair_witnesses', id_) is None, 'WITNESS_USED', id_)
    facts.put('repair_witnesses', id_, dict(kind=kind, segment=segment, generation=generation, tick=tick))


def trial_tick(facts, cfg, tick, inflow, bypassed):
    """按联合办理顺序试算一拍：无新阀令、破损、修补或复位，账上状态照常演进。"""
    frozen = river.freeze(facts, tick, inflow)
    u, d = frozen['u'], frozen['d']
    delta = max(F(0), u - d)
    sections = facts.rows('anchor_sections') if 'limits' in cfg else {}
    heights = None
    bags = entries = None
    if 'gas' in cfg:
        bags, entries = air.advance(facts, dict(tick=tick, valves={}), sections, None)
        heights = {s: bags[s]['height'] for s in SEGMENTS}
    structural = None
    if sections:
        structural = anchors.advance(facts, sections, delta, heights, None, tick)
        heights = {s: structural['segments'][s]['height'] for s in SEGMENTS}
        selected = structural['selected']
        if selected and 'gas' in cfg:
            air.collapse(facts, selected, bags[selected], entries[selected])
    if 'gas' in cfg:
        air.post(facts, bags, entries)
    ledger = river.advance(facts, frozen, heights)
    if bypassed:
        river.bypass(facts, ledger, bypassed)
    return structural, ledger


def trial_run(db, cfg, scene, version, first, inflows, plan):
    """从 version 的已入账状态沿拍段试到观察拍结束，返回排法指标；塌落则 None。"""
    max_load, high, peak = F(0), 0, None
    for offset, inflow in enumerate(inflows):
        tick = first + offset
        facts = Facts(db, scene, version + 1 + offset)
        structural, ledger = trial_tick(facts, cfg, tick, inflow, plan.get(tick, 0))
        if structural:
            if structural['selected'] is not None:
                return None
            max_load = max(max_load, max(F(item['load']) for item in structural['segments'].values()))
        high += ledger['status'] == 'HIGH'
        peak = F(ledger['d']) if peak is None else max(peak, F(ledger['d']))
    return dict(max_load=max_load, high=high, peak=peak)


def search_plans(db, cfg, scene, version, first, inflows, windows, amount, quota):
    """枚举能交足 quota 的剩余排法，按业务偏好排序：先锚固余量（最高锚载低者优先），
    再高水位读数少者优先，再水头峰值低者优先，最后旁排靠后者优先。"""
    count, remainder = divmod(quota, amount)
    if remainder or count > len(windows):
        return []
    results = []
    for combo in combinations(sorted(windows), count):
        plan = dict.fromkeys(combo, amount)
        db.execute('SAVEPOINT bypass_trial')
        try:
            metrics = trial_run(db, cfg, scene, version, first, inflows, plan)
        except Rejected as exc:
            if exc.code != 'BYPASS_WATER':
                raise
            metrics = None
        finally:
            db.execute('ROLLBACK TO bypass_trial')
            db.execute('RELEASE bypass_trial')
        if metrics is not None:
            results.append((plan, metrics))
    ticks = range(first, first + len(inflows))
    results.sort(key=lambda item: (item[1]['max_load'], item[1]['high'], item[1]['peak'],
                                   tuple(-item[0].get(t, 0) for t in reversed(ticks))))
    return results


def suggestion(first, inflows, result):
    plan, metrics = result
    return dict(plan=[dict(tick=t, bypass=plan.get(t, 0)) for t in range(first, first + len(inflows))],
                max_load=metrics['max_load'], high=metrics['high'], peak=metrics['peak'])


def open_bypass(db, obj):
    req = bypass_order(obj)
    scene, key = req['scene'], req['key']
    with transaction(db, write=True):
        cfg, version, tick = scenario(db, scene)
        require(cfg['mode'] == 'joint', 'MODE_MISMATCH', 'joint')
        prior = db.execute('SELECT request,receipt FROM bypass_events WHERE scene=? AND key=?',
                           (scene, key)).fetchone()
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', key)
            return load(prior[1])
        require(version == req['version'], 'VERSION_CONFLICT', str(version))
        facts = Facts(db, scene, version)
        order = facts.get('bypass_orders', 'bypass')
        require(not (order and order['state'] == 'OPEN'), 'BYPASS_ACTIVE', scene)
        sections = facts.rows('anchor_sections')
        require(all(item['state'] == 'IN_SERVICE' for item in sections.values()), 'BYPASS_ANCHOR', scene)
        first = tick + 1
        last = tick + len(req['inflows'])
        require(last <= cfg['ticks'], 'BYPASS_WINDOW', str(last))
        require(all(first <= t < last for t in req['open']), 'BYPASS_WINDOW', 'open tick')
        plans = search_plans(db, cfg, scene, version, first, req['inflows'], req['open'],
                             req['amount'], req['quota'])
        require(plans, 'BYPASS_INFEASIBLE', scene)
        advice = suggestion(first, req['inflows'], plans[0])
        order = dict(state='OPEN', key=key, opened_version=version, opened_tick=tick,
                     first=first, last=last, inflows=req['inflows'], open=req['open'],
                     amount=req['amount'], quota=req['quota'], delivered=0,
                     remaining=req['quota'], prefix=[], suggestion=advice)
        facts.put('bypass_orders', 'bypass', order)
        receipt = dict(scene=scene, key=key, version=version, tick=tick, first=first, last=last,
                       inflows=req['inflows'], open=req['open'], amount=req['amount'],
                       quota=req['quota'], reason='OPENED', suggestion=advice)
        db.execute('INSERT INTO bypass_events VALUES (?,?,?,?,?)',
                   (scene, version, key, dump(req), dump(receipt)))
    return wire(receipt)


def bypass_status(db, scene):
    with transaction(db, write=True):
        cfg, version, tick = scenario(db, scene)
        require(cfg['mode'] == 'joint', 'MODE_MISMATCH', 'joint')
        order = Facts(db, scene, version).get('bypass_orders', 'bypass')
        summary = None
        if order:
            summary = {name: order[name] for name in
                       ('state', 'key', 'first', 'last', 'inflows', 'open', 'amount', 'quota',
                        'delivered', 'remaining', 'prefix', 'suggestion')}
            if order['state'] == 'OPEN':
                first = tick + 1
                inflows = order['inflows'][first - order['first']:]
                windows = [t for t in order['open'] if t >= first]
                plans = search_plans(db, cfg, scene, version, first, inflows, windows,
                                     order['amount'], order['remaining'])
                summary['suggestion'] = suggestion(first, inflows, plans[0]) if plans else None
            else:
                summary['closed_tick'] = order['closed_tick']
        return wire(dict(scene=scene, mode=cfg['mode'], version=version, tick=tick, order=summary))


def repairs(facts, req, sections, delta, mode):
    repair, reset = req.get('repair'), req.get('reset')
    if repair and reset:
        require(repair['segment'] != reset['segment'], 'ACTION_CONFLICT')
    witness_ids = [item['witness'] for item in (reset, repair) if item]
    if reset and mode == 'joint':
        witness_ids.append(reset['seal_witness'])
    require(len(set(witness_ids)) == len(witness_ids), 'WITNESS_USED')
    for action in (repair, reset):
        if action:
            s = action['segment']
            require(req.get('tear') != s and s not in req.get('valves', {}), 'ACTION_CONFLICT', s)
    if repair:
        s = repair['segment']
        air.validate_repair(facts.get('bags', s), repair, delta, sections.get(s, {}).get('state') == 'COLLAPSED')
        witness(facts, repair['witness'], 'SEAL', s, repair['generation'], req['tick'])
    if reset:
        s = reset['segment']
        anchors.validate_reset(sections[s], reset, delta)
        if mode == 'joint':
            bag = facts.get('bags', s)
            require(reset['seal_generation'] == bag['generation'], 'STALE_WITNESS', s)
            witness(facts, reset['seal_witness'], 'SEAL', s, bag['generation'], req['tick'])
        witness(facts, reset['witness'], 'ANCHOR', s, reset['generation'], req['tick'])
    return (reset['segment'] if reset else None), witness_ids


def step(db, obj, mode='joint', *, fault=None):
    req = request(obj, mode)
    scene, tick, key = (req[k] for k in ('scene', 'tick', 'key'))
    with transaction(db, write=True):
        cfg, version, previous_tick = scenario(db, scene)
        require(cfg['mode'] == mode, 'MODE_MISMATCH', mode)
        prior = db.execute('SELECT request,receipt FROM events WHERE scene=? AND key=?', (scene, key)).fetchone()
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', key)
            return load(prior[1])
        require(version == req['version'], 'VERSION_CONFLICT', str(version))
        require(tick == previous_tick + 1, 'TICK_ORDER', str(previous_tick + 1))
        require(tick <= cfg['ticks'], 'SCENE_COMPLETE')
        new_version = version + 1
        facts = Facts(db, scene, new_version)
        order = facts.get('bypass_orders', 'bypass') if mode == 'joint' else None
        bypassed = req.get('bypass', 0)
        if order and order['state'] == 'OPEN':
            require(not (req.get('valves') or req.get('tear') or req.get('repair') or req.get('reset')),
                    'BYPASS_LOCKED', key)
            require(req['inflow'] == order['inflows'][tick - order['first']], 'BYPASS_INFLOW', str(tick))
            if tick == order['last'] or tick not in order['open']:
                require(bypassed == 0, 'BYPASS_CLOSED_TICK', str(tick))
            else:
                require(bypassed in (0, order['amount']), 'BYPASS_AMOUNT', str(tick))
            require(bypassed <= order['remaining'], 'BYPASS_QUOTA', str(tick))
        else:
            order = None
            require(bypassed == 0, 'BYPASS_INACTIVE', key)
        frozen = river.freeze(facts, tick, req['inflow']) if 'inflow' in req else None
        u = frozen['u'] if frozen else req.get('u', F(0))
        d = frozen['d'] if frozen else req.get('d', F(0))
        delta = max(F(0), u - d)
        sections = facts.rows('anchor_sections') if 'limits' in cfg else {}
        restored, witnesses = repairs(facts, req, sections, delta, mode)
        heights = req.get('heights')
        receipt = dict(scene=scene, mode=mode, version=new_version, tick=tick, key=key,
                       reason='COMMITTED', witnesses=witnesses)
        if 'gas' in cfg:
            bags, entries = air.advance(facts, req, sections, restored)
            heights = {s: bags[s]['height'] for s in SEGMENTS}
        if sections:
            structural = anchors.advance(facts, sections, delta, heights, restored, tick)
            structural.update(u=u, d=d)
            selected = structural['selected']
            heights = {s: structural['segments'][s]['height'] for s in SEGMENTS}
            receipt['anchors'] = structural
            if selected and 'gas' in cfg:
                air.collapse(facts, selected, bags[selected], entries[selected])
        if 'gas' in cfg:
            air.post(facts, bags, entries)
            receipt['air'] = {s: dict(bag=bags[s], gas=entries[s]) for s in SEGMENTS}
        if fault:
            fault('before_river')
        if frozen:
            ledger = river.advance(facts, frozen, heights)
            if bypassed:
                river.bypass(facts, ledger, bypassed)
            receipt['river'] = ledger
        if order:
            remaining = order['remaining'] - bypassed
            windows = [t for t in order['open'] if t > tick]
            inflows = order['inflows'][tick + 1 - order['first']:]
            plans = search_plans(db, cfg, scene, new_version, tick + 1, inflows, windows,
                                 order['amount'], remaining)
            require(plans, 'BYPASS_INFEASIBLE', str(tick))
            order = dict(order, delivered=order['delivered'] + bypassed, remaining=remaining,
                         prefix=order['prefix'] + [dict(tick=tick, bypass=bypassed)])
            if tick == order['last']:
                require(remaining == 0, 'LEDGER_INVARIANT', 'bypass quota')
                order.update(state='CLOSED', closed_version=new_version, closed_tick=tick)
            facts.put('bypass_orders', 'bypass', order)
            receipt['bypass'] = dict(state=order['state'], delivered=order['delivered'],
                                     remaining=remaining)
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?)', (scene, new_version, tick, key, dump(req), dump(receipt)))
        db.execute('UPDATE scenarios SET version=?,tick=? WHERE scene=?', (new_version, tick, scene))
    if fault:
        fault('after_commit')
    return wire(receipt)


def show(db, scene, domain=None):
    with transaction(db):
        cfg, version, tick = scenario(db, scene)
        require(domain is None or cfg['mode'] in (domain, 'joint'), 'MODE_MISMATCH', domain)
        tables = TABLES if cfg['mode'] == 'joint' and domain is None else DOMAINS[domain or cfg['mode']]
        facts = Facts(db, scene, version)
        return dict(scene=scene, mode=cfg['mode'], version=version, tick=tick, config=cfg,
                    facts={table: facts.rows(table) for table in tables})


def audit(db, scene, version=None):
    with transaction(db), connect(':memory:') as replay:
        cfg, current, tick = scenario(db, scene)
        version = current if version is None else integer(version, 0, current)
        start(replay, cfg)
        differences = []
        if current != tick:
            differences.append(dict(entity='scenarios', field='clock', expected=current, actual=tick))
        events = db.execute('SELECT version,tick,key,request,receipt FROM events WHERE scene=? AND version<=? ORDER BY version',
                            (scene, version)).fetchall()
        expected_versions = list(range(1, version + 1))
        if [row[0] for row in events] != expected_versions:
            differences.append(dict(entity='events', field='versions', expected=expected_versions, actual=[r[0] for r in events]))
        openings = {}
        for opened, okey, payload, receipt in db.execute(
                'SELECT version,key,request,receipt FROM bypass_events WHERE scene=? AND version<=? ORDER BY version',
                (scene, version)):
            openings.setdefault(opened, []).append((okey, payload, receipt))

        def replay_openings(at):
            for okey, payload, receipt in openings.get(at, []):
                expected = open_bypass(replay, load(payload))
                if expected != load(receipt):
                    differences.append(dict(entity='bypass_events', key=okey, expected=expected, actual=load(receipt)))

        for index, event_tick, key, payload, receipt in events:
            replay_openings(index - 1)
            expected = step(replay, load(payload), cfg['mode'])
            if expected != load(receipt) or (index, event_tick, key) != (expected['version'], expected['tick'], expected['key']):
                differences.append(dict(entity='receipt', version=index, expected=expected, actual=load(receipt),
                                        event_tick=event_tick, event_key=key))
        replay_openings(version)
        for table in TABLES:
            sql = f'SELECT version,id,data FROM {table} WHERE scene=? AND version<=?'
            expected, actual = ({(v, id_): load(data) for v, id_, data in connection.execute(sql, (scene, version))}
                                for connection in (replay, db))
            for v, id_ in sorted(expected.keys() | actual.keys()):
                if expected.get((v, id_)) != actual.get((v, id_)):
                    differences.append(dict(entity=table, id=id_, version=v, expected=expected.get((v, id_)),
                                            actual=actual.get((v, id_))))
        facts = Facts(replay, scene, version)
        return dict(scene=scene, version=version, ok=not differences, differences=differences,
                    water_batches=facts.rows('water_batches'), reaches=facts.rows('reaches'),
                    overload_records=facts.rows('overload_records'))
