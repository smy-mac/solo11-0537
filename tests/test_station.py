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

    def test_switch_recall_completes_journey_keeps_q(self):
        scene = 'recall-complete'
        create(self.db, scene)
        for step in definition('switch-control')['steps'][:14]:
            self.assertTrue(self.event(scene, step['domain'], step['id'], step['t'], step['action'], **step['args'])['ok'])
        stale = self.event(scene, 'route', 'stale', 3, 'recall', generation=1, report='e013')
        self.assertEqual(stale['code'], 'SWITCH_REPORT')
        accepted = self.event(scene, 'route', 'recall', 3, 'recall', generation=1, report='e014')
        self.assertEqual(accepted['code'], 'RECALL_RECORDED')
        self.assertEqual(len(Scene(self.db, scene).rows('switch_recalls')), 1)
        follow = self.event(scene, 'route', 'recall-again', 3, 'recall', generation=1, report='e014')
        self.assertEqual((follow['code'], follow['event_id']), ('RECALL_RECORDED', 'recall'))
        self.assertEqual(len(Scene(self.db, scene).rows('switch_recalls')), 1)
        finish = self.event(scene, 'route', 'to-10', 3, 'move_sample', generation=1, p=10)
        self.assertTrue(finish['ok'])
        proof = self.event(scene, 'route', 'r-proof', 3, 'prove', generation=1, p=10, report='to-10',
                           witnesses=[dict(evidence_id='r-l', source='left', p=10),
                                       dict(evidence_id='r-r', source='right', p=10)])
        self.assertEqual(proof['code'], 'SWITCH_PROVEN')
        view = show(self.db, 'route', scene)
        self.assertEqual(view['recall']['state'], 'R_PROVEN')
        self.assertEqual(view['recall']['scope'], 'NEW_ENTRY')
        # the parked R proof can be taken by one new Q, not by two
        self.assertEqual(view['candidates']['Q']['blockers'], [])
        first = self.event(scene, 'route', 'q-set', 3, 'set', name='Q', instance_id='Q1')
        self.assertEqual(first['locks'], dict(D='Q1', B='Q1', C='Q1', S='Q1'))
        self.assertEqual(self.event(scene, 'route', 'q-again', 3, 'set', name='Q', instance_id='Q2')['code'], 'SET_BLOCKED')
        # while Q holds S the recall may not move the switch
        self.assertEqual(self.event(scene, 'route', 'early-return', 4, 'move_start', target='N')['code'],
                         'SWITCH_LOCKED')
        loss = self.event(scene, 'route', 'loss', 4, 'indication_loss', generation=1,
                          witness=dict(evidence_id='loss-w', source='detector'))
        self.assertTrue(loss['ok'])
        before = self.event(scene, 'route', 'resume-blocked', 5, 'resume', instance_id='Q1')
        self.assertEqual(before['code'], 'RESUME_BLOCKED')
        restore = self.event(scene, 'route', 'restore', 5, 'restore_proof', generation=2, p=10,
                             witnesses=[dict(evidence_id='restore-l', source='left', p=10),
                                        dict(evidence_id='restore-r', source='right', p=10)])
        self.assertTrue(restore['ok'])
        resumed = self.event(scene, 'route', 'resume-real', 5, 'resume', instance_id='Q1')
        self.assertEqual((resumed['code'], resumed['routes']['Q1']), ('RESUMED', 'ARMED'))
        cancelled = self.event(scene, 'route', 'cancel-q', 5, 'cancel', instance_id='Q1')
        self.assertEqual(cancelled['locks'], {})
        late = self.event(scene, 'route', 'late-q', 6, 'set', name='Q', instance_id='Q3')
        self.assertEqual(late['code'], 'SET_BLOCKED')
        self.assertEqual(late['reason']['blockers'], [['S', 'SWITCH_NOT_PROVEN', 'R']])
        self.assertTrue(self.event(scene, 'route', 'return', 6, 'move_start', target='N')['ok'])
        self.assertTrue(self.event(scene, 'route', 'n-4', 6, 'move_sample', generation=3, p=4)['ok'])
        self.assertEqual(self.event(scene, 'route', 'n-stale', 6, 'prove', generation=3, p=0, report='n-4',
                                    witnesses=[dict(evidence_id='n-l', source='left', p=0),
                                               dict(evidence_id='n-r', source='right', p=0)])['code'], 'SWITCH_REPORT')
        self.assertTrue(self.event(scene, 'route', 'n-0', 6, 'move_sample', generation=3, p=0)['ok'])
        self.assertTrue(self.event(scene, 'route', 'n-proof', 6, 'prove', generation=3, p=0, report='n-0',
                                    witnesses=[dict(evidence_id='n2-l', source='left', p=0),
                                               dict(evidence_id='n2-r', source='right', p=0)])['ok'])
        ordered = self.event(scene, 'route', 'p-after', 6, 'set', name='P', instance_id='P1')
        self.assertEqual(ordered['locks'], dict(A='P1', B='P1', C='P1', S='P1'))
        recall = Scene(self.db, scene).one('switch_recalls')
        self.assertEqual((recall['state'], recall['successor'], recall['closed_event']), ('CLOSED', 'return', 'n-proof'))
        self.assertEqual(recall['closed_seq'], Scene(self.db, scene).one('events', 'id=?', ('n-proof',))['seq'])
        self.assertEqual(recall['closed_t'], 6)
        self.assertEqual(show(self.db, 'route', scene)['recall'], None)
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_switch_recall_reverse_in_place_retires_journey(self):
        scene = 'recall-reverse'
        create(self.db, scene)
        for step in definition('switch-control')['steps'][:14]:
            self.assertTrue(self.event(scene, step['domain'], step['id'], step['t'], step['action'], **step['args'])['ok'])
        accepted = self.event(scene, 'route', 'recall', 3, 'recall', generation=1, report='e014',
                              witness=dict(evidence_id='stop-w', source='stopdesk', p=4))
        self.assertEqual(accepted['code'], 'RECALL_RECORDED')
        view = show(self.db, 'route', scene)
        self.assertEqual((view['recall']['mode'], view['recall']['state']), ('REVERSE_IN_PLACE', 'MOVING'))
        self.assertEqual(view['recall']['witness'], 'stop-w')
        # the old journey loses reporting and proving rights at once
        self.assertEqual(self.event(scene, 'route', 'old-10', 3, 'move_sample', generation=1, p=10)['code'], 'RECALL_REVERSED')
        self.assertEqual(self.event(scene, 'route', 'old-proof', 3, 'prove', generation=1, p=10, report='e015',
                                    witnesses=[dict(evidence_id='old-l', source='left', p=10),
                                               dict(evidence_id='old-r', source='right', p=10)])['code'], 'RECALL_REVERSED')
        self.assertEqual(self.event(scene, 'route', 'q-zero', 3, 'set', name='Q', instance_id='Q1')['code'], 'SET_BLOCKED')
        self.assertTrue(self.event(scene, 'route', 'loss', 4, 'indication_loss', generation=1,
                                   witness=dict(evidence_id='loss-w', source='detector'))['ok'])
        restore = self.event(scene, 'route', 'restore', 5, 'restore_proof', generation=2, p=10,
                             witnesses=[dict(evidence_id='restore-l', source='left', p=10),
                                        dict(evidence_id='restore-r', source='right', p=10)])
        self.assertEqual(restore['code'], 'SWITCH_PROVEN')
        self.assertEqual(show(self.db, 'route', scene)['recall']['state'], 'R_PROVEN')
        self.assertEqual(self.event(scene, 'route', 'q-blocked', 5, 'set', name='Q', instance_id='Q2')['code'], 'SET_BLOCKED')
        # even after a fresh restore the R proof can only restart the return, never a Q
        self.assertTrue(self.event(scene, 'route', 'loss-again', 5, 'indication_loss', generation=2,
                                   witness=dict(evidence_id='loss-2', source='detector'))['ok'])
        self.assertTrue(self.event(scene, 'route', 'restore-again', 5, 'restore_proof', generation=3, p=10,
                                   witnesses=[dict(evidence_id='re2-l', source='left', p=10),
                                              dict(evidence_id='re2-r', source='right', p=10)])['ok'])
        self.assertEqual(self.event(scene, 'route', 'q-still-blocked', 5, 'set', name='Q', instance_id='Q3')['code'],
                         'SET_BLOCKED')
        order = self.event(scene, 'route', 'return', 6, 'move_start', target='N')
        self.assertEqual((order['code'], order['switch']['state']), ('MOVING', 'MOVING'))
        self.assertTrue(self.event(scene, 'route', 'n-4', 6, 'move_sample', generation=4, p=4)['ok'])
        self.assertTrue(self.event(scene, 'route', 'n-0', 6, 'move_sample', generation=4, p=0)['ok'])
        self.assertTrue(self.event(scene, 'route', 'n-proof', 6, 'prove', generation=4, p=0, report='n-0',
                                    witnesses=[dict(evidence_id='n-l', source='left', p=0),
                                               dict(evidence_id='n-r', source='right', p=0)])['ok'])
        ordered = self.event(scene, 'route', 'p-after', 6, 'set', name='P', instance_id='P1')
        self.assertEqual(ordered['locks'], dict(A='P1', B='P1', C='P1', S='P1'))
        closed = Scene(self.db, scene).one('switch_recalls')
        self.assertEqual((closed['state'], closed['mode'], closed['successor']), ('CLOSED', 'REVERSE_IN_PLACE', 'return'))
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_switch_recall_receipts_survive_reopen_and_legacy_switch_unchanged(self):
        scene = 'recall-reopen'
        create(self.db, scene)
        for step in definition('switch-control')['steps'][:14]:
            self.assertTrue(self.event(scene, step['domain'], step['id'], step['t'], step['action'], **step['args'])['ok'])
        accepted = self.event(scene, 'route', 'recall', 3, 'recall', generation=1, report='e014')
        receipt = Scene(self.db, scene).one('receipts', 'id=?', ('recall',))
        self.reopen()
        replay = apply(self.db, 'route', {'scene': scene, 'id': 'recall', 'expected_version': receipt['version'],
                                          't': 3, 'action': 'recall', 'args': dict(generation=1, report='e014')})
        self.assertEqual(replay, accepted)
        self.assertEqual(Scene(self.db, scene).one('receipts', 'id=?', ('recall',)), receipt)
        # a completed follow-on keeps its execution right: the returned N move is
        # only startable from the R proof this recall itself recorded, and cannot be
        # replaced by an unrelated move
        self.assertTrue(self.event(scene, 'route', 'to-10', 3, 'move_sample', generation=1, p=10)['ok'])
        self.assertTrue(self.event(scene, 'route', 'r-proof', 3, 'prove', generation=1, p=10, report='to-10',
                                    witnesses=[dict(evidence_id='r-l', source='left', p=10),
                                               dict(evidence_id='r-r', source='right', p=10)])['ok'])
        back = self.event(scene, 'route', 'return-r', 4, 'move_start', target='N')
        self.assertEqual((back['code'], back['switch']['generation']), ('MOVING', 2))
        self.assertEqual(Scene(self.db, scene).one('switch_recalls', 'id=?', ('recall',))['successor'],
                         'return-r')
        self.assertEqual(self.event(scene, 'route', 'double-start', 4, 'move_start', target='R')['code'],
                         'SWITCH_START_STATE')
        # meanwhile a switch moving without a recall is still handled by the old rules
        unique = 'legacy'
        legacy = definition('route-ok')
        create(self.db, unique, legacy['mode'], legacy['initial'])
        for step in legacy['steps']:
            result = self.event(unique, step['domain'], step['id'], step['t'], step['action'], **step['args'])
            self.assertTrue(result['ok'])
        self.assertTrue(audit(self.db, unique)['ok'])
