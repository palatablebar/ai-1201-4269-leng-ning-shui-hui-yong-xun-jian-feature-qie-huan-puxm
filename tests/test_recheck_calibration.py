import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from condensateops.cli import SAMPLES
from condensateops.desk import CondensateDesk
from condensateops.schema import ContractError, WalkInquiry, MeterStop, WalkReview
from condensateops.walksheet_export import service as publication


SAMPLE = json.loads(SAMPLES.read_text(encoding='utf-8'))
CLOCK = SAMPLE['demand']['at']


def incoming(**request):
    return WalkReview(WalkInquiry.parse(SAMPLE['demand'] | request))


def ready(samples=None):
    frame = incoming()
    frame.recheck_samples = samples or {}
    frame.walk_candidates['option'] = MeterStop('option', '候选点', 'north',
                                                 {'calibrated_priority': .7, 'feature_view': {'source': 'native'}}
                                                 ).vote('match', 1.)
    return frame


class TestReasoning(TestCase):
    def test_partial_receipt_does_not_override_measured_drift(self):
        # A lone early receipt is not representative; blend it with the calibrated drift.
        frame = ready({'points': {'option': {'urgency': 9., 'observed_at': 20004, 'exposure': 7}},
                       'orders': []})
        publication.calibrate(frame)
        applied = frame.walk_candidates['option'].telemetry_facts['calibrated_priority']
        self.assertEqual(frame.walk_candidates['option'].telemetry_facts['recheck']['source'], 'partial_receipt')
        self.assertAlmostEqual(applied, .35 * .9 + .65 * .7, places=6)

    def test_complete_order_is_authoritative(self):
        sample = {'points': {'option': {'urgency': 3., 'observed_at': 20004, 'exposure': 7},
                             'other': {'urgency': 9., 'observed_at': 20006, 'exposure': 7}},
                  'orders': [{'exposure': 7, 'points': [{'ref': 'other', 'urgency': 9., 'observed_at': 20006},
                                                        {'ref': 'option', 'urgency': 3., 'observed_at': 20004}]}]}
        frame = ready(sample)
        frame.walk_candidates['other'] = MeterStop('other', '另一点', 'north',
                                                   {'calibrated_priority': .8, 'feature_view': {'source': 'native'}}
                                                   ).vote('match', 2.)
        publication.calibrate(frame)
        self.assertEqual(frame.walk_candidates['option'].telemetry_facts['calibrated_priority'], .3)
        self.assertEqual(frame.walk_trace['calibration']['points']['option']['source'], 'complete_order')

    def test_next_shift_dispatch_keeps_rechecked_precedence(self):
        # Both points of one order were rechecked and carry a clear order; next shift can
        # dispatch both, so the later decision follows the measured precedence.
        sample = SAMPLE['nextshift']
        with TemporaryDirectory() as home:
            desk = CondensateDesk(Path(home) / 'ledger.sqlite')
            desk.publish(SAMPLE['seed'])
            first = desk.lookup(SAMPLE['demand'])
            desk.feedback(SAMPLE['feedback'] | {'exposure': first['request']})
            line = desk.lookup(sample)
        delivered = [item['ref'] for item in line['result']]
        self.assertEqual(delivered[:2], ['replacement-a', 'replacement-b'])
        context = line['context']['calibration']
        self.assertEqual(context['points']['replacement-a']['source'], 'complete_order')
        self.assertGreater(context['points']['replacement-a']['urgency'],
                           context['points']['replacement-b']['urgency'])


class TestLedger(TestCase):
    def setUp(self):
        self.home = TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.desk = CondensateDesk(Path(self.home.name) / 'ledger.sqlite')
        self.desk.publish(SAMPLE['seed'])
        self.line = self.desk.lookup(SAMPLE['demand'])

    def submit(self, **recheck):
        return self.desk.feedback({'exposure': self.line['request'], **recheck})

    def test_undispatched_point_cannot_report(self):
        with self.assertRaises(ContractError) as seen:
            self.desk.feedback({'exposure': self.line['request'], 'ref': 'replacement-d',
                                'observed_at': 20001, 'urgency': 1.})
        self.assertEqual(seen.exception.code, 'undispatched_point')
        other = self.desk.lookup({'query': 'unrecognized phrase for this desk', 'scope': 'unknown-desk', 'at': CLOCK,
                                  'actor': 'operator', 'limit': 5, 'facts': {}})
        self.assertEqual(other['result'], [])
        with self.assertRaises(ContractError) as seen:
            self.desk.feedback({'exposure': other['request'], 'ref': 'option',
                                'observed_at': 20001, 'urgency': 1.})
        self.assertEqual(seen.exception.code, 'exposure_not_dispatched')

    def test_correction_wins_over_late_old_record(self):
        self.submit(ref='replacement-a', observed_at=20004, urgency=9.)
        answer = self.submit(ref='replacement-a', observed_at=20000, urgency=1.)
        self.assertEqual(answer['recorded'], [])
        self.assertEqual(len(answer['late']), 1)
        self.assertEqual(answer['late'][0]['kept']['urgency'], 9.)
        later = self.desk.feedback({'exposure': self.line['request'], 'ref': 'replacement-a',
                                    'observed_at': 20007, 'urgency': 4.})
        self.assertTrue(later['recorded'])
        self.assertEqual(later['recorded'][0]['urgency'], 4.)
        with self.desk.journal.transaction() as db:
            held = db.execute('SELECT observed_at, urgency FROM rechecks WHERE exposure=? AND ref=?',
                              [self.line['request'], 'replacement-a']).fetchone()
        self.assertEqual(tuple(held), (20007, 4.))

    def test_recheck_clock_does_not_leak_future(self):
        self.submit(ref='replacement-a', observed_at=20004, urgency=9.)
        earlier = self.desk.lookup(SAMPLE['demand'])
        self.assertNotIn('calibration', earlier['context'])
        self.assertEqual([item['ref'] for item in earlier['result']], ['replacement-a', 'replacement-b'])

    def test_replay_is_stable(self):
        body = {'exposure': self.line['request'], 'ref': 'replacement-a', 'observed_at': 20004, 'urgency': 9.}
        first = self.desk.feedback(body)
        again = self.desk.feedback(body)
        self.assertTrue(again['replayed'])
        self.assertEqual(first['recorded'], again['recorded'])

    def test_second_shift_can_be_sorted_on_the_complete_order(self):
        # Rechecked points are dispatched early, then both measured urgencies are in.
        # The next shift's order must follow the measurement, not the raw retrieval score.
        self.submit(ref='replacement-a', observed_at=20004, urgency=5.)
        self.submit(ref='replacement-b', observed_at=20006, urgency=9.)
        line = self.desk.lookup(SAMPLE['nextshift'])
        self.assertEqual([item['ref'] for item in line['result']][:2], ['replacement-b', 'replacement-a'])
