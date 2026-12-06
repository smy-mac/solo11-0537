from .model import TRACKS, choice, ident, integer, require

WINDOW = dict(clear1=None, clear2=None, candidate=None, candidate_t=None)


def axle_count(ctx, track):
    if track in 'EF':
        return 0
    fixture = ctx.one('fixture_proofs', 'track=?', (track,)) if ctx.mode == 'circuit' else None
    return len(ctx.rows('axle_positions', 'position=?', (track,))) + (fixture['axles'] if fixture else 0)


def status(ctx, track):
    row = ctx.one('circuits', 'track=?', (track,))
    count = axle_count(ctx, track)
    current = ctx.one('circuit_samples', 'id=?', (row['current_sample'],))
    pair = [row['clear1'], row['clear2']] if row['clear2'] else []
    if ctx.mode == 'route' and row['last_sample'] is None and row['generation'] == 0:
        fixture = ctx.one('fixture_proofs', 'track=?', (track,))
        if fixture and fixture['proof']:
            pair = [fixture['proof'] + '-1', fixture['proof'] + '-2']
    if count:
        state, reason = 'OCCUPIED', 'AXLES_PRESENT'
        if current and current['x'] <= 2:
            reason = 'AXLE_SAMPLE_CONFLICT'
    elif not row['fault'] and current and current['x'] >= 6:
        state, reason = 'OCCUPIED', 'RAW_OCCUPIED'
    elif row['fault']:
        state, reason = 'UNTRUSTED', 'ACTIVE_FAULT'
    elif pair:
        state, reason = 'CLEAR', None
    else:
        state, reason = 'UNKNOWN', 'CLEAR_PAIR_MISSING'
    return dict(track=track, state=state, reason=reason, axles=count, healthy=not row['fault'],
                generation=row['generation'], clear_epoch=row['clear_epoch'], fault=row['fault'],
                last_sample=row['last_sample'],
                clear_samples=pair, s=2 if pair else int(row['candidate'] is not None))


def invalidate(ctx, track):
    row = ctx.one('circuits', 'track=?', (track,))
    fields = WINDOW.copy()
    if row['clear2']:
        fields['clear_epoch'] = row['clear_epoch'] + 1
    ctx.update('circuits', 'track=?', (track,), **fields)


def sample(ctx, track, x):
    choice(track, tuple(TRACKS))
    integer(x, 0, 9)
    row = ctx.one('circuits', 'track=?', (track,))
    require(row['last_t'] is None or ctx.t > row['last_t'], 'SAMPLE_TIME')
    count = axle_count(ctx, track)
    window = WINDOW.copy()
    epoch = row['clear_epoch']
    if x <= 2 and not count and not row['fault']:
        if row['candidate_t'] is not None and 1 <= ctx.t - row['candidate_t'] <= 2:
            # The candidate graduates into a standing pair and stops being a pending candidate,
            # so the next reading starts a fresh window instead of overwriting this pair.
            window.update(clear1=row['candidate'], clear2=ctx.event)
        elif row['clear2']:
            window.update(clear1=row['clear1'], clear2=row['clear2'])
        window.update(candidate=ctx.event, candidate_t=ctx.t)
    elif row['clear2']:
        # A non-qualifying sample breaks the standing clear pair: the CLEAR proof is lost,
        # even though no fault occurs and the circuit generation is unchanged.
        epoch += 1
    reason = 'AXLE_SAMPLE_CONFLICT' if count and x <= 2 else 'SAMPLE_RECORDED'
    ctx.add('circuit_samples', id=ctx.event, track=track, t=ctx.t, x=x, generation=row['generation'], reason=reason)
    ctx.update('circuits', 'track=?', (track,), last_sample=ctx.event, current_sample=ctx.event, last_t=ctx.t,
               clear_epoch=epoch, **window)
    from .route import approach
    if track in 'EF' and status(ctx, track)['state'] == 'OCCUPIED':
        approach(ctx, track)
    return reason


def fault(ctx, track, generation, witness):
    choice(track, tuple(TRACKS))
    integer(generation, 0, 10000)
    row = ctx.one('circuits', 'track=?', (track,))
    require(row['generation'] == generation, 'GENERATION')
    require(not row['fault'], 'ALREADY_FAULTED')
    key, _ = ctx.witness(witness)
    ctx.add('circuit_faults', id=ctx.event, track=track, generation=generation, witness=key)
    ctx.update('circuits', 'track=?', (track,), generation=generation + 1, fault=ctx.event, current_sample=None,
               clear_epoch=row['clear_epoch'] + (1 if row['clear2'] else 0), **WINDOW)
    from .route import freeze
    freeze(ctx, track)
    return 'FAULT_RECORDED'


def requalify(ctx, track, generation, fault_id, witness):
    choice(track, tuple(TRACKS))
    integer(generation, 0, 10000)
    ident(fault_id)
    row = ctx.one('circuits', 'track=?', (track,))
    require(row['generation'] == generation, 'GENERATION')
    require(row['fault'] == fault_id, 'FAULT_REFERENCE')
    key, _ = ctx.witness(witness)
    ctx.update('circuit_faults', 'id=?', (fault_id,), repair=key)
    ctx.update('circuits', 'track=?', (track,), fault=None, current_sample=None,
               clear_epoch=row['clear_epoch'] + (1 if row['clear2'] else 0), **WINDOW)
    return 'REQUALIFIED'


ACTIONS = {f.__name__: f for f in (sample, fault, requalify)}
