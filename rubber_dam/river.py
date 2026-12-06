from fractions import Fraction as F

from .model import SEGMENTS, require


def initial(facts, config):
    for reach in ('U', 'D'):
        facts.put('reaches', reach, dict(volume=F(config[reach]), initial_volume=F(config[reach]),
                                                peak=None, peak_tick=None, total_out=F(0), total_in=F(0)))


def freeze(facts, tick, inflow):
    upstream, downstream = (facts.get('reaches', s) for s in ('U', 'D'))
    prior_u, prior_d = F(upstream['volume']), F(downstream['volume'])
    arrivals = {id_: row for id_, row in facts.rows('water_batches').items() if row['arrived'] is None}
    require(all(row['due'] == tick for row in arrivals.values()), 'LEDGER_INVARIANT', 'arrival tick')
    arrived = sum((F(row['volume']) for row in arrivals.values()), F(0))
    wu, wd = prior_u + inflow, prior_d + arrived
    return dict(u=wu / 2, d=wd / 4, wu=wu, wd=wd, prior_u=prior_u, prior_d=prior_d,
                arrivals=arrivals, arrived=arrived, inflow=F(inflow), tick=tick,
                upstream=upstream, downstream=downstream)


def advance(facts, frozen, heights):
    u, d, wu, wd, tick = (frozen[k] for k in ('u', 'd', 'wu', 'wd', 'tick'))
    flows = {}
    for s in SEGMENTS:
        h = heights[s]
        coefficient = F(1, 2) if d > h else F(1)
        reason = 'DOWNSTREAM_HEAD' if u <= d else 'BELOW_CREST' if u <= h else 'SUBMERGED' if d > h else 'FREE'
        flows[s] = dict(height=h, coefficient=coefficient, reason=reason,
                        demand=2 * max(F(0), u - max(d, h)) * coefficient)
    total = sum(item['demand'] for item in flows.values())
    share = min(F(1), wu / total) if total else F(0)
    for id_, row in frozen['arrivals'].items():
        facts.put('water_batches', id_, dict(row, arrived=tick))
    for s, item in flows.items():
        volume = item['demand'] * share
        item.update(flow=volume, batch=None)
        if volume:
            id_ = f'water:{tick}:{s}'
            item['batch'] = id_
            facts.put('water_batches', id_, dict(segment=s, source=tick, due=tick + 1, arrived=None, volume=volume))
    sent = sum((item['flow'] for item in flows.values()), F(0))
    require(sent == total * share, 'WATER_BALANCE', 'allocation')
    out = min(wd, d)
    end_u, end_d = wu - sent, wd - out
    lhs = end_u + end_d + sent + out
    rhs = frozen['prior_u'] + frozen['prior_d'] + frozen['arrived'] + frozen['inflow']
    require(lhs == rhs and min(end_u, end_d) >= 0, 'WATER_BALANCE')
    upstream, downstream = frozen['upstream'], frozen['downstream']
    upstream.update(volume=end_u, total_in=F(upstream['total_in']) + frozen['inflow'])
    downstream.update(volume=end_d, total_out=F(downstream['total_out']) + out)
    require(end_u + end_d + sent + downstream['total_out'] + F(downstream.get('total_bypass', 0))
            == F(upstream['initial_volume']) + F(downstream['initial_volume'])
            + upstream['total_in'], 'WATER_BALANCE', 'cumulative')
    if downstream['peak'] is None or d > F(downstream['peak']):
        downstream.update(peak=d, peak_tick=tick)
    facts.put('reaches', 'U', upstream)
    facts.put('reaches', 'D', downstream)
    id_ = f'station:{tick}'
    ledger = dict(id=id_, tick=tick, u=u, d=d, status='HIGH' if d >= F(3, 2) else 'NORMAL', out=out,
                  wu=wu, wd=wd, end_u=end_u, end_d=end_d, flows=flows, share=share, sent=sent,
                  arrived=frozen['arrived'], arrivals=list(frozen['arrivals']), inflow=frozen['inflow'],
                  prior_u=frozen['prior_u'], prior_d=frozen['prior_d'],
                  balance=dict(start=rhs, end=lhs), peak=downstream['peak'], peak_tick=downstream['peak_tick'],
                  total_out=downstream['total_out'], total_in=upstream['total_in'])
    facts.put('station_ledger', id_, ledger)
    return ledger


def bypass(facts, ledger, volume):
    """当拍常规出流完成后，从仍在 D 的水中旁排固定份量。

    旁排水量单独记 total_bypass，不并入自然出流 total_out；逐拍两侧
    （期末 U、D、在途、下泄、旁排）与累计两侧都重新对平。"""
    volume = F(volume)
    downstream = facts.get('reaches', 'D')
    end_d = F(downstream['volume'])
    require(F(0) < volume <= end_d, 'BYPASS_WATER')
    end_d -= volume
    downstream.update(volume=end_d, total_bypass=F(downstream.get('total_bypass', 0)) + volume)
    facts.put('reaches', 'D', downstream)
    upstream = facts.get('reaches', 'U')
    require(F(ledger['end_u']) + end_d + F(ledger['sent']) + F(ledger['out']) + volume
            == F(ledger['balance']['start']), 'WATER_BALANCE', 'bypass')
    require(F(ledger['end_u']) + end_d + F(ledger['sent']) + F(downstream['total_out'])
            + F(downstream['total_bypass'])
            == F(upstream['initial_volume']) + F(downstream['initial_volume'])
            + F(upstream['total_in']), 'WATER_BALANCE', 'cumulative')
    ledger.update(end_d=end_d, bypass=volume)
    facts.put('station_ledger', ledger['id'], ledger)
    return ledger
