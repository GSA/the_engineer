import copy
import json
from pathlib import Path
import tempfile
import unittest

from engineer_context.collect import collect_with_clients
from engineer_context.config import parse_task
from engineer_context.librarian import ProviderError
from engineer_context.revalidate import reread_plan, revalidate_with_clients
from engineer_context.upstream import (
    ack_upstream_changes,
    apply_kata_notifications,
    check_upstream_changes,
)
from test_context_collect import BUSINESS, CONFIG, BusinessClient
from test_context_config import TASK


def make_change_event(
    seq,
    *,
    upstream_key='a' * 24,
    upstream_id='PROJ-101',
    locator='https://jira.example.invalid/browse/PROJ-101',
    previous_receipt_id=None,
    receipt_id='rcpt-' + '1' * 24,
    upstream_version='1',
    classification='initial',
    changed_fields=None,
    changed_sections=None,
):
    return {
        'schema': 'collector.change/v1',
        'seq': seq,
        'observed_at': f'2026-12-09T00:0{seq}:00Z',
        'upstream_key': upstream_key,
        'origin': {
            'connector': 'jira',
            'kind': 'api-object',
            'system': 'jira',
            'instance': 'https://jira.example.invalid',
            'upstream_id': upstream_id,
            'locator': locator,
        },
        'previous_receipt_id': previous_receipt_id,
        'receipt_id': receipt_id,
        'upstream_version': upstream_version,
        'classification': classification,
        'changed_fields': list(changed_fields or []),
        'changed_sections': list(changed_sections or []),
    }


class VersionedLibrarian(BusinessClient):
    """Simulates Librarian across v1 (D2) -> trivial v2 (still D2) -> material v3 (D3 superseding D2)."""

    def __init__(self, active_receipt='D2'):
        super().__init__(False)
        self.active_receipt = active_receipt
        self.d2_locator = 'data/extractions/.local/D2/' + 'a' * 64 + '/extraction.json#overview'
        self.d3_locator = 'data/extractions/.local/D3/' + 'b' * 64 + '/extraction.json#overview'

    async def get(self, locator):
        if self.active_receipt == 'D2' and locator == self.d2_locator:
            res = copy.deepcopy(BUSINESS)
            res['pieces'][0].update(
                locator=self.d2_locator,
                path=self.d2_locator.partition('#')[0],
                source_hash='a' * 64,
                text='Initial v1 acceptance criteria.',
            )
            return res
        if self.active_receipt == 'D3':
            if locator == self.d2_locator:
                raise ProviderError(
                    'superseded',
                    f'qualified business evidence superseded by D3 ({self.d3_locator})',
                    details={
                        'superseded_by_receipt': 'D3',
                        'reread_locators': [self.d3_locator],
                        'published_at': '2026-12-09T00:03:00Z',
                    },
                )
            if locator == self.d3_locator:
                res = copy.deepcopy(BUSINESS)
                res['pieces'][0].update(
                    locator=self.d3_locator,
                    path=self.d3_locator.partition('#')[0],
                    source_hash='b' * 64,
                    text='Material v3 updated acceptance criteria.',
                )
                return res
        raise ProviderError('missing', 'qualified business evidence unavailable')


class UpstreamStalenessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bucket = self.root / 'bucket'
        (self.bucket / 'index').mkdir(parents=True, mode=0o700)
        (self.bucket / 'state' / 'consumers').mkdir(parents=True, mode=0o700)

    def write_changes(self, events):
        path = self.bucket / 'index' / 'changes.jsonl'
        lines = [json.dumps(ev, sort_keys=True, separators=(',', ':')) + '\n' for ev in events]
        path.write_text(''.join(lines), encoding='utf-8')
        path.chmod(0o600)
        return path

    async def test_e2e_v1_collect_to_trivial_v2_to_material_v3_and_reread_collect(self):
        rcpt_v1 = 'rcpt-' + '1' * 24
        rcpt_v2 = 'rcpt-' + '2' * 24
        rcpt_v3 = 'rcpt-' + '3' * 24
        librarian = VersionedLibrarian(active_receipt='D2')

        # 1. v1 collect -> ready
        ev_v1 = make_change_event(1, receipt_id=rcpt_v1, upstream_version='1', classification='initial')
        self.write_changes([ev_v1])
        task_record = {
            'uid': TASK['issue_uid'],
            'short_id': 'yqr1',
            'qualified_id': 'the_engineer#yqr1',
            'project_uid': TASK['project_uid'],
            'status': 'open',
            'metadata': {
                'jira.key': 'PROJ-101',
                'jira.upstream_version': '1',
                'collector.receipt_id': rcpt_v1,
            },
        }
        req_v1 = {
            'task': TASK.copy(),
            'business': [{'locator': librarian.d2_locator, 'required': True}],
        }
        packet_v1 = await collect_with_clients(CONFIG, req_v1, librarian)
        self.assertEqual(packet_v1['readiness'], 'ready')

        # Initial v1 matches the task's current receipt, so nothing needs reread; ack seq 1.
        initial_check = check_upstream_changes(
            bucket_path=self.bucket,
            consumer='engineer',
            tasks=[task_record],
            packets=[packet_v1],
        )
        self.assertEqual(initial_check['status'], 'ready')
        self.assertEqual(initial_check['affected_tasks'], [])
        self.assertEqual(initial_check['affected_packets'], [])
        ack_upstream_changes(self.bucket, consumer='engineer', seq=1)

        # 2. Trivial v2 -> zero packet churn, stays ready
        ev_v2 = make_change_event(
            2,
            previous_receipt_id=rcpt_v1,
            receipt_id=rcpt_v2,
            upstream_version='2',
            classification='trivial',
            changed_fields=['Rank'],
        )
        self.write_changes([ev_v1, ev_v2])
        trivial_check = check_upstream_changes(
            bucket_path=self.bucket,
            consumer='engineer',
            tasks=[task_record],
            packets=[packet_v1],
        )
        self.assertEqual(trivial_check['status'], 'ready')
        self.assertEqual(trivial_check['affected_tasks'], [])
        self.assertEqual(trivial_check['affected_packets'], [])
        val_v2 = await revalidate_with_clients(CONFIG, packet_v1, parse_task(TASK), librarian)
        self.assertEqual(val_v2['readiness'], 'ready')

        # 3. Material v3 -> flags needs-reread with D_new locator (chaining v1 -> v2 -> v3)
        ev_v3 = make_change_event(
            3,
            previous_receipt_id=rcpt_v2,
            receipt_id=rcpt_v3,
            upstream_version='3',
            classification='material',
            changed_fields=['description', 'acceptance'],
            changed_sections=['overview'],
        )
        self.write_changes([ev_v1, ev_v2, ev_v3])
        librarian.active_receipt = 'D3'

        val_v3 = await revalidate_with_clients(CONFIG, packet_v1, parse_task(TASK), librarian)
        self.assertEqual(val_v3['readiness'], 'blocked')
        self.assertEqual(val_v3['checks'][0]['status'], 'superseded')
        self.assertEqual(val_v3['checks'][0]['superseded_by_receipt'], 'D3')
        self.assertEqual(val_v3['checks'][0]['reread_locators'], [librarian.d3_locator])

        material_check = check_upstream_changes(
            bucket_path=self.bucket,
            consumer='engineer',
            tasks=[task_record],
            packets=[packet_v1],
            revalidations=[val_v3],
        )
        self.assertEqual(material_check['schema'], 'engineer.upstream-staleness/v1')
        self.assertEqual(material_check['status'], 'needs-reread')
        self.assertEqual(len(material_check['affected_tasks']), 1)
        affected_task = material_check['affected_tasks'][0]
        self.assertEqual(affected_task['ref'], 'the_engineer#yqr1')
        self.assertEqual(affected_task['status'], 'needs-reread')
        self.assertEqual(affected_task['previous_receipt_id'], rcpt_v1)
        self.assertEqual(affected_task['latest_receipt_id'], rcpt_v3)
        self.assertEqual(affected_task['latest_upstream_version'], '3')
        self.assertEqual(affected_task['changed_fields'], ['description', 'acceptance'])
        self.assertEqual(affected_task['reread_locators'], [librarian.d3_locator])

        self.assertEqual(len(material_check['affected_packets']), 1)
        affected_pkt = material_check['affected_packets'][0]
        self.assertEqual(affected_pkt['packet_digest'], packet_v1['digest'])
        self.assertEqual(affected_pkt['status'], 'needs-reread')
        self.assertEqual(affected_pkt['superseded_by_receipt'], 'D3')
        self.assertEqual(affected_pkt['reread_locators'], [librarian.d3_locator])
        self.assertEqual(
            affected_pkt['collect_request']['business'],
            [{'locator': librarian.d3_locator, 'required': True}],
        )

        # 4. Reread collect -> ready
        plan = reread_plan(packet_v1, val_v3, max_locators=CONFIG.limits.max_business_locators)
        self.assertEqual(plan['collect_request'], affected_pkt['collect_request'])
        packet_v3 = await collect_with_clients(CONFIG, plan['collect_request'], librarian)
        self.assertEqual(packet_v3['readiness'], 'ready')
        self.assertIn('Material v3 updated acceptance criteria.', packet_v3['business'][0]['response']['pieces'][0]['text'])
        val_after = await revalidate_with_clients(CONFIG, packet_v3, parse_task(TASK), librarian)
        self.assertEqual(val_after['readiness'], 'ready')

        # Update task metadata and ack seq 3 -> upstream check is ready again
        task_record['metadata']['collector.receipt_id'] = rcpt_v3
        task_record['metadata']['jira.upstream_version'] = '3'
        ack_upstream_changes(self.bucket, consumer='engineer', seq=3)
        post_reread_check = check_upstream_changes(
            bucket_path=self.bucket,
            consumer='engineer',
            tasks=[task_record],
            packets=[packet_v3],
        )
        self.assertEqual(post_reread_check['status'], 'ready')
        self.assertEqual(post_reread_check['affected_tasks'], [])
        self.assertEqual(post_reread_check['affected_packets'], [])

    def test_consumer_cursor_validation_and_bounds(self):
        rcpt_v1 = 'rcpt-' + '1' * 24
        self.write_changes([make_change_event(1, receipt_id=rcpt_v1, classification='initial')])
        with self.assertRaises(ValueError):
            ack_upstream_changes(self.bucket, consumer='../bad', seq=1)
        with self.assertRaises(ValueError):
            ack_upstream_changes(self.bucket, consumer='engineer', seq=2)
        with self.assertRaises(ValueError):
            ack_upstream_changes(self.bucket, consumer='engineer', seq=-1)
        state = ack_upstream_changes(self.bucket, consumer='engineer', seq=1)
        self.assertEqual(state['acked_seq'], 1)
        # Re-acking lower seq does not regress acked_seq
        state2 = ack_upstream_changes(self.bucket, consumer='engineer', seq=0)
        self.assertEqual(state2['acked_seq'], 1)

    def test_apply_kata_notifications_records_metadata_commands(self):
        rcpt_v1 = 'rcpt-' + '1' * 24
        rcpt_v2 = 'rcpt-' + '2' * 24
        ev_v1 = make_change_event(1, receipt_id=rcpt_v1, upstream_version='1', classification='initial')
        ev_v2 = make_change_event(
            2,
            previous_receipt_id=rcpt_v1,
            receipt_id=rcpt_v2,
            upstream_version='2',
            classification='material',
            changed_fields=['summary'],
        )
        task_record = {
            'uid': TASK['issue_uid'],
            'short_id': 'yqr1',
            'qualified_id': 'the_engineer#yqr1',
            'project_uid': TASK['project_uid'],
            'status': 'open',
            'metadata': {'jira.key': 'PROJ-101', 'collector.receipt_id': rcpt_v1},
        }
        report = check_upstream_changes(
            changes=[ev_v1, ev_v2],
            tasks=[task_record],
            locator_map={rcpt_v2: {'superseded_by_receipt': 'D3', 'reread_locators': ['D3/extraction.json#s1']}},
        )
        self.assertEqual(report['status'], 'needs-reread')
        executed = []
        applied = apply_kata_notifications(report, runner=lambda argv: executed.append(argv))
        self.assertEqual(len(applied), 1)
        self.assertTrue(any('context.status' in cmd and 'needs-reread' in cmd for cmd in executed))
        self.assertTrue(any('context.latest_receipt_id' in cmd and rcpt_v2 in cmd for cmd in executed))

    async def test_trivial_v4_after_material_v3_does_not_flag_task_already_at_v3_and_preserves_other_locators(self):
        rcpt_v1 = 'rcpt-' + '1' * 24
        rcpt_v3 = 'rcpt-' + '3' * 24
        rcpt_v4 = 'rcpt-' + '4' * 24
        ev_v1 = make_change_event(1, receipt_id=rcpt_v1, upstream_version='1', classification='initial')
        ev_v3 = make_change_event(2, previous_receipt_id=rcpt_v1, receipt_id=rcpt_v3,
                                  upstream_version='3', classification='material', changed_fields=['description'])
        ev_v4 = make_change_event(3, previous_receipt_id=rcpt_v3, receipt_id=rcpt_v4,
                                  upstream_version='4', classification='trivial', changed_fields=['Rank'])

        # Task already refreshed to v3 (rcpt_v3) must not be flagged when trivial v4 arrives
        task_at_v3 = {
            'uid': TASK['issue_uid'],
            'short_id': 'yqr1',
            'qualified_id': 'the_engineer#yqr1',
            'status': 'open',
            'metadata': {'jira.key': 'PROJ-101', 'collector.receipt_id': rcpt_v3, 'jira.upstream_version': '3'},
        }
        report_v3 = check_upstream_changes(changes=[ev_v1, ev_v3, ev_v4], tasks=[task_at_v3])
        self.assertEqual(report_v3['status'], 'ready')
        self.assertEqual(report_v3['affected_tasks'], [])

        # Multi-locator packet on task still at v1 replaces only the superseded D2 locator via locator_map
        task_at_v1 = copy.deepcopy(task_at_v3)
        task_at_v1['metadata']['collector.receipt_id'] = rcpt_v1
        task_at_v1['metadata']['jira.upstream_version'] = '1'
        d2_loc = 'data/extractions/.local/D2/' + 'a' * 64 + '/extraction.json#overview'
        d3_loc = 'data/extractions/.local/D3/' + 'b' * 64 + '/extraction.json#overview'
        req = {
            'task': TASK.copy(),
            'business': [
                {'locator': d2_loc, 'required': True},
                {'locator': 'documents/guide.md#intro', 'required': False},
            ],
        }
        pkt = await collect_with_clients(CONFIG, req, BusinessClient())
        report_v1 = check_upstream_changes(
            changes=[ev_v1, ev_v3, ev_v4],
            tasks=[task_at_v1],
            packets=[pkt],
            locator_map={'D2': {'superseded_by_receipt': 'D3', 'reread_locators': [d3_loc]}},
        )
        self.assertEqual(report_v1['status'], 'needs-reread')
        self.assertEqual(report_v1['affected_tasks'][0]['reread_locators'], [d3_loc])
        self.assertEqual(report_v1['affected_packets'][0]['collect_request']['business'], [
            {'locator': d3_loc, 'required': True},
            {'locator': 'documents/guide.md#intro', 'required': False},
        ])

    async def test_multiple_affected_scopes_and_overlapping_issue_keys_and_refreshed_packet_guards(self):
        rcpt_a1 = 'rcpt-' + 'a' * 24
        rcpt_a2 = 'rcpt-' + 'b' * 24
        rcpt_b1 = 'rcpt-' + 'c' * 24
        rcpt_b2 = 'rcpt-' + 'd' * 24
        rcpt_other = 'rcpt-' + 'e' * 24

        # 1. Two scopes affected by two upstream items, with replacements keyed by upstream_id
        ev_a = make_change_event(
            1, upstream_key='1' * 24, upstream_id='PROJ-10',
            locator='https://jira.example.invalid/browse/PROJ-10',
            previous_receipt_id=rcpt_a1, receipt_id=rcpt_a2,
            upstream_version='2', classification='material', changed_fields=['summary'],
        )
        ev_b = make_change_event(
            2, upstream_key='2' * 24, upstream_id='PROJ-20',
            locator='https://jira.example.invalid/browse/PROJ-20',
            previous_receipt_id=rcpt_b1, receipt_id=rcpt_b2,
            upstream_version='2', classification='material', changed_fields=['description'],
        )
        pkt_two = await collect_with_clients(
            CONFIG,
            {
                'task': TASK.copy(),
                'business': [
                    {'locator': 'https://jira.example.invalid/browse/PROJ-10', 'required': False},
                    {'locator': 'https://jira.example.invalid/browse/PROJ-20', 'required': True},
                    {'locator': 'https://jira.example.invalid/browse/PROJ-101', 'required': True},
                ],
            },
            BusinessClient(),
        )
        rep_two = check_upstream_changes(
            changes=[ev_a, ev_b],
            packets=[pkt_two],
            locator_map={
                'PROJ-10': {'superseded_by_receipt': 'D10', 'reread_locators': ['D10/extraction.json#s1']},
                'PROJ-20': {'superseded_by_receipt': 'D20', 'reread_locators': ['D20/extraction.json#s2']},
            },
        )
        self.assertEqual(rep_two['status'], 'needs-reread')
        # Both PROJ-10 and PROJ-20 are replaced; PROJ-101 is NOT matched by substring 'PROJ-10'!
        self.assertEqual(
            rep_two['affected_packets'][0]['collect_request']['business'],
            [
                {'locator': 'D10/extraction.json#s1', 'required': False},
                {'locator': 'D20/extraction.json#s2', 'required': True},
                {'locator': 'https://jira.example.invalid/browse/PROJ-101', 'required': True},
            ],
        )

        # 2. Direct locator_map hint does not falsely attach an unrelated Collector update
        ev_unrelated = make_change_event(
            1, upstream_key='9' * 24, upstream_id='OTHER-999',
            locator='https://jira.example.invalid/browse/OTHER-999',
            previous_receipt_id=rcpt_a1, receipt_id=rcpt_other,
            upstream_version='2', classification='material', changed_fields=['unrelated_field'],
        )
        pkt_direct = await collect_with_clients(
            CONFIG,
            {'task': TASK.copy(), 'business': [{'locator': 'data/extractions/.local/D2/' + 'a' * 64 + '/extraction.json#s1', 'required': True}]},
            BusinessClient(),
        )
        rep_direct = check_upstream_changes(
            changes=[ev_unrelated],
            packets=[pkt_direct],
            locator_map={'D2': {'superseded_by_receipt': 'D3', 'reread_locators': ['D3/extraction.json#s1']}},
        )
        self.assertEqual(rep_direct['status'], 'needs-reread')
        self.assertNotIn('upstream_id', rep_direct['affected_packets'][0])
        self.assertNotIn('latest_receipt_id', rep_direct['affected_packets'][0])

        # 3. Refreshed packet with unchanged revalidation or already-updated task is not falsely marked stale
        pkt_origin = await collect_with_clients(
            CONFIG,
            {'task': TASK.copy(), 'business': [{'locator': 'https://jira.example.invalid/browse/PROJ-10', 'required': True}]},
            BusinessClient(),
        )
        val_unchanged = await revalidate_with_clients(CONFIG, pkt_origin, parse_task(TASK), BusinessClient())
        task_already_updated = {
            'uid': TASK['issue_uid'],
            'short_id': 'yqr1',
            'qualified_id': 'the_engineer#yqr1',
            'status': 'open',
            'metadata': {'jira.key': 'PROJ-10', 'collector.receipt_id': rcpt_a2, 'jira.upstream_version': '2'},
        }
        rep_fresh = check_upstream_changes(
            changes=[ev_a],
            tasks=[task_already_updated],
            packets=[pkt_origin],
            revalidations=[val_unchanged],
        )
        self.assertEqual(rep_fresh['status'], 'ready')
        self.assertEqual(rep_fresh['affected_tasks'], [])
        self.assertEqual(rep_fresh['affected_packets'], [])

    def test_symlink_and_malformed_events_are_refused(self):
        link = self.root / 'symlink-bucket'
        link.symlink_to(self.bucket, target_is_directory=True)
        with self.assertRaises(ValueError):
            check_upstream_changes(bucket_path=link)
        with self.assertRaises(ValueError):
            check_upstream_changes(changes=[{'schema': 'wrong'}])
