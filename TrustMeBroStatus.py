"""Read-only loan status endpoint for the Trust Me Bro Protocol.

Accepts a loan address (query string or JSON body), reconstructs the loan
from chain history plus the IPFS terms document, and returns a JSON status
report. This script never moves funds and never writes to the chain.
"""
import os
import time

from apps.TrustMeBro import TrustMeBroCommon as common
from helpers.loghelpers import LOG
from spellbookscripts.spellbookscript import SpellbookScript
from validators.validators import valid_address


class TrustMeBroStatus(SpellbookScript):
    """Return the full status of a loan, given its address."""

    def run(self, *args, **kwargs):
        """Handle a status request."""
        LOG.info(f'Running Spellbook Script: {os.path.splitext(os.path.basename(__file__))[0]}')
        common.load_env()

        if self._wants_list():
            self.http_response = build_hosted_list()
            return

        funded_address = self._funded_probe_address()
        if funded_address is not None:
            if not valid_address(funded_address):
                return self.exit_with_error('Not a valid Bitcoin address')
            self.http_response = build_funded_probe(funded_address)
            return

        address = self._requested_address()
        if address is None:
            return self.exit_with_error('No loan address supplied')
        if not valid_address(address):
            return self.exit_with_error('Not a valid Bitcoin address')

        self.http_response = build_status(address)

    def _funded_probe_address(self):
        """Return the address to probe for funding, or None if not requested.

        ``?funded=<address>`` answers one question the full status cannot:
        has a freshly prepared (but not yet announced) loan address received
        confirmed funds yet? This is what lets the borrower page wait for the
        funding step without needing an announcement to exist.

        HTTP GET query parameters arrive in ``self.json`` (see
        ``HTTPGetRequestTrigger.set_json_data``), with ``self.data['query']``
        as an alternative shape; check both so the probe works from the page
        and from a direct URL alike.
        """
        if isinstance(self.json, dict) and isinstance(self.json.get('funded'), str):
            return self.json['funded'].strip()

        if isinstance(self.data, dict):
            query = self.data.get('query')
            if isinstance(query, dict) and isinstance(query.get('funded'), str):
                return query['funded'].strip()
        return None

    def _wants_list(self):
        """True when the caller asked for this instance's hosted loans."""
        if isinstance(self.json, dict) and self.json.get('list') in (True, 1, '1', 'true'):
            return True
        if isinstance(self.data, dict):
            query = self.data.get('query')
            if isinstance(query, dict) and query.get('list') in ('1', 'true', True, 1):
                return True
        return False

    def _requested_address(self):
        """Extract the loan address from the JSON body or the query string."""
        if isinstance(self.json, dict) and isinstance(self.json.get('address'), str):
            return self.json['address'].strip()

        if isinstance(self.data, dict):
            query = self.data.get('query')
            if isinstance(query, dict) and isinstance(query.get('address'), str):
                return query['address'].strip()

        return None


def build_status(address, include_qr=True):
    """Reconstruct the full status report for a loan address.

    :param address: the loan address
    :param include_qr: attach a QR data URI for the address (skip in bulk lists)
    :return: a JSON-encodable dict describing the loan, or an error dict
    """
    response = common.transactions(address=address)
    if 'transactions' not in response:
        LOG.error(f'Unable to fetch transactions for {address}: {response}')
        return {'error': 'Unable to fetch transactions from the block explorer'}

    transactions = response['transactions']
    announcement = common.find_announcement(account=address, transactions=transactions)

    if announcement is None:
        return {
            'address': address,
            'found': False,
            'message': 'No Trust Me Bro loan announcement found for this address',
        }

    funders = common.funding_transactions(
        account=address,
        transactions=transactions,
        announcement_txid=announcement['txid'],
    )
    principal = common.principal_sats(funders)
    promised = common.promised_sats(principal=principal, bps=announcement['bps'])

    record = common.load_loan_record(address)
    repayment_address = common.repayment_address_for(address)
    repayments = _repayment_history(repayment_address) if repayment_address else []
    repaid = sum(entry['value'] for entry in repayments)

    document, document_status = _loan_document(announcement['cid'])
    rate_consistent = common.document_rate_matches(document, announcement['bps'])

    deadline = common.parse_deadline(document)
    current_height = None
    if deadline is not None and isinstance(deadline.get('block'), int):
        latest = common.latest_block()
        if isinstance(latest, dict) and isinstance(latest.get('block'), dict):
            current_height = latest['block'].get('height')

    status = compute_loan_status(
        principal=principal,
        promised=promised,
        repaid=repaid,
        deadline=deadline,
        current_height=current_height,
    )

    result = {
        'address': address,
        'found': True,
        'announcement': {
            'txid': announcement['txid'],
            'block_height': announcement['block_height'],
            'interest_bps': announcement['bps'],
            'interest_percent': round(announcement['bps'] / 100, 2),
            'cid': announcement['cid'],
        },
        'terms': {
            'available': document is not None,
            'status': document_status,
            'rate_consistent': rate_consistent,
            'document': document if rate_consistent is not False else None,
        },
        'funding': {
            'principal_sats': principal,
            'funder_count': len(funders),
            'funders': funders,
        },
        'repayment': {
            'address': repayment_address,
            'promised_sats': promised,
            'repaid_sats': repaid,
            'fraction': (repaid / promised) if promised else 0.0,
            'history': repayments,
        },
        'status': status,
        'hosted': record is not None,
        'record_state': record.get('state') if record is not None else None,
    }
    if include_qr:
        result['address_qr'] = common.make_qr_data_uri(address)
    return result


def build_funded_probe(address):
    """Report whether a prepared loan address has confirmed funding yet.

    A loan must be funded before its announcement can be broadcast (the
    announcement spends a UTXO to carry the OP_RETURN). Before announcement
    there are no chain facts to reconstruct, so this light probe answers only
    what the create wizard needs to poll for.

    :param address: the prepared loan address
    :return: dict with 'funded', 'utxo_count' and 'confirmed_sats'
    """
    response = common.utxos(address=address, confirmations=common.MIN_CONFIRMATIONS)
    if not isinstance(response, dict) or 'utxos' not in response:
        LOG.error(f'Unable to fetch utxos for {address}: {response}')
        return {'address': address, 'funded': False, 'utxo_count': 0,
                'confirmed_sats': 0, 'error': 'Unable to fetch utxos from the block explorer'}

    spendable = response.get('utxos') or []
    confirmed_sats = 0
    for utxo in spendable:
        confirmed_sats += int(utxo.get('value') or 0)

    return {
        'address': address,
        'funded': len(spendable) > 0,
        'utxo_count': len(spendable),
        'confirmed_sats': confirmed_sats,
    }


def build_hosted_list():
    """Return the loans hosted on this instance, with their live status.

    Only entries this instance actually hosts appear; a stranger's loan is
    inspectable by address but never appears in this list.
    """
    entries = []
    for record in common.hosted_loans():
        status = build_status(record['address'], include_qr=False)
        entries.append({
            'address': record['address'],
            'created_at': record.get('created_at'),
            'interest_bps': record.get('bps'),
            'interest_percent': round((record.get('bps') or 0) / 100, 2),
            'cid': record.get('cid'),
            'state': record.get('state'),
            'needs_reconciliation': record.get('state') == 'needs_reconciliation',
            'repayment_address': record.get('repayment_address'),
            'repayment_address_qr': common.make_qr_data_uri(record.get('repayment_address')),
            'status': status,
        })

    needs_reconciliation_count = sum(
        1 for entry in entries if entry['needs_reconciliation']
    )
    return {'loans': entries, 'count': len(entries),
            'needs_reconciliation_count': needs_reconciliation_count}


def _repayment_history(repayment_address):
    """List confirmed payments into a loan's repayment address.

    Only genuine inflows count: a payout spends FROM R (and returns change
    back to R), so transactions that spend from R are skipped to avoid
    double-counting the payout's change as a fresh repayment.
    """
    response = common.transactions(address=repayment_address)
    if 'transactions' not in response:
        return []

    history = []
    for tx in response['transactions']:
        if (tx.get('confirmations') or 0) < common.MIN_CONFIRMATIONS:
            continue

        spends_from_r = any(
            tx_input.get('address') == repayment_address
            for tx_input in tx.get('inputs', [])
        )
        if spends_from_r:
            continue  # a payout (and its change back to R), not a new repayment

        value = 0
        for output in tx.get('outputs', []):
            if output.get('address') == repayment_address:
                value += int(output.get('value') or 0)
        if value <= 0:
            continue

        history.append({
            'txid': tx.get('txid'),
            'block_height': tx.get('block_height'),
            'value': value,
        })

    return history


def _loan_document(cid):
    """Fetch a loan document from IPFS, falling back to the local cache.

    Returns a (document, status) tuple where status is one of 'fresh',
    'cached', 'stale-cache' or 'unavailable'.
    """
    document, age = common.cached_document(cid)
    if document is not None and age is not None and age < common.DOCUMENT_TTL:
        return document, 'cached'

    from helpers.ipfshelpers import get_json
    try:
        fetched = get_json(cid=cid)
        if isinstance(fetched, dict):
            common.cache_document(cid=cid, document=fetched)
            return fetched, 'fresh'
        LOG.error(f'Unable to fetch IPFS document {cid}: document is not a dict')
    except Exception as ex:  # noqa: BLE001 - IPFS failure modes are many
        LOG.error(f'Unable to fetch IPFS document {cid}: {ex}')

    if document is not None:
        return document, 'stale-cache'

    return None, 'unavailable'


def compute_loan_status(principal, promised, repaid, deadline, now=None, current_height=None):
    """Derive the human-facing loan status.

    :param principal: satoshis received from funders
    :param promised: satoshis that should be repaid per the agreed multiple
    :param repaid: satoshis received at the repayment address
    :param deadline: optional dict with 'utc' and/or 'block' keys
    :param now: optional current unix time, for testing
    :param current_height: optional current block height, for testing
    :return: dict with 'state', 'label', 'deadline_missed' and 'fraction'
    """
    fraction = (repaid / promised) if promised else 0.0

    if principal == 0:
        state = 'unfunded'
        label = 'Announced, awaiting lenders'
    elif fraction >= 1.0:
        state = 'settled'
        label = 'Repaid in full'
    elif repaid > 0:
        state = 'partial'
        label = 'Partially repaid'
    else:
        state = 'open'
        label = 'Open, nothing repaid yet'

    deadline_missed = False
    if deadline is not None and state in ('open', 'partial'):
        now = int(time.time()) if now is None else now
        if isinstance(deadline.get('utc'), str):
            parsed = common.parse_deadline_utc(deadline['utc'])
            if parsed is None:
                LOG.error(f'Unable to parse deadline: {deadline["utc"]}')
            elif now > parsed:
                deadline_missed = True
        if isinstance(deadline.get('block'), int) and current_height is not None:
            deadline_missed = deadline_missed or current_height > deadline['block']

    return {
        'state': state,
        'label': label,
        'fraction': fraction,
        'deadline_missed': deadline_missed,
    }
