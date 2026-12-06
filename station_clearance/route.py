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


def switch_matches(ctx, direction, entry=True):
    """Whether S offers the requested direction.

    A brand-new route (``entry``) needs a fresh-entry qualification, so during a
    recall the R proof only qualifies while the recall has not yet spent its Q
    opportunity.  A route that already holds S resumes or cancels its own ledger,
    which is the continuation the recall keeps alive, and may use any current proof.
    """
    if direction is None:
        return True
    row = ctx.one('switches')
    if row['state'] != 'PROVEN_' + direction or row['p'] != POS[direction]:
        return False
    if row['proof'] == 'initial-N' and row['generation'] == 0:
        return direction == 'N'
    proof = ctx.one('switch_proofs', 'id=?', (row['proof'],))
    if not (proof and proof['generation'] == row['generation'] and proof['p'] == row['p']):
        return False
    if entry:
        from .switch import active_recall
        running = active_recall(ctx)
        if running is not None and running['state'] == 'R_PROVEN':
            return running['r_proof'] == row['proof'] and running['scope'] != 'CONTINUATION'
    return True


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
    state = acquire(ctx, name, instance_id)
    from .switch import consume_entry
    consume_entry(ctx, name)
    return state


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
    if 'S' in held and not switch_matches(ctx, PATHS[route['name']][2], entry=False):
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
    if not switch_matches(ctx, direction, entry=False):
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


def request_cancel(ctx, instance_id):
    route = instance(ctx, instance_id)
    require(route['state'] in ('ARMED', 'APPROACH_LOCKED', 'FROZEN') and not route['train']
            and route['prior'] != 'IN_USE', 'CANCEL_STATE')
    ctx.add('cancel_requests', id=ctx.event, instance=route['id'], t=ctx.t)
    transition(ctx, route, 'CANCEL_PENDING')
    return 'CANCEL_PENDING'


def confirm_cancel(ctx, instance_id, request_id, role, operator, witness):
    route = instance(ctx, instance_id)
    ident(request_id)
    choice(role, ('DESK', 'REVIEW'))
    ident(operator)
    request = ctx.one('cancel_requests', 'id=? AND instance=?', (request_id, route['id']))
    require(route['state'] == 'CANCEL_PENDING' and request, 'CANCEL_REQUEST')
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
ACTIONS.update({f.__name__: f for f in (resume, cancel, request_cancel, confirm_cancel)})
