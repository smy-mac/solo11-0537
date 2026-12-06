from contextlib import closing
import inspect
import sqlite3

from . import circuit, route, train
from .coordination import release_ready
from .model import Reject, ident, integer, require
from .store import Scene, connect, create, dump, initialize, load
from .views import present, summary

DOMAINS = {module.__name__.split('.')[-1]: module.ACTIONS for module in (circuit, route, train)}


def envelope(data):
    require(isinstance(data, dict) and set(data) == {'scene', 'id', 'expected_version', 't', 'action', 'args'}, 'BAD_ENVELOPE')
    ident(data['scene'])
    ident(data['id'])
    integer(data['expected_version'], 0, 10000)
    integer(data['t'], 0, 1000000)
    ident(data['action'])
    require(isinstance(data['args'], dict), 'BAD_ARGS')


def apply(db, domain, data, hook=None):
    envelope(data)
    scene, key = data['scene'], data['id']
    request = dump(dict(domain=domain, data=data))
    fact = dump({k: data[k] for k in ('t', 'action', 'args')})
    db.execute('BEGIN IMMEDIATE')
    try:
        ctx = Scene(db, scene, key, t=data['t'], hook=hook)
        version = ctx.meta['version']
        ctx.seq = version + 1
        old = ctx.one('receipts', 'id=?', (key,))
        if old:
            require(old['payload'] == request, 'REQUEST_CONFLICT', key)
            db.commit()
            return load(old['result'])
        same = ctx.one('events', 'domain=? AND fact=?', (domain, fact))
        if same:
            result = load(same['result'])
        else:
            db.execute('SAVEPOINT domain_change')
            try:
                require(ctx.mode == 'joint' or ctx.mode == domain, 'SCENE_MODE')
                function = DOMAINS[domain].get(data['action'])
                require(function is not None, 'ACTION_DOMAIN')
                require(data['expected_version'] == version, 'VERSION_CONFLICT', version)
                require(version < 10000, 'EVENT_LIMIT')
                require(ctx.t >= ctx.meta['last_t'], 'TIME_REVERSED')
                try:
                    inspect.signature(function).bind(ctx, **data['args'])
                except TypeError as error:
                    raise Reject('BAD_ARGS', str(error)) from error
                code = function(ctx, **data['args'])
                if (domain, data['action']) in {('circuit', 'sample'), ('train', 'cross'), ('train', 'tail'), ('route', 'resume'), ('route', 'fixture_passage')}:
                    release_ready(ctx)
                result = dict(ok=True, scene=scene, event_id=key, seq=ctx.seq, version=ctx.seq,
                              code=code, reason=None, **summary(ctx), evidence=ctx.rows('evidence', 'seq=?', (ctx.seq,)))
                if getattr(ctx, 'arbitration', None):
                    result['arbitration'] = ctx.arbitration
                ctx.add('events', seq=ctx.seq, id=key, domain=domain, fact=fact, result=dump(result))
                db.execute('UPDATE scenes SET version=?,last_t=? WHERE id=?', (ctx.seq, ctx.t, scene))
                db.execute('RELEASE domain_change')
            except Reject as error:
                db.execute('ROLLBACK TO domain_change')
                db.execute('RELEASE domain_change')
                result = dict(ok=False, scene=scene, event_id=key, seq=None, version=version,
                              code=error.code, reason=error.detail if error.detail is not None else error.code)
        ctx.add('receipts', id=key, payload=request, result=dump(result), version=version)
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def historical(db, scene, version):
    source = Scene(db, scene)
    integer(version, 0, source.meta['version'])
    replica = connect(':memory:')
    try:
        initialize(replica)
        create(replica, scene, source.mode, load(source.meta['initial']))
        for row in source.rows('events', 'seq<=?', (version,), 'seq'):
            result = apply(replica, row['domain'], dict(load(row['fact']), scene=scene, id=row['id'],
                                                       expected_version=row['seq'] - 1))
            require(result['ok'], 'REPLAY_REJECTED', row['id'])
        return replica
    except BaseException:
        replica.close()
        raise


def show(db, domain, scene, version=None):
    ctx = Scene(db, scene)
    if version is not None:
        replica = historical(db, scene, version)
        try:
            return show(replica, domain, scene)
        finally:
            replica.close()
    return dict(ok=True, scene=scene, mode=ctx.mode, version=ctx.meta['version'],
                **present(ctx, domain), evidence=ctx.rows('evidence'))



def replay_receipts(db, original, mismatch):
    receipt_id = None
    try:
        for receipt in original.rows('receipts'):
            receipt_id = receipt['id']
            payload = load(receipt['payload'])
            require(payload['data']['scene'] == original.id and payload['data']['id'] == receipt_id, 'RECEIPT_ID')
            result = apply(db, payload['domain'], payload['data'])
            rebuilt = Scene(db, original.id).one('receipts', 'id=?', (receipt_id,))
            if dump(result) != receipt['result'] or rebuilt != receipt:
                return mismatch('receipts', receipt_id, 'RECEIPT_RESULT')
        rebuilt = Scene(db, original.id)
        if rebuilt.rows('events', order='seq') != original.rows('events', order='seq'):
            return mismatch('receipts', receipt_id, 'MISSING_OR_EXTRA_SUCCESS_RECEIPT')
        return None
    except (Reject, ValueError, sqlite3.Error, KeyError, TypeError) as error:
        return mismatch('receipts', receipt_id, getattr(error, 'code', str(error)))


def audit(db, scene):
    original = Scene(db, scene)
    replica = connect(':memory:')
    compared_event = None
    location = 'scenes'

    def mismatch(position, event, detail):
        return dict(ok=False, code='AUDIT_DIFFERENCE', scene=scene, location=position, event_id=event, reason=detail)

    try:
        initialize(replica)
        create(replica, scene, original.mode, load(original.meta['initial']))
        location = 'events'
        for event in original.rows('events', order='seq'):
            compared_event = event['id']
            result = apply(replica, event['domain'], dict(load(event['fact']), scene=scene,
                                                          id=event['id'], expected_version=event['seq'] - 1))
            if not result['ok'] or dump(result) != event['result']:
                return mismatch(location, compared_event, 'EVENT_REPLAY')
        # The accepted stream is authoritative for projections. Rebuild request history
        # independently because aliases and rejected requests do not advance that stream.
        with closing(connect(':memory:')) as requests:
            initialize(requests)
            create(requests, scene, original.mode, load(original.meta['initial']))
            difference = replay_receipts(requests, original, mismatch)
            if difference:
                return difference
        rebuilt = Scene(replica, scene)
        if dict(rebuilt.meta) != dict(original.meta):
            return mismatch('scenes', compared_event, 'SCENE_PROJECTION')
        tables = ('events', 'evidence', 'fixture_proofs', 'fixture_boundaries', 'circuits', 'circuit_samples', 'circuit_faults',
                  'switches', 'switch_traversals', 'switch_proofs', 'route_instances', 'resource_locks', 'releases',
                  'route_transitions', 'cancel_requests', 'confirmations', 'manifests', 'axle_positions',
                  'boundary_crossings', 'tail_witnesses', 'terminations', 'arbitrations', 'arbitration_steps')
        for location in tables:
            left, right = original.rows(location), rebuilt.rows(location)
            if left != right:
                from itertools import zip_longest
                for a, b in zip_longest(left, right):
                    if a != b:
                        item = b or a
                        reference = item.get('event') or item.get('set_event') or item.get('report')
                        if not reference and item.get('seq'):
                            event = rebuilt.one('events', 'seq=?', (item['seq'],))
                            reference = event['id'] if event else None
                        owner = item.get('instance')
                        if owner and not reference:
                            route_row = rebuilt.one('route_instances', 'id=?', (owner,))
                            reference = route_row['set_event'] if route_row else None
                        return mismatch(location, reference or item.get('last_sample') or item.get('id') or compared_event,
                                        dict(stored=a, replayed=b))
        return dict(ok=True, scene=scene, version=original.meta['version'], code='AUDIT_OK')
    except (Reject, ValueError, sqlite3.Error, KeyError, TypeError) as error:
        return mismatch(location, compared_event, getattr(error, 'code', str(error)))
    finally:
        replica.close()
