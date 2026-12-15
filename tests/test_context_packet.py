"""Dropping provenance or accepting a tampered handoff is a consumer bug."""
import copy
import json
import unittest
from engineer_context.config import parse_task
from engineer_context.packet import seal_packet, validate_packet
from test_context_config import TASK


def packet_value():
    return dict(schema='engineer.task-context/v2', packet_id='packet-1', observed_at='2026-10-29T00:00:00Z',
                task=TASK.copy(), run_ref=None, providers={},
                business=[dict(request={'locator': 'doc:1'}, required=True, response={'handling': ['restricted'], 'pieces': [dict(locator='doc:1', path='doc.md', source_hash='abc', line_start=1, line_end=2, text='Exact\npassage', reasons=['qualified'])]})],
                capabilities={'assertions': {'status': 'unavailable'}, 'contributions': {'status': 'unavailable'}}, issues=[], readiness='ready')

def superseded_validation(sealed, **overrides):
    """Revalidation receipt marking scope 0 of `sealed` superseded by D3."""
    check = {'provider': 'librarian', 'scope': 0, 'required': True, 'status': 'superseded',
             'reason': 'superseded by D3', 'superseded_by_receipt': 'D3',
             'reread_locators': ['data/extractions/.local/D3/def/extraction.json#s1']}
    return {'schema': 'engineer.context-revalidation/v1', 'packet_digest': sealed['digest'], 'task': sealed['task'],
            'observed_at': '2026-12-09T00:00:00Z', 'checks': [check], 'readiness': 'blocked', **overrides}


class PacketTests(unittest.TestCase):
    def test_packet_round_trip_retains_exact_passage(self):
        original = packet_value(); before = copy.deepcopy(original)
        sealed = seal_packet(original); decoded = json.loads(json.dumps(sealed))
        validate_packet(decoded, parse_task(TASK))
        self.assertEqual(decoded['business'][0]['response']['pieces'][0]['text'], 'Exact\npassage')
        self.assertEqual(decoded['business'][0]['response']['handling'], ['restricted'])
        self.assertEqual(original, before)

    def test_retired_v1_code_packet_is_rejected(self):
        packet = dict(packet_value(), schema='engineer.task-context/v1', code=[], associations=[])
        with self.assertRaises(ValueError): seal_packet(packet)

    def test_packet_digest_detects_mutation(self):
        sealed = seal_packet(packet_value()); sealed['business'][0]['response']['handling'] = []
        with self.assertRaises(ValueError): validate_packet(sealed)

    def test_handoff_rejects_wrong_task_or_workspace(self):
        sealed = seal_packet(packet_value())
        for field in TASK:
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_packet(sealed, parse_task(dict(TASK, **{field: 'other'})))

    def test_malformed_packet_is_not_sealable(self):
        for field, value in [('schema', 'unknown'), ('business', {}), ('readiness', 'maybe'), ('observed_at', float('nan'))]:
            packet = packet_value(); packet[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError): seal_packet(packet)
