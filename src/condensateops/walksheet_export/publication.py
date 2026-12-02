from collections import Counter, defaultdict
from heapq import heappop, heappush
from .contracts import outlet

PARTIAL_RECHECK = .35


def calibrate(frame):
    """Turn completed rechecks into the urgency used to rank next shift's walk points.

    A branch that was rechecked on its own only gets a cautious correction, because early
    receipts are not a representative sample. Once both points of one order are in, their
    measured urgency is authoritative and the pair keeps its measured precedence.
    """
    samples = frame.recheck_samples or {}
    measured = samples.get('points', {})
    paired = {}
    for order in samples.get('orders', []):
        for position, point in enumerate(order['points'], 1):
            paired[point['ref']] = (order['exposure'], position, len(order['points']))
    applied = {}
    for ref, model in tuple(frame.walk_candidates.items()):
        point = measured.get(ref)
        if point is None:
            continue
        urgency = point['urgency'] / 10.
        drift = model.telemetry_facts.get('calibrated_priority')
        if ref in paired:
            exposure, position, size = paired[ref]
            value, source = urgency, 'complete_order'
        else:
            exposure, position, size = point.get('exposure'), None, None
            value, source = PARTIAL_RECHECK * urgency + (1 - PARTIAL_RECHECK) * (drift or 0.), 'partial_receipt'
        audit = {'observed_at': point['observed_at'], 'urgency': point['urgency'],
                 'source': source, 'exposure': exposure, 'applied': round(value, 7)}
        if position is not None:
            audit['order_size'] = size
            audit['position'] = position
        frame.walk_candidates[ref] = model.vote('recheck_urgency', value * .2,
                                                calibrated_priority=round(value, 7), recheck=audit)
        applied[ref] = audit
    if applied:
        frame.walk_trace['calibration'] = {'points': applied,
                                           'complete_orders': [order['exposure']
                                                               for order in samples.get('orders', [])]}

def select_representatives(frame, versions):
    settings = outlet(frame,versions)
    by_group = defaultdict(list)
    for ref, model in tuple(frame.walk_candidates.items()):
        if model.score < settings.min_score:
            frame.reject(ref, 'below_evidence_floor')
            continue
        evidence = result_record(model,frame)
        if validate_proof(evidence,frame):
            by_group[model.group].append((model,evidence))
        else:
            frame.reject(ref,'publication_evidence_missing')
    candidates = []
    for group, packets in by_group.items():
        packets.sort(key=lambda pair: operational_priority(pair[0],frame))
        extras = packets[settings.group_cap:]
        for model,_ in extras:
            frame.reject(model.ref,'publication_group_limit')
        candidates.extend(packets[:settings.group_cap])
    primary = settings.fields.get('mandatory_group')
    candidates.sort(key=lambda pair: (primary is not None and pair[0].group != primary,
                                      operational_priority(pair[0], frame)))
    delivered = [packet for _, packet in candidates[:frame.demand.limit]]
    delivered = enforce_rechecked_precedence(frame, delivered)
    if len(delivered) < settings.fields.get('minimum_choices',0) or (primary and not any(x['group']==primary for x in delivered)):
        frame.reading_exceptions['coverage_below_publication_minimum'] += 1
    return finalize(frame,settings,delivered)


def enforce_rechecked_precedence(frame, delivered):
    """Keep a fully rechecked order's measured precedence inside the dispatch."""
    orders = {order['exposure']: order['points'] for order in (frame.recheck_samples or {}).get('orders', [])}
    ranks = {item.get('ref'): position for position, item in enumerate(delivered)}
    for points in orders.values():
        refs = [point['ref'] for point in points]
        if not all(ref in ranks for ref in refs):
            continue
        slots = sorted(ranks[ref] for ref in refs)
        for slot, ref in zip(slots, refs):
            ranks[ref] = slot
        rebuilt = sorted(delivered, key=lambda item: ranks.get(item.get('ref'), len(delivered)))
        delivered[:] = rebuilt
    return delivered


def operational_priority(option, frame):
    at = frame.demand.at
    request = frame.demand.telemetry_facts
    return (-(option.telemetry_facts.get('feature_view',{}).get('source') in ('native','legacy')), -option.telemetry_facts.get('calibrated_priority', 0), -option.score, option.ref)


def finalize(frame, proof, delivered):
    frame.scheduled_walks = delivered
    frame.walk_trace['decision'] = 'order-walk_ready' if delivered else 'order-walk_no_action'
    frame.walk_trace['publication'] = proof.ref
    attach_bundle(frame)
    publication_record(frame)


RESULT_KEYS = ('feature_view', 'calibrated_priority', 'itinerary', 'recall', 'criteria', 'source_trace', 'recheck')


def result_record(entry, frame):
    record = entry.deliver(RESULT_KEYS)
    record['walk_stop'] = {'branch': entry.ref, 'reading': entry.telemetry_facts.get('feature_view'), 'visit_at': entry.telemetry_facts.get('itinerary', {}).get('start')}
    return record


KNOWN_CRITERIA = ('minimum_depth', 'max_round_minutes', 'expected_inlet_level', 'max_jitter', 'min_reading_density', 'min_pressure_grade', 'range_reference', 'max_backpressure', 'min_trial_load', 'max_discard', 'min_bypass', 'target_incident_rate', 'min_joint_margin', 'min_tested_valves', 'max_water_loss', 'max_blocked_legs', 'moisture_reference', 'min_stop_priority', 'max_pass_length')

def attach_bundle(frame):
    status = {'missing': [], 'applied': {}, 'active_release_profiles': len(frame.meter_profiles)}
    requested = [field for field in KNOWN_CRITERIA if field in frame.demand.telemetry_facts]
    for field in requested:
        values = [item['criteria'][field] for item in frame.scheduled_walks if field in item.get('criteria', {})]
        if not values:
            status['missing'].append(field)
            continue
        readings = [proof['observed'] for proof in values]
        status['applied'][field] = {'stage': values[0]['stage'], 'min': min(readings), 'max': max(readings),
                                    'coverage': len(values), 'units': values[0]['units']}
    if requested:
        frame.walk_trace['evidence'] = status


def validate_proof(packet, frame):
    walk = packet['walk_stop']
    sample = walk.get('reading')
    if sample:
        if sample['value'] < 0 or sample['version'] <= 0 and frame.meter_profiles:
            return False
        packet['walk_instructions'] = {'visit_at': walk['visit_at'], 'liters_per_hour': sample['value'],
                                       'recheck_meter': sample['source'] not in ('native','legacy')}
    return True


from ..schema import checksum


def publication_record(frame):
    if not frame.scheduled_walks:
        return
    proof = [value['walk_instructions'] for value in frame.scheduled_walks if 'walk_instructions' in value]
    origin = {name: frame.meter_profiles[name] for name in ('return_pipe_terms', 'branch_inventory', 'access_windows', 'walksheet_export') if name in frame.meter_profiles}
    packet = {'records': proof, 'catalogue': origin, 'scope': frame.demand.scope, 'time': frame.demand.at}
    if proof:
        frame.walk_trace['walksheet_export_receipt'] = {'count': len(proof), 'digest': checksum(packet),
                                                         'versions': {key: value['version'] for key, value in origin.items()}}
