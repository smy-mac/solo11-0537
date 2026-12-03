from .model import POS, choice, ident, integer, require


def move_start(ctx, target):
    choice(target, POS)
    row = ctx.one('switches')
    require(not ctx.one('resource_locks', 'resource=?', ('S',)), 'SWITCH_LOCKED')
    require(row['state'] == 'PROVEN_' + ('R' if target == 'N' else 'N'), 'SWITCH_START_STATE')
    generation = row['generation'] + 1
    ctx.update('switches', '1', (), state='MOVING', target=target, generation=generation, proof=None, report=None)
    ctx.add('switch_traversals', id=ctx.event, generation=generation, action='move_start', p=row['p'], target=target)
    return 'MOVING'


def move_sample(ctx, generation, p):
    integer(generation, 0, 10000)
    integer(p, 0, 10)
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(row['state'] == 'MOVING', 'SWITCH_NOT_MOVING')
    direction = 1 if row['target'] == 'R' else -1
    require((p - row['p']) * direction >= 1, 'SWITCH_NONMONOTONE')
    ctx.update('switches', '1', (), p=p, report=ctx.event)
    ctx.add('switch_traversals', id=ctx.event, generation=generation, action='move_sample', p=p, target=row['target'])
    return 'POSITION_RECORDED'


def indication_loss(ctx, generation, witness):
    integer(generation, 0, 10000)
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(row['state'] != 'LOST', 'ALREADY_LOST')
    ctx.witness(witness)
    ctx.update('switches', '1', (), generation=generation + 1, state='LOST', proof=None)
    ctx.add('switch_traversals', id=ctx.event, generation=generation + 1, action='indication_loss', p=row['p'], target=row['target'])
    from .route import freeze
    freeze(ctx, 'S')
    return 'INDICATION_LOST'


def establish(ctx, generation, p, witnesses, report, restore):
    integer(generation, 0, 10000)
    integer(p, 0, 10)
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(p in (0, 10), 'SWITCH_ENDPOINT')
    direction = 'N' if p == 0 else 'R'
    if restore:
        require(row['state'] == 'LOST', 'SWITCH_NOT_LOST')
        lock = ctx.one('resource_locks', 'resource=?', ('S',))
        if lock:
            from .model import PATHS
            route = ctx.one('route_instances', 'id=?', (lock['instance'],))
            require(PATHS[route['name']][2] == direction, 'SWITCH_LOCK_DIRECTION')
    else:
        observation = ctx.one('switch_traversals', 'id=?', (report,))
        require(row['state'] == 'MOVING' and row['p'] == p and row['target'] == direction
                and row['report'] == report and observation and observation['action'] == 'move_sample'
                and observation['generation'] == generation and observation['p'] == p, 'SWITCH_REPORT')
    require(isinstance(witnesses, list) and len(witnesses) == 2, 'BAD_WITNESS')
    keys, sources = [], []
    for witness in witnesses:
        require(isinstance(witness, dict) and set(witness) == {'p', 'evidence_id', 'source'}, 'BAD_WITNESS')
        require(integer(witness['p'], 0, 10) == p, 'SWITCH_WITNESS_DIRECTION')
        key, source = ctx.witness({k: witness[k] for k in ('evidence_id', 'source')})
        keys.append(key)
        sources.append(source)
    require(sources[0] != sources[1], 'WITNESS_SOURCE')
    ctx.add('switch_proofs', id=ctx.event, generation=generation, p=p, witness1=keys[0], witness2=keys[1], report=report)
    ctx.update('switches', '1', (), state='PROVEN_' + direction, p=p, target=None, proof=ctx.event,
               report=row['report'])
    return 'SWITCH_PROVEN'


def prove(ctx, generation, p, report, witnesses):
    return establish(ctx, generation, p, witnesses, ident(report), False)


def restore_proof(ctx, generation, p, witnesses):
    return establish(ctx, generation, p, witnesses, None, True)


ACTIONS = {f.__name__: f for f in (move_start, move_sample, prove, indication_loss, restore_proof)}
