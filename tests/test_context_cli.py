from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from engineer_context.cli import main
from engineer_context.packet import seal_packet
from test_context_config import TASK, config_value
from test_context_packet import packet_value

class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'packet.json'

    def test_cli_blocked_exit_is_distinct_from_invalid(self):
        value=packet_value(); value['readiness']='blocked'; self.path.write_text(json.dumps(seal_packet(value)))
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(main(['report','--packet',str(self.path)]),2)
            self.path.write_text('{}')
            self.assertEqual(main(['report','--packet',str(self.path)]),1)

    def test_report_uses_the_configured_budget_for_large_packets(self):
        value=packet_value()
        value['business'][0]['response']['pieces'][0]['text']='x'*1200000
        self.path.write_text(json.dumps(seal_packet(value)))
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(main(['report','--packet',str(self.path)]),1)
            self.assertEqual(main(['report','--packet',str(self.path),'--max-bytes','2000000']),0)

    def test_retired_code_scope_is_invalid_input_not_a_traceback(self):
        config=self.path.parent/'config.json'; request=self.path.parent/'request.json'
        config.write_text(json.dumps(config_value()))
        request.write_text(json.dumps(dict(task=TASK.copy(),business=[],code=[])))
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(main(['collect','--config',str(config),'--request',str(request),
                                   '--output',str(self.path.parent/'packet.out')]),1)

    def test_report_does_not_contact_providers(self):
        self.path.write_text(json.dumps(seal_packet(packet_value())))
        with patch('engineer_context.cli.collect',side_effect=AssertionError('must not collect')),redirect_stdout(io.StringIO()):
            self.assertEqual(main(['report','--packet',str(self.path)]),0)

    def test_cli_reread_plan_writes_updated_collect_request(self):
        root = Path(self.temp.name) / 'priv'
        root.mkdir(mode=0o700)
        pkt_path = root / 'packet.json'
        val_path = root / 'validation.json'
        out_path = root / 'reread-plan.json'
        sealed = seal_packet(packet_value())
        pkt_path.write_text(json.dumps(sealed))
        val_path.write_text(json.dumps({
            'schema': 'engineer.context-revalidation/v1',
            'packet_digest': sealed['digest'],
            'task': sealed['task'],
            'observed_at': '2026-12-09T00:00:00Z',
            'checks': [{
                'provider': 'librarian',
                'scope': 0,
                'required': True,
                'status': 'superseded',
                'reason': 'superseded by D3',
                'superseded_by_receipt': 'D3',
                'reread_locators': ['data/extractions/.local/D3/def/extraction.json#s1'],
            }],
            'readiness': 'blocked',
        }))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(['reread-plan', '--packet', str(pkt_path), '--validation', str(val_path), '--output', str(out_path)])
        self.assertEqual(code, 0)
        plan = json.loads(out_path.read_text())
        self.assertEqual(plan['schema'], 'engineer.context-reread-plan/v1')
        self.assertTrue(plan['needs_reread'])
        self.assertEqual(plan['collect_request']['business'],
                         [{'locator': 'data/extractions/.local/D3/def/extraction.json#s1', 'required': True}])

    def test_cli_upstream_check_distinguishes_ready_from_needs_reread(self):
        root = Path(self.temp.name) / 'priv_up'
        root.mkdir(mode=0o700)
        changes_path = root / 'changes.jsonl'
        tasks_path = root / 'tasks.json'
        out_path = root / 'staleness.json'
        rcpt_v1 = 'rcpt-' + '1' * 24
        rcpt_v2 = 'rcpt-' + '2' * 24
        rcpt_v3 = 'rcpt-' + '3' * 24
        ev1 = {
            'schema': 'collector.change/v1', 'seq': 1, 'observed_at': '2026-12-09T00:01:00Z',
            'upstream_key': 'a' * 24,
            'origin': {'connector': 'jira', 'kind': 'api-object', 'system': 'jira',
                       'instance': 'https://jira.example.invalid', 'upstream_id': 'PROJ-101',
                       'locator': 'https://jira.example.invalid/browse/PROJ-101'},
            'previous_receipt_id': None, 'receipt_id': rcpt_v1, 'upstream_version': '1',
            'classification': 'initial', 'changed_fields': [], 'changed_sections': [],
        }
        ev2 = dict(ev1, seq=2, previous_receipt_id=rcpt_v1, receipt_id=rcpt_v2,
                   upstream_version='2', classification='trivial', changed_fields=['Rank'])
        tasks_path.write_text(json.dumps([{
            'uid': TASK['issue_uid'], 'short_id': 'yqr1', 'qualified_id': 'the_engineer#yqr1',
            'status': 'open', 'metadata': {'jira.key': 'PROJ-101', 'collector.receipt_id': rcpt_v1},
        }]))
        changes_path.write_text(json.dumps(ev1) + '\n' + json.dumps(ev2) + '\n')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(['upstream-check', '--changes', str(changes_path),
                                   '--tasks', str(tasks_path), '--output', str(out_path)]), 0)
        self.assertEqual(json.loads(out_path.read_text())['status'], 'ready')

        ev3 = dict(ev1, seq=3, previous_receipt_id=rcpt_v2, receipt_id=rcpt_v3,
                   upstream_version='3', classification='material', changed_fields=['description'])
        changes_path.write_text(json.dumps(ev1) + '\n' + json.dumps(ev2) + '\n' + json.dumps(ev3) + '\n')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(['upstream-check', '--changes', str(changes_path),
                                   '--tasks', str(tasks_path), '--output', str(out_path)]), 2)
        report = json.loads(out_path.read_text())
        self.assertEqual(report['status'], 'needs-reread')
        self.assertEqual(report['affected_tasks'][0]['latest_receipt_id'], rcpt_v3)


class SeamsCliTests(unittest.TestCase):
    def test_seams_reports_budget_truncation_and_rejects_bad_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            lib=Path(temp)/'svc'/'lib'; lib.mkdir(parents=True)
            for i in range(3): (lib/f'stack{i}.ts').write_text("const x = Fn.importValue('e');\n")
            args=['seams','--repos',str(Path(temp)/'svc'),'--format','json']
            out=io.StringIO()
            with redirect_stdout(out): self.assertEqual(main([*args,'--max-files','1']),0)
            payload=json.loads(out.getvalue())
            self.assertEqual(payload['total_seams'],1)
            self.assertIn('file budget (1)',payload['scan_truncated'][0])
            with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
                self.assertEqual(main([*args,'--max-files','0']),1)
