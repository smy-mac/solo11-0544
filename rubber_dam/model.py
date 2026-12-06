import json
import re
from fractions import Fraction

SEGMENTS = ('A', 'B')
MODES = ('joint', 'air', 'river', 'anchors')


class Rejected(ValueError):
    def __init__(self, code, detail=''):
        self.code, self.detail = code, detail
        super().__init__(f'{code}: {detail}')


def require(condition, code, detail=''):
    if not condition:
        raise Rejected(code, detail)


def fields(obj, allowed, required=()):
    require(isinstance(obj, dict), 'INVALID_INPUT', 'expected object')
    require(set(required) <= obj.keys() <= set(allowed), 'INVALID_INPUT',
            f'fields: missing {sorted(set(required) - obj.keys())}, unknown {sorted(obj.keys() - set(allowed))}')
    return obj


def text(value):
    require(isinstance(value, str) and bool(value.strip()), 'INVALID_INPUT', 'identifier')
    return value


def integer(value, low, high):
    require(type(value) is int and low <= value <= high, 'INVALID_INPUT', f'integer {low}..{high}')
    return value


def head(value):
    if type(value) is int:
        return Fraction(integer(value, 0, 12100))
    require(isinstance(value, str) and re.fullmatch(r'[0-9]+/[0-9]+', value), 'INVALID_INPUT', 'head fraction')
    numerator_text, denominator_text = (part.lstrip('0') or '0' for part in value.split('/'))
    require(len(numerator_text) <= 8 and len(denominator_text) <= 4, 'INVALID_INPUT', 'head range')
    numerator, denominator = int(numerator_text), int(denominator_text)
    require(1 <= denominator <= 1000 and numerator <= 12100 * denominator, 'INVALID_INPUT', 'head range')
    return Fraction(numerator, denominator)


def height(value):
    value = head(value)
    require(value in (0, 1, 2), 'INVALID_INPUT', 'height')
    return value


def wire(value):
    if isinstance(value, Fraction):
        return f'{value.numerator}/{value.denominator}'
    if isinstance(value, dict):
        return {key: wire(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(item) for item in value]
    return value


def dump(value):
    return json.dumps(wire(value), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def load(source):
    def pairs(items):
        obj = dict(items)
        require(len(obj) == len(items), 'INVALID_INPUT', 'duplicate field')
        return obj
    return json.loads(source, object_pairs_hook=pairs)


def segment(value):
    require(value in SEGMENTS, 'INVALID_INPUT', 'segment')
    return value


def evidence(obj, revival, joint):
    keys = {'segment', 'generation', 'witness'}
    if revival and joint:
        keys |= {'seal_generation', 'seal_witness'}
    fields(obj, keys, keys)
    result = dict(obj, segment=segment(obj['segment']), generation=integer(obj['generation'], 0, 120),
                  witness=text(obj['witness']))
    if revival and joint:
        result.update(seal_generation=integer(obj['seal_generation'], 0, 120), seal_witness=text(obj['seal_witness']))
    return result


def config(obj):
    base = {'scene', 'mode', 'ticks'}
    require(isinstance(obj, dict) and obj.get('mode') in MODES, 'INVALID_INPUT', 'mode')
    mode = obj['mode']
    allowed = set(base)
    if mode in ('joint', 'air'):
        allowed.add('gas')
    if mode in ('joint', 'anchors'):
        allowed.add('limits')
    if mode in ('joint', 'river'):
        allowed |= {'U', 'D'}
    fields(obj, allowed, base)
    result = dict(scene=text(obj['scene']), mode=mode, ticks=integer(obj['ticks'], 1, 120))
    for name in allowed & {'U', 'D'}:
        result[name] = integer(obj.get(name, 0), 0, 100)
    for name, default, low, high in [('gas', 6, 0, 6), ('limits', 20, 1, 100)]:
        if name in allowed:
            values = fields(obj.get(name, {}), SEGMENTS)
            result[name] = {s: integer(values.get(s, default), low, high) for s in SEGMENTS}
    return result


def request(obj, mode):
    base = {'scene', 'key', 'version', 'tick'}
    allowed, required = set(base), set(base)
    if mode in ('joint', 'air'):
        allowed |= {'valves', 'tear', 'repair'}
    if mode in ('joint', 'anchors'):
        allowed.add('reset')
    if mode in ('joint', 'river'):
        allowed.add('inflow')
    if mode == 'joint':
        allowed.add('bypass')
    if mode in ('river', 'anchors'):
        required.add('heights')
    if mode == 'anchors':
        required |= {'u', 'd'}
    fields(obj, allowed | required, required)
    result = dict(scene=text(obj['scene']), key=text(obj['key']), version=integer(obj['version'], 0, 120),
                  tick=integer(obj['tick'], 1, 120))
    if 'valves' in allowed:
        result['valves'] = fields(obj.get('valves', {}), SEGMENTS)
        for value in result['valves'].values():
            require(value in ('HOLD', 'FILL', 'VENT'), 'INVALID_INPUT', 'valve')
    if 'inflow' in allowed:
        result['inflow'] = integer(obj.get('inflow', 0), 0, 100)
    if 'bypass' in obj:
        result['bypass'] = integer(obj['bypass'], 0, 100)
    if 'tear' in obj:
        result['tear'] = segment(obj['tear'])
    for name in ('repair', 'reset'):
        if name in obj:
            result[name] = evidence(obj[name], name == 'reset', mode == 'joint')
    if 'heights' in required:
        result['heights'] = {s: height(v) for s, v in fields(obj['heights'], SEGMENTS, SEGMENTS).items()}
    if mode == 'anchors':
        result.update(u=head(obj['u']), d=head(obj['d']))
    return result


def bypass_order(obj):
    allowed = {'scene', 'key', 'version', 'inflows', 'open', 'amount', 'quota'}
    fields(obj, allowed, allowed)
    result = dict(scene=text(obj['scene']), key=text(obj['key']), version=integer(obj['version'], 0, 120))
    inflows = obj['inflows']
    require(type(inflows) is list and 1 <= len(inflows) <= 8, 'INVALID_INPUT', 'inflows 1..8')
    result['inflows'] = [integer(value, 0, 100) for value in inflows]
    windows = obj['open']
    require(type(windows) is list, 'INVALID_INPUT', 'open')
    windows = [integer(value, 1, 120) for value in windows]
    require(len(set(windows)) == len(windows), 'INVALID_INPUT', 'open duplicate')
    result['open'] = sorted(windows)
    result['amount'] = integer(obj['amount'], 1, 100)
    result['quota'] = integer(obj['quota'], 1, 800)
    return result
