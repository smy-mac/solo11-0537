from .model import Reject, ident, require
from .store import dump, load

POLICY = 'EXISTING_ROUTE_FIRST'
PENDING = 'PENDING'
CLOSED = 'CLOSED'


def _witness_shape(ctx, witness):
    require(isinstance(witness, dict) and set(witness) == {'evidence_id', 'source'}, 'BAD_WITNESS')
    return ident(witness['evidence_id']), ident(witness['source'])


def active(ctx):
    return bool(getattr(ctx, 'arbitration_active', False))


def pending_p(ctx, instance_id):
    if active(ctx):
        return None
    return ctx.one('arbitrations', "state=? AND p_instance=?", (PENDING, instance_id))


def pending_k(ctx, instance_id):
    if active(ctx):
        return None
    return ctx.one('arbitrations', "state=? AND k_instance=?", (PENDING, instance_id))


def guard_route_apply(ctx, instance_id):
    ticket = pending_p(ctx, instance_id) or pending_k(ctx, instance_id)
    require(ticket is None, 'ARBITRATION_PENDING', ticket['id'] if ticket else None)


def guard_train_entry(ctx, instance_id):
    ticket = pending_p(ctx, instance_id)
    require(ticket is None, 'ARBITRATION_PENDING', ticket['id'] if ticket else None)


def open_arbitration(ctx, p_instance, p_train, p_axle, p_witness,
                     k_instance, k_train, k_axle, k_witness):
    require(ctx.mode == 'joint', 'SCENE_MODE')
    for value in (p_instance, p_train, p_axle, k_instance, k_train, k_axle):
        ident(value)
    _witness_shape(ctx, p_witness)
    _witness_shape(ctx, k_witness)
    from .route import instance
    p_row = instance(ctx, p_instance)
    require(p_row['name'] == 'P', 'ARBITRATION_ROUTE', p_row['name'])
    require(p_row['state'] in ('ARMED', 'APPROACH_LOCKED') and p_row['train'] is None,
            'ARBITRATION_STATE', p_row['state'])
    require(ctx.one('arbitrations', 'state=?', (PENDING,)) is None, 'ARBITRATION_PENDING')
    require(ctx.one('route_instances', 'id=?', (k_instance,)) is None, 'INSTANCE_USED', k_instance)
    from .train import manifest
    manifest(ctx, p_train)
    manifest(ctx, k_train)
    ctx.add('arbitrations', id=ctx.event, p_instance=p_instance, p_route=p_row['name'],
            p_train=p_train, p_axle=p_axle, p_witness=dump(p_witness),
            k_instance=k_instance, k_route='K', k_train=k_train, k_axle=k_axle,
            k_witness=dump(k_witness), state=PENDING, policy=POLICY, outcome=None, honored=None,
            t=ctx.t, closed_seq=None, close_event=None, detail='[]')
    return 'ARBITRATION_OPENED'


def _trial(ctx, operation):
    ctx.db.execute('SAVEPOINT arb_trial')
    try:
        operation()
    except Reject as error:
        ctx.db.execute('ROLLBACK TO arb_trial')
        ctx.db.execute('RELEASE arb_trial')
        return dict(feasible=False, code=error.code, reason=error.detail)
    ctx.db.execute('ROLLBACK TO arb_trial')
    ctx.db.execute('RELEASE arb_trial')
    return dict(feasible=True, code=None, reason=None)


def _add_step(ctx, ticket, step_id, kind, branch, state, code, detail=None):
    ctx.add('arbitration_steps', ticket=ticket, step_id=step_id, kind=kind, branch=branch,
            state=state, seq=ctx.seq, event=ctx.event, code=code, detail=dump(detail))


def close_arbitration(ctx, ticket_id):
    require(ctx.mode == 'joint', 'SCENE_MODE')
    ident(ticket_id)
    ticket = ctx.one('arbitrations', 'id=?', (ticket_id,))
    require(ticket is not None, 'ARBITRATION_NOT_FOUND', ticket_id)
    require(ticket['state'] == PENDING, 'ARBITRATION_CLOSED', ticket['state'])
    from . import coordination, route, train
    p_witness, k_witness = load(ticket['p_witness']), load(ticket['k_witness'])

    def run_p():
        train.cross(ctx, ticket['p_train'], ticket['p_instance'], 'BEFORE-A',
                    ticket['p_axle'], p_witness)
        coordination.release_ready(ctx)

    def run_k():
        route.cancel(ctx, ticket['p_instance'])
        route.set_route(ctx, 'K', ticket['k_instance'])
        train.cross(ctx, ticket['k_train'], ticket['k_instance'], 'BEFORE-A',
                    ticket['k_axle'], k_witness)
        coordination.release_ready(ctx)

    ctx.arbitration_active = True
    try:
        p_decision = _trial(ctx, run_p)
        k_decision = _trial(ctx, run_k)
        _add_step(ctx, ticket_id, ticket_id + '#trial-p', 'trial', 'P',
                  'TRIAL' if p_decision['feasible'] else 'FAILED',
                  p_decision['code'], p_decision['reason'])
        _add_step(ctx, ticket_id, ticket_id + '#trial-k', 'trial', 'K',
                  'TRIAL' if k_decision['feasible'] else 'FAILED',
                  k_decision['code'], k_decision['reason'])
        if p_decision['feasible']:
            outcome, honored = 'P_HONORED', 'P'
            plan = (
                ('cross', 'P', ticket_id + '#p-cross',
                 lambda: train.cross(ctx, ticket['p_train'], ticket['p_instance'], 'BEFORE-A',
                                     ticket['p_axle'], p_witness)),
                ('release', 'P', ticket_id + '#p-release', lambda: coordination.release_ready(ctx)),
            )
        elif k_decision['feasible']:
            outcome, honored = 'K_HONORED', 'K'
            plan = (
                ('cancel', 'K', ticket_id + '#k-cancel', lambda: route.cancel(ctx, ticket['p_instance'])),
                ('set', 'K', ticket_id + '#k-set', lambda: route.set_route(ctx, 'K', ticket['k_instance'])),
                ('cross', 'K', ticket_id + '#k-cross',
                 lambda: train.cross(ctx, ticket['k_train'], ticket['k_instance'], 'BEFORE-A',
                                     ticket['k_axle'], k_witness)),
                ('release', 'K', ticket_id + '#k-release', lambda: coordination.release_ready(ctx)),
            )
        else:
            outcome, honored, plan = 'NONE', None, ()
        applied = []
        for kind, branch, step_id, operation in plan:
            code = operation()
            _add_step(ctx, ticket_id, step_id, kind, branch, 'APPLIED', code)
            applied.append(dict(step=kind, branch=branch, code=code))
    finally:
        ctx.arbitration_active = False

    detail = dict(policy=ticket['policy'], p=p_decision, k=k_decision, applied=applied,
                  rationale=('existing route P was armed first; honour it before the K diversion'
                             if honored == 'P' else
                             'P branch infeasible and K diversion fully executable'
                             if honored == 'K' else 'neither request could be executed'))
    ctx.update('arbitrations', 'id=?', (ticket_id,), state=CLOSED, outcome=outcome, honored=honored,
               closed_seq=ctx.seq, close_event=ctx.event, detail=dump(detail))
    ctx.arbitration = dict(ticket=ticket_id, policy=ticket['policy'], outcome=outcome, honored=honored,
                           p=p_decision, k=k_decision, applied=applied)
    return 'ARBITRATION_CLOSED'


ACTIONS = {f.__name__: f for f in (open_arbitration, close_arbitration)}
