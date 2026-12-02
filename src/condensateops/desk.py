from .journal import InspectionLedger
from .schema import ContractError, WalkInquiry, WalkReview, boolean, checksum, encode, instant, integer, key, number, text

from .return_pipe_terms import service as return_pipe_terms
from .branch_inventory import service as branch_inventory
from .telemetry_codec import service as telemetry_codec
from .reading_freshness import service as reading_freshness
from .water_priority import service as water_priority
from .access_windows import service as access_windows
from .walksheet_export import service as walksheet_export

ORDER = (return_pipe_terms, branch_inventory, telemetry_codec, reading_freshness, water_priority, access_windows, walksheet_export)
OPERATORS = {module.STAGE: module for module in ORDER}
LEXICON, INVENTORY, *RULES, DELIVERY = ORDER
PROTECTED = ()


def calibration(db, scope, at):
    """Rechecks from the last week, with the latest result for each branch and any fully rechecked order."""
    points, groups = {}, {}
    for row in InspectionLedger.calibrations(db, scope, at):
        ref, exposure = row['ref'], row['exposure']
        earlier = points.get(ref)
        if earlier is None or row['observed_at'] > earlier['observed_at']:
            points[ref] = dict(row)
        groups.setdefault(exposure, set()).add(ref)
    orders = []
    for exposure, refs in sorted(groups.items()):
        members = [points[ref] for ref in sorted(refs)]
        if len(members) != 2 or round(members[0]['urgency'], 9) == round(members[1]['urgency'], 9):
            continue
        orders.append({'exposure': exposure, 'points': [
            {'ref': point['ref'], 'urgency': point['urgency'], 'observed_at': point['observed_at']}
            for point in sorted(members, key=lambda point: (-point['urgency'], point['ref']))]})
    return {'points': {ref: {'urgency': point['urgency'], 'observed_at': point['observed_at'],
                             'exposure': point['exposure']} for ref, point in points.items()},
            'orders': orders}


def parse_operations(raw):
    commands = raw.get('operations', {})
    if not isinstance(commands, dict) or set(commands) - OPERATORS.keys():
        raise ContractError('unknown_stage', 'operation keys must identify known stages')
    for stage, items in commands.items():
        if not isinstance(items, list) or len(items) > 1000:
            raise ContractError('invalid_patch', stage)
    return commands


def parse_blocks(raw):
    items = raw.get('withdrawals', {})
    if not isinstance(items, dict) or len(items) > 1000:
        raise ContractError('invalid_withdrawals', 'withdrawals must be keyed by reference')
    return {key(ref, 'reference'): boolean(block, ref) for ref, block in items.items()}


def parse_release(raw):
    unexpected = raw.keys() - {'command', 'expected', 'reason', 'operations', 'withdrawals', 'restore'}
    if unexpected:
        raise ContractError('unknown_release_field', min(unexpected))
    identifier = key(raw.get('command'), 'command')
    expected = integer(raw.get('expected'), 'expected', 0, 2**63 - 1)
    restore = raw.get('restore')
    if restore is not None:
        restore = integer(restore, 'restore', 0, 2**63 - 1)
    return identifier, expected, text(raw.get('reason'), 'reason'), restore


RECHECK_FIELDS = {'ref': 'ref', 'point': 'ref', 'branch': 'ref',
                  'observed_at': 'observed_at', 'completed_at': 'observed_at',
                  'urgency': 'urgency', 'priority': 'urgency', 'severity': 'urgency', 'score': 'urgency'}
RECHECK_REQUIRED = ('ref', 'observed_at', 'urgency')


def parse_recheck(raw):
    if not isinstance(raw, dict):
        raise ContractError('invalid_recheck', 'each recheck must be an object')
    fields = {}
    for name, value in raw.items():
        canonical = RECHECK_FIELDS.get(name)
        if canonical is None:
            raise ContractError('unknown_recheck_field', name)
        if canonical in fields:
            raise ContractError('duplicate_recheck_field', canonical)
        fields[canonical] = value
    for name in RECHECK_REQUIRED:
        if name not in fields:
            raise ContractError('missing_recheck_field', name)
    return key(fields['ref'], 'ref'), instant(fields['observed_at'], 'observed_at'), \
        number(fields['urgency'], 'urgency', 0, 10)


def parse_feedback(raw, actor=None):
    unknown = raw.keys() - {'exposure', 'rechecks', 'recheck', 'actor'} - RECHECK_FIELDS.keys()
    if unknown:
        raise ContractError('unknown_feedback_field', min(unknown))
    if 'actor' in raw and actor is not None and raw['actor'] != actor:
        raise ContractError('actor_mismatch', 'the request actor is determined by the gateway')
    exposure = integer(raw.get('exposure'), 'exposure', 1, 2**63 - 1)
    flat = {name for name in raw if name in RECHECK_FIELDS}
    if 'rechecks' in raw or 'recheck' in raw:
        if flat:
            raise ContractError('mixed_recheck_shape', 'submit either a list or one flat recheck')
        listed = raw.get('rechecks', [raw.get('recheck')])
        if not isinstance(listed, list) or not 0 < len(listed) <= 50:
            raise ContractError('invalid_rechecks', 'supply one or more recheck objects')
    elif flat:
        listed = [{name: raw[name] for name in flat}]
    else:
        raise ContractError('invalid_rechecks', 'no recheck submitted')
    return exposure, [parse_recheck(item) for item in listed]


class CondensateDesk:
    def __init__(self, filename):
        self.journal = InspectionLedger(filename)

    def publish(self, request):
        command_id, expected_head, reason, restore_to = parse_release(request)
        edits, withdrawn = parse_operations(request), parse_blocks(request)
        if restore_to is not None and (edits or withdrawn):
            raise ContractError('mixed_restore', 'restore and editable records require separate releases')
        stamp = checksum(request)
        with self.journal.transaction(change=True) as db:
            earlier = self.journal.load_replay(db, command_id, stamp)
            if earlier:
                return dict(earlier, replayed=True)
            latest = self.journal.head(db)
            if latest != expected_head:
                raise ContractError('revision_conflict', f'{expected_head} != {latest}')
            snapshot = self.journal.read_profiles(db, latest)
            if restore_to is not None:
                target = self.restoration(db, restore_to, snapshot)
            else:
                target = snapshot.copy()
            update = self.apply_edits(db, edits, snapshot, target, latest + 1)
            audited, failures, pointers = update
            proposed = audited or withdrawn or restore_to is not None
            if proposed:
                destination = latest + 1
                self.journal.commit_release(db,destination,latest,restore_to,reason,pointers,withdrawn)
            else:
                destination = latest
            answer = {'parent':latest,'revision':destination,'restored_from':restore_to,'profiles':pointers,
                      'changes':audited,'rejected':failures,'withdrawal_changes':len(withdrawn),'replayed':False}
            db.execute('INSERT INTO commands(command_id,digest,receipt) VALUES (?,?,?)', (command_id,stamp,encode(answer)))
            return answer

    def restoration(self, db, revision, live):
        known = db.execute('SELECT EXISTS(SELECT 1 FROM releases WHERE revision=?)',[revision]).fetchone()[0]
        if not known:
            raise ContractError('unknown_release', str(revision))
        original = self.journal.read_profiles(db,revision)
        for stage in set(live).intersection(PROTECTED):
            original[stage] = live[stage]
        return original

    def apply_edits(self, db, commands, established, target, new_version):
        accepted, rejections = {}, {}
        pointers = {label:value[0] for label,value in target.items()}
        for label, actions in sorted(commands.items()):
            handler = OPERATORS[label]
            profile, proof, original = established.get(label, (0, '', []))
            replacement, rejected = handler.apply_patch(original, actions, new_version)
            if rejected:
                rejections[label] = rejected
            if original == replacement:
                continue
            rows_to_index = INVENTORY.index_rows if handler is INVENTORY else None
            self.journal.build_profile(db,label,new_version,(profile,original),replacement,rows_to_index)
            pointers[label] = new_version
            accepted[label] = dict(before=len(original),after=len(replacement))
        return accepted, rejections, pointers

    def lookup(self, raw, actor=None):
        demand = WalkInquiry.parse(raw, actor)
        with self.journal.transaction(change=True) as db:
            revision = self.journal.head(db)
            source = self.journal.read_profiles(db, revision)
            frame = WalkReview(demand, previous_round=self.journal.remembered(db, demand),
                          withdrawn=self.journal.withdrawal_refs(db),
                          recheck_samples=calibration(db, demand.scope, demand.at))

            for module in ORDER:
                profile, digest, rows = source.get(module.STAGE, (0, '', []))
                frame.meter_profiles[module.STAGE] = {'version': profile, 'digest': digest[:16]}
                if module is INVENTORY:
                    frame.indexed = self.journal.find_refs(db, module.STAGE, profile, frame.branch_terms)
                module.evaluate(frame, rows)
            exposure = self.journal.record_lookup(db, demand, revision, frame.walk_trace.get('remember'),
                                                  len(frame.scheduled_walks), frame.walk_trace.pop('allocation', None))
            self.journal.record_dispatch(db, exposure,
                                         [item['ref'] for item in frame.scheduled_walks if item.get('ref')])
        for private_field in ('remember',):
            frame.walk_trace.pop(private_field, None)
        return {'revision': revision, 'request': exposure, 'profiles': frame.meter_profiles, 'result': frame.scheduled_walks,
                'context': frame.walk_trace, 'reasons': dict(sorted(frame.reading_exceptions.items()))}

    def feedback(self, raw, actor=None):
        exposure, submitted = parse_feedback(raw, actor)
        with self.journal.transaction(change=True) as db:
            if not db.execute('SELECT EXISTS(SELECT 1 FROM lookups WHERE id=?)', [exposure]).fetchone()[0]:
                raise ContractError('unknown_exposure', str(exposure))
            dispatched = set(self.journal.dispatched(db, exposure))
            if not dispatched:
                raise ContractError('exposure_not_dispatched', 'this lookup recommended no walk points')
            incoming, recorded, late = {}, [], []
            for reference, observed_at, urgency in submitted:
                if reference not in dispatched:
                    raise ContractError('undispatched_point', reference)
                candidate = {'ref': reference, 'observed_at': observed_at, 'urgency': urgency,
                             'submitted_by': actor or 'operator'}
                previous = incoming.get(reference)
                if previous is None or observed_at >= previous['observed_at']:
                    incoming[reference] = candidate
            for reference, candidate in sorted(incoming.items()):
                held = self.journal.recheck(db, exposure, reference)
                if held is not None and candidate['observed_at'] < held['observed_at']:
                    late.append({'ref': reference,
                                 'kept': {name: held[name] for name in ('observed_at', 'urgency', 'submitted_by')},
                                 'submitted': {name: candidate[name] for name in ('observed_at', 'urgency', 'submitted_by')}})
                    continue
                self.journal.record_recheck(db, exposure, reference, candidate['observed_at'],
                                            candidate['urgency'], candidate['submitted_by'])
                recorded.append({name: candidate[name] for name in ('observed_at', 'urgency', 'submitted_by')}
                                | {'ref': reference})
            answer = {'exposure': exposure, 'recorded': recorded, 'late': late,
                      'pending': sorted(dispatched - set(incoming))}
            stamp = checksum({'exposure': exposure, 'rechecks': incoming, 'actor': actor})
            receipt_id = f'exposure-{exposure}:{stamp[:16]}'
            earlier = self.journal.load_replay(db, receipt_id, stamp)
            if earlier is not None:
                return dict(earlier, replayed=True)
            db.execute('INSERT INTO commands(command_id,digest,receipt) VALUES (?,?,?)',
                       (receipt_id, stamp, encode(answer)))
            return answer

    def status(self):
        with self.journal.transaction() as db:
            parent = self.journal.head(db)
            current = self.journal.read_profiles(db, parent)
            history = [dict(row) for row in db.execute('SELECT * FROM releases ORDER BY revision DESC LIMIT 15')]
            return {'revision': parent, 'history': history,
                    'withdrawn': sorted(self.journal.withdrawal_refs(db)),
                    'profiles': {stage: {'version': ver, 'rows': len(rows), 'digest': digest[:16]}
                                 for stage, (ver, digest, rows) in current.items()}}
