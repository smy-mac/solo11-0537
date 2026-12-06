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

    def _witness(self, key, source='observer'):
        return dict(evidence_id=key, source=source)

    def _scoped_pending(self, scene, tracks=('E', 'A', 'B', 'C')):
        # Joint ledger: two clear readings (x=2) per track at seconds 0 and 1, P set at 2,
        # scoped cancellation requested at 3. Every unit holds a generation-0 clear pair.
        for t in (0, 1):
            for track in tracks:
                self.assertTrue(self.event(scene, 'circuit', f's-{t}-{track}', t, 'sample',
                                           track=track, x=2)['ok'])
        armed = self.event(scene, 'route', f'{scene}-set', 2, 'set', name='P', instance_id='P1')
        self.assertEqual(armed['locks'], dict(A='P1', B='P1', C='P1', S='P1'))
        request = self.event(scene, 'route', 'req', 3, 'request_cancel',
                             instance_id='P1', scoped=True)
        self.assertEqual(request['code'], 'CANCEL_PENDING')
        return request

    def _scope_sign(self, scene, key, t, role, operator, units, witness=None, request='req'):
        return self.event(scene, 'route', key, t, 'confirm_scope_cancel', instance_id='P1',
                          request_id=request, role=role, operator=operator,
                          witness=witness or self._witness('w-' + key), units=list(units))

    def _desk_all(self, scene, t=8, prefix='desk', units=('E', 'A', 'BS', 'C')):
        results = []
        for unit in units:
            key = f'{prefix}-{unit}'
            results.append(self._scope_sign(scene, key, t, 'DESK', f'desk-{unit}', [unit],
                                            witness=self._witness('w-' + key)))
        return results

    def _review_all(self, scene, t, prefix='review', units=('E', 'A', 'BS', 'C')):
        results = []
        for unit in units:
            key = f'{prefix}-{unit}'
            results.append(self._scope_sign(scene, key, t, 'REVIEW', f'review-{unit}', [unit],
                                            witness=self._witness('w-' + key)))
        return results

    def test_scoped_cancel_continuous_clear_keeps_signatures(self):
        scene = 'scoped-continuous'
        create(self.db, scene)
        self._scoped_pending(scene)
        # Before the five-second wait no signature is accepted.
        early = self._scope_sign(scene, 'early', 7, 'DESK', 'desk-E', ['E'])
        self.assertEqual(early['code'], 'CANCEL_WAIT')
        self._desk_all(scene)
        # A swaps its clear sample pair while the circuit never leaves CLEAR: at seconds 9 and
        # 10 it reports further qualifying readings that update the pair in place.
        for t in (9, 10):
            self.assertTrue(self.event(scene, 'circuit', f'a-cont-{t}', t, 'sample', track='A', x=2)['ok'])
        view = show(self.db, 'route', scene)['instances']['P1']
        # DESK has covered every unit once; only REVIEW signatures are missing.
        self.assertEqual(view['scope']['missing'], ['E', 'A', 'BS', 'C'])
        self.assertTrue(all(sheet['valid'] for sheet in view['scope']['sheets']))
        self.assertEqual({item['unit']: item['missing'] for item in view['scope']['units']},
                         {unit: ['REVIEW'] for unit in ('E', 'A', 'BS', 'C')})
        results = self._review_all(scene, 11)
        self.assertEqual(results[-1]['code'], 'CANCELLED')
        self.assertEqual(results[-1]['locks'], {})
        ending = Scene(self.db, scene).one('terminations')
        proof = load(ending['proof'])
        self.assertEqual(proof['kind'], 'SCOPED_CANCEL')
        # The original DESK sheet for A still participates in the closing even though A
        # swapped its clear pair in place while remaining CLEAR the whole time.
        a_unit = next(item for item in proof['units'] if item['unit'] == 'A')
        self.assertEqual(a_unit['desk'], ['desk-A'])
        self.assertEqual(a_unit['review'], ['review-A'])
        self.assertEqual(len(proof['confirmations']), 8)
        self.assertEqual(len(Scene(self.db, scene).rows('releases')), 4)
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scoped_cancel_interrupted_clear_requires_new_desk_for_a(self):
        scene = 'scoped-interrupted'
        create(self.db, scene)
        self._scoped_pending(scene)
        self._desk_all(scene)
        # A leaves CLEAR (x=5 is an uncertain reading and resets the window) at second 9, then
        # rebuilds a fresh clear pair at 10 and 11. Generation never changes.
        self.assertEqual(self.event(scene, 'circuit', 'a-break', 9, 'sample', track='A', x=5)['code'],
                         'SAMPLE_RECORDED')
        for t in (10, 11):
            self.assertTrue(self.event(scene, 'circuit', f'a-back-{t}', t, 'sample',
                                       track='A', x=2)['ok'])
        ctx = Scene(self.db, scene)
        view_a = circuit.status(ctx, 'A')
        self.assertEqual((view_a['generation'], view_a['state'], view_a['clear_epoch']), (0, 'CLEAR', 1))
        view = show(self.db, 'route', scene)['instances']['P1']
        scope = view['scope']
        a_sheet = next(sheet for sheet in scope['sheets'] if sheet['id'] == 'desk-A')
        self.assertFalse(a_sheet['valid'])
        self.assertEqual(a_sheet['invalid'], [dict(unit='A', reason='PROOF_SUPERSEDED',
                                                   after='desk-A', event='a-break')])
        # The query shows what the old signature covered and what invalidated it, plus who is missing.
        missing_by_unit = {item['unit']: item['missing'] for item in scope['units']}
        self.assertEqual(missing_by_unit['A'], ['DESK', 'REVIEW'])
        for unit in ('E', 'BS', 'C'):
            self.assertEqual(missing_by_unit[unit], ['REVIEW'])
        a_state = next(item for item in scope['units'] if item['unit'] == 'A')
        self.assertEqual(a_state['missing'], ['DESK', 'REVIEW'])
        # REVIEW signs everything; without a fresh DESK for A the route stays locked.
        results = self._review_all(scene, 12)
        self.assertEqual(results[-1]['code'], 'SCOPE_CONFIRMATION_RECORDED')
        self.assertEqual(len(Scene(self.db, scene).rows('resource_locks')), 4)
        scope = show(self.db, 'route', scene)['instances']['P1']['scope']
        self.assertEqual(scope['missing'], ['A'])
        self.assertEqual(next(item for item in scope['units'] if item['unit'] == 'A')['missing'], ['DESK'])
        # A is proven again, but the stale DESK sheet no longer matches the new token, so the
        # fresh DESK signature is what finally closes the route.
        closing = self._scope_sign(scene, 'desk-a-new', 13, 'DESK', 'desk-a-redo', ['A'])
        self.assertEqual(closing['code'], 'CANCELLED')
        self.assertEqual(closing['locks'], {})
        ending = Scene(self.db, scene).one('terminations')
        proof = load(ending['proof'])
        a_unit = next(item for item in proof['units'] if item['unit'] == 'A')
        self.assertEqual(a_unit['desk'], ['desk-a-new'])
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scoped_joint_sheet_is_one_common_declaration(self):
        # Chosen semantics: a multi-unit sheet is a joint declaration. Losing the proof of one
        # unit invalidates the whole sheet, including the never-broken units declared on it.
        scene = 'scoped-joint'
        create(self.db, scene)
        self._scoped_pending(scene)
        # At second 8 DESK signs one joint sheet for E and A, and another sheet for BS and C.
        first = self._scope_sign(scene, 'desk-ea', 8, 'DESK', 'desk-ea-op', ['E', 'A'],
                                 witness=self._witness('w-desk-ea'))
        second = self._scope_sign(scene, 'desk-bsc', 8, 'DESK', 'desk-bsc-op', ['BS', 'C'],
                                  witness=self._witness('w-desk-bsc'))
        self.assertEqual([first['code'], second['code']], ['SCOPE_CONFIRMATION_RECORDED'] * 2)
        # Same interruption as before: A leaves CLEAR at 9, re-proves at 10-11.
        self.event(scene, 'circuit', 'a-break', 9, 'sample', track='A', x=5)
        for t in (10, 11):
            self.event(scene, 'circuit', f'a-back-{t}', t, 'sample', track='A', x=2)
        # REVIEW completes every unit. The E/A sheet is wholly invalid, including E.
        review = self._review_all(scene, 12)
        self.assertEqual(review[-1]['code'], 'SCOPE_CONFIRMATION_RECORDED')
        view = show(self.db, 'route', scene)['instances']['P1']['scope']
        ea = next(sheet for sheet in view['sheets'] if sheet['id'] == 'desk-ea')
        bsc = next(sheet for sheet in view['sheets'] if sheet['id'] == 'desk-bsc')
        self.assertFalse(ea['valid'])
        self.assertEqual({item['unit'] for item in ea['invalid']}, {'A'})
        self.assertTrue(bsc['valid'])
        self.assertEqual(view['missing'], ['E', 'A'])
        # DESK re-signs only A: E still lacks a DESK declaration because the joint sheet died with A.
        only_a = self._scope_sign(scene, 'desk-a-new', 13, 'DESK', 'desk-a-new-op', ['A'])
        self.assertEqual(only_a['code'], 'SCOPE_CONFIRMATION_RECORDED')
        self.assertEqual(len(Scene(self.db, scene).rows('resource_locks')), 4)
        view = show(self.db, 'route', scene)['instances']['P1']['scope']
        self.assertEqual(view['missing'], ['E'])
        close = self._scope_sign(scene, 'desk-e-new', 14, 'DESK', 'desk-e-new-op', ['E'])
        self.assertEqual(close['code'], 'CANCELLED')
        ending = Scene(self.db, scene).one('terminations')
        proof = load(ending['proof'])
        # The surviving BS/C sheet is still the DESK declaration relied on for those units.
        bs = next(item for item in proof['units'] if item['unit'] == 'BS')
        c_unit = next(item for item in proof['units'] if item['unit'] == 'C')
        self.assertEqual(bs['desk'], ['desk-bsc'])
        self.assertEqual(c_unit['desk'], ['desk-bsc'])
        # The original E/A sheet is not relied on anywhere; E is covered by the fresh sheet.
        e_unit = next(item for item in proof['units'] if item['unit'] == 'E')
        self.assertEqual(e_unit['desk'], ['desk-e-new'])
        self.assertNotIn('desk-ea', proof['confirmations'])
        self.assertIn('desk-bsc', proof['confirmations'])
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scoped_cancel_unit_fault_recovery_and_idempotent_close(self):
        scene = 'scoped-fault'
        create(self.db, scene)
        self._scoped_pending(scene)
        # DESK signs every unit separately, nothing closed yet.
        self._desk_all(scene)
        # B loses trust in its current generation. BS freezes with the route but stays pending.
        fault = self.event(scene, 'circuit', 'fault-b', 9, 'fault', track='B', generation=0,
                           witness=self._witness('w-fault-b'))
        self.assertTrue(fault['ok'])
        self.assertEqual(fault['routes']['P1'], 'CANCEL_PENDING')
        # While B is not re-qualified, REVIEW can sign E, A and C but cannot sign S alone to
        # make up BS, and cannot sign BS either.
        for unit in ('E', 'A', 'C'):
            ok = self._scope_sign(scene, f'review-{unit}', 10, 'REVIEW', f'review-{unit}-op', [unit])
            self.assertEqual(ok['code'], 'SCOPE_CONFIRMATION_RECORDED')
        alone = self._scope_sign(scene, 'review-s-alone', 10, 'REVIEW', 'review-s-op', ['S'])
        self.assertEqual(alone['code'], 'BAD_SCOPE')
        blocked = self._scope_sign(scene, 'review-bs-blocked', 10, 'REVIEW', 'review-bs-op', ['BS'])
        self.assertEqual(blocked['code'], 'SCOPE_NOT_PROVEN')
        self.assertEqual(blocked['reason'], [['B', 'UNTRUSTED']])
        view = show(self.db, 'route', scene)['instances']['P1']['scope']
        self.assertEqual(view['missing'], ['BS'])
        bs_state = next(item for item in view['units'] if item['unit'] == 'BS')
        self.assertEqual(bs_state['blockers'], [['B', 'UNTRUSTED']])
        # Re-qualify B and build a new clear pair in the new generation.
        self.event(scene, 'circuit', 'repair-b', 11, 'requalify', track='B', generation=1,
                   fault_id='fault-b', witness=self._witness('w-repair-b'))
        for t in (12, 13):
            self.event(scene, 'circuit', f'b-back-{t}', t, 'sample', track='B', x=2)
        # Reopen the ledger: E, A, C signatures survive; BS still needs both new signatures.
        view = show(self.db, 'route', scene)['instances']['P1']['scope']
        self.assertEqual(view['missing'], ['BS'])
        self.assertTrue(all(sheet['valid'] for sheet in view['sheets'] if 'BS' not in sheet['units']))
        stale = next(sheet for sheet in view['sheets'] if sheet['id'] == 'desk-BS')
        self.assertFalse(stale['valid'])
        desk_bs = self._scope_sign(scene, 'desk-bs-new', 14, 'DESK', 'desk-bs-new-op', ['BS'])
        self.assertEqual(desk_bs['code'], 'SCOPE_CONFIRMATION_RECORDED')
        review_bs = self._scope_sign(scene, 'review-bs-new', 15, 'REVIEW', 'review-bs-new-op', ['BS'])
        self.assertEqual(review_bs['code'], 'CANCELLED')
        self.assertEqual(review_bs['locks'], {})
        # Resending the last signature with the same envelope returns the original receipt.
        resent = self.event(scene, 'route', 'review-bs-new', 15, 'confirm_scope_cancel',
                            version=review_bs['version'] - 1, instance_id='P1', request_id='req',
                            role='REVIEW', operator='review-bs-new-op',
                            witness=self._witness('w-review-bs-new'), units=['BS'])
        self.assertEqual(resent, review_bs)
        ctx = Scene(self.db, scene)
        ending = ctx.one('terminations')
        proof = load(ending['proof'])
        bs = next(item for item in proof['units'] if item['unit'] == 'BS')
        # The two sheets covering the recovered B/S are exactly the post-recovery pair.
        self.assertEqual(bs, dict(unit='BS', proof=bs['proof'], desk=['desk-bs-new'], review=['review-bs-new']))
        releases = ctx.rows('releases')
        self.assertEqual([row['resource'] for row in releases], ['A', 'B', 'C', 'S'])
        for row in releases:
            self.assertEqual(load(row['proof'])['request'], 'req')
        # Replaying to the fault version reconstructs the outstanding scope view exactly:
        # the DESK/BS sheet is already invalid while every other sheet still stands.
        fault_event = ctx.one('events', 'id=?', ('fault-b',))
        historical = show(self.db, 'route', scene, fault_event['seq'])['instances']['P1']['scope']
        self.assertTrue(next(s for s in historical['sheets'] if s['id'] == 'desk-BS')['invalid'])
        self.assertTrue(all(s['valid'] for s in historical['sheets'] if s['id'] != 'desk-BS'))
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scoped_request_rejects_legacy_confirmation_and_partial_release(self):
        scene = 'scoped-legacy'
        create(self.db, scene)
        self._scoped_pending(scene)
        # The legacy two-signature flow must not touch a scoped request.
        legacy = self.event(scene, 'route', 'legacy-desk', 8, 'confirm_cancel', instance_id='P1',
                            request_id='req', role='DESK', operator='alice',
                            witness=self._witness('w-legacy'))
        self.assertEqual(legacy['code'], 'SCOPE_REQUEST')
        self._desk_all(scene)
        # Sampling and partial signatures never give a lock back early.
        self.event(scene, 'circuit', 'c-again', 9, 'sample', track='C', x=2)
        partial = self._review_all(scene, 10, units=('E', 'A'))
        self.assertEqual(partial[-1]['code'], 'SCOPE_CONFIRMATION_RECORDED')
        self.assertEqual(len(Scene(self.db, scene).rows('resource_locks')), 4)
        # Reusing an operator on the opposite side is rejected, even on a different unit.
        reused = self._scope_sign(scene, 'review-c-bad', 11, 'REVIEW', 'desk-E', ['C'])
        self.assertEqual(reused['code'], 'OPERATOR_REUSED')
        rest = self._review_all(scene, 11, units=('BS', 'C'))
        self.assertEqual(rest[-1]['code'], 'CANCELLED')
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scoped_operator_is_bound_to_one_role(self):
        scene = 'scoped-operator'
        create(self.db, scene)
        self._scoped_pending(scene)
        # One DESK operator may sign several units (and joint sheets) within that role.
        first = self._scope_sign(scene, 'desk-ea', 8, 'DESK', 'alice', ['E', 'A'])
        more = self._scope_sign(scene, 'desk-bsc', 8, 'DESK', 'alice', ['BS', 'C'])
        self.assertEqual([first['code'], more['code']], ['SCOPE_CONFIRMATION_RECORDED'] * 2)
        # The same operator cannot appear on the REVIEW side of the same request.
        crossed = self._scope_sign(scene, 'alice-review', 9, 'REVIEW', 'alice', ['E'])
        self.assertEqual(crossed['code'], 'OPERATOR_REUSED')
        # A different operator on REVIEW is fine and differs from the DESK operator on that unit.
        ok = self._scope_sign(scene, 'bob-review-e', 9, 'REVIEW', 'bob', ['E'])
        self.assertEqual(ok['code'], 'SCOPE_CONFIRMATION_RECORDED')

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
