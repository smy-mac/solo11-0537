from . import circuit, route, train
from .coordination import segment
from .model import PATHS, resources
from .store import dump, load


def present(ctx, domain):
    if domain == 'circuit':
        return dict(circuits={track: circuit.status(ctx, track) for track in 'EFABCD'},
                    samples=ctx.rows('circuit_samples'), faults=ctx.rows('circuit_faults'),
                    fixture_proofs=ctx.rows('fixture_proofs'))
    if domain == 'train':
        trains = {}
        for manifest in ctx.rows('manifests'):
            key = manifest['id']
            route_row = ctx.one('route_instances', 'id=?', (manifest['instance'],))
            sections = [segment(ctx, route_row, track) for track in PATHS[route_row['name']][1]] if route_row else []
            blockers = []
            if not route_row:
                blockers.append('UNKNOWN_BINDING')
            elif manifest['state'] != 'CLEARED':
                terminal = sections[-1]
                if not terminal['axles_complete']:
                    blockers.append('EXIT_AXLES_MISSING')
                if not terminal['tail_correct']:
                    blockers.append('TAIL_MISSING')
                if not terminal['circuit_clear']:
                    blockers.append('EXIT_CLEAR_MISSING')
                if route_row['state'] == 'FROZEN':
                    blockers.append('ROUTE_FROZEN')
            trains[key] = dict(manifest, axles=load(manifest['axles']), counts=train.positions(ctx, key),
                               positions=ctx.rows('axle_positions', 'train=?', (key,)),
                               prefixes=train.counts(ctx, route_row) if route_row else {},
                               conserved=train.conservation(ctx, route_row, manifest) if route_row else
                               train.positions(ctx, key) == {'BEFORE': manifest['n']},
                               segments=sections, blockers=blockers)
        return dict(trains=trains, crossings=ctx.rows('boundary_crossings'), tails=ctx.rows('tail_witnesses'))
    instances = {}
    for row in ctx.rows('route_instances'):
        key = row['id']
        held = route.locks(ctx, key)
        got = route.acquired(ctx, key)
        released = {item['resource'] for item in ctx.rows('releases', 'instance=?', (key,))}
        request = ctx.one('cancel_requests', 'instance=?', (key,))
        confirmations = ctx.rows('confirmations', 'request=?', (request['id'],)) if request else []
        valid = []
        blockers = []
        if row['state'] == 'FROZEN':
            blockers = route.resume_blockers(ctx, row) or ['EXPLICIT_RESUME_REQUIRED']
        elif row['state'] in ('ARMED', 'APPROACH_LOCKED', 'CANCEL_PENDING'):
            snapshot, blockers = route.cancellation_snapshot(ctx, row)
            if not blockers:
                valid = [item['id'] for item in confirmations if item['snapshot'] == dump(snapshot)]
            if row['state'] == 'CANCEL_PENDING':
                if ctx.meta['last_t'] - request['t'] < 5:
                    blockers.append('CANCEL_WAIT')
                if len(valid) < 2:
                    blockers.append('CONFIRMATIONS_MISSING')
            elif row['approached']:
                blockers.append('APPROACH_LOCKED')
        sections = [segment(ctx, row, track) for track in PATHS[row['name']][1]] if row['train'] or row['state'] == 'IN_USE' or row['prior'] == 'IN_USE' else []
        if row['state'] == 'IN_USE':
            first = next((section for section in sections if section['track'] in held), None)
            if first:
                blockers = [reason for reason, missing in (
                    ('CLEAR_MISSING', not first['circuit_clear']), ('AXLES_MISSING', not first['axles_complete']),
                    ('TAIL_MISSING', first['tail_correct'] is False)) if missing]
        instances[key] = dict(row, blockers=blockers, freeze_history=load(row['blockers']), locks=sorted(held),
                              acquired=sorted(got), released=sorted(released),
                              pending=sorted(set(resources(row['name'])) - got),
                              segments=sections, request=request, confirmations=confirmations,
                              valid_confirmations=valid)
    return dict(switch=ctx.one('switches'), switch_traversals=ctx.rows('switch_traversals'),
                switch_proofs=ctx.rows('switch_proofs'), fixture_boundaries=ctx.rows('fixture_boundaries'), instances=instances,
                candidates={name: route.set_blockers(ctx, name) for name in PATHS},
                locks=ctx.rows('resource_locks'), acquisitions=ctx.rows('acquisitions'), releases=ctx.rows('releases'),
                transitions=ctx.rows('route_transitions'), terminations=ctx.rows('terminations'))


def summary(ctx):
    return dict(locks={row['resource']: row['instance'] for row in ctx.rows('resource_locks')},
                circuits={track: circuit.status(ctx, track) for track in 'EFABCD'},
                routes={row['id']: row['state'] for row in ctx.rows('route_instances')},
                route_changes=ctx.rows('route_transitions', 'seq=?', (ctx.seq,)),
                switch=ctx.one('switches'),
                prefixes={row['id']: train.counts(ctx, row) for row in ctx.rows('route_instances')},
                positions={row['id']: train.positions(ctx, row['id']) for row in ctx.rows('manifests')},
                releases=ctx.rows('releases', 'seq=?', (ctx.seq,)))
