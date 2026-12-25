"""Create a Trust Me Bro loan announcement.

Two-step by design (simpler, and the key-control proof is real):

  1. the borrower sends a small amount to the loan address first
  2. this script spends that UTXO back to the same address in a transaction
     that carries the loan OP_RETURN, proving control of the key at
     announcement time

The loan address is derived from the app's own hot wallet at a fresh BIP44
index, so each loan is isolated. The repayment address is derived and its
payout trigger is created here too.
"""
import os
import time

from action.actiontype import ActionType
from action.sendtransactionaction import TransactionType
from apps.TrustMeBro import TrustMeBroCommon as common
from helpers.actionhelpers import get_action
from helpers.configurationhelpers import get_minimum_output_value
from helpers.hotwallethelpers import get_address_from_wallet
from helpers.loghelpers import LOG
from helpers.triggerhelpers import get_trigger
from spellbookscripts.spellbookscript import SpellbookScript
from trigger.triggertype import TriggerType

WALLET_TYPE = common.WALLET_TYPE
BIP44_ACCOUNT = common.BIP44_ACCOUNT

# A loan's repayment trigger survives until the loan is settled; ten years is
# effectively 'until settled'. It is cleaned up explicitly when settled.
REPAYMENT_TRIGGER_LIFETIME = 60 * 60 * 24 * 365 * 10


def next_loan_index():
    """Return the next unused BIP44 index for a loan address.

    Starts from a high base so loan addresses never collide with the wallet's
    ordinary addresses (0, 1, 2 ... are used by setup scripts and demos).
    """
    base = 1000
    used = set()
    records_dir = common.LOANS_DIR
    if os.path.isdir(records_dir):
        for name in os.listdir(records_dir):
            if not name.endswith('.json'):
                continue
            record = common.load_loan_record(name[:-5])
            if record and isinstance(record.get('bip44_index'), int):
                used.add(record['bip44_index'])

    index = base
    while index in used:
        index += 1
    return index


class TrustMeBroCreate(SpellbookScript):
    """Create a new loan: derive its address, announce it, arm its repayment."""

    def run(self, *args, **kwargs):
        """Create a loan announcement."""
        LOG.info(f'Running Spellbook Script: {os.path.splitext(os.path.basename(__file__))[0]}')
        common.load_env()

        if not common.api_token_authorized(self.json, common.signing_token_from_request()):
            if not common.request_context_available():
                LOG.error('TrustMeBroCreate rejected request: no active bottle request context; the X-TrustMeBro-Token header cannot be read and the token gate is failing closed')
            return self.exit_with_error('Unauthorized')

        if not isinstance(self.json, dict):
            return self.exit_with_error('Expected a JSON body')

        action = self.json.get('action')
        if action == 'prepare':
            return self._prepare()
        if action == 'full':
            return self._full()

        return self._announce()

    def _full(self):
        """Author and pin the terms document, then prepare a funded address.

        This is the one-shot front half of the wizard: the borrower supplies
        the terms in the form, this pins them to IPFS and returns a fresh loan
        address to fund. The rate is taken once and used for both the document
        and (later) the on-chain bps, so the two cannot disagree.
        """
        interest_percent = self.json.get('interest_percent')
        document = common.build_document({
            'interest_percent': interest_percent,
            'description': self.json.get('description'),
            'deadline_utc': self.json.get('deadline_utc'),
            'deadline_block': self.json.get('deadline_block'),
        })
        if document is None:
            return self.exit_with_error('interest_percent must be a non-negative number')

        if document.get('deadline_utc') is not None and common.parse_deadline_utc(document['deadline_utc']) is None:
            return self.exit_with_error('deadline_utc is not a valid date/time')

        from helpers.ipfshelpers import add_json
        try:
            raw_cid = add_json(document)
        except Exception as ex:  # noqa: BLE001 - IPFS failure modes are many
            LOG.error(f'Unable to pin loan document: {ex}')
            return self.exit_with_error('Unable to pin the terms document to IPFS')

        cid = common.normalise_cid(raw_cid)
        if cid is None:
            return self.exit_with_error('IPFS returned an unusable content identifier')

        prepared = self._prepare_response()
        prepared['action'] = 'full'
        prepared['cid'] = cid
        prepared['bps'] = round(float(interest_percent) * 100)
        prepared['document'] = document
        self.http_response = prepared

    def _prepare_response(self):
        """Derive a fresh loan address and build the shared prepare response."""
        index = next_loan_index()
        address = get_address_from_wallet(account=BIP44_ACCOUNT, index=index)
        return {
            'action': 'prepare',
            'bip44_index': index,
            'loan_address': address,
            'loan_address_qr': common.make_qr_data_uri(address),
            'minimum_funding_sats': max(get_minimum_output_value(), 10000),
            'next': 'Send a small amount to loan_address, then POST action=announce with interest_percent and cid',
        }

    def _prepare(self):
        """Derive a fresh loan address and tell the borrower to fund it."""
        self.http_response = self._prepare_response()

    def _announce(self):
        """Build and broadcast the OP_RETURN announcement."""
        index = self.json.get('bip44_index')
        interest_percent = self.json.get('interest_percent')
        cid = self.json.get('cid')

        if not isinstance(index, int):
            return self.exit_with_error('bip44_index is required (call action=prepare first)')
        if not isinstance(interest_percent, (int, float)) or interest_percent < 0:
            return self.exit_with_error('interest_percent must be a non-negative number')
        cid = common.normalise_cid(cid)
        if cid is None:
            return self.exit_with_error('cid is required and must be a valid content identifier')

        bps = round(float(interest_percent) * 100)
        payload = common.encode_op_return(bps, cid)
        if payload is None:
            return self.exit_with_error('Unable to encode the announcement payload')

        address = get_address_from_wallet(account=BIP44_ACCOUNT, index=index)

        record = common.load_loan_record(address)
        if record is not None and record.get('announcement_txid'):
            return self.exit_with_error('This address already has a loan announcement')

        funding = common.utxos(address=address, confirmations=1)
        if 'utxos' not in funding or not funding['utxos']:
            return self.exit_with_error(
                'The loan address has no confirmed funds. Send it a small amount first '
                f'(at least {max(get_minimum_output_value(), 10000)} sats) and wait for a confirmation.')

        action = get_action(action_id='TrustMeBroAnnounce', action_type=ActionType.SENDTRANSACTION)
        action.transaction_type = TransactionType.SEND2SINGLE
        action.wallet_type = WALLET_TYPE
        action.bip44_account = BIP44_ACCOUNT
        action.bip44_index = index
        action.sending_address = address
        action.receiving_address = address  # spend back to self; the point is the OP_RETURN
        action.op_return_data = payload
        action.utxo_confirmations = 1

        success = action.run()
        if not success or not action.txid:
            return self.exit_with_error('Broadcasting the announcement transaction failed')

        # The announcement is now on-chain and cannot be undone. From here on the
        # request must never abort: the broadcast txid has to reach disk before
        # any step that can fail, otherwise an interruption leaves the chain
        # announced but this instance with no loan record, no repayment address
        # mapping and no repayment trigger, so lenders are never paid.
        try:
            repayment_address = get_address_from_wallet(
                account=BIP44_ACCOUNT,
                index=index + common.REPAYMENT_INDEX_OFFSET,
            )
        except Exception as ex:  # noqa: BLE001 - wallet derivation can fail many ways
            LOG.critical(
                f'Unable to derive the repayment address for loan {address} '
                f'(announcement {action.txid}); persisting the record without one: {ex}'
            )
            repayment_address = None

        trigger_id = f'TrustMeBroRepay_{index}'
        record = {
            'address': address,
            'bip44_index': index,
            'announcement_txid': action.txid,
            'bps': bps,
            'cid': cid,
            'repayment_address': repayment_address,
            'repayment_trigger_id': trigger_id,
            'created_at': int(time.time()),
            'state': 'announcement_broadcast',
        }
        # Persist the record carrying the txid FIRST, so the broadcast can never
        # be lost even if the repayment setup below fails.
        common.save_loan_record(record)

        repayment_setup_ok = False
        if repayment_address is not None:
            try:
                common.save_repayment_address(address, repayment_address)
                self._arm_repayment(address, repayment_address, index)
            except Exception as ex:  # noqa: BLE001 - cleanup must not lose the record
                LOG.critical(
                    f'Loan {address} was announced on-chain (txid {action.txid}) but '
                    f'arming its repayment failed; reconcile manually: {ex}'
                )
            else:
                repayment_setup_ok = True

        # The broadcast is durable. The terminal state records whether repayment
        # setup completed, so a partially set up loan remains identifiable on disk
        # (for manual reconciliation) even after log rotation.
        record['state'] = 'active' if repayment_setup_ok else 'needs_reconciliation'
        common.save_loan_record(record)

        self.http_response = {
            'action': 'announce',
            'loan_address': address,
            'loan_address_qr': common.make_qr_data_uri(address),
            'announcement_txid': action.txid,
            'interest_percent': interest_percent,
            'cid': cid,
            'repayment_address': repayment_address,
            'repayment_address_qr': common.make_qr_data_uri(repayment_address),
        }

    def _arm_repayment(self, loan_address, repayment_address, index):
        """Create the Received trigger that pays lenders when repayment arrives."""
        trigger_id = f'TrustMeBroRepay_{index}'
        trigger = get_trigger(trigger_id=trigger_id)
        trigger.trigger_type = TriggerType.RECEIVED
        trigger.address = repayment_address
        trigger.amount = 1  # fire on any receipt above dust
        trigger.script = os.path.join('TrustMeBro', 'TrustMeBroRepay.py')
        trigger.multi = True
        trigger.data = {'loan_address': loan_address}
        trigger.status = 'Active'
        trigger.self_destruct = int(time.time()) + REPAYMENT_TRIGGER_LIFETIME
        trigger.destruct_actions = False
        trigger.save()
