"""Reviewed healthy-policy authority is distinct from independent fallback."""
from dataclasses import replace
import types
import unittest
import test_native_boundary as fx
from backup_control import Decision
from native_ledger import NativeSafetyError


class ReviewedPrimaryTests(unittest.TestCase):
    def test_healthy_normal_and_eight_priced_policy_not_rewritten_as_generic16(self):
        gate,facts,clock,primary,event,writes=fx.EngineGateTests().setup_gate()
        gate.source_sha256='a'*64
        # A declared healthy source's ordinary3.5s request is not repriced as
        # generic16 or truncated to a fallback ceiling. This is NOT new proof.
        primary.decision=Decision(1,.4,3.5,'NORMAL','original-decision',True,0.,'reviewed-primary-policy')
        facts=replace(facts,limits=())
        evaluation=gate.runtime.evaluate(facts)
        ref=types.SimpleNamespace(facts_key=facts.key,source_sha256='A'*64)
        gate.authority.invalidate('rejected_edit_optional_token_revoked')
        self.assertTrue(gate.commit_reviewed_primary(evaluation,facts,ref,pair='humidity'))
        issue=gate.ledger.issues[0]
        self.assertEqual(issue.nominal_s,3.5);self.assertIsNone(issue.exposure_upper_s)
        self.assertEqual(len(writes),1);self.assertEqual(writes[0][0],'ON')
        # Already enabled NORMAL continuation has no new ENABLE or universal
        #10s timer. Native physical counters still advance independently.
        on=fx.channels();on[3].update(output_disabled=False,output=100.)
        gate.ledger.observe(on,10.2);clock.now=10.2
        active=gate.facts(pair='humidity',target=90.,limits=(),armed_profile_valid=True,context_id='declared-test')
        self.assertEqual(active.active_reserved_remaining_s,0.)
        primary.decision=Decision(1,.4,3.5,'NORMAL','original-keep',False)
        evaluation=gate.runtime.evaluate(active)
        ref=types.SimpleNamespace(facts_key=active.key,source_sha256='a'*64)
        self.assertTrue(gate.commit_reviewed_primary(evaluation,active,ref,pair='humidity'))
        self.assertEqual(len(writes),1);self.assertEqual(len(gate.ledger.issues),1)
        self.assertTrue(gate.ledger.pending_positive_upper(clock.now)==float('inf'))
    def test_reviewed_reference_cannot_authorize_another_brain_or_source(self):
        gate,facts,clock,primary,event,writes=fx.EngineGateTests().setup_gate()
        gate.source_sha256='a'*64;evaluation=gate.evaluate(facts)
        ref=types.SimpleNamespace(facts_key=facts.key,source_sha256='b'*64)
        with self.assertRaises(NativeSafetyError):gate.commit_reviewed_primary(evaluation,facts,ref,pair='humidity')
        self.assertFalse(writes);self.assertFalse(gate.ledger.issues)

if __name__=='__main__':unittest.main(verbosity=2)
