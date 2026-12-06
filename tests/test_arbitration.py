import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from station_clearance.model import Reject
from station_clearance.service import apply, audit, show
from station_clearance.store import Scene, connect, create, initialize, load

ROOT = Path(__file__).resolve().parents[1]
TRACKS = 'EABCD'


def witness(key, source='desk'):
    return dict(evidence_id=key, source=source)


class ArbitrationTests(unittest.TestCase):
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
        return apply(self.db, domain, dict(scene=scene, id=key, expected_version=version, t=t,
                                           action=action, args=args))

    def ledger(self, scene, jia_axles=('ja1',), yi_axles=('yi1')):
        create(self.db, scene)
        for t in (0, 1):
            for track in TRACKS:
                result = self.event(scene, 'circuit', f's{t}-{track}', t, 'sample', track=track, x=2)
                self.assertTrue(result['ok'], result)
        armed = self.event(scene, 'route', 'set-p', 2, 'set', name='P', instance_id='P1')
        self.assertEqual(armed['code'], 'ARMED')
        self.assertTrue(self.event(scene, 'train', 'reg-jia', 2, 'register',
                                   train_id='JIA', axles=list(jia_axles))['ok'])
        self.assertTrue(self.event(scene, 'train', 'reg-yi', 2, 'register',
                                   train_id='YI', axles=list(yi_axles))['ok'])

    def open_ticket(self, scene, key='open', t=3, p_axle='ja1', k_axle='yi1',
                    p_witness='wp', k_witness='wk', k_instance='K1'):
        return self.event(scene, 'route', key, t, 'open_arbitration',
                          p_instance='P1', p_train='JIA', p_axle=p_axle, p_witness=witness(p_witness),
                          k_instance=k_instance, k_train='YI', k_axle=k_axle, k_witness=witness(k_witness))

    def close_ticket(self, scene, key='close', ticket='open', t=3):
        return self.event(scene, 'route', key, t, 'close_arbitration', ticket_id=ticket)

    def test_open_only_registers_contention(self):
        scene = 'open-only'
        self.ledger(scene)
        result = self.open_ticket(scene)
        self.assertEqual(result['code'], 'ARBITRATION_OPENED')
        self.assertNotIn('arbitration', result)
        ctx = Scene(self.db, scene)
        ticket = ctx.one('arbitrations')
        self.assertEqual(ticket['state'], 'PENDING')
        self.assertIsNone(ticket['outcome'])
        # P keeps its original locks, both trains still BEFORE, no witness consumed.
        self.assertEqual({row['resource']: row['instance'] for row in ctx.rows('resource_locks')},
                         {'A': 'P1', 'B': 'P1', 'C': 'P1', 'S': 'P1'})
        self.assertTrue(all(row['position'] == 'BEFORE' for row in ctx.rows('axle_positions')))
        self.assertEqual(ctx.rows('evidence'), [])
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'ARMED')
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_pending_ticket_blocks_ordinary_entries_but_accepts_circuits(self):
        scene = 'guards'
        self.ledger(scene)
        self.assertTrue(self.open_ticket(scene)['ok'])
        blocked = (
            ('train', 'cross-p', 'cross', dict(train_id='JIA', instance_id='P1', edge='BEFORE-A',
                                               axle='ja1', witness=witness('b1'))),
            ('route', 'cancel-p', 'cancel', dict(instance_id='P1')),
            ('route', 'request-p', 'request_cancel', dict(instance_id='P1')),
            ('route', 'set-k', 'set', dict(name='K', instance_id='K1')),
        )
        for domain, key, action, args in blocked:
            result = self.event(scene, domain, key, 3, action, **args)
            self.assertFalse(result['ok'], key)
            self.assertEqual(result['code'], 'ARBITRATION_PENDING', key)
            self.assertEqual(result['reason'], 'open')
        # A second opening is refused while one ticket is still pending.
        self.assertEqual(self.open_ticket(scene, key='open-2', k_instance='K2')['code'],
                         'ARBITRATION_PENDING')
        # Circuit sampling and失信 stay on their normal procedures.
        sample = self.event(scene, 'circuit', 'sample-a', 3, 'sample', track='A', x=2)
        self.assertTrue(sample['ok'])
        fault = self.event(scene, 'circuit', 'fault-c', 3, 'fault', track='C', generation=0,
                           witness=witness('wf'))
        self.assertEqual(fault['code'], 'FAULT_RECORDED')
        # Nothing moved: locks intact, no crossings, witnesses of the ticket unused.
        ctx = Scene(self.db, scene)
        self.assertEqual(len(ctx.rows('resource_locks')), 4)
        self.assertEqual(ctx.rows('boundary_crossings'), [])
        self.assertEqual([row['id'] for row in ctx.rows('evidence')], ['wf'])
        # After reopen the pending ticket still guards the same entries.
        self.reopen()
        for domain, key, action, args in blocked:
            result = self.event(scene, domain, key + '-reopen', 4, action, **args)
            self.assertEqual(result['code'], 'ARBITRATION_PENDING', key)
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_scene_without_ticket_keeps_ordinary_procedures(self):
        scene = 'no-ticket'
        self.ledger(scene)
        ordinary = self.event(scene, 'train', 'plain-entry', 3, 'cross', train_id='JIA',
                              instance_id='P1', edge='BEFORE-A', axle='ja1', witness=witness('w1'))
        self.assertTrue(ordinary['ok'])
        self.assertEqual(ordinary['routes']['P1'], 'IN_USE')

    def test_jia_valid_yi_second_axle_honours_p_only(self):
        scene = 'p-only'
        self.ledger(scene, yi_axles=('yi1', 'yi2'))
        self.assertTrue(self.open_ticket(scene, k_axle='yi2')['ok'])
        result = self.close_ticket(scene)
        self.assertTrue(result['ok'])
        arbitration = result['arbitration']
        self.assertEqual(arbitration['outcome'], 'P_HONORED')
        self.assertEqual(arbitration['honored'], 'P')
        self.assertTrue(arbitration['p']['feasible'])
        self.assertFalse(arbitration['k']['feasible'])
        self.assertEqual(arbitration['k']['code'], 'AXLE_SEQUENCE')
        ctx = Scene(self.db, scene)
        # Only the JIA crossing exists; no P cancellation, no K instance, no YI crossing.
        crossings = ctx.rows('boundary_crossings')
        self.assertEqual(len(crossings), 1)
        self.assertEqual(crossings[0]['id'], 'close')
        self.assertEqual(crossings[0]['train'], 'JIA')
        self.assertEqual(crossings[0]['instance'], 'P1')
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'IN_USE')
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))
        self.assertEqual(ctx.rows('terminations'), [])
        self.assertTrue(all(row['position'] == 'BEFORE'
                            for row in ctx.rows('axle_positions', 'train=?', ('YI',))))
        self.assertEqual([row['id'] for row in ctx.rows('evidence')], ['wp'])
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_both_first_axles_invalid_returns_reasons_and_preserves_ledger(self):
        scene = 'none'
        self.ledger(scene, jia_axles=('ja1', 'ja2'), yi_axles=('yi1', 'yi2'))
        self.assertTrue(self.open_ticket(scene, p_axle='ja2', k_axle='yi2')['ok'])
        result = self.close_ticket(scene)
        arbitration = result['arbitration']
        self.assertEqual(arbitration['outcome'], 'NONE')
        self.assertIsNone(arbitration['honored'])
        self.assertEqual(arbitration['p']['code'], 'AXLE_SEQUENCE')
        self.assertEqual(arbitration['k']['code'], 'AXLE_SEQUENCE')
        self.assertEqual(arbitration['p']['reason']['expected_ordinal'], 1)
        ctx = Scene(self.db, scene)
        self.assertEqual(ctx.one('arbitrations')['state'], 'CLOSED')
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'ARMED')
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))
        self.assertEqual(ctx.rows('boundary_crossings'), [])
        self.assertEqual(ctx.rows('evidence'), [])
        self.assertEqual(ctx.rows('terminations'), [])
        self.assertTrue(all(row['position'] == 'BEFORE' for row in ctx.rows('axle_positions')))
        # Closed ticket releases the desk: ordinary cancellation works again.
        cancel = self.event(scene, 'route', 'cancel-now', 4, 'cancel', instance_id='P1')
        self.assertEqual(cancel['code'], 'CANCELLED')
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_default_policy_honours_existing_p_when_both_feasible(self):
        scene = 'policy-p'
        self.ledger(scene)
        self.assertTrue(self.open_ticket(scene)['ok'])
        result = self.close_ticket(scene)
        arbitration = result['arbitration']
        self.assertEqual(arbitration['policy'], 'EXISTING_ROUTE_FIRST')
        self.assertEqual(arbitration['outcome'], 'P_HONORED')
        detail = load(Scene(self.db, scene).one('arbitrations')['detail'])
        self.assertIn('existing route P was armed first', detail['rationale'])
        ctx = Scene(self.db, scene)
        self.assertEqual({row['resource']: row['instance'] for row in ctx.rows('resource_locks')},
                         {'A': 'P1', 'B': 'P1', 'C': 'P1', 'S': 'P1'})
        self.assertEqual(ctx.one('boundary_crossings')['train'], 'JIA')
        self.assertTrue(all(row['position'] == 'BEFORE'
                            for row in ctx.rows('axle_positions', 'train=?', ('YI',))))
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))

    def test_request_arrangement_swap_gives_same_outcome(self):
        receipts = []
        for scene, order in (('swap-a', ('p', 'k')), ('swap-b', ('k', 'p'))):
            self.ledger(scene)
            p_args = dict(p_instance='P1', p_train='JIA', p_axle='ja1', p_witness=witness('wp'))
            k_args = dict(k_instance='K1', k_train='YI', k_axle='yi1', k_witness=witness('wk'))
            args = dict(**p_args, **k_args) if order == ('p', 'k') else dict(**k_args, **p_args)
            opened = self.event(scene, 'route', 'open', 3, 'open_arbitration', **args)
            self.assertTrue(opened['ok'], opened)
            receipts.append(self.close_ticket(scene)['arbitration'])
        for field in ('policy', 'outcome', 'honored'):
            self.assertEqual(receipts[0][field], receipts[1][field])
        self.assertEqual(receipts[0]['outcome'], 'P_HONORED')
        for scene in ('swap-a', 'swap-b'):
            self.assertTrue(audit(self.db, scene)['ok'])

    def test_k_diversion_executes_three_steps_atomically(self):
        scene = 'k-honoured'
        self.ledger(scene, jia_axles=('ja1', 'ja2'), yi_axles=('yi1',))
        self.assertTrue(self.open_ticket(scene, p_axle='ja2', k_axle='yi1')['ok'])
        result = self.close_ticket(scene)
        arbitration = result['arbitration']
        self.assertEqual(arbitration['outcome'], 'K_HONORED')
        self.assertEqual(arbitration['p']['code'], 'AXLE_SEQUENCE')
        self.assertEqual([(step['step'], step['code']) for step in arbitration['applied']],
                         [('cancel', 'CANCELLED'), ('set', 'ARMED'),
                          ('cross', 'AXLE_CROSSED'), ('release', None)])
        ctx = Scene(self.db, scene)
        p1, k1 = (ctx.one('route_instances', 'id=?', (key,)) for key in ('P1', 'K1'))
        self.assertEqual(p1['state'], 'CANCELLED')
        self.assertEqual(k1['state'], 'IN_USE')
        self.assertEqual({row['resource']: row['instance'] for row in ctx.rows('resource_locks')},
                         {'A': 'K1', 'D': 'K1'})
        crossing = ctx.one('boundary_crossings')
        self.assertEqual((crossing['train'], crossing['instance'], crossing['axle']), ('YI', 'K1', 'yi1'))
        self.assertTrue(all(row['position'] == 'BEFORE'
                            for row in ctx.rows('axle_positions', 'train=?', ('JIA',))))
        term = ctx.one('terminations')
        self.assertEqual((term['instance'], term['kind']), ('P1', 'CANCELLED'))
        self.assertEqual([row['id'] for row in ctx.rows('evidence')], ['wk'])
        # Business records trace every cancel/set/cross step of the diversion.
        steps = ctx.rows('arbitration_steps', order='rowid')
        self.assertEqual([(row['kind'], row['branch'], row['state']) for row in steps],
                         [('trial', 'P', 'FAILED'), ('trial', 'K', 'TRIAL'),
                          ('cancel', 'K', 'APPLIED'), ('set', 'K', 'APPLIED'),
                          ('cross', 'K', 'APPLIED'), ('release', 'K', 'APPLIED')])
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_k_evidence_failure_leaves_no_cancel_lock_or_consumed_witness(self):
        scene = 'k-rollback'
        self.ledger(scene, jia_axles=('ja1', 'ja2'), yi_axles=('yi1',))
        # Consume the K witness on an E fault cycle that does not freeze P.
        self.assertTrue(self.event(scene, 'circuit', 'fault-e', 3, 'fault', track='E',
                                   generation=0, witness=witness('wk'))['ok'])
        self.assertTrue(self.event(scene, 'circuit', 'repair-e', 3, 'requalify', track='E',
                                   generation=1, fault_id='fault-e', witness=witness('wrep'))['ok'])
        for t in (4, 5):
            self.assertTrue(self.event(scene, 'circuit', f're-e-{t}', t, 'sample',
                                       track='E', x=2)['ok'])
        # P first axle is valid; only the K branch (valid axle, reused witness) is attempted.
        self.assertTrue(self.open_ticket(scene, t=6, p_axle='ja1', k_axle='yi1')['ok'])
        result = self.close_ticket(scene, t=6)
        arbitration = result['arbitration']
        self.assertEqual(arbitration['outcome'], 'P_HONORED')
        self.assertTrue(arbitration['p']['feasible'])
        self.assertEqual(arbitration['k']['code'], 'EVIDENCE_USED')
        ctx = Scene(self.db, scene)
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'IN_USE')
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))
        self.assertEqual(len(ctx.rows('boundary_crossings')), 1)
        self.assertEqual(ctx.rows('terminations'), [])
        # The only evidence is the pre-existing fault/repair pair plus JIA's entry witness;
        # the failed K trial consumed nothing and left no trace.
        self.assertEqual(sorted(row['id'] for row in ctx.rows('evidence')),
                         ['wk', 'wp', 'wrep'])
        self.assertEqual(ctx.one('boundary_crossings')['witness'], 'wp')
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_approach_lock_forces_p_branch_even_when_policy_was_diversion(self):
        scene = 'approach'
        self.ledger(scene)
        self.assertTrue(self.open_ticket(scene)['ok'])
        approach = self.event(scene, 'circuit', 'occupy-e', 4, 'sample', track='E', x=8)
        self.assertEqual(approach['routes']['P1'], 'APPROACH_LOCKED')
        # Ordinary cancellation is blocked by the pending ticket before approach rules even apply.
        self.assertEqual(self.event(scene, 'route', 'cancel-try', 4, 'cancel',
                                    instance_id='P1')['code'], 'ARBITRATION_PENDING')
        result = self.close_ticket(scene, t=4)
        arbitration = result['arbitration']
        self.assertEqual(arbitration['outcome'], 'P_HONORED')
        self.assertEqual(arbitration['k']['code'], 'CANCEL_STATE')
        ctx = Scene(self.db, scene)
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'IN_USE')
        self.assertIsNone(ctx.one('route_instances', 'id=?', ('K1',)))
        self.assertEqual(ctx.one('boundary_crossings')['train'], 'JIA')
        self.assertTrue(all(row['position'] == 'BEFORE'
                            for row in ctx.rows('axle_positions', 'train=?', ('YI',))))
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_freeze_after_entry_keeps_locks_and_resend_returns_original_receipt(self):
        scene = 'freeze-resend'
        self.ledger(scene)
        self.assertTrue(self.open_ticket(scene)['ok'])
        closed = self.close_ticket(scene)
        self.assertEqual(closed['version'], Scene(self.db, scene).meta['version'])
        fault = self.event(scene, 'circuit', 'fault-a', 4, 'fault', track='A',
                           generation=0, witness=witness('wfault'))
        self.assertEqual(fault['routes']['P1'], 'FROZEN')
        self.assertEqual(set(fault['locks']), {'A', 'B', 'C', 'S'})
        ctx = Scene(self.db, scene)
        self.assertIsNone(ctx.one('manifests', 'id=?', ('YI',))['instance'])
        crossing_before = ctx.rows('boundary_crossings')
        version = ctx.meta['version']
        # Re-send the identical close envelope: original receipt only, nothing re-executed.
        resend = apply(self.db, 'route', dict(scene=scene, id='close', expected_version=version - 2,
                                              t=3, action='close_arbitration',
                                              args=dict(ticket_id='open')))
        self.assertEqual(json.dumps(resend, sort_keys=True), json.dumps(closed, sort_keys=True))
        ctx = Scene(self.db, scene)
        self.assertEqual(ctx.meta['version'], version)
        self.assertEqual(ctx.rows('boundary_crossings'), crossing_before)
        self.assertEqual(ctx.one('route_instances', 'id=?', ('P1',))['state'], 'FROZEN')
        # Reopen: the honoured party and its crossing remain queryable, frozen locks retained.
        self.reopen()
        view = show(self.db, 'route', scene)
        ticket = view['arbitrations'][0]
        self.assertEqual((ticket['outcome'], ticket['honored'], ticket['state']),
                         ('P_HONORED', 'P', 'CLOSED'))
        self.assertEqual(len(view['arbitration_steps']), 4)
        self.assertEqual(view['instances']['P1']['state'], 'FROZEN')
        self.assertEqual(view['instances']['P1']['locks'], ['A', 'B', 'C', 'S'])
        self.assertEqual(show(self.db, 'train', scene)['crossings'][0]['train'], 'JIA')
        self.assertTrue(audit(self.db, scene)['ok'])

    def test_cli_apply_show_and_audit_round_trip(self):
        def cli(*args, code=0):
            result = subprocess.run(
                [sys.executable or str(Path(sysconfig.get_path('scripts')) / 'python3'),
                 '-B', '-m', 'station_clearance', '--db', str(self.path), *args],
                cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, code, result.stderr or result.stdout[:400])
            return json.loads(result.stdout)

        scene = 'cli-scene'
        cli('init', '--scene', scene)

        def version_of():
            return Scene(self.db, scene).meta['version']

        for t in (0, 1):
            for track in TRACKS:
                event = dict(scene=scene, id=f's{t}-{track}', expected_version=version_of(), t=t,
                             action='sample', args=dict(track=track, x=2))
                path = self.path.parent / f'{t}-{track}.json'
                path.write_text(json.dumps(event), encoding='utf-8')
                cli('circuit', 'apply', '--input', str(path))
        for name, action, args in (
                ('set-p', 'set', dict(name='P', instance_id='P1')),
                ('reg-jia', 'register', dict(train_id='JIA', axles=['ja1'])),
                ('reg-yi', 'register', dict(train_id='YI', axles=['yi1']))):
            domain = 'route' if action == 'set' else 'train'
            path = self.path.parent / (name + '.json')
            path.write_text(json.dumps(dict(scene=scene, id=name, expected_version=version_of(), t=2,
                                            action=action, args=args)), encoding='utf-8')
            cli(domain, 'apply', '--input', str(path))
        path = self.path.parent / 'open.json'
        path.write_text(json.dumps(dict(
            scene=scene, id='open', expected_version=version_of(), t=3, action='open_arbitration',
            args=dict(p_instance='P1', p_train='JIA', p_axle='ja1', p_witness=witness('wp'),
                      k_instance='K1', k_train='YI', k_axle='yi1', k_witness=witness('wk')))),
            encoding='utf-8')
        self.assertEqual(cli('route', 'apply', '--input', str(path))['code'], 'ARBITRATION_OPENED')
        path = self.path.parent / 'close.json'
        path.write_text(json.dumps(dict(scene=scene, id='close', expected_version=version_of(), t=3,
                                        action='close_arbitration', args=dict(ticket_id='open'))),
                        encoding='utf-8')
        receipt = cli('route', 'apply', '--input', str(path))
        self.assertEqual(receipt['arbitration']['outcome'], 'P_HONORED')
        view = cli('route', 'show', '--scene', scene)
        self.assertEqual(view['arbitrations'][0]['honored'], 'P')
        self.assertTrue(cli('audit', '--scene', scene)['ok'])


if __name__ == '__main__':
    unittest.main()
