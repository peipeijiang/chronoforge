"""Portable timing skeleton. Never copy arbitrary plan fields into a template.

bindings is a *new* plan (including source and authorized assets), with shot
ends optional. Supply new speech.lines in playback order; the skeleton can
supply their timings, modes and anonymous role IDs. No sample is inherited.
"""
import copy
import math
from scripts.gate.media import RATIOS, require


def number(value, label):
    require(type(value) in (int, float) and math.isfinite(value), f'Invalid {label}')
    return value


def span(value, label, limit=math.inf):
    require(isinstance(value, (tuple, list)) and len(value) == 2, f'Expected {label}=[start,end]')
    a, b = (number(t, label) for t in value)
    require(0 <= a < b <= limit + .001, f'Invalid {label}: {a}–{b}')
    return [a, b]


def nodes(shot, seconds, *, portable=False):
    """Action times are source-shot local seconds. Descriptions are local only."""
    result = []
    for action in shot.get('actions', []):
        if isinstance(action, dict):
            at = number(action.get('at', action.get('start')), 'action time')
            row = {'at': at}
            if 'end' in action:
                row['end'] = span([at, action['end']], 'action', seconds)[1]
            if not portable:
                row.update({key: action[key] for key in ('label', 'action', 'type') if key in action})
            elif action.get('type') in ('cut', 'hold', 'gesture', 'product', 'transition'):
                row['type'] = action['type']
        else:
            at = number(action, 'action time')
            row = {'at': at}
        require(0 <= at <= seconds + .001, 'Action outside shot')
        result.append(row)
    return result


def make_template(plan):
    ratio = plan.get('ratio', '9:16')
    require(ratio in RATIOS, 'Unsupported template ratio')
    out = dict(schema='chronoforge.template/1', ratio=ratio, shots=[], lines=[], overlays=[])
    for flag in ('source_has_subtitles', 'source_has_music'):
        if type(plan.get(flag)) is bool:
            out[flag] = plan[flag]
    roles, refs, ids = {}, {}, {}
    begin = 0
    for shot in plan['shots']:
        end = span([begin, shot['end']], 'shot')[1]
        slots = [refs.setdefault(key, f'asset{len(refs)+1}') for key in shot.get('refs', plan.get('refs', {}))]
        out['shots'].append(dict(end=end, actions=nodes(shot, end-begin, portable=True), refs=slots))
        begin = end
    require(begin > 0, 'Empty template')
    for line in plan.get('speech', {}).get('lines', []):
        a, b = span([line['start'], line['end']], 'line', begin)
        mode = line.get('mode')
        require(mode in ('onscreen', 'offscreen'), 'Bind line mode before exporting')
        role = roles.setdefault(line['role'], f'role{len(roles)+1}')
        key = f'L{len(ids)+1}'
        require(line['id'] not in ids, 'Duplicate line id')
        ids[line['id']] = key
        out['lines'].append(dict(id=key, start=a, end=b, role=role, mode=mode))
    for item in plan.get('overlays', []):
        cue = dict(kind='sticker' if item.get('kind') == 'sticker' else 'subtitle')
        if 'line_id' in item:
            cue['line_id'] = ids[item['line_id']]
        if 'start' in item or 'end' in item:
            cue['start'], cue['end'] = span([item['start'], item['end']], 'cue')
        out['overlays'].append(cue)
    return out


def apply_template(template, bindings):
    require(template.get('schema') == 'chronoforge.template/1', 'Unsupported template')
    # Reconstruct through the same allowlist. A hand-edited template must not
    # inject voice, prompt, filename or authorization fields into the new plan.
    skeleton = make_template({**template, 'speech': {'lines': template['lines']}})
    plan = copy.deepcopy(bindings)
    require(plan.get('source') and len(plan.get('shots', [])) == len(skeleton['shots']),
            'Bind source and one new shot prompt per template shot')
    for key in ('ratio', 'source_has_subtitles', 'source_has_music'):
        if key in skeleton:
            plan.setdefault(key, skeleton[key])
    asset_map = {}
    for target, structure in zip(plan['shots'], skeleton['shots']):
        require(target.get('prompt') and target.get('end', structure['end']) == structure['end'],
                'Supply a new shot prompt without changing the template cut')
        target['end'] = structure['end']
        if structure['actions']:
            target.setdefault('actions', structure['actions'])
        keys = list(target.get('refs', plan.get('refs', {})))
        require(len(keys) >= len(structure['refs']), 'Bind all reference slots with new assets')
        for slot, key in zip(structure['refs'], keys):
            require(asset_map.setdefault(slot, key) == key, 'Inconsistent reference role order')
    lines = plan.get('speech', {}).get('lines', [])
    role_map, ids = {}, {}
    if skeleton['lines']:
        require(len(lines) == len(skeleton['lines']), 'Supply one localized line per template line')
        for line, cue in zip(lines, skeleton['lines']):
            for key in ('id', 'role', 'mode', 'start', 'end'):
                line.setdefault(key, cue[key])
            require(line.get('target') and role_map.setdefault(cue['role'], line['role']) == line['role'],
                    'Bind a translation and consistent speaker for every line')
            ids[cue['id']] = line['id']
    for item, cue in zip(plan.get('overlays', []), skeleton['overlays']):
        if 'line_id' in cue:
            item.setdefault('line_id', ids[cue['line_id']])
        for key in ('kind', 'start', 'end'):
            if key in cue:
                item.setdefault(key, cue[key])
    return plan
