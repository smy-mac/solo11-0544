from fractions import Fraction as F

from .model import SEGMENTS, require


def initial(facts, limits):
    for s, limit in limits.items():
        facts.put('anchor_sections', s, dict(state='IN_SERVICE', generation=0, limit=F(limit)))


def head_delta(u, d, backflow=False):
    delta = F(u) - F(d)
    return abs(delta) if backflow else max(F(0), delta)


def validate_reset(section, evidence, delta):
    require(section['state'] == 'COLLAPSED', 'RESET_STATE')
    require(evidence['generation'] == section['generation'], 'STALE_WITNESS')
    require(delta <= 1 and 4 * delta < F(section['limit']), 'RESET_HEAD')


def advance(facts, sections, delta, heights, restored, tick):
    record = {}
    candidates = []
    for s in SEGMENTS:
        section = sections[s]
        h = F(0) if section['state'] == 'COLLAPSED' or s == restored else heights[s]
        limit = F(section['limit'])
        load = 2 * delta * h
        reason = 'RESET' if s == restored else 'COLLAPSED' if section['state'] == 'COLLAPSED' else 'WITHIN_LIMIT'
        if reason == 'WITHIN_LIMIT' and load >= limit:
            candidates.append(s)
            reason = 'DEFERRED'
        record[s] = dict(trial_height=h, load=load, limit=limit, utilization=load / limit, reason=reason, height=h)
    selected = max(candidates, key=lambda s: record[s]['utilization']) if candidates else None
    for s, item in record.items():
        section = sections[s]
        if s == selected:
            section.update(state='COLLAPSED', generation=section['generation'] + 1)
            item.update(reason='COLLAPSE', height=F(0))
        elif s == restored:
            section['state'] = 'IN_SERVICE'
        if s in candidates:
            id_ = f'overload:{tick}:{s}'
            item['id'] = id_
            facts.put('overload_records', id_, dict(item, segment=s, tick=tick, generation=section['generation']))
        section['last'] = dict(item, tick=tick)
        facts.put('anchor_sections', s, section)
    return dict(segments=record, candidates=candidates, selected=selected, delta=delta)
