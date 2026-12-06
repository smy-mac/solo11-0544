from fractions import Fraction as F

from . import air, anchors, handoff, river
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
        row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (scene,)).fetchone()
        activated = None
        if row is None and mode == 'joint':
            cfg, activated = handoff.activate_pending(db, scene)
            row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (scene,)).fetchone()
        require(row is not None, 'SCENE_NOT_FOUND', scene)
        cfg, version, previous_tick = load(row[0]), row[1], row[2]
        require(cfg['mode'] == mode, 'MODE_MISMATCH', mode)
        prior = db.execute('SELECT request,receipt FROM events WHERE scene=? AND key=?', (scene, key)).fetchone()
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', key)
            return load(prior[1])
        if activated is None:
            require(handoff.authority_scene(db, scene) == scene, 'HANDOFF_CLOSED', scene)
            handoff.expire_open(db, scene)
        require(version == req['version'], 'VERSION_CONFLICT', str(version))
        require(tick == previous_tick + 1, 'TICK_ORDER', str(previous_tick + 1))
        require(tick <= cfg['ticks'], 'SCENE_COMPLETE')
        exercise_tick = handoff.base_tick(cfg) + tick
        new_version = version + 1
        facts = Facts(db, scene, new_version)
        frozen = river.freeze(facts, exercise_tick, req['inflow']) if 'inflow' in req else None
        u = frozen['u'] if frozen else req.get('u', F(0))
        d = frozen['d'] if frozen else req.get('d', F(0))
        delta = max(F(0), u - d)
        sections = facts.rows('anchor_sections') if 'limits' in cfg else {}
        restored, witnesses = repairs(facts, req, sections, delta, mode)
        heights = req.get('heights')
        receipt = dict(scene=scene, mode=mode, version=new_version, tick=tick, key=key,
                       reason='COMMITTED', witnesses=witnesses)
        if tick != exercise_tick:
            receipt['exercise_tick'] = exercise_tick
        if 'handoff' in cfg:
            receipt['handoff'] = cfg['handoff']
        if activated is not None:
            receipt['activated_handoff'] = activated['id']
        if 'gas' in cfg:
            domain_req = dict(req, tick=exercise_tick)
            bags, entries = air.advance(facts, domain_req, sections, restored)
            for entry in entries.values():
                entry['local_tick'] = tick
            heights = {s: bags[s]['height'] for s in SEGMENTS}
        if sections:
            structural = anchors.advance(facts, sections, delta, heights, restored, exercise_tick)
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
            receipt['river'] = river.advance(facts, frozen, heights)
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


def _chain(db, scene):
    """沿接班关系返回 (账名, 配置, 交班单号, 是否目标账)，从原账到目标账。"""
    cfg_row = db.execute('SELECT config FROM scenarios WHERE scene=?', (scene,)).fetchone()
    if cfg_row is None:
        registered = db.execute('SELECT source,id FROM handoffs WHERE successor=? AND state=?',
                                (scene, 'REGISTERED')).fetchall()
        require(bool(registered), 'SCENE_NOT_FOUND', scene)
        source, row_id = registered[0]
        return _chain(db, source) + [(scene, None, row_id, True)]
    cfg = load(cfg_row[0])
    if 'handoff' not in cfg:
        return [(scene, cfg, None, True)]
    link = db.execute('SELECT source FROM handoffs WHERE id=?', (cfg['handoff'],)).fetchone()
    require(link is not None, 'LEDGER_INVARIANT', cfg['handoff'])
    return [item[:3] + (False,) for item in _chain(db, link[0])] + [(scene, cfg, cfg['handoff'], True)]


def _rebuild(db, replay, scene, version):
    """在内存库重办整条交班链到目标账指定版本，返回收据流和交班行。"""
    receipts = {}
    chain = _chain(db, scene)
    pending_registration = chain[-1][2] if chain[-1][1] is None else None
    for chain_scene, cfg, link, is_target in chain:
        if cfg is None:
            continue  # 登记态占位：原账历史重放完后再补登记单
        if link is None:
            start(replay, cfg)
        else:
            request_ = load(db.execute('SELECT request FROM handoffs WHERE id=?', (link,)).fetchone()[0])
            handoff.handoff(replay, request_)
        limit = version if is_target else 120
        event_rows = db.execute(
            'SELECT version, request FROM events WHERE scene=? AND version<=? ORDER BY version',
            (chain_scene, limit)).fetchall()
        form_rows = db.execute(
            'SELECT version, request FROM handoffs WHERE source=? AND version<=? ORDER BY id',
            (chain_scene, limit)).fetchall()
        # 同版本先重放实报事件，再登记交班单，与生产时序一致
        ordered = [(v, p, 0) for v, p in event_rows] + [(v, p, 1) for v, p in form_rows]
        ordered.sort(key=lambda item: (item[0], item[2]))
        for item_version, payload_text, kind in ordered:
            payload = load(payload_text)
            if kind:
                if pending_registration is not None and payload['id'] == pending_registration:
                    continue  # 占位登记单等原账全部重放后再建，保证快照完整
                if link is not None and payload['id'] == link:
                    # 入账登记单已在上方建出；FIRST_TICK 随第一笔实报激活，审目标账版本 0 时停在登记态
                    if payload['transfer'] == handoff.FIRST_TICK and (not is_target or version > 0):
                        handoff.activate_pending(replay, chain_scene)
                    continue
                handoff.handoff(replay, payload)
            else:
                expected = step(replay, payload, cfg['mode'])
                receipts[(chain_scene, expected['version'])] = expected
    if pending_registration is not None:
        handoff.register_pending(replay, db, pending_registration)
    rows = {id_: (source, successor, version_, state, transfer, load(data))
            for id_, source, successor, version_, state, transfer, data in
            replay.execute('SELECT id,source,successor,version,state,transfer,data FROM handoffs')}
    return receipts, rows


def audit(db, scene, version=None):
    with transaction(db), connect(':memory:') as scratch:
        scenario_row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (scene,)).fetchone()
        if scenario_row is None:
            # FIRST_TICK 已登记、接班组尚未实报：账只存在于交班单中，只能审版本 0
            registered = db.execute('SELECT id FROM handoffs WHERE successor=? AND state=?',
                                    (scene, 'REGISTERED')).fetchall()
            require(bool(registered), 'SCENE_NOT_FOUND', scene)
            require(version in (None, 0), 'VERSION_CONFLICT', str(version))
            receipts, expected_handoffs = _rebuild(db, scratch, scene, 0)
            live_handoffs = {id_: (source, successor, version_, state, transfer, load(data))
                             for id_, source, successor, version_, state, transfer, data in db.execute(
                                 'SELECT id,source,successor,version,state,transfer,data FROM handoffs')
                             if successor == scene}
            expected_handoffs = {id_: value for id_, value in expected_handoffs.items()
                                 if id_ in live_handoffs}
            differences = []
            for id_ in sorted(live_handoffs.keys() | expected_handoffs.keys()):
                if live_handoffs.get(id_) != expected_handoffs.get(id_):
                    differences.append(dict(entity='handoffs', id=id_, expected=expected_handoffs.get(id_),
                                            actual=live_handoffs.get(id_)))
            return dict(scene=scene, version=0, ok=not differences, differences=differences,
                        water_batches={}, reaches={}, overload_records={})
        cfg, current, tick = load(scenario_row[0]), scenario_row[1], scenario_row[2]
        version = current if version is None else integer(version, 0, current)
        differences = []
        if current != tick:
            differences.append(dict(entity='scenarios', field='clock', expected=current, actual=tick))
        events = db.execute('SELECT version,tick,key,request,receipt FROM events WHERE scene=? AND version<=? ORDER BY version',
                            (scene, version)).fetchall()
        expected_versions = list(range(1, version + 1))
        if [row[0] for row in events] != expected_versions:
            differences.append(dict(entity='events', field='versions', expected=expected_versions, actual=[r[0] for r in events]))
        receipts, expected_handoffs = _rebuild(db, scratch, scene, version)
        replay = scratch
        replayed_exists = replay.execute('SELECT 1 FROM scenarios WHERE scene=?', (scene,)).fetchone() is not None
        for index, event_tick, key, payload, receipt in events:
            expected = receipts.get((scene, index))
            actual = load(receipt)
            if expected is None or expected != actual or (index, event_tick, key) != (
                    expected['version'], expected['tick'], expected['key']):
                differences.append(dict(entity='receipt', version=index, expected=expected, actual=actual,
                                        event_tick=event_tick, event_key=key))
        if replayed_exists:
            for table in TABLES:
                sql = f'SELECT version,id,data FROM {table} WHERE scene=? AND version<=?'
                expected, actual = ({(v, id_): load(data) for v, id_, data in connection.execute(sql, (scene, version))}
                                    for connection in (replay, db))
                for v, id_ in sorted(expected.keys() | actual.keys()):
                    if expected.get((v, id_)) != actual.get((v, id_)):
                        differences.append(dict(entity=table, id=id_, version=v, expected=expected.get((v, id_)),
                                                actual=actual.get((v, id_))))
        live_config_row = db.execute('SELECT config FROM scenarios WHERE scene=?', (scene,)).fetchone()
        replayed_config_row = replay.execute('SELECT config FROM scenarios WHERE scene=?', (scene,)).fetchone()
        if replayed_config_row is not None:
            live_config, replayed_config = load(live_config_row[0]), load(replayed_config_row[0])
            if live_config != replayed_config:
                differences.append(dict(entity='scenarios', field='config', expected=replayed_config, actual=live_config))
        elif version == 0:
            # 审 FIRST_TICK 接班账版本 0：重放停在登记态，期望状态就是尚未建账
            pass
        else:
            differences.append(dict(entity='scenarios', field='config', expected=None,
                                    actual=load(live_config_row[0])))
        chain_scenes = {item[0] for item in _chain(db, scene)}
        # 目标账自签的下游单超出本账审计范围（其生效由接班组事件驱动），只保留入账单
        incoming = {link for _, _, link, is_target in _chain(db, scene) if link is not None and not is_target}
        expected_handoffs = {id_: value for id_, value in expected_handoffs.items()
                             if value[0] in chain_scenes and (id_ in incoming or value[0] != scene)}
        live_handoffs = {id_: (source, successor, version_, state, transfer, load(data))
                         for id_, source, successor, version_, state, transfer, data in db.execute(
                             'SELECT id,source,successor,version,state,transfer,data FROM handoffs')
                         if source in chain_scenes and (id_ in incoming or source != scene)}
        # 审版本 0 且重放停在登记态：入账单以重放的登记态期望为准，活库后续生效/过期不影响历史版本
        if not replayed_exists and version == 0:
            live_handoffs = {id_: (expected_handoffs[id_] if id_ in expected_handoffs else value)
                             for id_, value in live_handoffs.items()}
        for id_ in sorted(live_handoffs.keys() | expected_handoffs.keys()):
            if live_handoffs.get(id_) != expected_handoffs.get(id_):
                differences.append(dict(entity='handoffs', id=id_, expected=expected_handoffs.get(id_),
                                        actual=live_handoffs.get(id_)))
        facts = Facts(replay, scene, version) if replayed_exists else None
        return dict(scene=scene, version=version, ok=not differences, differences=differences,
                    water_batches=facts.rows('water_batches') if facts else {},
                    reaches=facts.rows('reaches') if facts else {},
                    overload_records=facts.rows('overload_records') if facts else {})
