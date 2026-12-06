import concurrent.futures
import json
import sqlite3
import sysconfig
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from station_clearance import circuit, route, train
from station_clearance.fixtures import DEMO, definition, run
from station_clearance.model import Reject
from station_clearance.service import apply, audit, show
from station_clearance.store import Scene, connect, create, initialize, load

ROOT = Path(__file__).resolve().parents[1]


class StationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'station.db'
        self.reopen()
        initialize(self.db)

    def reopen(self):
        if hasattr(self, 'db'):
            self.db.close()
        self.db = self.enterContext(closing(connect(str(self.path))))

    def event(self, scene, domain, key, t, action, version=None, **args):
        version = Scene(self.db, scene).meta['version'] if version is None else version
        return apply(self.db, domain, dict(scene=scene, id=key, expected_version=version, t=t, action=action, args=args))

    def fixture_steps(self, name, intercept):
        fixture = definition(name)
        create(self.db, name, fixture['mode'], fixture['initial'])
        version = 0
        for step in fixture['steps']:
            data = {key: step[key] for key in ('t', 'action', 'id', 'args')}
            data.update(scene=name, expected_version=version)
            intercept(step['domain'], data)
            result = apply(self.db, step['domain'], data)
            if step['want'] is True:
                self.assertTrue(result['ok'], result)
            else:
                self.assertFalse(result['ok'], result)
                self.assertEqual(result['code'], step['want'])
            version = result['version']

    def route_ok_with_resends(self, scene='route-ok'):
        run(self.db, scene)
        alias = apply(self.db, 'route', dict(scene=scene, id='q-resend', expected_version=0, t=2,
                                             action='set', args=dict(name='Q', instance_id='Q1')))
        self.assertTrue(alias['ok'], alias)
        self.assertEqual(alias['event_id'], 'q-set')
        self.assertEqual(alias['version'], 5)
        stale = apply(self.db, 'route', dict(scene=scene, id='q-stale', expected_version=4, t=3,
                                            action='set', args=dict(name='Q', instance_id='Q1')))
        self.assertFalse(stale['ok'], stale)
        self.assertEqual((stale['code'], stale['version']), ('VERSION_CONFLICT', 5))
        return Scene(self.db, scene)

    def test_audit_resend_and_rejection_receipts(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        # Each accepted business action runs once during the audit, even
        # though the alias receipt replays the same accepted fact.
        original = route.ACTIONS['set']
        calls = []
        def counted(ctx, name, instance_id):
            calls.append(ctx.event)
            return original(ctx, name, instance_id)
        route.ACTIONS['set'] = counted
        try:
            result = audit(self.db, scene)
        finally:
            route.ACTIONS['set'] = original
        self.assertTrue(result['ok'], result)
        self.assertEqual(calls, ['q-set'])
        signs = {item['id']: item for item in result['receipts']}
        self.assertEqual(signs['q-set']['kind'], 'canonical')
        self.assertEqual(signs['q-resend']['kind'], 'alias')
        self.assertEqual(signs['q-resend']['version'], 5)
        self.assertEqual(signs['q-resend']['basis'], 'event_replay')
        self.assertEqual(signs['q-stale']['kind'], 'rejection')
        self.assertEqual(signs['q-stale']['version'], 5)
        self.assertTrue(all(item['signable'] for item in result['receipts']))
        self.assertEqual(result['receipt_signoff'],
                         {'e001': True, 'e002': True, 'e003': True, 'e004': True,
                          'q-set': True, 'q-resend': True, 'q-stale': True})
        self.assertEqual(result['pending'], [])

    def test_audit_corrupt_alias_locates_alias_not_origin(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        receipt = Scene(self.db, scene).one('receipts', 'id=?', ('q-resend',))
        stored = json.loads(receipt['result'])
        stored['locks'] = {}
        self.db.execute('UPDATE receipts SET result=? WHERE scene=? AND id=?',
                        (json.dumps(stored, sort_keys=True, separators=(',', ':')), scene, 'q-resend'))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual((result['location'], result['event_id'], result['reason']),
                         ('receipts', 'q-resend', 'RECEIPT_RESULT'))

    def test_audit_missing_execution_event(self):
        scene = 'route-ok'
        ctx = self.route_ok_with_resends(scene)
        lost = apply(self.db, 'route', dict(scene=scene, id='loss', expected_version=5, t=4,
                                            action='indication_loss',
                                            args=dict(generation=1,
                                                      witness=dict(evidence_id='wl', source='desk'))))
        self.assertTrue(lost['ok'])
        self.assertEqual(lost['routes']['Q1'], 'FROZEN')
        self.assertEqual(lost['locks'], dict(B='Q1', C='Q1', D='Q1', S='Q1'))
        self.assertTrue(audit(self.db, scene)['ok'])
        self.db.execute('PRAGMA foreign_keys=OFF')
        self.db.execute('DELETE FROM events WHERE scene=? AND id=?', (scene, 'loss'))
        self.db.commit()
        self.db.execute('PRAGMA foreign_keys=ON')
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual(result['location'], 'events')
        self.assertEqual(result['event_id'], 'loss')
        self.assertEqual(result['reason'], 'MISSING_EXECUTION')
        self.assertEqual(result['missing_event'], 'loss')

    def test_audit_missing_lock_projection(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        apply(self.db, 'route', dict(scene=scene, id='loss', expected_version=5, t=4,
                                     action='indication_loss',
                                     args=dict(generation=1,
                                               witness=dict(evidence_id='wl', source='desk'))))
        self.assertTrue(audit(self.db, scene)['ok'])
        self.db.execute("DELETE FROM resource_locks WHERE scene=? AND resource='S'", (scene,))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual(result['location'], 'resource_locks')
        self.assertEqual(result['resource'], 'S')
        self.assertIsNone(result['stored_instance'])
        self.assertEqual(result['replayed_instance'], 'Q1')
        self.assertEqual(result['locks']['S'], 'Q1')
        self.assertFalse(result['ownership_verified'])

    def test_audit_missing_original_receipt_signoff(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        self.db.execute('DELETE FROM receipts WHERE scene=? AND id=?', (scene, 'q-set'))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual((result['location'], result['event_id'], result['reason']),
                         ('receipts', 'q-set', 'MISSING_RECEIPT'))
        self.assertEqual(result['missing_receipt'], 'q-set')
        signs = {item['id']: item for item in result['receipts']}
        self.assertFalse(signs['q-set']['signable'])
        self.assertTrue(signs['q-resend']['signable'])
        self.assertTrue(signs['q-stale']['signable'])
        self.assertEqual(result['locks'], dict(B='Q1', C='Q1', D='Q1', S='Q1'))
        self.assertEqual(result['projection_locks'], dict(B='Q1', C='Q1', D='Q1', S='Q1'))

    def test_audit_missing_original_receipt_sequence_gap(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        # The alias is gone as well, so only the stale submission remains.
        # Option A still signs it: the independently replayed event stream
        # supplies the state at version 5, and the retained canonical
        # receipts e001-e004 precede it.
        self.db.execute('PRAGMA foreign_keys=OFF')
        self.db.execute('DELETE FROM receipts WHERE scene=? AND id IN (?,?)', (scene, 'q-set', 'q-resend'))
        self.db.commit()
        self.db.execute('PRAGMA foreign_keys=ON')
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual(result['location'], 'receipts')
        self.assertEqual(result['event_id'], 'q-set')
        self.assertEqual(result['reason'], 'MISSING_RECEIPT')
        self.assertNotIn('q-resend', result['receipt_signoff'])
        self.assertTrue(result['receipt_signoff']['q-stale'])
        self.assertEqual(result['pending'], ['q-set'])

    def test_audit_alias_version_must_match_submission_state(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        self.db.execute("UPDATE receipts SET version=7 WHERE scene=? AND id='q-resend'", (scene,))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual((result['event_id'], result['reason']),
                         ('q-resend', 'RECEIPT_VERSION'))

    def test_audit_rejection_result_and_version_checked(self):
        scene = 'route-ok'
        self.route_ok_with_resends(scene)
        receipt = Scene(self.db, scene).one('receipts', 'id=?', ('q-stale',))
        stored = json.loads(receipt['result'])
        stored['reason'] = 4
        self.db.execute('UPDATE receipts SET result=? WHERE scene=? AND id=?',
                        (json.dumps(stored, sort_keys=True, separators=(',', ':')), scene, 'q-stale'))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertFalse(result['ok'])
        self.assertEqual((result['event_id'], result['reason']),
                         ('q-stale', 'RECEIPT_RESULT'))
        self.db.execute('UPDATE receipts SET version=8 WHERE scene=? AND id=?', (scene, 'q-stale'))
        self.db.commit()
        result = audit(self.db, scene)
        self.assertEqual((result['event_id'], result['reason']),
                         ('q-stale', 'RECEIPT_VERSION'))



    def test_local_imports(self):
        for module in (circuit, route, train):
            print(module.__file__, flush=True)
            self.assertEqual(Path(module.__file__).resolve().parent, ROOT / 'station_clearance')

    def test_independent_fixtures(self):
        cases = ('circuit-ok', 'circuit-fault', 'route-ok', 'route-lost', 'train-ok', 'train-gap')
        reports = {name: {item['event_id']: item for item in run(self.db, name)['results']} for name in cases}
        self.assertEqual(reports['circuit-ok']['clear']['circuits']['A']['clear_samples'], ['e001', 'clear'])
        failed = reports['circuit-fault']
        self.assertEqual(failed['conflict']['code'], 'AXLE_SAMPLE_CONFLICT')
        self.assertEqual(failed['occupied']['circuits']['A']['state'], 'OCCUPIED')
        self.assertEqual(failed['gap']['circuits']['A']['s'], 1)
        self.assertEqual(failed['diagnostic']['circuits']['A']['s'], 0)
        circ = Scene(self.db, 'circuit-fault')
        self.assertEqual(len(circ.rows('circuit_faults')), 1)
        self.assertEqual(len(circ.rows('circuit_samples')), 7)
        self.assertEqual(circuit.status(circ, 'A')['s'], 2)
        for name in ('route-ok', 'route-lost'):
            section = Scene(self.db, name)
            self.assertEqual(reports[name]['q-set']['locks'], dict(B='Q1', C='Q1', D='Q1', S='Q1'))
            self.assertEqual(len(section.rows('switch_proofs')), 1)
            self.assertEqual(section.one('switch_proofs')['p'], 10)
            self.assertEqual(len(section.rows('switch_traversals')), 3)
        for name in ('train-ok', 'train-gap'):
            section = Scene(self.db, name)
            self.assertEqual(len(section.rows('boundary_crossings')), 8)
            self.assertEqual(len(section.rows('tail_witnesses')), 1)
            item = show(self.db, 'train', name)['trains']['T']
            self.assertEqual(item['counts'], {'OUT_C': 2})
            self.assertTrue(item['conserved'])
            self.assertEqual(list(item['prefixes'].values()), [2, 2, 2, 2])
        for name in cases:
            self.assertTrue(audit(self.db, name)['ok'], name)

    def test_front_reuse_and_tail(self):
        results = {row['event_id']: row for row in run(self.db, 'front-reuse')['results']}
        conflict = results['conflict-pair']
        self.assertEqual(conflict['prefixes']['P1']['A-B'], 1)
        self.assertEqual(conflict['circuits']['A']['axles'], 1)
        self.assertEqual(conflict['circuits']['B']['axles'], 1)
        self.assertEqual(conflict['circuits']['A']['s'], 0)
        a = results['released-a']
        self.assertEqual(a['locks'], dict(B='P1', C='P1', S='P1'))
        proof = load(a['releases'][0]['proof'])
        self.assertEqual(proof['clear_samples'][1], 'released-a')
        self.assertEqual(len(proof['crossings']), 2)
        self.assertEqual(results['released-bs']['locks'], dict(A='K1', C='P1', D='K1'))
        self.assertEqual(results['head-out']['circuits']['C']['axles'], 1)
        clear = results['clear-c']
        self.assertEqual(clear['circuits']['C']['s'], 2)
        self.assertEqual(clear['locks']['C'], 'P1')
        self.reopen()
        historical = show(self.db, 'route', 'front-reuse', clear['version'])['instances']['P1']
        self.assertEqual(historical['blockers'], ['TAIL_MISSING'])
        self.assertEqual(results['complete']['locks'], dict(A='K1', D='K1'))
        self.assertEqual(show(self.db, 'train', 'front-reuse')['trains']['T']['state'], 'CLEARED')
        end = Scene(self.db, 'front-reuse').one('terminations')
        self.assertEqual(load(end['proof'])['crossings'][-1], 'last-out')
        self.assertTrue(audit(self.db, 'front-reuse')['ok'])

    def test_frozen_resume_rollback(self):
        run(self.db, 'switch-control')

        def intercept(domain, data):
            scene = data['scene']
            if data['id'] == 'resume' or (data['action'] == 'set' and data['args']['name'] == 'P'):
                self.reopen()
                current = Scene(self.db, scene)
                self.assertEqual(len(current.rows('resource_locks')), 4)
                self.assertEqual(route.instance(current, 'Q1')['state'], 'FROZEN')
                if data['id'] != 'resume':
                    b = circuit.status(current, 'B')
                    self.assertEqual((b['generation'], b['healthy'], b['state']), (1, False, 'UNTRUSTED'))
            if data['id'] != 'resume':
                return
            def interrupt(stage, resource):
                self.assertEqual((stage, resource), ('release', 'D'))
                self.assertEqual(len(Scene(self.db, scene).rows('releases')), 1)
                raise sqlite3.OperationalError('injected write failure')
            with self.assertRaises(sqlite3.OperationalError):
                apply(self.db, domain, data, hook=interrupt)
            self.reopen()
            ctx = Scene(self.db, scene)
            self.assertEqual(ctx.meta['version'], data['expected_version'])
            self.assertEqual(ctx.rows('releases'), [])
            self.assertIsNone(ctx.one('receipts', 'id=?', ('resume',)))
            self.assertEqual(len(ctx.rows('resource_locks')), 4)
            self.assertEqual(train.counts(ctx, route.instance(ctx, 'Q1')),
                             {'BEFORE-D': 2, 'D-B': 2, 'B-C': 2, 'C-OUT_C': 0})
            self.assertEqual(route.instance(ctx, 'Q1')['state'], 'FROZEN')

        self.fixture_steps('frozen-resume', intercept)
        ctx = Scene(self.db, 'frozen-resume')
        self.assertEqual([x['resource'] for x in ctx.rows('releases', 'event=?', ('resume',))], ['D', 'B', 'S'])
        self.assertEqual(route.instance(ctx, 'Q1')['state'], 'COMPLETE')
        self.assertEqual(ctx.rows('resource_locks'), [])
        self.assertTrue(audit(self.db, 'frozen-resume')['ok'])

    def test_cancel_snapshot_second_signature_rollback(self):
        self.assertEqual(run(self.db, 'cancel-control')['results'][-1]['locks'], {})

        def intercept(domain, data):
            if data['id'] == 'first-desk':
                historical = show(self.db, 'route', 'double-confirm')['instances']['P1']
                self.assertEqual(historical['valid_confirmations'], [])
            if data['id'] == 'unknown-e':
                self.reopen()
            if data['id'] != 'second-desk':
                return
            ctx = Scene(self.db, 'double-confirm')
            view = show(self.db, 'route', 'double-confirm')['instances']['P1']
            self.assertEqual(view['valid_confirmations'], ['review'])
            def interrupt(stage, resource):
                self.assertEqual((stage, resource), ('release', 'A'))
                self.assertEqual(len(ctx.rows('confirmations')), 3)
                raise sqlite3.OperationalError('second signature interrupted')
            with self.assertRaises(sqlite3.OperationalError):
                apply(self.db, domain, data, hook=interrupt)
            self.reopen()
            ctx = Scene(self.db, 'double-confirm')
            self.assertEqual(ctx.meta['version'], data['expected_version'])
            self.assertEqual(len(ctx.rows('confirmations')), 2)
            self.assertEqual(len(ctx.rows('resource_locks')), 4)
            self.assertEqual(ctx.rows('releases'), [])
            self.assertIsNone(ctx.one('receipts', 'id=?', ('second-desk',)))

        self.fixture_steps('double-confirm', intercept)
        ctx = Scene(self.db, 'double-confirm')
        desk = ctx.one('events', 'id=?', ('first-desk',))
        unknown = ctx.one('events', 'id=?', ('unknown-e',))
        self.assertEqual(show(self.db, 'route', ctx.id, desk['seq'])['instances']['P1']['valid_confirmations'], ['first-desk'])
        self.assertEqual(show(self.db, 'circuit', ctx.id, unknown['seq'])['circuits']['E']['state'], 'UNKNOWN')
        self.assertEqual(len(ctx.rows('releases', 'event=?', ('second-desk',))), 4)
        self.assertEqual({row['instance'] for row in ctx.rows('resource_locks')}, {'Q1'})
        self.assertTrue(audit(self.db, ctx.id)['ok'])

    def test_circuit_numeric_boundaries_and_idempotency(self):
        create(self.db, 'manual')
        first = self.event('manual', 'circuit', 'f', 0, 'sample', track='A', x=2)
        self.assertEqual(self.event('manual', 'circuit', 'alias', 0, 'sample', version=0, track='A', x=2), first)
        with self.assertRaisesRegex(Reject, 'REQUEST_CONFLICT'):
            self.event('manual', 'circuit', 'f', 0, 'sample', version=0, track='A', x=3)
        rejected = self.event('manual', 'circuit', 'r', 0, 'sample', track='A', x=5)
        self.assertEqual(rejected['code'], 'SAMPLE_TIME')
        for t, value, state, s in ((1, 2, 'CLEAR', 2), (4, 2, 'CLEAR', 2), (5, 3, 'UNKNOWN', 0),
                                   (6, 5, 'UNKNOWN', 0), (7, 6, 'OCCUPIED', 0), (8, 2, 'UNKNOWN', 1),
                                   (10, 2, 'CLEAR', 2)):
            result = self.event('manual', 'circuit', f's{t}', t, 'sample', track='A', x=value)
            view = result['circuits']['A']
            self.assertEqual((view['state'], view['s']), (state, s))
        self.assertEqual(self.event('manual', 'circuit', 'r', 0, 'sample', version=1, track='A', x=5), rejected)
        self.assertEqual(self.event('manual', 'circuit', 'old', 12, 'sample', version=0, track='B', x=2)['code'], 'VERSION_CONFLICT')
        for i, value in enumerate((True, -1, 10)):
            self.assertEqual(self.event('manual', 'circuit', f'bad{i}', 12, 'sample', track='B', x=value)['code'], 'BAD_INTEGER')
        self.assertEqual(show(self.db, 'circuit', 'manual', 0)['circuits']['A']['state'], 'UNKNOWN')
        with self.assertRaises(Reject):
            load('{"t":0,"t":1}')
        with self.assertRaises(Reject):
            load('{"x":2.0}')
        self.assertTrue(audit(self.db, 'manual')['ok'])

    def test_two_connections_compete_for_version(self):
        fixture = definition('front-reuse')
        create(self.db, 'race')
        for i, step in enumerate(fixture['steps'][:12]):
            self.assertTrue(self.event('race', 'circuit', step['id'], step['t'], 'sample', i, **step['args'])['ok'])
        ready = threading.Barrier(2)
        def contender(name):
            with closing(connect(str(self.path))) as db:
                ready.wait(timeout=10)
                return apply(db, 'route', dict(scene='race', id=name, t=2, expected_version=12,
                                               action='set', args=dict(name=name, instance_id=name + '1')))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(contender, ('P', 'K')))
        self.assertEqual(sum(row['ok'] for row in results), 1)
        self.assertIn('VERSION_CONFLICT', [row['code'] for row in results])
        winner = next(row for row in results if row['ok'])
        ctx = Scene(self.db, 'race')
        self.assertEqual(ctx.meta['version'], 13)
        self.assertEqual({row['resource']: row['instance'] for row in ctx.rows('resource_locks')}, winner['locks'])
        self.assertEqual(len(ctx.rows('route_instances')), 1)
        self.assertTrue(audit(self.db, 'race')['ok'])

    def test_cli_demo_idempotency_and_readonly_tamper_audit(self):
        def cli(*args, code=0):
            result = subprocess.run([sys.executable or str(Path(sysconfig.get_path('scripts')) / 'python3'), '-B', '-m', 'station_clearance', '--db', str(self.path), *args],
                                    cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, code, result.stderr or result.stdout[:300])
            return json.loads(result.stdout)
        cli('init', '--scene', 'untouched')
        first = cli('demo')
        self.assertEqual(tuple(x['scene'] for x in first['scenarios']), DEMO)
        self.assertEqual(first, cli('demo'))
        self.assertEqual(cli('circuit', 'show', '--scene', 'untouched')['version'], 0)
        event = self.path.parent / 'event.json'
        fields = dict(scene='untouched', id='entry', t=0, expected_version=0, action='sample', args=dict(track='A', x=2))
        event.write_text(json.dumps(fields), encoding='utf-8')
        self.assertEqual(cli('circuit', 'apply', '--input', str(event))['version'], 1)
        self.assertTrue(cli('audit', '--scene', 'front-reuse')['ok'])
        self.db.execute("UPDATE circuits SET generation=77 WHERE scene='front-reuse' AND track='A'")
        before = self.path.read_bytes()
        result = cli('audit', '--scene', 'front-reuse', code=5)
        self.assertEqual(result['location'], 'circuits')
        self.assertTrue(result['event_id'])
        self.assertEqual(before, self.path.read_bytes())

    def test_fault_scope_pending_and_recovery(self):
        scene = 'fault-scope'
        create(self.db, scene)
        for step in definition('front-reuse')['steps'][:12]:
            self.event(scene, 'circuit', step['id'], step['t'], 'sample', **step['args'])
        self.event(scene, 'route', 'set-p', 2, 'set', name='P', instance_id='P1')
        self.event(scene, 'route', 'pending', 2, 'request_cancel', instance_id='P1')
        def witness(key):
            return dict(evidence_id=key, source='observer')
        lost = self.event(scene, 'circuit', 'fault-e', 3, 'fault', track='E', generation=0, witness=witness('w1'))
        self.assertEqual(lost['routes']['P1'], 'CANCEL_PENDING')
        self.assertEqual(lost['circuits']['A']['generation'], 0)
        self.assertEqual(lost['circuits']['E']['state'], 'UNTRUSTED')
        self.assertEqual(len(lost['locks']), 4)
        result = self.event(scene, 'route', 'blocked', 7, 'confirm_cancel', instance_id='P1', request_id='pending',
                            role='DESK', operator='alice', witness=witness('w2'))
        self.assertEqual(result['code'], 'CANCEL_BLOCKED')
        self.assertEqual(result['reason'], [['E', 'UNTRUSTED']])
        self.event(scene, 'circuit', 'fault-b', 7, 'fault', track='B', generation=0, witness=witness('w3'))
        pending = show(self.db, 'route', scene)['instances']['P1']
        self.assertEqual(pending['freeze_history'], [['E', 'fault-e'], ['B', 'fault-b']])
        self.assertEqual(pending['state'], 'CANCEL_PENDING')
        for track in ('E', 'B'):
            self.event(scene, 'circuit', 'repair-' + track, 8, 'requalify', track=track, generation=1,
                       fault_id='fault-' + track.lower(), witness=witness('repair-w-' + track))
        for t in (9, 10):
            for track in ('E', 'B'):
                self.event(scene, 'circuit', f'read-{t}-{track}', t, 'sample', track=track, x=2)
        first = self.event(scene, 'route', 'desk', 10, 'confirm_cancel', instance_id='P1', request_id='pending',
                           role='DESK', operator='alice', witness=witness('w2'))
        self.assertEqual(first['code'], 'CONFIRMATION_RECORDED')
        second = self.event(scene, 'route', 'review', 10, 'confirm_cancel', instance_id='P1', request_id='pending',
                            role='REVIEW', operator='bob', witness=witness('w4'))
        self.assertEqual(second['locks'], {})
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_manifest_capacity_and_evidence_reuse(self):
        scene = 'capacity'
        create(self.db, scene, 'train', {'binding': 'P'})
        for key, n in [('T', 16), ('U', 1), ('V', 1)]:
            registration = self.event(scene, 'train', 'reg-' + key, 0, 'register', train_id=key,
                                      axles=[f'a{i}' for i in range(1, n+1)])
            self.assertTrue(registration['ok'])
        invalid = self.event(scene, 'train', 'reg-invalid', 0, 'register', train_id='W', axles=['x'] * 17)
        self.assertEqual(invalid['code'], 'MANIFEST_SIZE')
        over = self.event(scene, 'train', 'reg-W', 0, 'register', train_id='W', axles=['x'])
        self.assertEqual(over['code'], 'ACTIVE_TRAIN_LIMIT')
        args = dict(train_id='T', instance_id='fixture-route', edge='BEFORE-A', axle='a1',
                    witness={'evidence_id': 'sensor-1', 'source': 'sensor'})
        entered = self.event(scene, 'train', 'first-axle', 1, 'cross', **args)
        self.assertEqual(self.event(scene, 'train', 'alias', 1, 'cross', version=0, **args), entered)
        args['axle'] = 'a2'
        self.assertEqual(self.event(scene, 'train', 'collision', 2, 'cross', **args)['code'], 'EVIDENCE_USED')
        self.assertEqual(show(self.db, 'train', scene)['trains']['T']['counts'], {'A': 1, 'BEFORE': 15})
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_isolated_route_boundary_proof(self):
        scene = 'isolated-route'
        initial = dict(clear=list('EFABCD'), boundaries=[
            dict(instance='P1', edge=edge, n=2, prefix=2, evidence=f'fixed-{i}', source='fixture-lab')
            for i, edge in enumerate(('BEFORE-A', 'A-B'))])
        with self.assertRaisesRegex(Reject, 'BAD_INITIAL'):
            create(self.db, 'joint', initial=initial)
        create(self.db, 'joint')
        joint = self.event('joint', 'route', 'try-fixed', 0, 'fixture_passage', instance_id='P1')
        self.assertEqual(joint['code'], 'SCENE_MODE')
        create(self.db, scene, 'route', initial)
        armed = self.event(scene, 'route', 'set', 0, 'set', name='P', instance_id='P1')
        self.assertEqual(len(armed['locks']), 4)
        self.assertEqual(armed['prefixes']['P1']['A-B'], 0)
        result = self.event(scene, 'route', 'fixed-entry', 1, 'fixture_passage', instance_id='P1')
        self.assertEqual(result['locks'], dict(B='P1', C='P1', S='P1'))
        proof = load(result['releases'][0]['proof'])
        self.assertEqual(proof['crossing_evidence'], ['fixed-1'])
        self.assertEqual(proof['fixture_source'], 'fixture-lab')
        self.assertTrue(audit(self.db, scene)['ok'])
