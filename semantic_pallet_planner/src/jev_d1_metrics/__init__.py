"""D1 offline analysis, outside the frozen driver source inventory."""
from collections import Counter
import fcntl
from math import prod
from pathlib import Path

from semantic_pallet_planner.jev_select import packaging_pair_driver as driver
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.packaging_comparisons import LABEL_RULE, VALID_CATEGORIES

VERSION = 'jev_jm_d1_offline_pair_metrics_v1'
UNKNOWN = 'UNKNOWN'
STRATEGY = {'ALL_ITEMS_PLACED': 'COMPLETE', 'STOP_NO_PHYSICAL_CANDIDATE': 'EMPTY_POOL',
            'PREDICTED_STATIC_INSTABILITY': 'PREDICTED_STATIC_INSTABILITY'}
SECONDARY = LABEL_RULE['secondary_directions']
TOLERANCE = {**LABEL_RULE['absolute_equivalence'], 'items': 0}


def _totals(items, size):
    return {'items': len(items), 'volume_mm3': sum(prod(size(item)) for item in items),
            'mass_kg': sum(item['mass_kg'] for item in items)}


def _placed(items):
    return _totals(items, lambda item: item['oriented_size_mm'])


def _latency_basis(transport):
    latency = transport.get('latency_s')
    if latency is None:
        return 'MISSING'
    stages = transport.get('stage_timings') or {}
    # Each stage is bounded by the total, and stages can overlap.
    if any(duration > latency for duration in stages.values()):
        return 'TOTAL_SHORTER_THAN_STAGE'
    if transport.get('network_attempted') is True:
        return 'TIMED_NETWORK_ATTEMPT'
    if latency > 0:
        return 'SAVED_NONZERO_LATENCY'
    # The ledger synthesizes this outcome after an interrupted send or a
    # transport exception. Its default zero is an audit detail.
    if (transport.get('status') == 'UNKNOWN_IN_FLIGHT' and transport.get('error') == 'UNKNOWN_SEND'
            and transport.get('network_attempted') is None):
        return 'UNKNOWN_SEND_PLACEHOLDER'
    if stages:
        return 'SAVED_ZERO_WITH_ZERO_STAGES'
    return 'ZERO_WITHOUT_MEASUREMENT_EVIDENCE'


def _cost(summary, events, requests, *, production=None):
    transport_samples = []
    for row in requests:
        transport = row.get('transport') or {}
        selection = row.get('selection') or {}
        state = row['state']
        selection_status = selection.get('status')
        failure = None
        if row['send_started'] and state not in ('INTENT', 'SENDING', 'UNKNOWN_SEND'):
            if state == 'FAILED':
                failure = 'PROVIDER_FAILURE'
            elif selection_status == 'invalid_response':
                failure = 'INVALID_RESPONSE'
        basis = _latency_basis(transport)
        raw_latency = transport.get('latency_s', UNKNOWN)
        measured = basis in ('SAVED_ZERO_WITH_ZERO_STAGES', 'TIMED_NETWORK_ATTEMPT', 'SAVED_NONZERO_LATENCY')
        transport_samples.append({
            'attempt_id': row.get('attempt_id'), 'decision_id': row['decision_id'], 'state': state,
            'send_started': row['send_started'], 'failure_category': failure,
            'selection_status': selection_status, 'transport_status': transport.get('status'),
            'transport_digest': row.get('transport_digest'),
            'saved_transport_latency_s': raw_latency if measured else UNKNOWN,
            'raw_transport_latency_s': raw_latency, 'latency_basis': basis,
            'network_attempted': transport.get('network_attempted', UNKNOWN),
            'stage_timings_s': transport.get('stage_timings', UNKNOWN),
            'usage': selection.get('usage') or UNKNOWN,
        })
    if production is not None:
        _production_samples(transport_samples, requests, production['timings'])
    usage = [r['usage'] for r in transport_samples if r['state'] != 'INTENT']
    accounting_keys = ('real_calls', 'send_quota_used', 'unknown_send_count', 'unconfirmed_send_count')
    accounting_keys += ('test_double_calls', 'confirmed_test_double_calls') if production is None else ('confirmed_network_attempts',)
    tail = {} if production is None else {
        'prefix_import_s': production['prefix_import_s'],
        'prefix_import_source': 'measured perf_counter during shared archive validation in prepare',
        'order_wall_s': (production['end'] or {}).get('duration_s', UNKNOWN),
        'order_wall_source': 'saved slot start and end clock timestamps including recovery downtime',
        'provider_failures': sum(sample['failure_category'] == 'PROVIDER_FAILURE' for sample in transport_samples),
        'invalid_responses': sum(sample['failure_category'] == 'INVALID_RESPONSE' for sample in transport_samples),
    }
    return {
        **{key: summary[key] for key in accounting_keys},
        'failed_requests': sum(sample['failure_category'] is not None for sample in transport_samples),
        'singleton_actions': sum((e.get('selection') or {}).get('status') == 'singleton' for e in events),
        'request_samples': transport_samples,
        'usage': ({k: sum(row[k] for row in usage) for k in ('input_tokens', 'output_tokens')}
                  if usage and all(row != UNKNOWN for row in usage) else UNKNOWN),
        'actual_cost_usd': 0 if production is not None and summary['real_calls'] == 0 else UNKNOWN,
        'raw_event_timings_s': [
            {'decision_id': e.get('decision_id'),
             'samples': {key: UNKNOWN if value is None else value for key, value in e['timings'].items()}}
            for e in events if e.get('timings')
        ],
        'monitor_duration_samples_s': [
            {'decision_id': e.get('decision_id'),
             'duration_s': ((e['monitor'].get('result') or {}).get('duration_s', UNKNOWN))}
            for e in events if e.get('monitor')
        ],
        'prefix_import_s': UNKNOWN, 'order_wall_s': UNKNOWN, **tail,
    }


def _production_samples(samples, requests, timings):
    from semantic_pallet_planner.jev_select.transport import strict_json, validate_transport
    for sample, row in zip(samples, requests, strict=True):
        timing = timings.get(row['decision_id'])
        transport = row['transport']
        if sample.get('network_attempted') is None:
            sample['network_attempted'] = UNKNOWN
        sample['total_request_s'] = timing['duration_s'] if timing else UNKNOWN
        source = 'local Choice fixture' if row.get('origin') == 'test_double' else 'JevTransport.complete'
        sample['total_request_source'] = f'perf_counter around {source}' if timing else UNKNOWN
        sample['actual_cost_usd'] = 0 if transport and transport['network_attempted'] is False else UNKNOWN
        sample['transport_stage_source'] = 'JevTransport' if transport and 'stage_timings' in transport else UNKNOWN
        if transport and transport['status'] == 'OK':
            try:
                payload = strict_json(validate_transport(transport))
                usage = payload.get('usage') if isinstance(payload, dict) else None
                if (isinstance(usage, dict) and set(usage) == {'input_tokens', 'output_tokens'}
                        and all(type(count) is int and count >= 0 for count in usage.values())):
                    sample['usage'] = usage
            except (ValueError, RecursionError):
                pass


def _slot(ex, summary, saved, order, *, production=False, c1=False):
    status = summary['status']
    category = STRATEGY.get(summary['reason'], 'TECHNICAL_INVALID') if status == 'TERMINATED' else {
        'STOP_TECHNICAL': 'TECHNICAL_INVALID', 'CANCELLED': 'CANCELLED',
        'NOT_RUN': 'NOT_RUN', 'RUNNING': 'IN_PROGRESS',
    }[status]
    out = {**summary, 'category': category, 'role': ex['role'], 'repeat_slot': ex['repeat_slot'],
           'checkpoint_digest': digest(saved['checkpoint']), 'requests_digest': digest(saved['requests']),
           'valid_strategy_result': category in VALID_CATEGORIES}
    if status == 'NOT_RUN':
        return {**out, 'completed': 'NOT_RUN', 'stable_complete': 'NOT_RUN', 'diagnostics': 'NOT_RUN',
                'cost': 'NOT_RUN'}

    cp = saved['checkpoint']
    state = cp['state']
    prefix = ex['material']['retained']['state']
    inherited_ids = {item['item_id'] for item in prefix['placed_items']}
    final = state['placed_items']
    inherited = _placed([item for item in final if item['item_id'] in inherited_ids])
    new = _placed([item for item in final if item['item_id'] not in inherited_ids])
    placed = _placed(final)
    events = list(cp['events'])
    if saved['started'] and cp['pending_event']:
        events.append(cp['pending_event'])
    commits = [e for e in events if e['event'] == 'PLACE']
    prefix_proof = ex['material'].get('inherited_prefix') or {}
    inherited_stable = not inherited_ids or (
        prefix_proof.get('status') == 'SAVED_STABLE_COMMIT_EVIDENCE'
        and prefix_proof.get('state_digest') == digest(prefix)
        and all(prefix_proof.get(k) for k in ('monitor_record', 'commit_record', 'ready_record', 'events',
                                              'monitor_result_digest'))
        and inherited['items'] == len(inherited_ids)
    )
    if c1:
        proof_ids = [row['item_id'] for row in ex['material']['inherited_commits']]
        inherited_stable = (proof_ids == [item['item_id'] for item in prefix['placed_items']]
                            and len(inherited_ids) == inherited['items'] == summary['inherited_commits'] == 3)
    stable_commits = sum((e.get('monitor') or {}).get('status') == 'STABLE' for e in commits)
    stable_evidence = (inherited_stable and stable_commits == len(commits) == new['items']
                       == summary['new_commits'])
    completed = category == 'COMPLETE' and placed['items'] == order['items']
    stable_complete = UNKNOWN
    if category in VALID_CATEGORIES and stable_evidence and (category != 'COMPLETE' or completed):
        stable_complete = completed
    monitors = [(e, e['monitor']) for e in events if e.get('monitor')]
    counts = Counter(m['status'] for _, m in monitors)
    selected = sum((e.get('selection') or {}).get('status') in ('selected', 'singleton') for e in events)
    instability = next((e for e, m in monitors if m['status'] == 'UNSTABLE'), None)
    area = state['container']['length_mm'] * state['container']['width_mm']
    height = max((item['pose']['z_base_mm'] + item['oriented_size_mm'][2] for item in final), default=0)
    loading = {'placed_items': placed['items'], 'placed_mass_kg': placed['mass_kg'],
               'placed_volume_mm3': placed['volume_mm3'],
               'placed_item_ratio': placed['items'] / order['items'],
               'placed_volume_ratio': placed['volume_mm3'] / order['volume_mm3'],
               'placed_mass_ratio': placed['mass_kg'] / order['mass_kg']}
    first_decision_id = ex['first_decision_id'] if c1 else ex['job_id'] + '_D0000'
    return {**out, 'completed': completed, 'stable_complete': stable_complete,
            'diagnostics': {
                'loading': loading, 'inherited': inherited, 'new_commits': new,
                'inherited_stable_evidenced': inherited_stable, 'new_stable_commits': stable_commits,
                'fixed_container_utilization': placed['volume_mm3'] / (area * state['container']['max_height_mm']),
                'actual_height_mm': height, 'envelope_utilization': placed['volume_mm3'] / (area * height) if height else 'NA',
                'phase': cp['phase'], 'arrival_cursor': cp['cursor'], 'decision_index': cp['decision'],
                'selected_actions': selected,
                'first_step_monitor_results': sum(e['decision_id'] == first_decision_id for e, _ in monitors),
                'suffix_monitor_results': sum(e['decision_id'] != first_decision_id for e, _ in monitors),
                'monitor_statuses': {s: counts[s] for s in ('STABLE','UNSTABLE','UNASSESSABLE','ERROR','DISABLED')},
                'assessable_coverage': (counts['STABLE'] + counts['UNSTABLE']) / selected if selected else 'NA',
                'monitor_stop_reasons': [e.get('reason') or m['status'] for e, m in monitors
                                         if m['status'] in ('UNASSESSABLE', 'ERROR')],
                'first_predicted_instability_progress': {
                    'committed_items': len(instability['before']['placed_items']),
                    'committed_item_ratio': len(instability['before']['placed_items']) / order['items'],
                    'decision_id': instability['decision_id'],
                } if instability else 'NA',
            }, 'cost': _cost(summary, events, saved['requests'], production=saved if production else None)}


def _sign(value, tolerance):
    if value == UNKNOWN or abs(value) <= tolerance:
        return 0
    return 1 if value > 0 else -1


def _pair(repeat, a, b, *, superset='A'):
    valid = all(s['valid_strategy_result'] and type(s['stable_complete']) is bool for s in (a, b))
    result = {'repeat_slot': repeat, 'slots': [a['slot'], b['slot']], 'valid': valid,
              'categories': [a['category'], b['category']]}
    superset_key = 'delta_superset_a_minus_b' if superset == 'A' else 'delta_superset_b_minus_a'
    if not valid:
        return {**result, 'delta_b_minus_a': UNKNOWN, superset_key: UNKNOWN,
                'primary_outcome': UNKNOWN, 'secondary_pareto': UNKNOWN}

    def vector(row):
        diag = row['diagnostics']
        return {**diag['loading'], 'stable_complete': int(row['stable_complete']),
                **{k: diag[k] for k in ('actual_height_mm', 'envelope_utilization', 'fixed_container_utilization')}}

    va, vb = vector(a), vector(b)
    delta = {k: vb[k] - v if type(v) in (int, float) and type(vb[k]) in (int, float) else UNKNOWN
             for k, v in va.items()}
    tier = delta['stable_complete']
    primary = tier or _sign(delta['placed_volume_ratio'], TOLERANCE['ratio'])
    units = {'stable_complete': 'items', 'placed_items': 'items', 'placed_mass_kg': 'mass_kg',
             'actual_height_mm': 'height_mm'}
    equivalence = {k: abs(value) <= TOLERANCE[units.get(k, 'ratio')] if value != UNKNOWN else UNKNOWN
                   for k, value in delta.items() if k != 'placed_volume_mm3'}
    signs = {_sign(delta[k], TOLERANCE[units.get(k, 'ratio')]) * direction
             for k, direction in SECONDARY.items()} - {0}
    return {**result, 'delta_b_minus_a': delta,
            superset_key: {k: -v if v != UNKNOWN else UNKNOWN for k, v in delta.items()} if superset == 'A' else delta,
            'primary_outcome': {1: 'B', -1: 'A', 0: 'EQUIVALENT'}[primary],
            'equivalent_within_tolerance': equivalence,
            'secondary_pareto': ('NA' if tier else
                                 {frozenset(): 'EQUIVALENT', frozenset({1}): 'B', frozenset({-1}): 'A',
                                  frozenset({1, -1}): 'TRADE_OFF'}[frozenset(signs)])}


def _adapt(schedule, batch, saved, *, production=False, c1=False):
    """Project validated snapshots. Validation and storage access belong to the reader."""
    task = schedule['executions'][0]['task']
    order = _totals(task['items'], lambda item: item['dimensions_mm'].values())
    driver.need(order['items'] == (18 if c1 else 19) and order['volume_mm3'] > 0 and order['mass_kg'] > 0,
                'd1_whole_order')
    slots = [_slot(ex, row, snapshot, order, production=production, c1=c1) for ex, row, snapshot in
             zip(schedule['executions'], batch['slots'], saved, strict=True)]
    a1, b1, b2, a2 = slots
    superset = 'B' if c1 else 'A'
    pairs = [_pair('R1', a1, b1, superset=superset), _pair('R2', a2, b2, superset=superset)]
    keys = ('stable_complete', 'placed_volume_ratio')
    valid_deltas = [row['delta_b_minus_a'] for row in pairs if row['valid']]
    ranges = {key: [min(x[key] for x in valid_deltas), max(x[key] for x in valid_deltas)]
              for key in keys} if valid_deltas else UNKNOWN
    superset_range = ({'range_delta_superset_b_minus_a': ranges} if c1 else
                      {'range_delta_superset_a_minus_b': {k: [-hi, -lo] for k, (lo, hi) in ranges.items()}
                       if valid_deltas else UNKNOWN})
    return {'version': VERSION, 'scope': driver.SCOPE, 'task_id': task['task_id'],
            'task_digest': digest(task), 'schedule_digest': digest(schedule),
            'batch_result_digest': digest(batch), 'batch_status': batch['status'],
            'cancellation_digest': batch['cancellation_digest'], 'whole_order': order,
            'planned_slots': 4, 'slots': slots, 'planned_pairs': 2, 'valid_pairs': len(valid_deltas),
            'pairs': pairs, 'range_delta_b_minus_a': ranges,
            **superset_range, 'tolerances': dict(TOLERANCE),
            'real_calls_authorized': 0, 'real_calls': 0, 'formal_metrics': 'NOT_RUN', 'research_result': 'NOT_RUN'}


def read_metrics_v1(schedule_root, *, evidence_root):
    """Read a persisted constructed schedule under the existing batch/ledger locks."""
    root = Path(schedule_root).resolve()
    with (root / '.writer.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        schedule = driver.read(root / 'schedule.json')
        driver.need(Path(schedule['storage_root']) == root, 'd1_schedule_root')
        driver.validate_schedule(schedule, evidence_root=evidence_root)
        # The legacy ledger obtains its lock in append mode. Require existing
        # lock files so analysis never creates them in the evidence root.
        driver.need(all((Path(ex['storage_root']) / 'ledger/.writer.lock').is_file()
                        for ex in schedule['executions']), 'd1_missing_ledger_lock')
        batch = driver.batch_result(schedule)
        saved = [driver.validate_saved(ex) for ex in schedule['executions']]
        return _adapt(schedule, batch, saved)


def read_production_metrics_v1(schedule_root):
    """Read only the registered production receipts and journals."""
    from semantic_pallet_planner.jev_select import packaging_d1_production as production
    schedule, batch, snapshots = production.read_production(schedule_root)
    for saved in snapshots:
        saved['prefix_import_s'] = schedule['prefix_import_s']
    value = _adapt(schedule, batch, snapshots, production=True)
    value.update(version='jev_jm_d1_production_metrics_v1', scope=production.SCOPE,
                 real_calls_authorized=68,
                 send_quota_used=sum(s['send_quota_used'] for s in batch['slots']),
                 confirmed_network_attempts=sum(s['confirmed_network_attempts'] for s in batch['slots']),
                 unknown_send_count=sum(s['unknown_send_count'] for s in batch['slots']),
                 real_calls='UNKNOWN' if any(s['real_calls'] == UNKNOWN for s in batch['slots'])
                 else sum(s['real_calls'] for s in batch['slots']),
                 formal_metrics='NOT_RUN' if not any(s['started'] for s in snapshots) else 'PRODUCTION_LEDGER',
                 research_result='REGISTERED_P01_ONLY' if value['valid_pairs'] == 2 else
                 ('NOT_RUN' if not any(s['started'] for s in snapshots) else 'INCOMPLETE'))
    return value


def read_c1_verification_metrics_v1(schedule_root):
    """Read the C1 production journals in the zero-call verification scope."""
    from semantic_pallet_planner.jev_select import packaging_c1_production as production
    schedule, batch, snapshots = production.read_verification(schedule_root)
    value, direction = _c1_projection(schedule, batch, snapshots, outcome_key='verification_outcome')
    if direction == 'NOT_RUN':
        direction = 'INCOMPLETE'
    value.update(version='jev_jm_c1_production_verification_metrics_v1', scope=production.SCOPE,
                 verification_direction=direction, execution_admission='NOT_READY', permits_issued=0, GP6='PAUSED')
    return value


def _c1_projection(schedule, batch, snapshots, *, outcome_key):
    for saved in snapshots:
        saved['prefix_import_s'] = schedule['prefix_import_s']
    value = _adapt(schedule, batch, snapshots, production=True, c1=True)
    for comparison in value['pairs']:
        if comparison['valid']:
            outcome = {'B': 'SUPPORTS_B', 'A': 'REVERSE', 'EQUIVALENT': 'NEUTRAL'}[comparison['primary_outcome']]
        else:
            categories = comparison['categories']
            outcome = next((state for state in ('TECHNICAL_INVALID', 'CANCELLED') if state in categories),
                           'NOT_RUN' if categories == ['NOT_RUN', 'NOT_RUN'] else 'INCOMPLETE')
        comparison[outcome_key] = outcome
    directions = [row[outcome_key] for row in value['pairs']]
    direction = ('CONSISTENT_SUPPORT' if directions == ['SUPPORTS_B', 'SUPPORTS_B'] else
                 'DIRECTION_CONFLICT' if set(directions) == {'SUPPORTS_B', 'REVERSE'} else
                 'NO_CONSISTENT_SUPPORT' if value['valid_pairs'] == 2 else
                 'NOT_RUN' if directions == ['NOT_RUN', 'NOT_RUN'] else 'INCOMPLETE')
    value['superset_role'] = 'B'
    return value, direction


def _live_list_price(sample, row, service):
    from decimal import Decimal
    from semantic_pallet_planner.jev_select.transport import strict_json, validate_transport
    transport = row['transport'] or {}
    if not row['send_started'] or transport.get('network_attempted') is False:
        return Decimal(0)
    usage = sample['usage']
    if transport.get('status') != 'OK' or usage == UNKNOWN:
        return UNKNOWN
    try:
        reply = strict_json(validate_transport(transport))
    except (ValueError, RecursionError):
        return UNKNOWN
    if not isinstance(reply, dict) or reply.get('model') != service['runtime_config']['model']:
        return UNKNOWN
    rate = service['pricing_usd_per_million_tokens']
    return (Decimal(rate['input']) * usage['input_tokens'] +
            Decimal(rate['output']) * usage['output_tokens']) / 1_000_000


def read_c1_live_metrics_v1(schedule_root):
    """Project formal C1 receipts and journaled attempts in their registered scope."""
    from semantic_pallet_planner.jev_select import packaging_c1_live as production
    schedule, batch, snapshots = production.read_live(schedule_root)
    value, direction = _c1_projection(schedule, batch, snapshots, outcome_key='outcome')
    service = schedule['identity']['service']
    estimates = []
    failed = 0
    for slot, saved in zip(value['slots'], snapshots, strict=True):
        cost = slot['cost']
        if cost == 'NOT_RUN':
            continue
        slot_estimates = []
        for sample, row in zip(cost['request_samples'], saved['requests'], strict=True):
            estimate = _live_list_price(sample, row, service)
            sample['list_price_estimate_usd'] = UNKNOWN if estimate == UNKNOWN else float(estimate)
            slot_estimates.append(estimate)
        cost['list_price_estimate_usd'] = UNKNOWN if UNKNOWN in slot_estimates else float(sum(slot_estimates))
        estimates.extend(slot_estimates)
        failed += cost['failed_requests']
    started = any(s['started'] for s in snapshots)
    value.update(version='jev_jm_c1_live_metrics_v1', scope=production.SCOPE,
                 direction=direction, execution_admission=batch['execution_admission'],
                 launch_digest=batch['launch_digest'], real_calls_authorized=batch['real_calls_authorized'],
                 real_calls=batch['real_calls'],
                 **{key: sum(s[key] for s in batch['slots']) for key in
                    ('send_quota_used', 'confirmed_network_attempts', 'unconfirmed_send_count', 'unknown_send_count')},
                 failed_requests=failed, actual_cost_usd='NOT_RUN' if not started else
                 0 if batch['real_calls'] == 0 else UNKNOWN,
                 list_price_estimate_usd='NOT_RUN' if not started else
                 UNKNOWN if UNKNOWN in estimates else float(sum(estimates)),
                 pricing_basis=service['pricing_basis'],
                 pricing_reference_sha256=schedule['identity']['service_protocol_sha256'],
                 formal_metrics='PRODUCTION_LEDGER' if started else 'NOT_RUN',
                 research_result='REGISTERED_C1_ONLY' if value['valid_pairs'] == 2 else
                 'INCOMPLETE' if started else 'NOT_RUN', GP6='PAUSED')
    return value
