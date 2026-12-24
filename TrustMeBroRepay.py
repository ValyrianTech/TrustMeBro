# -*- coding: utf-8 -*-
"""Distribute a repayment proportionally to a loan's lenders.

Fired automatically by the Received trigger on a loan's repayment address R.
Whatever has arrived at R is sent to the lenders of the loan address A, in
proportion to what each of them contributed to A (the Send2SIL pattern).

The payout logic itself lives in TrustMeBroCommon.run_payout so the manual
repay endpoint and this automatic trigger cannot drift apart.
"""
import os

from action.actiontype import ActionType
from action.sendtransactionaction import TransactionType
from apps.TrustMeBro import TrustMeBroCommon as common
from helpers.actionhelpers import get_action
from helpers.loghelpers import LOG
from spellbookscripts.spellbookscript import SpellbookScript


class TrustMeBroRepay(SpellbookScript):
    """Pay lenders pro-rata from the repayment address."""

    def run(self, *args, **kwargs):
        """Run the payout, if it is safe to do so."""
        LOG.info('Running Spellbook Script: %s' % os.path.splitext(os.path.basename(__file__))[0])
        common.load_env()

        loan_address = None
        if isinstance(self.data, dict):
            loan_address = self.data.get('loan_address')
        if not loan_address:
            loan_address = self._record_from_trigger()

        if not loan_address:
            return self.exit_with_error('Unknown loan for this repayment trigger')

        result = common.run_payout(
            loan_address=loan_address,
            transactions_fn=common.transactions,
            utxos_fn=common.utxos,
            get_action_fn=get_action,
            action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
        )
        self.http_response = result

    def _record_from_trigger(self):
        """Find the loan address by scanning loan records for this trigger."""
        if not isinstance(self.trigger_id, str):
            return None
        for record in common.hosted_loans():
            if record.get('repayment_trigger_id') == self.trigger_id:
                return record.get('address')
        return None
