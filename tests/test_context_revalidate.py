import copy
import unittest
from engineer_context.config import parse_task
from engineer_context.collect import collect_with_clients
from engineer_context.librarian import ProviderError
from engineer_context.revalidate import build_collect_request, index_by_scope, merge_hint, new_hint, reread_plan, revalidate_with_clients
from test_context_collect import CONFIG, BUSINESS, BusinessClient, collection_request
from test_context_config import TASK

class ChangedBusiness(BusinessClient):
    async def get(self, locator):
        value=copy.deepcopy(BUSINESS); value['handling']=['new restriction']; return value

class ChangedBinding(BusinessClient):
    async def describe(self): return {'binding':{'project_id':'other'},'identity_kind':'configured'}

class RevalidateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.packet=await collect_with_clients(CONFIG,collection_request(),BusinessClient())

    async def test_unchanged_evidence_revalidates_ready(self):
        before=copy.deepcopy(self.packet)
        result=await revalidate_with_clients(CONFIG,self.packet,parse_task(TASK),BusinessClient())
        self.assertEqual(result['readiness'],'ready')
        self.assertEqual(result['packet_digest'],self.packet['digest'])
        self.assertEqual(result['task'],TASK)
        self.assertEqual(self.packet,before)

    async def test_handling_or_qualification_change_blocks_unchanged_text(self):
        result=await revalidate_with_clients(CONFIG,self.packet,parse_task(TASK),ChangedBusiness())
        self.assertEqual(result['readiness'],'blocked')
        self.assertEqual(result['checks'][0]['status'],'changed')

    async def test_wrong_handoff_or_tampered_digest_is_rejected(self):
        with self.assertRaises(ValueError):
            await revalidate_with_clients(CONFIG,self.packet,parse_task(dict(TASK,workspace_id='wrong')),BusinessClient())
        self.packet['business'][0]['response']['handling']=[]
        with self.assertRaises(ValueError):
            await revalidate_with_clients(CONFIG,self.packet,parse_task(TASK),BusinessClient())

    async def test_changed_binding_or_failed_required_provider_blocks(self):
        for client in [ChangedBinding(),BusinessClient(True)]:
            result=await revalidate_with_clients(CONFIG,self.packet,parse_task(TASK),client)
            self.assertEqual(result['readiness'],'blocked')

    async def test_superseded_receipt_surfaces_replacement_and_builds_reread_plan(self):
        class SupersededBusiness(BusinessClient):
            async def get(self, locator):
                raise ProviderError(
                    'superseded',
                    'receipt superseded by D3 (data/extractions/.local/D3/def/extraction.json#overview)',
                    details={
                        'superseded_by_receipt': 'D3',
                        'reread_locators': ['data/extractions/.local/D3/def/extraction.json#overview'],
                        'published_at': '2026-12-09T00:00:00Z',
                    },
                )

        result = await revalidate_with_clients(CONFIG, self.packet, parse_task(TASK), SupersededBusiness())
        self.assertEqual(result['readiness'], 'blocked')
        check = result['checks'][0]
        self.assertEqual(check['status'], 'superseded')
        self.assertEqual(check['superseded_by_receipt'], 'D3')
        self.assertEqual(check['reread_locators'], ['data/extractions/.local/D3/def/extraction.json#overview'])
        self.assertEqual(check['published_at'], '2026-12-09T00:00:00Z')

        plan = reread_plan(self.packet, result, max_locators=CONFIG.limits.max_business_locators)
        self.assertEqual(plan['schema'], 'engineer.context-reread-plan/v1')
        self.assertTrue(plan['needs_reread'])
        self.assertEqual(len(plan['superseded']), 1)
        self.assertEqual(plan['superseded'][0]['original_locator'], 'doc.md#section')
        self.assertEqual(plan['superseded'][0]['superseded_by_receipt'], 'D3')
        self.assertEqual(plan['collect_request']['business'],
                         [{'locator': 'data/extractions/.local/D3/def/extraction.json#overview', 'required': True}])

    async def test_reread_plan_rejects_mismatched_validation_and_deduplicates_locators(self):
        req = dict(task=TASK.copy(), business=[
            dict(locator='doc.md#s1', required=False),
            dict(locator='doc.md#s2', required=True),
            dict(locator='keep.md#s3', required=True),
        ])
        packet = await collect_with_clients(CONFIG, req, BusinessClient())

        class MultiSuperseded(BusinessClient):
            async def get(self, locator):
                if locator.startswith('doc.md'):
                    raise ProviderError(
                        'superseded',
                        'superseded by D5',
                        details={'superseded_by_receipt': 'D5', 'reread_locators': ['D5/extraction.json#merged']},
                    )
                return copy.deepcopy(BUSINESS)

        validation = await revalidate_with_clients(CONFIG, packet, parse_task(TASK), MultiSuperseded())
        plan = reread_plan(packet, validation, max_locators=CONFIG.limits.max_business_locators)
        self.assertTrue(plan['needs_reread'])
        self.assertEqual(plan['collect_request']['business'], [
            {'locator': 'D5/extraction.json#merged', 'required': True},
            {'locator': 'keep.md#s3', 'required': True},
        ])

        bad_validation = copy.deepcopy(validation)
        bad_validation['packet_digest'] = 'wrong'
        with self.assertRaises(ValueError):
            reread_plan(packet, bad_validation)

        with self.assertRaises(ValueError):
            reread_plan(packet, validation, max_locators=1)

    async def test_collect_superseded_locator_preserves_supersession_across_revalidate_and_reread_plan(self):
        class AlreadySuperseded(BusinessClient):
            async def get(self, locator):
                raise ProviderError(
                    'superseded',
                    'superseded by D3',
                    details={
                        'superseded_by_receipt': 'D3',
                        'reread_locators': ['data/extractions/.local/D3/def/extraction.json#overview'],
                        'published_at': '2026-12-09T00:00:00Z',
                    },
                )

        packet = await collect_with_clients(CONFIG, collection_request(), AlreadySuperseded())
        self.assertEqual(packet['readiness'], 'blocked')
        validation = await revalidate_with_clients(CONFIG, packet, parse_task(TASK), AlreadySuperseded())
        self.assertEqual(validation['readiness'], 'blocked')
        self.assertEqual(validation['checks'][0]['status'], 'superseded')
        self.assertEqual(validation['checks'][0]['superseded_by_receipt'], 'D3')

        plan = reread_plan(packet, validation, max_locators=CONFIG.limits.max_business_locators)
        self.assertTrue(plan['needs_reread'])
        self.assertEqual(
            plan['collect_request']['business'],
            [{'locator': 'data/extractions/.local/D3/def/extraction.json#overview', 'required': True}],
        )


class SharedHelperTests(unittest.TestCase):
    def test_merge_hint_keeps_first_receipt_and_distinct_locators(self):
        hint=new_hint()
        merge_hint(hint,'D3',['a','b']); merge_hint(hint,'D4',['b','c']); merge_hint(hint,None,[])
        self.assertEqual(hint,{'superseded_by_receipt':'D3','reread_locators':['a','b','c']})

    def test_index_by_scope_ignores_malformed_entries(self):
        self.assertEqual(index_by_scope([{'scope':1,'x':1},{'scope':True},{'scope':'2'},'bad',{}]),{1:{'scope':1,'x':1}})
        self.assertEqual(index_by_scope(None),{})

    def test_build_collect_request_dedupes_and_keeps_required(self):
        packet={'task':{'issue_uid':'u'},'run_ref':'run-1','business':[
            {'request':{'locator':'a'},'required':False},{'request':{'locator':'b'},'required':True}]}
        request=build_collect_request(packet,{0:['b','c']})
        self.assertEqual(request['business'],[{'locator':'b','required':True},{'locator':'c','required':False}])
        self.assertEqual(request['run_ref'],'run-1')
        with self.assertRaisesRegex(ValueError,'max_business_locators'):
            build_collect_request(packet,{0:['b','c']},max_locators=1)
