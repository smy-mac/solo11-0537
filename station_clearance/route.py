from .circuit import status
from .model import PATHS, POS, TERMINAL, choice, ident, require, resources
from .store import dump, load
from .switch import ACTIONS as SWITCH_ACTIONS


def instance(ctx, key):
    result = ctx.one('route_instances', 'id=?', (ident(key),))
    require(result is not None, 'INSTANCE_NOT_FOUND', key)
    return result


def locks(ctx, key):
    return {row['resource'] for row in ctx.rows('resource_locks', 'instance=?', (key,))}


def intact(ctx, route):
    released = {row['resource'] for row in ctx.rows('releases', 'instance=?', (route['id'],))}
    return locks(ctx, route['id']) == set(resources(route['name'])) - released


def transition(ctx, route, new, **fields):
    if new != route['state']:
        ctx.db.execute('''INSERT INTO route_transitions(scene,instance,seq,old,new,event) VALUES (?,?,?,?,?,?)
            ON CONFLICT(scene,instance,seq) DO UPDATE SET new=excluded.new''',
                       (ctx.id, route['id'], ctx.seq, route['state'], new, ctx.event))
    ctx.update('route_instances', 'id=?', (route['id'],), state=new, **fields)


def switch_matches(ctx, direction):
    if direction is None:
        return True
    row = ctx.one('switches')
    if row['state'] != 'PROVEN_' + direction or row['p'] != POS[direction]:
        return False
    if row['proof'] == 'initial-N' and row['generation'] == 0:
        return direction == 'N'
    proof = ctx.one('switch_proofs', 'id=?', (row['proof'],))
    return bool(proof and proof['generation'] == row['generation'] and proof['p'] == row['p'])


def set_blockers(ctx, name):
    end, path, direction = PATHS[name]
    blockers = []
    for track in path:
        state = status(ctx, track)['state']
        if state != 'CLEAR':
            blockers.append([track, state])
    for resource in resources(name):
        owner = ctx.one('resource_locks', 'resource=?', (resource,))
        if owner:
            blockers.append([resource, 'LOCKED', owner['instance']])
    if not switch_matches(ctx, direction):
        blockers.append(['S', 'SWITCH_NOT_PROVEN', direction])
    for route in ctx.rows('route_instances'):
        if route['state'] in TERMINAL:
            continue
        if route['name'] == name:
            blockers.append([name, 'NAME_ACTIVE', route['id']])
        if PATHS[route['name']][0] == end and route['train'] is None and route['state'] != 'IN_USE' and route['prior'] != 'IN_USE':
            blockers.append([end, 'APPROACH_CONFLICT', route['id']])
    return dict(resources=list(resources(name)), approach=end, blockers=blockers)


def acquire(ctx, name, key):
    approached = status(ctx, PATHS[name][0])['state'] == 'OCCUPIED'
    state = 'APPROACH_LOCKED' if approached else 'ARMED'
    ctx.add('route_instances', id=key, name=name, state=state, approached=int(approached), set_event=ctx.event or 'fixture-binding')
    for resource in resources(name):
        ctx.add('resource_locks', resource=resource, instance=key)
    if ctx.seq is not None:
        ctx.add('route_transitions', instance=key, seq=ctx.seq, old=None, new=state, event=ctx.event)
    return state


def set_route(ctx, name, instance_id):
    choice(name, PATHS)
    ident(instance_id)
    require(not ctx.one('route_instances', 'id=?', (instance_id,)), 'INSTANCE_USED')
    decision = set_blockers(ctx, name)
    require(not decision['blockers'], 'SET_BLOCKED', decision)
    return acquire(ctx, name, instance_id)


def approach(ctx, track):
    for route in ctx.rows('route_instances', 'train IS NULL AND state NOT IN (?,?)', TERMINAL):
        if PATHS[route['name']][0] == track:
            new = 'APPROACH_LOCKED' if route['state'] == 'ARMED' else route['state']
            transition(ctx, route, new, approached=1)


def freeze(ctx, resource):
    lock = ctx.one('resource_locks', 'resource=?', (resource,))
    if lock:
        route = instance(ctx, lock['instance'])
        blockers = load(route['blockers']) + [[resource, ctx.event]]
        prior = route['prior'] or route['state']
        state = 'CANCEL_PENDING' if route['state'] == 'CANCEL_PENDING' else 'FROZEN'
        transition(ctx, route, state, prior=prior, blockers=dump(blockers))
    elif resource in ('E', 'F'):
        for route in ctx.rows('route_instances', 'state=?', ('CANCEL_PENDING',)):
            if PATHS[route['name']][0] == resource:
                blockers = load(route['blockers']) + [[resource, ctx.event]]
                ctx.update('route_instances', 'id=?', (route['id'],), blockers=dump(blockers))


def resume_blockers(ctx, route):
    held = locks(ctx, route['id'])
    result = [r for r in sorted(held - {'S'}) if not status(ctx, r)['healthy']]
    if 'S' in held and not switch_matches(ctx, PATHS[route['name']][2]):
        result.append('S')
    if not intact(ctx, route):
        result.append('LOCK_LEDGER')
    return result


def resume(ctx, instance_id):
    route = instance(ctx, instance_id)
    require(route['state'] == 'FROZEN', 'NOT_FROZEN')
    blockers = resume_blockers(ctx, route)
    require(not blockers, 'RESUME_BLOCKED', blockers)
    new = 'IN_USE' if route['prior'] == 'IN_USE' else 'APPROACH_LOCKED' if route['approached'] else route['prior']
    transition(ctx, route, new, prior=None, blockers='[]')
    return 'RESUMED'


def cancellation_snapshot(ctx, route):
    end, path, direction = PATHS[route['name']]
    views = [status(ctx, track) for track in (end, *path)]
    blockers = [[view['track'], view['state']] for view in views if view['state'] != 'CLEAR']
    if not switch_matches(ctx, direction):
        blockers.append(['S', 'SWITCH_NOT_PROVEN'])
    if not intact(ctx, route):
        blockers.append(['LOCK_LEDGER'])
    from .train import counts
    entry = next(iter(counts(ctx, route).values())) if route['state'] == 'IN_USE' or route['prior'] == 'IN_USE' or route['train'] else 0
    if route['train'] or entry:
        blockers.append(['ENTRY', 'ALREADY_ENTERED'])
    snapshot = dict(resources=sorted(locks(ctx, route['id'])), entry=entry,
                    circuits=[[view['track'], view['generation'], view['clear_samples']] for view in views],
                    switch=ctx.one('switches')['proof'] if direction else None)
    return snapshot, blockers


def cancel(ctx, instance_id):
    route = instance(ctx, instance_id)
    require(route['state'] == 'ARMED' and not route['approached'] and not route['train'], 'CANCEL_STATE')
    snapshot, blockers = cancellation_snapshot(ctx, route)
    require(not blockers, 'CANCEL_BLOCKED', blockers)
    from .coordination import terminate
    terminate(ctx, route, 'CANCELLED', snapshot)
    return 'CANCELLED'


def request_cancel(ctx, instance_id, scoped=False):
    route = instance(ctx, instance_id)
    require(route['state'] in ('ARMED', 'APPROACH_LOCKED', 'FROZEN') and not route['train']
            and route['prior'] != 'IN_USE', 'CANCEL_STATE')
    require(isinstance(scoped, bool), 'BAD_CHOICE', scoped)
    ctx.add('cancel_requests', id=ctx.event, instance=route['id'], t=ctx.t, scoped=int(scoped))
    transition(ctx, route, 'CANCEL_PENDING')
    return 'CANCEL_PENDING'


def scope_units(route):
    """Minimum sign-off units: approach end, each ordinary section, and B/S together."""
    end, path, direction = PATHS[route['name']]
    units = [end]
    for track in path:
        if track == 'B' and direction:
            units.append('BS')
        else:
            units.append(track)
    return tuple(units)


def switch_token(ctx):
    row = ctx.one('switches')
    return dict(proof=row['proof'], generation=row['generation'], p=row['p'])


def unit_state(ctx, route, unit):
    """Current cancellation proof of one unit. proof=None names every blocker in that unit."""
    end, path, direction = PATHS[route['name']]
    blockers = []
    token = None
    if unit == 'BS':
        tokens = {}
        for track in ('B', 'S'):
            if track == 'S':
                if not switch_matches(ctx, direction):
                    blockers.append(['S', 'SWITCH_NOT_PROVEN'])
                else:
                    tokens['S'] = switch_token(ctx)
            else:
                view = status(ctx, track)
                if view['state'] != 'CLEAR':
                    blockers.append([track, view['state']])
                else:
                    tokens[track] = [view['generation'], view['clear_epoch'], view['clear_samples']]
        token = tokens if not blockers else None
    else:
        require(unit in (end, *path), 'BAD_CHOICE', unit)
        view = status(ctx, unit)
        if view['state'] != 'CLEAR':
            blockers.append([unit, view['state']])
        else:
            token = [view['generation'], view['clear_epoch'], view['clear_samples']]
    return dict(unit=unit, proof=token, blockers=blockers)


def route_states(ctx, route):
    return {unit: unit_state(ctx, route, unit) for unit in scope_units(route)}


def global_cancel_checks(ctx, route):
    """Whole-route conditions that must hold at request time and again at the final signature."""
    blockers = []
    from .train import counts
    entry = next(iter(counts(ctx, route).values())) if route['state'] == 'IN_USE' or route['prior'] == 'IN_USE' or route['train'] else 0
    if route['train'] or entry:
        blockers.append(['ENTRY', 'ALREADY_ENTERED'])
    if not intact(ctx, route):
        blockers.append(['LOCK_LEDGER'])
    return blockers


def scope_request(ctx, route):
    request = ctx.one('cancel_requests', 'instance=?', (route['id'],))
    require(request and request['scoped'], 'SCOPE_REQUEST')
    return request


def scoped_sheets(ctx, request_id):
    return ctx.rows('scope_confirmations', 'request=?', (request_id,), 'rowid')


def unit_epoch(proof):
    """The stable identity of a unit's cancellation proof. A clear pair can be swapped for a
    newer pair while the circuit stays CLEAR: the content changes but the epoch does not, so a
    signature keeps standing. The epoch advances only when the proof is actually lost."""
    if proof is None:
        return None
    if isinstance(proof, dict):  # BS combines the B circuit token with the switch token
        return dict(B=(proof['B'][0], proof['B'][1]),
                    S=(proof['S']['proof'], proof['S']['generation'], proof['S']['p']))
    return (proof[0], proof[1])


def valid_sheets(ctx, route, request):
    """A sheet is one joint declaration: it stays valid only while every unit on it still holds
    a cancellation proof in the same epoch witnessed when the sheet was signed. Swapping the
    underlying clear pair without leaving CLEAR keeps the declaration alive; any unit losing its
    proof invalidates the whole sheet, including its never-broken siblings."""
    current = route_states(ctx, route)
    result = []
    for sheet in scoped_sheets(ctx, request['id']):
        units, tokens = load(sheet['units']), load(sheet['tokens'])
        stale = [unit for unit in units
                 if unit_epoch(current[unit]['proof']) != unit_epoch(tokens[unit])]
        result.append(dict(sheet, units=units, tokens=tokens, valid=not stale, stale=stale))
    return result


def scope_coverage(ctx, route, request):
    """Per-unit declarations that can still be relied on, grouped by role."""
    coverage = {unit: dict(DESK=[], REVIEW=[]) for unit in scope_units(route)}
    for sheet in valid_sheets(ctx, route, request):
        if sheet['valid']:
            for unit in sheet['units']:
                coverage[unit][sheet['role']].append(sheet['id'])
    return coverage


def scope_blockers(ctx, route, request):
    blockers = global_cancel_checks(ctx, route)
    states = route_states(ctx, route)
    for unit, state in states.items():
        blockers.extend(state['blockers'])
    coverage = scope_coverage(ctx, route, request)
    missing = {unit: [role for role in ('DESK', 'REVIEW') if not coverage[unit][role]]
               for unit in scope_units(route)}
    missing = {unit: roles for unit, roles in missing.items() if roles}
    if ctx.meta['last_t'] - request['t'] < 5:
        blockers.append(['WAIT', 'CANCEL_WAIT', 5 - (ctx.meta['last_t'] - request['t'])])
    return blockers, missing, coverage, states


def confirm_scope_cancel(ctx, instance_id, request_id, role, operator, witness, units):
    route = instance(ctx, instance_id)
    ident(request_id)
    choice(role, ('DESK', 'REVIEW'))
    ident(operator)
    request = ctx.one('cancel_requests', 'id=? AND instance=?', (request_id, route['id']))
    require(route['state'] == 'CANCEL_PENDING' and request and request['scoped'], 'SCOPE_REQUEST')
    require(isinstance(units, list) and units and len(units) == len(set(units)), 'BAD_SCOPE')
    allowed = scope_units(route)
    for unit in units:
        require(isinstance(unit, str) and unit in allowed, 'BAD_SCOPE', unit)
    require(ctx.t - request['t'] >= 5, 'CANCEL_WAIT', 5 - (ctx.t - request['t']))
    require(not global_cancel_checks(ctx, route), 'CANCEL_BLOCKED', global_cancel_checks(ctx, route))
    states = route_states(ctx, route)
    blockers = [blocker for unit in units for blocker in states[unit]['blockers']]
    require(not blockers, 'SCOPE_NOT_PROVEN', blockers)
    # An operator belongs to exactly one side of the desk for a request: the same person cannot
    # sign as both DESK and REVIEW. Multiple same-role sheets by one operator are allowed (that is
    # exactly how a joint declaration covers several units).
    require(all(row['role'] == role for row in scoped_sheets(ctx, request_id)
                if row['operator'] == operator), 'OPERATOR_REUSED')
    # A unit that already carries a live same-role declaration cannot be signed again. Once the
    # covering sheet goes stale (the unit lost its proof), the coverage entry disappears and the
    # fresh signature is exactly the re-signing path that replaces it.
    coverage = scope_coverage(ctx, route, request)
    reused = [unit for unit in units if coverage[unit][role]]
    require(not reused, 'SCOPE_ALREADY_SIGNED', reused)
    key, _ = ctx.witness(witness)
    tokens = {unit: states[unit]['proof'] for unit in units}
    ctx.add('scope_confirmations', id=ctx.event, request=request_id, role=role, operator=operator,
            witness=key, units=dump(units), tokens=dump(tokens))
    blockers, missing, coverage, states = scope_blockers(ctx, route, request)
    if not blockers and not missing:
        from .coordination import terminate
        proof = dict(request=request_id, kind='SCOPED_CANCEL',
                     units=[dict(unit=unit, proof=states[unit]['proof'],
                                 desk=coverage[unit]['DESK'], review=coverage[unit]['REVIEW'])
                            for unit in allowed],
                     confirmations=sorted(sheet['id'] for sheet in valid_sheets(ctx, route, request)
                                          if sheet['valid']))
        terminate(ctx, route, 'CANCELLED', proof)
        return 'CANCELLED'
    return 'SCOPE_CONFIRMATION_RECORDED'


def confirm_cancel(ctx, instance_id, request_id, role, operator, witness):
    route = instance(ctx, instance_id)
    ident(request_id)
    choice(role, ('DESK', 'REVIEW'))
    ident(operator)
    request = ctx.one('cancel_requests', 'id=? AND instance=?', (request_id, route['id']))
    require(route['state'] == 'CANCEL_PENDING' and request, 'CANCEL_REQUEST')
    require(not request['scoped'], 'SCOPE_REQUEST')
    require(ctx.t - request['t'] >= 5, 'CANCEL_WAIT', 5 - (ctx.t - request['t']))
    snapshot, blockers = cancellation_snapshot(ctx, route)
    require(not blockers, 'CANCEL_BLOCKED', blockers)
    previous = ctx.rows('confirmations', 'request=? AND snapshot=?', (request_id, dump(snapshot)))
    require(all(row['operator'] != operator for row in previous), 'OPERATOR_REUSED')
    require(all(row['role'] != role for row in previous), 'ROLE_REUSED')
    key, _ = ctx.witness(witness)
    ctx.add('confirmations', id=ctx.event, request=request_id, role=role, operator=operator, witness=key, snapshot=dump(snapshot))
    if previous:
        from .coordination import terminate
        terminate(ctx, route, 'CANCELLED', dict(snapshot=snapshot, request=request_id,
                                               confirmations=[previous[0]['id'], ctx.event]))
        return 'CANCELLED'
    return 'CONFIRMATION_RECORDED'


def fixture_passage(ctx, instance_id):
    from .train import counts
    require(ctx.mode == 'route', 'SCENE_MODE')
    row = instance(ctx, instance_id)
    require(row['state'] in ('ARMED', 'APPROACH_LOCKED'), 'ENTRY_BLOCKED')
    proofs = ctx.rows('fixture_boundaries', 'instance=?', (row['id'],))
    prefixes = counts(ctx, row, fixed=True)
    sequence = list(prefixes.values())
    require(proofs and sequence[0] > 0 and len({proof['n'] for proof in proofs}) == 1
            and sequence[0] <= proofs[0]['n'] and sequence == sorted(sequence, reverse=True)
            and all(proof['edge'] in prefixes for proof in proofs), 'FIXTURE_BOUNDARY_PROOF')
    transition(ctx, row, 'IN_USE')
    return 'FIXTURE_PASSAGE_RECORDED'


ACTIONS = dict(SWITCH_ACTIONS, set=set_route, fixture_passage=fixture_passage)
ACTIONS.update({f.__name__: f for f in (resume, cancel, request_cancel, confirm_cancel, confirm_scope_cancel)})
