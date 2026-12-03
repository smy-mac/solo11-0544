from fractions import Fraction as F

from .model import SEGMENTS, require

GAS_COLUMNS = ('filled', 'vented', 'leaked', 'unloaded')


def shape(n, torn=False, fixed=False):
    maximum = 0 if fixed else 1 if torn else 2
    for h in range(maximum, -1, -1):
        capacity = 1 + F(h, 2)
        pressure = n / capacity
        if pressure >= (0, 2, 3)[h]:
            return dict(height=F(h), capacity=capacity, pressure=pressure,
                        basis='FIXED_ZERO' if fixed else 'TORN' if torn else 'INTACT')


def initial(facts, gas):
    for s, n in gas.items():
        facts.put('bags', s, dict(n=F(n), initial_n=F(n), valve='HOLD', pending=None, condition='INTACT',
                                  generation=0, totals=dict.fromkeys(GAS_COLUMNS, F(0)), **shape(F(n))))


def validate_repair(bag, evidence, delta, collapsed):
    require(not collapsed and bag['condition'] == 'TORN', 'REPAIR_STATE')
    require(evidence['generation'] == bag['generation'], 'STALE_WITNESS')
    require(bag['valve'] == 'HOLD' and bag['pending'] is None, 'REPAIR_VALVE')
    require(delta <= 1, 'REPAIR_HEAD')


def advance(facts, req, anchors, restored):
    bags, entries = {}, {}
    tick = req['tick']
    repaired = req.get('repair', {}).get('segment')
    for s in SEGMENTS:
        bag = facts.get('bags', s)
        collapsed = anchors.get(s, {}).get('state') == 'COLLAPSED'
        command = req['valves'].get(s)
        torn = req.get('tear') == s
        require(not (collapsed and (command or torn)), 'COLLAPSED_CONTROL', s)
        n = F(bag['n'])
        entry = dict(segment=s, tick=tick, before=n, filled=F(0), vented=F(0), leaked=F(0), unloaded=F(0),
                     reason='HOLD', order=None)
        if restored == s or repaired == s:
            bag.update(condition='INTACT', valve='HOLD')
            entry['reason'] = 'RESET' if restored == s else 'REPAIRED'
        if torn:
            require(bag['condition'] != 'TORN', 'ALREADY_TORN', s)
            bag.update(condition='TORN', generation=bag['generation'] + 1)
            entry['tear_generation'] = bag['generation']
        if bag['pending']:
            require(command is None, 'VENT_PENDING', s)
            order_id = bag['pending']
            order = facts.get('valve_orders', order_id)
            require(order['due'] == tick and order['state'] == 'PENDING', 'LEDGER_INVARIANT', order_id)
            facts.put('valve_orders', order_id, dict(order, state='APPLIED'))
            bag.update(valve='VENT', pending=None)
            entry.update(reason='VENT_APPLIED', order=order_id)
        elif command == 'VENT' and bag['valve'] != 'VENT':
            order_id = f'vent:{tick}:{s}'
            facts.put('valve_orders', order_id, dict(segment=s, requested=tick, due=tick + 1, valve='VENT', state='PENDING'))
            bag['pending'] = order_id
            entry.update(reason='VENT_PENDING', order=order_id)
        elif command:
            bag['valve'] = command
        if collapsed and restored != s:
            entry['reason'] = 'COLLAPSED'
        if bag['valve'] == 'FILL':
            entry['filled'] = min(F(3), 6 - n)
            if entry['order'] is None:
                entry['reason'] = 'FILL'
        elif bag['valve'] == 'VENT':
            entry['vented'] = min(F(3), n)
            if entry['order'] is None:
                entry['reason'] = 'VENT'
        n += entry['filled'] - entry['vented']
        if bag['condition'] == 'TORN' and not collapsed:
            entry['leaked'] = min(F(3), n)
            n -= entry['leaked']
        bag.update(n=n, **shape(n, bag['condition'] == 'TORN', collapsed or restored == s))
        bags[s], entries[s] = bag, entry
    return bags, entries


def collapse(facts, s, bag, entry):
    if bag['pending']:
        order_id = bag['pending']
        order = facts.get('valve_orders', order_id)
        facts.put('valve_orders', order_id, dict(order, state='CANCELLED'))
        entry['cancelled_order'] = order_id
    entry['unloaded'] = bag['n']
    bag.update(n=F(0), valve='HOLD', pending=None, **shape(F(0), fixed=True))


def post(facts, bags, entries):
    for s, bag in bags.items():
        item = entries[s]
        require(bag['n'] == item['before'] + item['filled'] - item['vented'] - item['leaked'] - item['unloaded']
                and 0 <= bag['n'] <= 6, 'GAS_BALANCE', s)
        id_ = f'gas:{item["tick"]}:{s}'
        totals = {name: F(bag['totals'][name]) + item[name] for name in GAS_COLUMNS}
        require(bag['n'] == F(bag['initial_n']) + totals['filled'] - totals['vented']
                - totals['leaked'] - totals['unloaded'], 'GAS_BALANCE', s)
        bag['totals'] = totals
        item.update(id=id_, after=bag['n'], totals=totals)
        facts.put('bags', s, bag)
        facts.put('gas_ledger', id_, item)
