from fractions import Fraction as F

from .model import SEGMENTS, require


def initial(facts, config):
    for reach in ('U', 'D'):
        facts.put('reaches', reach, dict(volume=F(config[reach]), initial_volume=F(config[reach]),
                                                peak=None, peak_tick=None, total_out=F(0), total_in=F(0)))


def freeze(facts, tick, inflow, tailwater=F(0)):
    upstream, downstream = (facts.get('reaches', s) for s in ('U', 'D'))
    prior_u, prior_d = F(upstream['volume']), F(downstream['volume'])
    arrivals = {id_: row for id_, row in facts.rows('water_batches').items() if row['arrived'] is None}
    require(all(row['due'] == tick for row in arrivals.values()), 'LEDGER_INVARIANT', 'arrival tick')
    arrived_u = sum((F(row['volume']) for row in arrivals.values() if row.get('destination') == 'U'), F(0))
    arrived_d = sum((F(row['volume']) for row in arrivals.values() if row.get('destination') != 'U'), F(0))
    wu, wd = prior_u + inflow + arrived_u, prior_d + tailwater + arrived_d
    return dict(u=wu / 2, d=wd / 4, wu=wu, wd=wd, prior_u=prior_u, prior_d=prior_d,
                arrivals=arrivals, arrived=arrived_u + arrived_d, arrived_u=arrived_u, arrived_d=arrived_d,
                inflow=F(inflow), tailwater=F(tailwater), tick=tick,
                upstream=upstream, downstream=downstream)


def advance(facts, frozen, heights, drill=False):
    u, d, wu, wd, tick = (frozen[k] for k in ('u', 'd', 'wu', 'wd', 'tick'))
    backflow = drill and d > u
    flows = {}
    for s in SEGMENTS:
        h = heights[s]
        if backflow:
            coefficient = F(1, 2) if u > h else F(1)
            reason = 'UPSTREAM_HEAD' if d <= u else 'BELOW_CREST' if d <= h else 'SUBMERGED' if u > h else 'FREE'
            demand = 2 * max(F(0), d - max(u, h)) * coefficient
        else:
            coefficient = F(1, 2) if d > h else F(1)
            reason = 'DOWNSTREAM_HEAD' if u <= d else 'BELOW_CREST' if u <= h else 'SUBMERGED' if d > h else 'FREE'
            demand = 2 * max(F(0), u - max(d, h)) * coefficient
        flows[s] = dict(height=h, coefficient=coefficient, reason=reason, demand=demand)
    total = sum(item['demand'] for item in flows.values())
    out = min(wd, d)
    if backflow:
        # 默认分配原则：自然出流按需求优先结清，两段回流共享剩余水头差预算并按需求同比减量。
        # 预算来自投影约束：本拍回流视为已到 U，投影水头 U 不得高过 D，即 2*(wu+R) <= wd-out-R。
        budget = max(F(0), wd - out - 2 * wu) / 3
        share = min(F(1), budget / total) if total else F(0)
    else:
        share = min(F(1), wu / total) if total else F(0)
    for id_, row in frozen['arrivals'].items():
        facts.put('water_batches', id_, dict(row, arrived=tick))
    for s, item in flows.items():
        volume = item['demand'] * share
        item.update(flow=volume, batch=None)
        if volume:
            id_ = f'{"back" if backflow else "water"}:{tick}:{s}'
            item['batch'] = id_
            batch = dict(segment=s, source=tick, due=tick + 1, arrived=None, volume=volume)
            if drill:
                batch['destination'] = 'U' if backflow else 'D'
            facts.put('water_batches', id_, batch)
    issued = sum((item['flow'] for item in flows.values()), F(0))
    require(issued == total * share, 'WATER_BALANCE', 'allocation')
    forwarded, returned = (F(0), issued) if backflow else (issued, F(0))
    end_u, end_d = wu - forwarded, wd - out - returned
    lhs = end_u + end_d + issued + out
    rhs = frozen['prior_u'] + frozen['prior_d'] + frozen['arrived'] + frozen['inflow'] + frozen['tailwater']
    require(lhs == rhs and min(end_u, end_d) >= 0, 'WATER_BALANCE')
    require(not backflow or 2 * (wu + returned) <= wd - out - returned, 'WATER_BALANCE', 'projection')
    upstream, downstream = frozen['upstream'], frozen['downstream']
    upstream.update(volume=end_u, total_in=F(upstream['total_in']) + frozen['inflow'])
    downstream.update(volume=end_d, total_out=F(downstream['total_out']) + out,
                      total_in=F(downstream['total_in']) + frozen['tailwater'])
    require(end_u + end_d + issued + downstream['total_out'] + F(upstream['total_out'])
            == F(upstream['initial_volume']) + F(downstream['initial_volume'])
            + upstream['total_in'] + downstream['total_in'], 'WATER_BALANCE', 'cumulative')
    if downstream['peak'] is None or d > F(downstream['peak']):
        downstream.update(peak=d, peak_tick=tick)
    facts.put('reaches', 'U', upstream)
    facts.put('reaches', 'D', downstream)
    id_ = f'station:{tick}'
    ledger = dict(id=id_, tick=tick, u=u, d=d, status='HIGH' if d >= F(3, 2) else 'NORMAL', out=out,
                  wu=wu, wd=wd, end_u=end_u, end_d=end_d, flows=flows, share=share, sent=forwarded,
                  arrived=frozen['arrived'], arrivals=list(frozen['arrivals']), inflow=frozen['inflow'],
                  prior_u=frozen['prior_u'], prior_d=frozen['prior_d'],
                  balance=dict(start=rhs, end=lhs), peak=downstream['peak'], peak_tick=downstream['peak_tick'],
                  total_out=downstream['total_out'], total_in=upstream['total_in'])
    if drill:
        ledger.update(tailwater=frozen['tailwater'], arrived_u=frozen['arrived_u'], arrived_d=frozen['arrived_d'],
                      direction='BACKFLOW' if backflow else 'FORWARD' if u > d else 'LEVEL',
                      returned=returned, total_tailwater=downstream['total_in'])
    facts.put('station_ledger', id_, ledger)
    return ledger
