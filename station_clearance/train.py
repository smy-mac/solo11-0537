from .circuit import invalidate
from .model import PATHS, edges, ident, integer, require
from .route import instance, locks, transition
from .store import dump


def manifest(ctx, train_id):
    row = ctx.one('manifests', 'id=?', (ident(train_id),))
    require(row is not None, 'TRAIN_NOT_FOUND', train_id)
    return row


def register(ctx, train_id, axles):
    ident(train_id)
    require(isinstance(axles, list) and 1 <= len(axles) <= 16, 'MANIFEST_SIZE')
    for axle in axles:
        ident(axle)
    require(len(set(axles)) == len(axles), 'AXLE_DUPLICATE')
    require(not ctx.one('manifests', 'id=?', (train_id,)), 'TRAIN_USED')
    require(len(ctx.rows('manifests')) < 32, 'MANIFEST_LIMIT')
    require(len(ctx.rows('manifests', 'state!=?', ('CLEARED',))) < 3, 'ACTIVE_TRAIN_LIMIT')
    ctx.add('manifests', id=train_id, axles=dump(axles), n=len(axles), state='REGISTERED')
    for ordinal, axle in enumerate(axles, 1):
        ctx.add('axle_positions', train=train_id, axle=axle, ordinal=ordinal, position='BEFORE')
    return 'TRAIN_REGISTERED'


def edge_id(origin, destination):
    return origin + '-' + destination


def crossing_rows(ctx, key, edge):
    return ctx.rows('boundary_crossings', 'instance=? AND edge=?', (key, edge), 'ordinal')


def prefix(ctx, key, edge):
    return len(crossing_rows(ctx, key, edge))


def counts(ctx, route, fixed=False):
    result = {edge_id(*edge): prefix(ctx, route['id'], edge_id(*edge)) for edge in edges(route['name'])}
    if ctx.mode == 'route' and (fixed or route['state'] == 'IN_USE' or route['prior'] == 'IN_USE'):
        for proof in ctx.rows('fixture_boundaries', 'instance=?', (route['id'],)):
            if proof['edge'] in result:
                result[proof['edge']] = proof['prefix']
    return result


def positions(ctx, train_id):
    result = {}
    for row in ctx.rows('axle_positions', 'train=?', (train_id,)):
        point = row['position']
        result[point] = result.get(point, 0) + 1
    return result


def conservation(ctx, route, train):
    points = positions(ctx, train['id'])
    path = PATHS[route['name']][1]
    outlet = 'OUT_' + path[-1]
    sequence = list(counts(ctx, route).values())
    sequence = [train['n'], *sequence, 0]
    return (sum(points.values()) == train['n'] and
            all(points.get(point, 0) == left - right
                for point, left, right in zip(('BEFORE', *path, outlet), sequence, sequence[1:])))


def cross(ctx, train_id, instance_id, edge, axle, witness):
    train = manifest(ctx, train_id)
    route = instance(ctx, instance_id)
    from .route_arbitration import guard_train_entry
    guard_train_entry(ctx, instance_id)
    ident(axle)
    ident(edge)
    pairs = {edge_id(*pair): pair for pair in edges(route['name'])}
    require(edge in pairs, 'WRONG_EDGE', list(pairs))
    origin, destination = pairs[edge]
    if train['instance'] is None:
        require(origin == 'BEFORE' and route['train'] is None and route['state'] in ('ARMED', 'APPROACH_LOCKED'), 'ENTRY_BLOCKED')
        require(intact_entry(ctx, route), 'LOCK_LEDGER')
    else:
        require(train['instance'] == route['id'] and route['train'] == train_id, 'TRAIN_BINDING')
        require(route['state'] in ('IN_USE', 'FROZEN'), 'CROSS_STATE')
    position = ctx.one('axle_positions', 'train=? AND axle=?', (train_id, axle))
    ordinal = prefix(ctx, route['id'], edge) + 1
    require(position and position['ordinal'] == ordinal and position['position'] == origin,
            'AXLE_SEQUENCE', dict(expected_ordinal=ordinal, expected_origin=origin))
    key, source = ctx.witness(witness)
    if train['instance'] is None:
        transition(ctx, route, 'IN_USE', train=train_id)
        ctx.update('manifests', 'id=?', (train_id,), state='IN_USE', instance=route['id'])
    ctx.add('boundary_crossings', id=ctx.event, train=train_id, instance=route['id'], edge=edge,
            ordinal=ordinal, axle=axle, origin=origin, destination=destination, witness=key, source=source)
    ctx.update('axle_positions', 'train=? AND axle=?', (train_id, axle), position=destination)
    for track in (origin, destination):
        if track in ('A', 'B', 'C', 'D'):
            invalidate(ctx, track)
    require(conservation(ctx, route, train), 'AXLE_CONSERVATION')
    return 'AXLE_CROSSED'


def intact_entry(ctx, route):
    from .model import resources
    return locks(ctx, route['id']) == set(resources(route['name']))


def tail(ctx, train_id, instance_id, n, axle, crossing_id, witness):
    train = manifest(ctx, train_id)
    route = instance(ctx, instance_id)
    integer(n, 1, 16)
    ident(axle)
    ident(crossing_id)
    require(route['train'] == train_id and train['instance'] == route['id'], 'TRAIN_BINDING')
    require(route['state'] in ('IN_USE', 'FROZEN'), 'TAIL_STATE')
    require(not ctx.one('tail_witnesses', 'instance=?', (route['id'],)), 'TAIL_ALREADY_RECORDED')
    terminal = edges(route['name'])[-1]
    rows = crossing_rows(ctx, route['id'], edge_id(*terminal))
    require(len(rows) == train['n'] and positions(ctx, train_id) == {terminal[1]: train['n']}, 'TAIL_AXLES_MISSING')
    crossing = rows[-1]
    require(n == train['n'] and crossing['axle'] == axle and crossing['id'] == crossing_id, 'TAIL_MISMATCH')
    key, source = ctx.witness(witness)
    require(source != crossing['source'], 'WITNESS_SOURCE')
    ctx.add('tail_witnesses', id=ctx.event, instance=route['id'], train=train_id, n=n, axle=axle,
            crossing=crossing_id, witness=key, source=source)
    return 'TAIL_RECORDED'


ACTIONS = {f.__name__: f for f in (register, cross, tail)}
