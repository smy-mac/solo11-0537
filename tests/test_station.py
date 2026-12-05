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

    def follow_scene(self, scene):
        create(self.db, scene)
        for t in (0, 1):
            for track in 'EFABCD':
                self.event(scene, 'circuit', f'clear-{t}-{track}', t, 'sample', track=track, x=2)
        self.event(scene, 'route', 'set-p', 2, 'set', name='P', instance_id='P1')
        self.event(scene, 'train', 'reg-t1', 2, 'register', train_id='T1', axles=['a1', 'a2'])

    @staticmethod
    def sensor(key, source='detector'):
        return dict(evidence_id=key, source=source)

    def test_follow_entry_section_by_section(self):
        scene = 'follow-main'
        self.follow_scene(scene)
        for i, (edge, axle) in enumerate((('BEFORE-A', 'a1'), ('BEFORE-A', 'a2'),
                                          ('A-B', 'a1'), ('A-B', 'a2')), 1):
            self.event(scene, 'train', f't1-run-{i}', 2, 'cross', train_id='T1', instance_id='P1',
                       edge=edge, axle=axle, witness=self.sensor(f'w-t1-run-{i}'))
        self.event(scene, 'train', 'reg-t2', 2, 'register', train_id='T2', axles=['b1', 'b2'])
        # The front has not released A yet: the whole follow report is rejected.
        early = self.event(scene, 'train', 'follow-early', 2, 'follow', train_id='T2', instance_id='P2',
                           ahead_id='P1', axle='b1', witness=self.sensor('w-follow-early'))
        self.assertEqual(early['code'], 'FOLLOW_RELEASE')
        self.event(scene, 'circuit', 'clear-3-A', 3, 'sample', track='A', x=2)
        released = self.event(scene, 'circuit', 'clear-4-A', 4, 'sample', track='A', x=2)
        self.assertEqual(released['locks'], dict(B='P1', C='P1', S='P1'))
        # A is CLEAR but locked by another instance: rejected as well, rear stays unbound.
        self.event(scene, 'route', 'set-k', 4, 'set', name='K', instance_id='K1')
        locked = self.event(scene, 'train', 'follow-locked', 4, 'follow', train_id='T2', instance_id='P2',
                            ahead_id='P1', axle='b1', witness=self.sensor('w-follow-locked'))
        self.assertEqual(locked['code'], 'FOLLOW_LOCKED')
        waiting = show(self.db, 'train', scene)['trains']['T2']
        self.assertIsNone(waiting['instance'])
        self.assertEqual(waiting['counts'], {'BEFORE': 2})
        self.event(scene, 'route', 'cancel-k', 4, 'cancel', instance_id='K1')
        # One report: instance created, A locked, first axle across BEFORE-A.
        followed = self.event(scene, 'train', 'follow', 5, 'follow', train_id='T2', instance_id='P2',
                              ahead_id='P1', axle='b1', witness=self.sensor('w-follow'))
        self.assertEqual(followed['code'], 'FOLLOW_RECORDED')
        self.assertEqual(followed['locks'], dict(A='P2', B='P1', C='P1', S='P1'))
        self.assertEqual(followed['positions']['T2'], {'A': 1, 'BEFORE': 1})
        self.assertEqual(followed['prefixes']['P2']['BEFORE-A'], 1)
        follower = show(self.db, 'route', scene)['instances']['P2']
        self.assertEqual(follower['ahead'], 'P1')
        self.assertEqual(follower['locks'], ['A'])
        self.assertEqual(follower['pending'], ['B', 'C', 'S'])
        self.assertEqual(follower['released'], [])
        entered_version = followed['version']
        # The rear's second axle enters A on the held lock.
        entered_a = self.event(scene, 'train', 't2-in-2', 5, 'cross', train_id='T2', instance_id='P2',
                               edge='BEFORE-A', axle='b2', witness=self.sensor('w-t2-in-2'))
        self.assertEqual(entered_a['positions']['T2'], {'A': 2})
        # Crossing A-B before the front releases B: axle and prefix stay put.
        blocked = self.event(scene, 'train', 't2-ab-early', 5, 'cross', train_id='T2', instance_id='P2',
                             edge='A-B', axle='b1', witness=self.sensor('w-t2-ab-early'))
        self.assertEqual(blocked['code'], 'FOLLOW_RELEASE')
        waiting = show(self.db, 'train', scene)['trains']['T2']
        self.assertEqual(waiting['prefixes']['A-B'], 0)
        self.assertEqual(waiting['counts'], {'A': 2})
        # The front actually moves into C; a clear pair on B releases B and S.
        for i, axle in enumerate(('a1', 'a2'), 1):
            self.event(scene, 'train', f't1-bc-{i}', 6, 'cross', train_id='T1', instance_id='P1',
                       edge='B-C', axle=axle, witness=self.sensor(f'w-t1-bc-{i}'))
        self.event(scene, 'circuit', 'clear-7-B', 7, 'sample', track='B', x=2)
        released_b = self.event(scene, 'circuit', 'clear-8-B', 8, 'sample', track='B', x=2)
        self.assertEqual(released_b['locks'], dict(A='P2', C='P1'))
        # The rear's first axle takes B and S inside the same crossing.
        entered = self.event(scene, 'train', 't2-ab-1', 8, 'cross', train_id='T2', instance_id='P2',
                             edge='A-B', axle='b1', witness=self.sensor('w-t2-ab-1'))
        self.assertEqual(entered['locks'], dict(A='P2', B='P2', C='P1', S='P2'))
        # Reporting towards C still waits for the front to clear out.
        blocked_c = self.event(scene, 'train', 't2-bc-early', 8, 'cross', train_id='T2', instance_id='P2',
                               edge='B-C', axle='b1', witness=self.sensor('w-t2-bc-early'))
        self.assertEqual(blocked_c['code'], 'FOLLOW_RELEASE')
        # Contemporary distrust on B freezes the rear, which keeps B and S; the front keeps C.
        fault = self.event(scene, 'circuit', 'fault-b', 9, 'fault', track='B', generation=0,
                           witness=self.sensor('w-fault-b', 'observer'))
        self.assertEqual(fault['routes']['P1'], 'IN_USE')
        self.assertEqual(fault['routes']['P2'], 'FROZEN')
        self.assertEqual(fault['locks'], dict(A='P2', B='P2', C='P1', S='P2'))
        # The second axle's A-B is refused while frozen and the prefix does not advance.
        frozen = self.event(scene, 'train', 't2-ab-frozen', 9, 'cross', train_id='T2', instance_id='P2',
                            edge='A-B', axle='b2', witness=self.sensor('w-t2-ab-frozen'))
        self.assertEqual(frozen['code'], 'CROSS_STATE')
        waiting = show(self.db, 'train', scene)['trains']['T2']
        self.assertEqual(waiting['prefixes']['A-B'], 1)
        self.assertEqual(waiting['counts'], {'A': 1, 'B': 1})
        # Requalify B and explicitly resume; the axle then crosses with a new request, and
        # the occupancy left by the first axle does not block it.
        self.event(scene, 'circuit', 'repair-b', 10, 'requalify', track='B', generation=1,
                   fault_id='fault-b', witness=self.sensor('w-repair-b', 'observer'))
        resumed = self.event(scene, 'route', 'resume-p2', 10, 'resume', instance_id='P2')
        self.assertEqual(resumed['routes']['P2'], 'IN_USE')
        second = self.event(scene, 'train', 't2-ab-2', 10, 'cross', train_id='T2', instance_id='P2',
                            edge='A-B', axle='b2', witness=self.sensor('w-t2-ab-2'))
        self.assertTrue(second['ok'], second)
        self.assertEqual(second['positions']['T2'], {'B': 2})
        self.event(scene, 'circuit', 'clear-11-A', 11, 'sample', track='A', x=2)
        released_a = self.event(scene, 'circuit', 'clear-12-A', 12, 'sample', track='A', x=2)
        self.assertEqual(released_a['locks'], dict(B='P2', C='P1', S='P2'))
        # The front's own tail settles only its own remaining locks.
        for i, axle in enumerate(('a1', 'a2'), 1):
            self.event(scene, 'train', f't1-out-{i}', 12, 'cross', train_id='T1', instance_id='P1',
                       edge='C-OUT_C', axle=axle, witness=self.sensor(f'w-t1-out-{i}'))
        self.event(scene, 'circuit', 'clear-13-C', 13, 'sample', track='C', x=2)
        self.event(scene, 'circuit', 'clear-14-C', 14, 'sample', track='C', x=2)
        tail_t1 = self.event(scene, 'train', 't1-tail', 14, 'tail', train_id='T1', instance_id='P1',
                             n=2, axle='a2', crossing_id='t1-out-2', witness=self.sensor('w-t1-tail', 'observer'))
        self.assertEqual(tail_t1['routes']['P1'], 'COMPLETE')
        self.assertEqual(tail_t1['routes']['P2'], 'IN_USE')
        self.assertEqual(tail_t1['locks'], dict(B='P2', S='P2'))
        # The rear takes C at its first B-C crossing, then releases B and S behind itself.
        entered_c = self.event(scene, 'train', 't2-bc-1', 14, 'cross', train_id='T2', instance_id='P2',
                               edge='B-C', axle='b1', witness=self.sensor('w-t2-bc-1'))
        self.assertEqual(entered_c['locks'], dict(B='P2', C='P2', S='P2'))
        self.event(scene, 'train', 't2-bc-2', 14, 'cross', train_id='T2', instance_id='P2',
                   edge='B-C', axle='b2', witness=self.sensor('w-t2-bc-2'))
        self.event(scene, 'circuit', 'clear-15-B', 15, 'sample', track='B', x=2)
        released_bs = self.event(scene, 'circuit', 'clear-16-B', 16, 'sample', track='B', x=2)
        self.assertEqual(released_bs['locks'], dict(C='P2'))
        # All axles out is not enough: termination waits for the train's own tail proof.
        for i, axle in enumerate(('b1', 'b2'), 1):
            self.event(scene, 'train', f't2-out-{i}', 16, 'cross', train_id='T2', instance_id='P2',
                       edge='C-OUT_C', axle=axle, witness=self.sensor(f'w-t2-out-{i}'))
        self.event(scene, 'circuit', 'clear-17-C', 17, 'sample', track='C', x=2)
        holding = self.event(scene, 'circuit', 'clear-18-C', 18, 'sample', track='C', x=2)
        self.assertEqual(holding['locks'], dict(C='P2'))
        view = show(self.db, 'train', scene)['trains']['T2']
        self.assertEqual(view['counts'], {'OUT_C': 2})
        self.assertEqual(view['blockers'], ['TAIL_MISSING'])
        done = self.event(scene, 'train', 't2-tail', 18, 'tail', train_id='T2', instance_id='P2',
                          n=2, axle='b2', crossing_id='t2-out-2', witness=self.sensor('w-t2-tail', 'observer'))
        self.assertEqual(done['locks'], {})
        # Both trains cleared; axle order, lock ownership and terminations check out.
        trains = show(self.db, 'train', scene)['trains']
        self.assertEqual((trains['T1']['state'], trains['T2']['state']), ('CLEARED', 'CLEARED'))
        crossings = Scene(self.db, scene).rows('boundary_crossings')
        self.assertEqual([row['id'] for row in crossings if row['instance'] == 'P1'],
                         ['t1-run-1', 't1-run-2', 't1-run-3', 't1-run-4',
                          't1-bc-1', 't1-bc-2', 't1-out-1', 't1-out-2'])
        self.assertEqual([row['id'] for row in crossings if row['instance'] == 'P2'],
                         ['follow', 't2-in-2', 't2-ab-1', 't2-ab-2', 't2-bc-1', 't2-bc-2', 't2-out-1', 't2-out-2'])
        ends = {row['instance']: row for row in Scene(self.db, scene).rows('terminations')}
        self.assertEqual(ends['K1']['kind'], 'CANCELLED')
        self.assertEqual({key for key, row in ends.items() if row['kind'] == 'COMPLETE'}, {'P1', 'P2'})
        self.assertEqual(load(ends['P1']['proof'])['crossings'][-1], 't1-out-2')
        self.assertEqual(load(ends['P2']['proof'])['crossings'][-1], 't2-out-2')
        self.assertEqual(load(ends['P2']['proof'])['tail_event'], 't2-tail')
        # Ordinary whole-route setting is unaffected.
        self.event(scene, 'route', 'set-p3', 19, 'set', name='P', instance_id='P3')
        gone = self.event(scene, 'route', 'cancel-p3', 19, 'cancel', instance_id='P3')
        self.assertEqual(gone['locks'], {})
        # Historical replay shows the follower right after entry: only A acquired.
        past = show(self.db, 'route', scene, entered_version)['instances']['P2']
        self.assertEqual((past['locks'], past['pending'], past['released']), (['A'], ['B', 'C', 'S'], []))
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_follow_entry_secures_continuation(self):
        scene = 'follow-eager'
        self.follow_scene(scene)
        for i, (edge, axle) in enumerate((('BEFORE-A', 'a1'), ('BEFORE-A', 'a2'), ('A-B', 'a1'),
                                          ('A-B', 'a2'), ('B-C', 'a1'), ('B-C', 'a2')), 1):
            self.event(scene, 'train', f't1-run-{i}', 2, 'cross', train_id='T1', instance_id='P1',
                       edge=edge, axle=axle, witness=self.sensor(f'w-t1-run-{i}'))
        self.event(scene, 'circuit', 'clear-3-A', 3, 'sample', track='A', x=2)
        self.event(scene, 'circuit', 'clear-4-A', 4, 'sample', track='A', x=2)
        self.event(scene, 'circuit', 'clear-4-B', 4, 'sample', track='B', x=2)
        released = self.event(scene, 'circuit', 'clear-5-B', 5, 'sample', track='B', x=2)
        self.assertEqual(released['locks'], dict(C='P1'))
        self.assertEqual(show(self.db, 'route', scene)['switch']['state'], 'PROVEN_N')
        self.event(scene, 'train', 'reg-t2', 5, 'register', train_id='T2', axles=['b1', 'b2'])
        # Front in C, A and B released with clear pairs, S proven N: the follow report
        # locks A and also takes B together with S for the rear train at once.
        followed = self.event(scene, 'train', 'follow', 5, 'follow', train_id='T2', instance_id='P2',
                              ahead_id='P1', axle='b1', witness=self.sensor('w-follow'))
        self.assertEqual(followed['code'], 'FOLLOW_RECORDED')
        self.assertEqual(followed['locks'], dict(A='P2', B='P2', C='P1', S='P2'))
        follower = show(self.db, 'route', scene)['instances']['P2']
        self.assertEqual(follower['locks'], ['A', 'B', 'S'])
        self.assertEqual(follower['pending'], ['C'])
        got = {row['resource']: row['event']
               for row in Scene(self.db, scene).rows('acquisitions', 'instance=?', ('P2',))}
        self.assertEqual(got, {'A': 'follow', 'B': 'follow', 'S': 'follow'})
        # A normal switch move towards R is refused: the continuation is already secured.
        refused = self.event(scene, 'route', 'move-r', 5, 'move_start', target='R')
        self.assertEqual(refused['code'], 'SWITCH_LOCKED')
        kept = show(self.db, 'route', scene)
        self.assertEqual(kept['switch']['state'], 'PROVEN_N')
        self.assertEqual(kept['instances']['P2']['locks'], ['A', 'B', 'S'])
        # The rear advances on the protection it already holds.
        self.event(scene, 'train', 't2-in-2', 6, 'cross', train_id='T2', instance_id='P2',
                   edge='BEFORE-A', axle='b2', witness=self.sensor('w-t2-in-2'))
        for i, axle in enumerate(('b1', 'b2'), 1):
            crossed = self.event(scene, 'train', f't2-ab-{i}', 6, 'cross', train_id='T2', instance_id='P2',
                                 edge='A-B', axle=axle, witness=self.sensor(f'w-t2-ab-{i}'))
            self.assertTrue(crossed['ok'], crossed)
        self.event(scene, 'circuit', 'clear-7-A', 7, 'sample', track='A', x=2)
        released_a = self.event(scene, 'circuit', 'clear-8-A', 8, 'sample', track='A', x=2)
        self.assertEqual(released_a['locks'], dict(B='P2', C='P1', S='P2'))
        for i, axle in enumerate(('a1', 'a2'), 1):
            self.event(scene, 'train', f't1-out-{i}', 8, 'cross', train_id='T1', instance_id='P1',
                       edge='C-OUT_C', axle=axle, witness=self.sensor(f'w-t1-out-{i}'))
        self.event(scene, 'circuit', 'clear-9-C', 9, 'sample', track='C', x=2)
        self.event(scene, 'circuit', 'clear-10-C', 10, 'sample', track='C', x=2)
        tail_t1 = self.event(scene, 'train', 't1-tail', 10, 'tail', train_id='T1', instance_id='P1',
                             n=2, axle='a2', crossing_id='t1-out-2', witness=self.sensor('w-t1-tail', 'observer'))
        self.assertEqual(tail_t1['locks'], dict(B='P2', S='P2'))
        entered_c = self.event(scene, 'train', 't2-bc-1', 10, 'cross', train_id='T2', instance_id='P2',
                               edge='B-C', axle='b1', witness=self.sensor('w-t2-bc-1'))
        self.assertEqual(entered_c['locks'], dict(B='P2', C='P2', S='P2'))
        self.event(scene, 'train', 't2-bc-2', 10, 'cross', train_id='T2', instance_id='P2',
                   edge='B-C', axle='b2', witness=self.sensor('w-t2-bc-2'))
        self.event(scene, 'circuit', 'clear-11-B', 11, 'sample', track='B', x=2)
        self.event(scene, 'circuit', 'clear-12-B', 12, 'sample', track='B', x=2)
        for i, axle in enumerate(('b1', 'b2'), 1):
            self.event(scene, 'train', f't2-out-{i}', 12, 'cross', train_id='T2', instance_id='P2',
                       edge='C-OUT_C', axle=axle, witness=self.sensor(f'w-t2-out-{i}'))
        self.event(scene, 'circuit', 'clear-13-C', 13, 'sample', track='C', x=2)
        self.event(scene, 'circuit', 'clear-14-C', 14, 'sample', track='C', x=2)
        done = self.event(scene, 'train', 't2-tail', 14, 'tail', train_id='T2', instance_id='P2',
                          n=2, axle='b2', crossing_id='t2-out-2', witness=self.sensor('w-t2-tail', 'observer'))
        self.assertEqual(done['locks'], {})
        trains = show(self.db, 'train', scene)['trains']
        self.assertEqual((trains['T1']['state'], trains['T2']['state']), ('CLEARED', 'CLEARED'))
        self.assertTrue(audit(self.db, scene)['ok'])
