"""Explicit repay endpoint for the Trust Me Bro Protocol.

POST {address} to trigger the payout for a loan hosted on this instance. This
is the same distribution the automatic Received trigger performs; it exists so
the borrower can ask for a payout on demand (for example after a deposit that
arrived while the node was offline).
"""
import os

from action.actiontype import ActionType
from action.sendtransactionaction import TransactionType
from apps.TrustMeBro import TrustMeBroCommon as common
from helpers.actionhelpers import get_action
from helpers.loghelpers import LOG
from spellbookscripts.spellbookscript import SpellbookScript
from validators.validators import valid_address


class TrustMeBroRepayManual(SpellbookScript):
    """Run the payout for a loan on demand."""

    def run(self, *args, **kwargs):
        """Trigger a payout for the requested loan address."""
        LOG.info(f'Running Spellbook Script: {os.path.splitext(os.path.basename(__file__))[0]}')
        common.load_env()

        if not common.api_token_authorized(self.json, common.signing_token_from_request()):
            if not common.request_context_available():
                LOG.error('TrustMeBroRepayManual rejected request: no active bottle request context; the X-TrustMeBro-Token header cannot be read and the token gate is failing closed')
            return self.exit_with_error('Unauthorized')

        if not isinstance(self.json, dict) or not isinstance(self.json.get('address'), str):
            return self.exit_with_error('Expected a JSON body with an address')

        address = self.json['address'].strip()
        if not valid_address(address):
            return self.exit_with_error('Not a valid Bitcoin address')

        if common.load_loan_record(address) is None:
            return self.exit_with_error('This loan is not hosted on this instance')

        result = common.run_payout(
            loan_address=address,
            transactions_fn=common.transactions,
            utxos_fn=common.utxos,
            get_action_fn=get_action,
            action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
        )
        self.http_response = result
