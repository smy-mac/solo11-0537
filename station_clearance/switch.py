from .model import POS, choice, ident, integer, require

# Two substantively different dispositions are available to the desk.  By default a
# retraction finishes the journey already under way and only then returns the switch,
# which keeps one Q opportunity available.  A recall submitted with a fresh
# on-site stop witness instead reverses in place and retires the old journey.


def active_recall(ctx):
    return ctx.one('switch_recalls', 'state<>?', ('CLOSED',))


def recall(ctx, generation, report, witness=None):
    """Accept the desk retraction against the switch generation and latest report.

    The generation and report identify the journey that is actually running; a
    report superseded by a later one is rejected.  A fresh on-site stop witness
    bound to the current report opts into reversing in place; without one the desk
    completes the running journey first and returns afterwards.  Either way only
    one unfinished return may sit on the ledger.
    """
    integer(generation, 0, 10000)
    ident(report)
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(row['state'] == 'MOVING', 'SWITCH_NOT_MOVING')
    require(row['target'] == 'R', 'SWITCH_RECALL_TARGET')
    require(row['report'] == report, 'SWITCH_REPORT')
    observation = ctx.one('switch_traversals', 'id=?', (report,))
    require(observation is not None and observation['action'] == 'move_sample'
            and observation['generation'] == generation and observation['p'] == row['p'], 'SWITCH_REPORT')
    require(active_recall(ctx) is None, 'RECALL_ACTIVE')
    mode = 'COMPLETE_THEN_RETURN'
    stop = None
    if witness is not None:
        require(isinstance(witness, dict) and set(witness) in (
            {'evidence_id', 'source'}, {'evidence_id', 'source', 'p'}), 'BAD_WITNESS')
        if 'p' in witness:
            require(integer(witness['p'], 0, 10) == row['p'], 'SWITCH_WITNESS_DIRECTION')
        mode = 'REVERSE_IN_PLACE'
        stop = ctx.witness({k: witness[k] for k in ('evidence_id', 'source')})[0]
    ctx.add('switch_recalls', id=ctx.event, generation=generation, report=report, witness=stop,
            mode=mode, state='MOVING', p=row['p'], scope=None, successor=None, return_generation=None,
            r_generation=None, r_proof=None, closed_event=None, closed_seq=None, closed_t=None, closed_proof=None)
    return 'RECALL_RECORDED'


def move_start(ctx, target):
    choice(target, POS)
    row = ctx.one('switches')
    require(not ctx.one('resource_locks', 'resource=?', ('S',)), 'SWITCH_LOCKED')
    require(row['state'] == 'PROVEN_' + ('R' if target == 'N' else 'N'), 'SWITCH_START_STATE')
    running = active_recall(ctx)
    if running is not None:
        require(running['state'] == 'R_PROVEN' and running['successor'] is None
                and running['r_generation'] == row['generation'] and target == 'N', 'RECALL_STATE')
    generation = row['generation'] + 1
    ctx.update('switches', '1', (), state='MOVING', target=target, generation=generation, proof=None, report=None)
    ctx.add('switch_traversals', id=ctx.event, generation=generation, action='move_start', p=row['p'], target=target)
    if running is not None:
        ctx.update('switch_recalls', 'id=?', (running['id'],), successor=ctx.event, return_generation=generation)
    return 'MOVING'


def move_sample(ctx, generation, p):
    integer(generation, 0, 10000)
    integer(p, 0, 10)
    running = active_recall(ctx)
    if running is not None:
        require(not (running['mode'] == 'REVERSE_IN_PLACE' and running['generation'] == generation),
                'RECALL_REVERSED')
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(row['state'] == 'MOVING', 'SWITCH_NOT_MOVING')
    direction = 1 if row['target'] == 'R' else -1
    require((p - row['p']) * direction >= 1, 'SWITCH_NONMONOTONE')
    ctx.update('switches', '1', (), p=p, report=ctx.event)
    ctx.add('switch_traversals', id=ctx.event, generation=generation, action='move_sample', p=p, target=row['target'])
    return 'POSITION_RECORDED'


def close_if_finished(ctx, generation, p, proof):
    """Settle the outstanding return once its own N proof is established."""
    running = active_recall(ctx)
    if running is not None and p == 0 and running['return_generation'] == generation:
        ctx.update('switch_recalls', 'id=?', (running['id'],), state='CLOSED', closed_event=ctx.event,
                   closed_seq=ctx.seq, closed_t=ctx.t, closed_proof=proof)


def settle_passed_through(ctx, generation, p, proof):
    """Record the R proof of a completed journey as the recall's route qualification."""
    running = active_recall(ctx)
    if running is not None and p == 10 and running['mode'] == 'COMPLETE_THEN_RETURN' \
            and running['state'] == 'MOVING' and generation == running['generation']:
        ctx.update('switch_recalls', 'id=?', (running['id'],), state='R_PROVEN', r_generation=generation,
                   r_proof=proof, scope='NEW_ENTRY')


def consume_entry(ctx, name):
    """A new Q that actually acquired S spends the recall's single Q opportunity."""
    from .model import PATHS
    if PATHS[name][2] != 'R':
        return
    running = active_recall(ctx)
    row = ctx.one('switches')
    if running is not None and running['state'] == 'R_PROVEN' and running['scope'] == 'NEW_ENTRY' \
            and running['r_proof'] == row['proof']:
        ctx.update('switch_recalls', 'id=?', (running['id'],), scope='CONTINUATION')


def indication_loss(ctx, generation, witness):
    integer(generation, 0, 10000)
    row = ctx.one('switches')
    require(row['generation'] == generation, 'GENERATION')
    require(row['state'] != 'LOST', 'ALREADY_LOST')
    running = active_recall(ctx)
    ctx.witness(witness)
    ctx.update('switches', '1', (), generation=generation + 1, state='LOST', proof=None)
    ctx.add('switch_traversals', id=ctx.event, generation=generation + 1, action='indication_loss', p=row['p'],
            target=row['target'])
    if running is not None:
        ctx.update('switch_recalls', 'id=?', (running['id'],), state='LOST', scope='CONTINUATION')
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
    running = active_recall(ctx)
    if running is not None and running['mode'] == 'REVERSE_IN_PLACE' and running['generation'] == generation:
        require(False, 'RECALL_REVERSED')
    result = establish(ctx, generation, p, witnesses, ident(report), False)
    settle_passed_through(ctx, generation, p, ctx.event)
    close_if_finished(ctx, generation, p, ctx.event)
    return result


def restore_proof(ctx, generation, p, witnesses):
    result = establish(ctx, generation, p, witnesses, None, True)
    running = active_recall(ctx)
    if running is not None and p == 10:
        ctx.update('switch_recalls', 'id=?', (running['id'],), state='R_PROVEN', r_generation=generation,
                   r_proof=ctx.event, scope='CONTINUATION')
    close_if_finished(ctx, generation, p, ctx.event)
    return result


ACTIONS = {f.__name__: f for f in (move_start, move_sample, prove, indication_loss, restore_proof, recall)}
