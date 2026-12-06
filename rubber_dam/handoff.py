from .model import dump, fields, integer, load, require, text
from .storage import TABLES, Facts, transaction

IMMEDIATE = 'IMMEDIATE'
FIRST_TICK = 'FIRST_TICK'
TRANSFERS = (IMMEDIATE, FIRST_TICK)
REGISTERED = 'REGISTERED'
EFFECTIVE = 'EFFECTIVE'
EXPIRED = 'EXPIRED'


def handoff_request(obj):
    fields(obj, {'scene', 'id', 'version', 'successor', 'transfer'},
           {'scene', 'id', 'version', 'successor'})
    result = dict(scene=text(obj['scene']), id=text(obj['id']),
                  version=integer(obj['version'], 0, 120), successor=text(obj['successor']))
    transfer = obj.get('transfer', IMMEDIATE)
    require(transfer in TRANSFERS, 'INVALID_INPUT', 'transfer')
    result['transfer'] = transfer
    require(result['scene'] != result['successor'], 'INVALID_INPUT', 'successor')
    return result


def base_tick(cfg):
    return int(cfg.get('base_tick', 0))


def open_row(db, source):
    return db.execute('SELECT id,state,transfer,data FROM handoffs WHERE source=? AND state IN (?,?)',
                      (source, REGISTERED, EFFECTIVE)).fetchone()


def take_snapshot(db, source, version):
    rows = {}
    for table in TABLES:
        records = db.execute(f'SELECT id,data FROM {table} WHERE scene=? AND version<=?', (source, version)).fetchall()
        rows[table] = {id_: data for id_, data in records}
    return rows


def apply_snapshot(db, successor, rows):
    for table, records in rows.items():
        for id_, data in records.items():
            db.execute(f'INSERT INTO {table} VALUES (?,?,?,?)', (successor, 0, id_, data))


def successor_config(cfg, handoff_id, tick, remaining):
    result = dict(cfg)
    result.update(ticks=remaining, base_tick=base_tick(cfg) + tick, handoff=handoff_id)
    return result


def create_successor(db, row_id, source_cfg, version, tick, successor, rows):
    remaining = source_cfg['ticks'] - tick
    require(remaining > 0, 'SCENE_COMPLETE')
    cfg = successor_config(source_cfg, row_id, tick, remaining)
    require(db.execute('SELECT 1 FROM scenarios WHERE scene=?', (successor,)).fetchone() is None,
            'SCENE_EXISTS', successor)
    db.execute('INSERT INTO scenarios VALUES (?,?,0,0)', (successor, dump(cfg)))
    apply_snapshot(db, successor, rows)
    return cfg


def register_pending(db, live_db, row_id):
    """审计重放：原账历史重放完成后，按活库登记单原样落库，保证快照完整一致。"""
    row = live_db.execute('SELECT id,source,successor,version,state,transfer,request,data FROM handoffs WHERE id=?',
                          (row_id,)).fetchone()
    require(row is not None, 'LEDGER_INVARIANT', row_id)
    with transaction(db, write=True):
        if db.execute('SELECT 1 FROM handoffs WHERE id=?', (row_id,)).fetchone():
            return
        db.execute('INSERT INTO handoffs VALUES (?,?,?,?,?,?,?,?)', row)


def handoff(db, obj):
    req = handoff_request(obj)
    source, row_id, version, successor, transfer = (req[k] for k in ('scene', 'id', 'version', 'successor', 'transfer'))
    with transaction(db, write=True):
        existing = db.execute('SELECT request FROM handoffs WHERE id=?', (row_id,)).fetchone()
        if existing is not None:
            # 审计重放时同单同请求幂等；同号不同载荷按冲突拒收
            require(load(existing[0]) == req, 'HANDOFF_DUPLICATE', row_id)
            row = db.execute('SELECT state,data FROM handoffs WHERE id=?', (row_id,)).fetchone()
            record = load(row[1])
            return _receipt(row_id, req, record, row[0], db, source)
        row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (source,)).fetchone()
        require(row is not None, 'SCENE_NOT_FOUND', source)
        cfg, current, tick = load(row[0]), row[1], row[2]
        require(cfg['mode'] == 'joint', 'MODE_MISMATCH', cfg['mode'])
        require(version == current, 'VERSION_CONFLICT', str(current))
        require(open_row(db, source) is None, 'HANDOFF_DUPLICATE', source)
        remaining = cfg['ticks'] - tick
        require(remaining > 0, 'SCENE_COMPLETE')
        rows = take_snapshot(db, source, version)
        if transfer == FIRST_TICK:
            record = dict(id=row_id, source=source, successor=successor, version=version,
                          state=REGISTERED, transfer=transfer, request=req, snapshot=rows)
            db.execute('INSERT INTO handoffs VALUES (?,?,?,?,?,?,?,?)',
                       (row_id, source, successor, version, REGISTERED, transfer, dump(req), dump(record)))
            return _receipt(row_id, req, record, REGISTERED, db, source)
        new_cfg = create_successor(db, row_id, cfg, version, tick, successor, rows)
        record = dict(id=row_id, source=source, successor=successor, version=version,
                      state=EFFECTIVE, transfer=transfer, request=req, snapshot=rows)
        db.execute('INSERT INTO handoffs VALUES (?,?,?,?,?,?,?,?)',
                   (row_id, source, successor, version, EFFECTIVE, transfer, dump(req), dump(record)))
        return _receipt(row_id, req, record, EFFECTIVE, db, source, new_cfg)


def _receipt(row_id, req, record, state, db, source, new_cfg=None):
    cfg_row = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (source,)).fetchone()
    cfg = load(cfg_row[0])
    tick = cfg_row[2]
    remaining = cfg['ticks'] - tick
    result = dict(id=row_id, source=source, successor=req['successor'], version=req['version'],
                  state=state, transfer=req['transfer'], remaining=remaining,
                  exercise_tick=base_tick(cfg) + tick + 1)
    if state == EFFECTIVE:
        result['authority'] = req['successor']
        result['base_tick'] = new_cfg['base_tick'] if new_cfg is not None else base_tick(
            load(db.execute('SELECT config FROM scenarios WHERE scene=?', (req['successor'],)).fetchone()[0]))
    else:
        result['authority'] = source
    return result


def activate_pending(db, successor):
    """FIRST_TICK 交权：接班组第一笔合法实报到来时把交班单转为生效并建账。"""
    row = db.execute('SELECT id,source,version,state,data FROM handoffs WHERE successor=?', (successor,)).fetchone()
    require(row is not None, 'SCENE_NOT_FOUND', successor)
    row_id, source, version, state, data = row
    require(state == REGISTERED, 'HANDOFF_EXPIRED', row_id)
    record = load(data)
    current = db.execute('SELECT config,version,tick FROM scenarios WHERE scene=?', (source,)).fetchone()
    require(current is not None, 'SCENE_NOT_FOUND', source)
    cfg, cur_version, tick = load(current[0]), current[1], current[2]
    if cur_version != version:
        db.execute('UPDATE handoffs SET state=? WHERE id=?', (EXPIRED, row_id))
        record['state'] = EXPIRED
        db.execute('UPDATE handoffs SET data=? WHERE id=?', (dump(record), row_id))
        require(False, 'HANDOFF_EXPIRED', row_id)
    new_cfg = create_successor(db, row_id, cfg, version, tick, successor, record['snapshot'])
    db.execute('UPDATE handoffs SET state=? WHERE id=?', (EFFECTIVE, row_id))
    record['state'] = EFFECTIVE
    db.execute('UPDATE handoffs SET data=? WHERE id=?', (dump(record), row_id))
    return new_cfg, record


def expire_open(db, source):
    """原班在 FIRST_TICK 登记后又推进一拍，旧单指定断面立即过期。"""
    row = open_row(db, source)
    if row is None:
        return None
    row_id, state, transfer, data = row
    if state != REGISTERED or transfer != FIRST_TICK:
        return None
    record = load(data)
    record['state'] = EXPIRED
    db.execute('UPDATE handoffs SET state=?,data=? WHERE id=?', (EXPIRED, dump(record), row_id))
    return row_id


def authority_scene(db, scene):
    """返回此刻有权推进该演练的账名；交班生效后原账失去推进权。"""
    row = db.execute('SELECT state,successor FROM handoffs WHERE source=? AND state IN (?,?)',
                     (scene, REGISTERED, EFFECTIVE)).fetchone()
    if row is not None and row[0] == EFFECTIVE:
        return row[1]
    return scene


def handoff_show(db, scene):
    with transaction(db):
        row = db.execute('SELECT config FROM scenarios WHERE scene=?', (scene,)).fetchone()
        if row is None:
            pending = db.execute('SELECT id,source,state FROM handoffs WHERE successor=?', (scene,)).fetchall()
            require(pending, 'SCENE_NOT_FOUND', scene)
            cfg = None
        else:
            cfg = load(row[0])
        entries = db.execute(
            'SELECT id,source,successor,version,state,transfer,data FROM handoffs WHERE source=? OR successor=? ORDER BY id',
            (scene, scene)).fetchall()
        result = dict(scene=scene, handoffs=[])
        if cfg is not None:
            result['base_tick'] = base_tick(cfg)
            result['authority'] = authority_scene(db, scene)
        for row_id, source, successor, version, state, transfer, data in entries:
            record = load(data)
            item = dict(id=row_id, source=source, successor=successor, version=version,
                        state=state, transfer=transfer)
            snapshot = record.get('snapshot', {})
            in_transit = sorted(id_ for id_, batch in snapshot.get('water_batches', {}).items()
                                if load(batch)['arrived'] is None)
            pending_orders = sorted(id_ for id_, order in snapshot.get('valve_orders', {}).items()
                                    if load(order)['state'] == 'PENDING')
            item['snapshot'] = dict(in_transit=in_transit, pending_orders=pending_orders)
            if state == EFFECTIVE:
                target = db.execute('SELECT version,tick,config FROM scenarios WHERE scene=?', (successor,)).fetchone()
                if target:
                    successor_cfg = load(target[2])
                    item['successor_version'] = target[0]
                    item['successor_tick'] = target[1]
                    item['successor_base_tick'] = base_tick(successor_cfg)
                    facts = Facts(db, successor, target[0])
                    item['delivered'] = {id_: batch['arrived'] for id_, batch in facts.rows('water_batches').items()
                                         if id_ in in_transit}
                    item['applied_orders'] = {id_: order['state'] for id_, order in facts.rows('valve_orders').items()
                                              if id_ in pending_orders}
            result['handoffs'].append(item)
        return result
