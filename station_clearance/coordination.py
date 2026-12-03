from .circuit import status
from .model import PATHS, edges, require
from .route import intact, locks, transition
from .store import dump
from .train import crossing_rows, edge_id, positions


def release(ctx, route, resource, proof):
    deleted = ctx.db.execute('DELETE FROM resource_locks WHERE scene=? AND resource=? AND instance=?',
                             (ctx.id, resource, route['id']))
    require(deleted.rowcount == 1, 'LOCK_LEDGER', resource)
    ctx.add('releases', instance=route['id'], resource=resource, seq=ctx.seq, event=ctx.event, proof=dump(proof))
    if ctx.hook:
        ctx.hook('release', resource)


def terminate(ctx, route, kind, proof):
    for resource in sorted(locks(ctx, route['id'])):
        release(ctx, route, resource, proof)
    transition(ctx, route, kind)
    if kind == 'COMPLETE':
        ctx.update('manifests', 'id=?', (route['train'],), state='CLEARED')
    ctx.add('terminations', instance=route['id'], id=ctx.event, kind=kind, proof=dump(proof))


def segment(ctx, route, track):
    _, path, direction = PATHS[route['name']]
    i = path.index(track)
    edge = edge_id(*edges(route['name'])[i + 1])
    view = status(ctx, track)
    train = ctx.one('manifests', 'id=?', (route['train'],))
    rows = crossing_rows(ctx, route['id'], edge)
    tail = ctx.one('tail_witnesses', 'instance=?', (route['id'],)) if i == len(path) - 1 else None
    fixed = ctx.one('fixture_boundaries', 'instance=? AND edge=?', (route['id'], edge)) if ctx.mode == 'route' else None
    n = train['n'] if train else fixed['n'] if fixed else None
    prefix = fixed['prefix'] if fixed else len(rows)
    return dict(track=track, edge=edge, prefix=prefix, n=n, axles=view['axles'],
                circuit_clear=view['state'] == 'CLEAR', axles_complete=n is not None and prefix == n,
                tail_correct=bool(tail) if i == len(path) - 1 else None,
                crossings=[row['id'] for row in rows], crossing_evidence=[fixed['evidence']] if fixed else [row['witness'] for row in rows],
                fixture_source=fixed['source'] if fixed else None,
                clear_samples=view['clear_samples'], tail_event=tail['id'] if tail else None,
                tail_evidence=tail['witness'] if tail else None)


def release_ready(ctx):
    for route in ctx.rows('route_instances', 'state=?', ('IN_USE',)):
        require(intact(ctx, route), 'LOCK_LEDGER', route['id'])
        _, path, direction = PATHS[route['name']]
        held = locks(ctx, route['id'])
        for track in path:
            if track not in held:
                continue
            proof = segment(ctx, route, track)
            if not (proof['circuit_clear'] and proof['axles_complete'] and not proof['axles']):
                break
            if track == path[-1]:
                if proof['tail_correct']:
                    proof['positions'] = positions(ctx, route['train'])
                    terminate(ctx, route, 'COMPLETE', proof)
                break
            release(ctx, route, track, proof)
            if track == 'B' and direction:
                release(ctx, route, 'S', proof)
