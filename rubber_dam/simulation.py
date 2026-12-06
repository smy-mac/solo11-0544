from fractions import Fraction as F

from . import air, anchors, river
from .model import SEGMENTS, config, dump, integer, load, request, require, wire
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
        drill = bool(cfg.get('backflow'))
        require(drill or 'tailwater' not in req, 'INVALID_INPUT', 'tailwater')
        prior = db.execute('SELECT request,receipt FROM events WHERE scene=? AND key=?', (scene, key)).fetchone()
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', key)
            return load(prior[1])
        require(version == req['version'], 'VERSION_CONFLICT', str(version))
        require(tick == previous_tick + 1, 'TICK_ORDER', str(previous_tick + 1))
        require(tick <= cfg['ticks'], 'SCENE_COMPLETE')
        new_version = version + 1
        facts = Facts(db, scene, new_version)
        frozen = river.freeze(facts, tick, req['inflow'], req.get('tailwater', 0)) if 'inflow' in req else None
        u = frozen['u'] if frozen else req.get('u', F(0))
        d = frozen['d'] if frozen else req.get('d', F(0))
        delta = anchors.head_delta(u, d, drill)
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
            receipt['river'] = river.advance(facts, frozen, heights, drill)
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
        for index, event_tick, key, payload, receipt in events:
            expected = step(replay, load(payload), cfg['mode'])
            if expected != load(receipt) or (index, event_tick, key) != (expected['version'], expected['tick'], expected['key']):
                differences.append(dict(entity='receipt', version=index, expected=expected, actual=load(receipt),
                                        event_tick=event_tick, event_key=key))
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
