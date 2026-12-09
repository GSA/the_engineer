import unittest
from engineer_context.report import render_report
from engineer_context.packet import seal_packet
from test_context_packet import packet_value

class ReportTests(unittest.TestCase):
    def test_report_has_exact_citations_and_no_asserted_link(self):
        result=render_report(seal_packet(packet_value()))
        for text in ['doc:1','abc','Exact\npassage','unavailable','public']:
            self.assertIn(text,result)
        self.assertNotIn('implements',result)

    def test_rendition_piece_keeps_its_original_source_location(self):
        # Rendition pieces are indexed as extraction JSON, so a citation needs the
        # original location the provider reports, not just the indexed line range.
        value=packet_value()
        piece=value['business'][0]['response']['pieces'][0]
        piece.update(title='Attachment 2',role='reference-attachment',
                     source_location={'member':'word/document.xml','line':4120,'element':'w:p[18]'})
        result=render_report(seal_packet(value))
        for text in ['word/document.xml','4120','w:p[18]','Attachment 2','reference-attachment']:
            self.assertIn(text,result)

    def test_report_renders_supersession_notice_from_revalidation(self):
        sealed = seal_packet(packet_value())
        validation = {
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
        }
        rendered = render_report(sealed, validation)
        self.assertIn('Supersession notice (scope 0): superseded by D3; reread: data/extractions/.local/D3/def/extraction.json#s1', rendered)
