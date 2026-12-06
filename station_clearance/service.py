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


def apply(db, domain, data, hook=None, record=True):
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
                ctx.add('events', seq=ctx.seq, id=key, domain=domain, fact=fact, result=dump(result))
                db.execute('UPDATE scenes SET version=?,last_t=? WHERE id=?', (ctx.seq, ctx.t, scene))
                db.execute('RELEASE domain_change')
            except Reject as error:
                db.execute('ROLLBACK TO domain_change')
                db.execute('RELEASE domain_change')
                result = dict(ok=False, scene=scene, event_id=key, seq=None, version=version,
                              code=error.code, reason=error.detail if error.detail is not None else error.code)
        if record:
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



def receipts_in_order(ctx):
    return ctx.rows('receipts', order='rowid')


def receipt_fact(payload):
    data = payload['data']
    return dump({k: data[k] for k in ('t', 'action', 'args')})


def receipt_kind(receipt, payload, event_by_id, event_by_fact, stored):
    if receipt['id'] in event_by_id:
        return 'canonical'
    if stored['ok'] and (payload['domain'], receipt_fact(payload)) in event_by_fact:
        return 'alias'
    return 'rejection'


def receipt_basis(kind):
    return {'canonical': 'event_replay', 'alias': 'event_replay', 'rejection': 'version_snapshot'}[kind]


def ownership(ctx, original=None):
    locks = {row['resource']: row['instance'] for row in ctx.rows('resource_locks')}
    projection = {row['resource']: row['instance'] for row in (original or ctx).rows('resource_locks')}
    return dict(locks=locks, ownership=locks, replayed_locks=locks,
                projection_locks=projection, ownership_verified=locks == projection)


def ledger(checks, missing=()):
    pending = [item['id'] for item in checks if not item['signable']]
    pending.extend(key for key in missing if key not in pending)
    return dict(receipts=checks, pending=pending,
                receipt_signoff={item['id']: item['signable'] for item in checks})


def audit(db, scene):
    """Recompute the committed ledger once along the event stream.

    The event stream is authoritative for state: every accepted fact is
    executed exactly once, in seq order.  Receipts are then checked against
    the version recorded when they were submitted.  Receipts that merely
    repeat an accepted fact (re-keyed resubmissions) or that were rejected do
    not advance the stream, so an alias is checked against the independently
    recomputed result of its origin event, and a rejection is re-run on a
    disposable snapshot of the state at the version it recorded.  Neither
    path executes an accepted business action a second time.
    """
    owned = not db.in_transaction
    if owned:
        # Read the whole ledger from one committed cut.  The caller may have
        # already opened a transaction (the CLI does), in which case it owns
        # the snapshot.
        db.execute('BEGIN')
    original = Scene(db, scene)
    replica = connect(':memory:')
    compared_event = None
    location = 'scenes'
    events = original.rows('events', order='seq')
    receipts = receipts_in_order(original)
    states = {}
    event_by_id = {event['id']: event for event in events}
    event_by_fact = {(event['domain'], event['fact']): event for event in events}
    missing_receipts = [event['id'] for event in events if event['id'] not in {row['id'] for row in receipts}]

    def mismatch(position, reference, detail, **extra):
        return dict(ok=False, code='AUDIT_DIFFERENCE', scene=scene, location=position, event_id=reference,
                    reason=detail, **extra)

    def version_mismatch(receipt, detail, **extra):
        return mismatch('receipts', receipt['id'], detail, receipt=receipt['id'],
                        receipt_version=receipt['version'], **extra)

    def snapshot(source):
        target = connect(':memory:')
        try:
            source.backup(target)
            return target
        except BaseException:
            target.close()
            raise

    def timeline_holds(position, version, missing):
        """The recorded version is the number of accepted facts committed
        before this submission.  Every such fact must already appear in the
        accepted stream, and any whose original receipt is missing must be
        accounted for by the independently replayed events."""
        committed = set()
        for earlier in receipts[:position]:
            if earlier['id'] in event_by_id:
                committed.add(event_by_id[earlier['id']]['seq'])
        required = {event['seq'] for event in events if event['seq'] <= version}
        absent = {event_by_id[key]['seq'] for key in missing if key in event_by_id}
        return (required <= committed | absent
                and not any(seq > version for seq in committed)
                and 0 <= version <= original.meta['version'])

    def origin_precedes(position, origin):
        """A retained origin receipt must sit before the re-keyed submission.
        When it is missing, the replayed event supplies the business context
        instead, but the recorded version and the receipt order still anchor
        the submission."""
        return origin['id'] in missing_receipts or \
            any(row['id'] == origin['id'] for row in receipts[:position])

    try:
        payloads = {}
        kinds = {}
        for receipt in receipts:
            payload = load(receipt['payload'])
            payloads[receipt['id']] = payload
            kinds[receipt['id']] = receipt_kind(receipt, payload, event_by_id, event_by_fact,
                                                load(receipt['result']))
        # A receipt that reported success must attribute a fact that exists in
        # the accepted stream.  Reporting success for an absent fact is a
        # missing execution, whether or not its projection can be re-derived.
        for receipt in receipts:
            stored = load(receipt['result'])
            fact = receipt_fact(payloads[receipt['id']])
            domain = payloads[receipt['id']]['domain']
            if stored['ok'] and stored.get('event_id') not in event_by_id \
                    and (domain, fact) not in event_by_fact:
                return mismatch('events', receipt['id'], 'MISSING_EXECUTION', receipt=receipt['id'],
                                missing_event=stored.get('event_id') or receipt['id'],
                                version=stored['version'])
        # A rejected receipt must record a fact the stream never accepted;
        # otherwise the rejection contradicts the accepted stream.
        for receipt in receipts:
            stored = load(receipt['result'])
            if not stored['ok'] and receipt['id'] in event_by_id:
                return mismatch('receipts', receipt['id'], 'RECEIPT_CONTRADICTION', receipt=receipt['id'],
                                event=receipt['id'], version=receipt['version'])
        needed = {receipt['version'] for receipt in receipts if kinds[receipt['id']] == 'rejection'}
        initialize(replica)
        create(replica, scene, original.mode, load(original.meta['initial']))
        if 0 in needed:
            states[0] = snapshot(replica)
        location = 'events'
        replayed = {}
        for expected, event in enumerate(events, 1):
            compared_event = event['id']
            if event['seq'] != expected:
                return mismatch('events', compared_event, 'MISSING_EVENT', missing_seq=expected,
                                version=event['seq'] - 1)
            result = apply(replica, event['domain'], dict(load(event['fact']), scene=scene,
                                                          id=event['id'], expected_version=event['seq'] - 1),
                           record=False)
            if not result['ok'] or dump(result) != event['result']:
                return mismatch(location, compared_event, 'EVENT_REPLAY')
            replayed[event['id']] = dump(result)
            if event['seq'] in needed:
                states[event['seq']] = snapshot(replica)

        checks = []
        location = 'receipts'
        for position, receipt in enumerate(receipts):
            signable = True
            compared_event = receipt['id']
            payload = payloads[receipt['id']]
            data = payload['data']
            envelope(data)
            require(data['scene'] == scene and data['id'] == receipt['id'], 'RECEIPT_ID')
            domain = payload['domain']
            require(domain in DOMAINS, 'RECEIPT_DOMAIN')
            fact = receipt_fact(payload)
            kind = kinds[receipt['id']]
            origin = None
            if kind == 'canonical':
                event = event_by_id[receipt['id']]
                origin = event['id']
                if receipt['version'] != event['seq'] - 1:
                    return version_mismatch(receipt, 'RECEIPT_VERSION', event=event['id'])
                if (domain != event['domain'] or fact != event['fact']
                        or data['expected_version'] != event['seq'] - 1):
                    return mismatch('receipts', receipt['id'], 'RECEIPT_ORIGIN', receipt=receipt['id'],
                                    event=event['id'], version=receipt['version'])
                # The event stream replay independently recomputed this result
                # once; compare the complete receipt against that recomputation.
                if receipt['result'] != replayed[event['id']]:
                    return mismatch('receipts', receipt['id'], 'RECEIPT_RESULT', receipt=receipt['id'],
                                    event=event['id'], version=receipt['version'])
            elif kind == 'alias':
                origin = event_by_fact[(domain, fact)]['id']
                event = event_by_id[origin]
                if event['seq'] > receipt['version']:
                    return version_mismatch(receipt, 'RECEIPT_ORIGIN', origin=origin)
                if not timeline_holds(position, receipt['version'], missing_receipts):
                    return version_mismatch(receipt, 'RECEIPT_VERSION', origin=origin)
                if not origin_precedes(position, event):
                    return version_mismatch(receipt, 'RECEIPT_ORIGIN', origin=origin)
                # Compare the complete stored result with the result the event
                # replay independently computed for the origin fact; a
                # re-keyed submission never gets folded into the event seq.
                if receipt['result'] != replayed[origin]:
                    return mismatch('receipts', receipt['id'], 'RECEIPT_RESULT', receipt=receipt['id'],
                                    origin=origin, version=receipt['version'])
            else:
                version = receipt['version']
                if not timeline_holds(position, version, missing_receipts):
                    return version_mismatch(receipt, 'RECEIPT_VERSION')
                state = states.get(version)
                if state is None:
                    return version_mismatch(receipt, 'RECEIPT_VERSION', state='MISSING_SNAPSHOT')
                trial = snapshot(state)
                try:
                    rebuilt = apply(trial, domain, data, record=False)
                finally:
                    trial.close()
                if dump(rebuilt) != receipt['result']:
                    return mismatch('receipts', receipt['id'], 'RECEIPT_RESULT', receipt=receipt['id'],
                                    version=version)
            checks.append(dict(id=receipt['id'], domain=domain, kind=kind,
                               version=receipt['version'], recorded_version=receipt['version'],
                               signable=signable, basis=receipt_basis(kind)))
        rebuilt = Scene(replica, scene)
        if missing_receipts:
            checks = [dict(id=key, domain=event_by_id[key]['domain'], kind='canonical',
                           version=event_by_id[key]['seq'] - 1,
                           recorded_version=event_by_id[key]['seq'] - 1,
                           signable=False, basis='missing_receipt')
                      for key in missing_receipts] + checks
            return mismatch('receipts', missing_receipts[0], 'MISSING_RECEIPT',
                            missing_receipt=missing_receipts[0],
                            first_original=missing_receipts[0],
                            replayed_version=rebuilt.meta['version'],
                            **ledger(checks), **ownership(rebuilt, original))
        if dict(rebuilt.meta) != dict(original.meta):
            return mismatch('scenes', compared_event, 'SCENE_PROJECTION',
                            **ledger(checks), **ownership(rebuilt, original))
        tables = ('events', 'evidence', 'fixture_proofs', 'fixture_boundaries', 'circuits', 'circuit_samples', 'circuit_faults',
                  'switches', 'switch_traversals', 'switch_proofs', 'route_instances', 'resource_locks', 'releases',
                  'route_transitions', 'cancel_requests', 'confirmations', 'manifests', 'axle_positions',
                  'boundary_crossings', 'tail_witnesses', 'terminations')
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
                        extra = dict(ledger(checks), **ownership(rebuilt, original))
                        if location == 'resource_locks':
                            extra.update(resource=item.get('resource'),
                                         stored_instance=a['instance'] if a else None,
                                         replayed_instance=b['instance'] if b else None)
                        return mismatch(location, reference or item.get('last_sample') or item.get('id') or compared_event,
                                        dict(stored=a, replayed=b), **extra)
        return dict(ok=True, scene=scene, version=original.meta['version'], code='AUDIT_OK',
                    **ledger(checks), **ownership(rebuilt, original))
    except (Reject, ValueError, sqlite3.Error, KeyError, TypeError) as error:
        return mismatch(location, compared_event, getattr(error, 'code', str(error)))
    finally:
        for state in states.values():
            state.close()
        replica.close()
        if owned:
            # Audit never writes; releasing the read snapshot is enough.
            db.rollback()

