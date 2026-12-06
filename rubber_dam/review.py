from itertools import combinations, product
from fractions import Fraction as F

from . import simulation
from .model import (SEGMENTS, Rejected, dump, fields, head, height, integer,
                    load, require, segment, text, wire)
from .storage import connect, transaction

STRATEGIES = ('earliest', 'fewest')
DEFAULT_STRATEGY = 'earliest'
MAX_BEATS = 4
MAX_TRAJECTORIES = 64
MAX_REPORTS = 10
INVARIANT = ('LEDGER_INVARIANT', 'GAS_BALANCE', 'WATER_BALANCE')
VALVES = ('HOLD', 'FILL', 'VENT')
STATUS = ('NORMAL', 'HIGH')


def parse_report(obj):
    fields(obj, {'id', 'tick', 'height', 'head', 'status'}, {'id', 'tick'})
    claims = [name for name in ('height', 'head', 'status') if name in obj]
    require(len(claims) == 1, 'INVALID_INPUT', 'report claim')
    report = dict(id=text(obj['id']), tick=integer(obj['tick'], 1, 120))
    if 'height' in obj:
        evidence = fields(obj['height'], {'segment', 'value'}, {'segment', 'value'})
        report['height'] = dict(segment=segment(evidence['segment']), value=height(evidence['value']))
    elif 'head' in obj:
        report['head'] = head(obj['head'])
    else:
        require(obj['status'] in STATUS, 'INVALID_INPUT', 'status')
        report['status'] = obj['status']
    return report


def parse_reports(value, minimum=0):
    require(isinstance(value, list) and minimum <= len(value) <= MAX_REPORTS,
            'INVALID_INPUT', f'reports {minimum}..{MAX_REPORTS}')
    reports = [parse_report(item) for item in value]
    require(len({report['id'] for report in reports}) == len(reports), 'INVALID_INPUT', 'duplicate report id')
    return sorted(reports, key=lambda report: report['id'])


def parse_paper(obj):
    fields(obj, {'scene', 'paper', 'version', 'beats'}, {'scene', 'paper', 'version', 'beats'})
    raw_beats = obj['beats']
    require(isinstance(raw_beats, list) and 1 <= len(raw_beats) <= MAX_BEATS,
            'INVALID_INPUT', f'beats 1..{MAX_BEATS}')
    beats, total = [], 1
    for item in raw_beats:
        fields(item, {'inflow', 'combos'}, {'combos'})
        require(isinstance(item['combos'], list) and item['combos'], 'INVALID_INPUT', 'combos')
        combos = []
        for raw in item['combos']:
            fields(raw, SEGMENTS)
            combo = {}
            for s in SEGMENTS:
                if s in raw:
                    require(raw[s] in VALVES, 'INVALID_INPUT', 'valve')
                    combo[s] = raw[s]
            if combo not in combos:
                combos.append(combo)
        total *= len(combos)
        require(total <= MAX_TRAJECTORIES, 'INVALID_INPUT', 'trajectories')
        beats.append(dict(inflow=integer(item.get('inflow', 0), 0, 100), combos=combos))
    return dict(scene=text(obj['scene']), paper=text(obj['paper']),
                version=integer(obj['version'], 0, 120), beats=beats)


def parse_submit(obj):
    fields(obj, {'scene', 'paper', 'key', 'strategy', 'reports'}, {'scene', 'paper', 'key', 'reports'})
    strategy = obj.get('strategy', DEFAULT_STRATEGY)
    require(strategy in STRATEGIES, 'INVALID_INPUT', 'strategy')
    return dict(scene=text(obj['scene']), paper=text(obj['paper']), key=text(obj['key']),
                strategy=strategy, reports=parse_reports(obj['reports']))


def parse_amend(obj):
    fields(obj, {'scene', 'paper', 'key', 'slip', 'reports'}, {'scene', 'paper', 'key', 'slip', 'reports'})
    return dict(scene=text(obj['scene']), paper=text(obj['paper']), key=text(obj['key']),
                slip=text(obj['slip']), reports=parse_reports(obj['reports'], minimum=1))


def claim_of(report):
    if 'height' in report:
        return dict(height=report['height'])
    if 'head' in report:
        return dict(head=report['head'])
    return dict(status=report['status'])


def actual_of(report, observed):
    if 'height' in report:
        return observed['heights'][report['height']['segment']]
    if 'head' in report:
        return observed['d']
    return observed['status']


def holds(report, observed):
    return actual_of(report, observed) == (report['height']['value'] if 'height' in report
                                           else report['head'] if 'head' in report
                                           else report['status'])


def trajectories(db, cfg, paper):
    """Replay the recorded events up to the paper's base version into a private
    in-memory ledger, then walk every allowed combination sequence onward.
    Only sequences that survive every beat under the normal business rules
    come back as legal; the real ledger is never touched."""
    scene = paper['scene']
    base = db.execute('SELECT request FROM events WHERE scene=? AND version<=? ORDER BY version',
                      (scene, paper['version'])).fetchall()
    legal, failures = [], []
    for sequence in product(*(beat['combos'] for beat in paper['beats'])):
        with connect(':memory:') as replay:
            simulation.start(replay, cfg)
            for (payload,) in base:
                simulation.step(replay, load(payload), 'joint')
            observed, beats = {}, []
            tick = paper['version']
            try:
                for index, combo in enumerate(sequence):
                    tick = paper['version'] + index + 1
                    step_req = dict(scene=scene, key=f'\0review:{tick}', version=tick - 1, tick=tick,
                                    inflow=paper['beats'][index]['inflow'], valves=combo)
                    river = simulation.step(replay, step_req, 'joint')['river']
                    observed[tick] = dict(tick=tick, d=F(river['d']), status=river['status'],
                                          heights={s: F(river['flows'][s]['height']) for s in SEGMENTS})
                    beats.append(observed[tick])
            except Rejected as exc:
                require(exc.code not in INVARIANT, exc.code, exc.detail)
                failures.append(dict(combos=list(sequence), tick=tick, code=exc.code, detail=exc.detail))
                continue
            legal.append(dict(combos=list(sequence), observed=observed, beats=beats))
    return legal, failures


def pick_rejection(strategy, reports, sat):
    """Choose the minimal incompatible set of report ids: every proper removal
    must restore consistency, so the slip itself proves the reports cannot
    hold simultaneously. 'earliest' narrows to the first conflicting beat;
    'fewest' minimizes the count, ties broken by sorted ids."""
    count = len(sat[0])

    def consistent(indices):
        return any(all(sat[i][j] for i in indices) for j in range(count))

    def minimal(indices):
        found = []
        for size in range(1, len(indices) + 1):
            for subset in combinations(indices, size):
                if not consistent(subset) and all(consistent([i for i in subset if i != x]) for x in subset):
                    found.append(tuple(sorted(reports[i]['id'] for i in subset)))
        return found

    if strategy == 'fewest':
        chosen = min(minimal(tuple(range(len(reports)))), key=lambda ids: (len(ids), ids))
        return list(chosen), None
    for tick in sorted({report['tick'] for report in reports}):
        eligible = tuple(i for i, report in enumerate(reports) if report['tick'] <= tick)
        if not consistent(eligible):
            chosen = min(minimal(eligible), key=lambda ids: (len(ids), ids))
            return list(chosen), tick
    raise AssertionError('reports are consistent')


def grade(db, cfg, paper, reports, strategy):
    legal, failures = trajectories(db, cfg, paper)
    receipt = dict(scene=paper['scene'], paper=paper['paper'], strategy=strategy)
    if not legal:
        return dict(receipt, kind='INVALID', reason='NO_LEGAL_TRAJECTORY', failures=failures)
    first, last = paper['version'] + 1, paper['version'] + len(paper['beats'])
    for report in reports:
        require(first <= report['tick'] <= last, 'INVALID_INPUT', f"report {report['id']} tick {first}..{last}")
    sat = [[holds(report, trajectory['observed'][report['tick']]) for trajectory in legal]
           for report in reports]
    for j, trajectory in enumerate(legal):
        if all(row[j] for row in sat):
            return dict(receipt, kind='PASS',
                        witness=dict(combos=trajectory['combos'], beats=trajectory['beats']),
                        reports={r['id']: dict(tick=r['tick'], claim=claim_of(r),
                                               actual=actual_of(r, trajectory['observed'][r['tick']]))
                                 for r in reports})
    rejected, tick = pick_rejection(strategy, reports, sat)
    receipt.update(kind='REJECTED', rejected=rejected, submitted=[r['id'] for r in reports])
    if tick is not None:
        receipt['tick'] = tick
    return receipt


def event_row(db, scene, key):
    return db.execute('SELECT request,receipt,paper,kind,reports,strategy FROM review_events '
                      'WHERE scene=? AND key=?', (scene, key)).fetchone()


def get_paper(db, scene, paper_id):
    row = db.execute('SELECT data FROM review_papers WHERE scene=? AND id=?', (scene, paper_id)).fetchone()
    require(row is not None, 'PAPER_NOT_FOUND', paper_id)
    return load(row[0])


def record(db, req, kind, slip, reports, receipt, strategy):
    db.execute('INSERT INTO review_events VALUES (?,?,?,?,?,?,?,?,?)',
               (req['scene'], req['key'], req['paper'], kind, slip, dump(req),
                dump(reports), dump(receipt), strategy))


def create(db, obj):
    req = parse_paper(obj)
    with transaction(db, write=True):
        cfg, version, _ = simulation.scenario(db, req['scene'])
        require(cfg['mode'] == 'joint', 'MODE_MISMATCH', 'joint')
        require(req['version'] <= version, 'INVALID_INPUT', 'version not submitted')
        require(req['version'] + len(req['beats']) <= cfg['ticks'], 'INVALID_INPUT', 'beats beyond scenario ticks')
        prior = db.execute('SELECT data FROM review_papers WHERE scene=? AND id=?',
                           (req['scene'], req['paper'])).fetchone()
        if prior:
            require(prior[0] == dump(req), 'PAPER_CONFLICT', req['paper'])
        else:
            db.execute('INSERT INTO review_papers VALUES (?,?,?)', (req['scene'], req['paper'], dump(req)))
        return wire(dict(kind='PAPER', **req))


def submit(db, obj):
    req = parse_submit(obj)
    with transaction(db, write=True):
        cfg, _, _ = simulation.scenario(db, req['scene'])
        prior = event_row(db, req['scene'], req['key'])
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', req['key'])
            return load(prior[1])
        paper = get_paper(db, req['scene'], req['paper'])
        receipt = wire(grade(db, cfg, paper, req['reports'], req['strategy']))
        record(db, req, 'SUBMIT', None, req['reports'], receipt, req['strategy'])
        return receipt


def amend(db, obj):
    req = parse_amend(obj)
    with transaction(db, write=True):
        cfg, _, _ = simulation.scenario(db, req['scene'])
        prior = event_row(db, req['scene'], req['key'])
        if prior:
            require(prior[0] == dump(req), 'KEY_CONFLICT', req['key'])
            return load(prior[1])
        paper = get_paper(db, req['scene'], req['paper'])
        slip = event_row(db, req['scene'], req['slip'])
        slip_receipt = load(slip[1]) if slip else None
        require(slip is not None and slip[2] == req['paper'] and slip_receipt['kind'] == 'REJECTED',
                'SLIP_NOT_FOUND', req['slip'])
        require(db.execute('SELECT 1 FROM review_events WHERE scene=? AND slip=?',
                           (req['scene'], req['slip'])).fetchone() is None, 'SLIP_SUPERSEDED', req['slip'])
        scope = set(slip_receipt['rejected'])
        merged = {report['id']: report for report in parse_reports(load(slip[4]))}
        for change in req['reports']:
            require(change['id'] in scope, 'AMEND_SCOPE', change['id'])
            merged[change['id']] = change
        reports = sorted(merged.values(), key=lambda report: report['id'])
        receipt = wire(grade(db, cfg, paper, reports, slip[5]))
        record(db, req, 'AMEND', req['slip'], reports, receipt, slip[5])
        return receipt


def show(db, scene, paper_id=None):
    with transaction(db):
        cfg, version, tick = simulation.scenario(db, scene)
        sql, args = 'SELECT id,data FROM review_papers WHERE scene=?', [scene]
        if paper_id is not None:
            sql, args = sql + ' AND id=?', [scene, paper_id]
        papers = {}
        for pid, data in db.execute(sql + ' ORDER BY id', args).fetchall():
            rows = db.execute('SELECT key,kind,slip,reports,receipt,strategy FROM review_events '
                              'WHERE scene=? AND paper=? ORDER BY rowid', (scene, pid)).fetchall()
            successors = {row[2]: row[0] for row in rows if row[2]}
            events = [dict(key=key, kind=kind, slip=slip, strategy=strategy, reports=load(reports),
                           receipt=load(receipt), successor=successors.get(key))
                      for key, kind, slip, reports, receipt, strategy in rows]
            papers[pid] = dict(paper=load(data), events=events)
        require(paper_id is None or papers, 'PAPER_NOT_FOUND', paper_id)
        return dict(scene=scene, mode=cfg['mode'], version=version, tick=tick, papers=papers)
