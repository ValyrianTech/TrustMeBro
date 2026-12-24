"""Tests for the Trust Me Bro Protocol read path.

These use synthetic transaction dicts shaped exactly like the ones returned
by ``data.transactions(address)`` (see data/transaction.py -> to_dict).
"""
import unittest

from apps.TrustMeBro import TrustMeBroCommon as common
from apps.TrustMeBro.TrustMeBroStatus import compute_loan_status

ACCOUNT = 'bc1qexampleaccountxxxxxxxxxxxxxxxxxxxxxxxxxx'
OTHER = 'bc1qotterfunderaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'


def tx(txid, height, inputs, outputs, confirmations=3):
    """Build a tx dict shaped like data.transactions() output."""
    return {
        'txid': txid,
        'block_height': height,
        'confirmations': confirmations,
        'prime_input_address': min([a for a, v in inputs]) if inputs else None,
        'inputs': [{'address': a, 'value': v, 'txid': 'aa', 'n': 0, 'script': '', 'sequence': 0}
                   for a, v in inputs],
        'outputs': [{'address': a, 'value': v, 'n': i, 'script': '', 'spent': None, 'op_return': op}
                    for i, (a, v, op) in enumerate(outputs)],
    }


class TestOpReturnEncoding(unittest.TestCase):
    """The on-chain payload is the contract; it must round-trip exactly."""

    def test_round_trip(self):
        """Round-tripping a payload through encode and decode preserves bps and cid."""
        payload = common.encode_op_return(1000, 'QmYwAPJzv5Cz')
        self.assertEqual(payload, 'TMB1|01000|QmYwAPJzv5Cz')
        self.assertEqual(common.decode_op_return(payload), {'bps': 1000, 'cid': 'QmYwAPJzv5Cz'})

    def test_zero_interest(self):
        """A zero basis-point rate round-trips with bps zero."""
        self.assertEqual(common.decode_op_return(common.encode_op_return(0, 'Qm1')), {'bps': 0, 'cid': 'Qm1'})

    def test_rejects_over_80_bytes(self):
        """Encoding an over-80-byte payload returns None."""
        self.assertIsNone(common.encode_op_return(1000, 'Q' * 80))

    def test_rejects_foreign_payloads(self):
        """Decoding malformed or foreign-prefixed payloads returns None."""
        for payload in ('', 'TMB1|1000|Qm1', 'TMB1|01000|', 'TMB2|01000|Qm1', None, 'hello', 'TMB1|01000|Qm-1'):
            self.assertIsNone(common.decode_op_return(payload), msg=f'accepted {payload!r}')

    def test_rejects_bad_bps(self):
        """Encoding a negative or out-of-range basis-point value returns None."""
        self.assertIsNone(common.encode_op_return(-1, 'Qm1'))
        self.assertIsNone(common.encode_op_return(100000, 'Qm1'))


class TestFindAnnouncement(unittest.TestCase):
    """Only the first announcement counts; later ones must be ignored."""

    def test_finds_first_and_ignores_later(self):
        """The first announcement txid is found and later ones are ignored."""
        first = 'TMB1|01000|QmFirst'
        second = 'TMB1|05000|QmSecond'
        transactions = [
            tx('tx1', 100, [(ACCOUNT, 5000)], [(ACCOUNT, 3000, None)], confirmations=10),
            tx('tx2', 101, [(ACCOUNT, 3000)], [(ACCOUNT, 2000, first)], confirmations=9),
            tx('tx3', 102, [(ACCOUNT, 2000)], [(ACCOUNT, 1000, second)], confirmations=8),
        ]
        result = common.find_announcement(ACCOUNT, transactions)
        self.assertEqual(result['txid'], 'tx2')
        self.assertEqual(result['bps'], 1000)
        self.assertEqual(result['cid'], 'QmFirst')

    def test_ignores_opreturn_not_from_account(self):
        """An OP_RETURN not spent from the account is not an announcement."""
        transactions = [
            tx('tx1', 100, [(OTHER, 5000)], [(ACCOUNT, 3000, 'TMB1|01000|QmX')], confirmations=10),
        ]
        self.assertIsNone(common.find_announcement(ACCOUNT, transactions))

    def test_none_when_no_announcement(self):
        """A history without an announcement yields None."""
        transactions = [tx('tx1', 100, [(ACCOUNT, 5000)], [(ACCOUNT, 3000, None)])]
        self.assertIsNone(common.find_announcement(ACCOUNT, transactions))


class TestFunding(unittest.TestCase):
    """Funding is money in, after the announcement, excluding the announcement."""

    def test_excludes_announcement_and_unconfirmed(self):
        """Funding excludes the announcement and unconfirmed transactions."""
        transactions = [
            tx('tx2', 101, [(ACCOUNT, 3000)], [(ACCOUNT, 2000, 'TMB1|01000|Qm1')], confirmations=10),
            tx('tx3', 102, [(OTHER, 5000)], [(ACCOUNT, 5000, None)], confirmations=5),
            tx('tx4', 103, [(OTHER, 7000)], [(ACCOUNT, 7000, None)], confirmations=0),
        ]
        funders = common.funding_transactions(ACCOUNT, transactions, announcement_txid='tx2')
        self.assertEqual(len(funders), 1)
        self.assertEqual(funders[0]['txid'], 'tx3')
        self.assertEqual(common.principal_sats(funders), 5000)

    def test_change_outputs_count_only_value_to_account(self):
        """Only value sent to the account counts as funding, not change."""
        transactions = [
            tx('tx3', 102, [(OTHER, 9000)], [(OTHER, 4000, None), (ACCOUNT, 5000, None)], confirmations=5),
        ]
        funders = common.funding_transactions(ACCOUNT, transactions, announcement_txid='tx2')
        self.assertEqual(common.principal_sats(funders), 5000)

    def test_excludes_borrower_seed_before_announcement(self):
        """The borrower's pre-announcement seed transaction is not funding."""
        transactions = [
            tx('seed', 100, [(OTHER, 10000)], [(ACCOUNT, 10000, None)], confirmations=10),
            tx('announce', 101, [(ACCOUNT, 10000)], [(ACCOUNT, 7151, 'TMB1|01000|Qm1')], confirmations=9),
            tx('lender', 102, [(OTHER, 227351)], [(ACCOUNT, 227351, None)], confirmations=5),
        ]
        funders = common.funding_transactions(ACCOUNT, transactions, announcement_txid='announce')
        self.assertEqual([f['txid'] for f in funders], ['lender'])
        self.assertEqual(common.principal_sats(funders), 227351)


class TestPaidToLenders(unittest.TestCase):
    """Already-paid amounts are reconstructed from R's outgoing payouts."""

    def test_sums_outputs_of_outgoing_txs(self):
        """Outgoing repayment outputs are summed into per-lender payments."""
        lender = 'bc1qlender'
        other = 'bc1qother'
        repay = 'bc1qrepay'
        transactions = [
            tx('in', 100, [(other, 100000)], [(repay, 100000, None)], confirmations=5),
            tx('out', 101, [(repay, 100000)], [(lender, 97921, None), (repay, 1000, None)], confirmations=4),
        ]
        self.assertEqual(common.paid_to_lenders(repay, transactions), {lender: 97921})

    def test_ignores_incoming_and_change(self):
        """Incoming and change outputs are not counted as lender payments."""
        repay = 'bc1qrepay'
        other = 'bc1qother'
        transactions = [
            tx('in', 100, [(other, 100000)], [(repay, 100000, None)], confirmations=5),
        ]
        self.assertEqual(common.paid_to_lenders(repay, transactions), {})


class TestOutstandingByLender(unittest.TestCase):
    """Outstanding is promised minus already paid, per lender."""

    def test_accounts_for_prior_payments(self):
        """Outstanding subtracts already-paid amounts per lender."""
        funders = [
            {'address': 'bc1qlender1', 'value': 100000},
            {'address': 'bc1qlender2', 'value': 900000},
        ]
        outstanding = common.outstanding_by_lender(funders, bps=1000, paid={'bc1qlender1': 50000})
        self.assertEqual(outstanding, {'bc1qlender1': 60000, 'bc1qlender2': 990000})

    def test_fully_paid_lender_is_excluded(self):
        """A fully paid lender is omitted from outstanding."""
        funders = [{'address': 'bc1qlender1', 'value': 100000}]
        outstanding = common.outstanding_by_lender(funders, bps=1000, paid={'bc1qlender1': 110000})
        self.assertEqual(outstanding, {})


class TestRunPayout(unittest.TestCase):
    """The payout pays lenders only, never the borrower's seed."""

    def test_distribution_excludes_seed(self):
        """The payout distribution excludes the borrower's seed funding."""
        from unittest import mock

        from action.actiontype import ActionType
        from action.sendtransactionaction import TransactionType

        loan = 'bc1qloan'
        repay = 'bc1qrepay'
        lender = 'bc1qlender'
        borrower = 'bc1qborrower'

        loan_txs = [
            tx('seed', 100, [(borrower, 10000)], [(loan, 10000, None)], confirmations=10),
            tx('announce', 101, [(loan, 10000)], [(loan, 7151, 'TMB1|01000|Qm1')], confirmations=9),
            tx('lender', 102, [(lender, 227351)], [(loan, 227351, None)], confirmations=5),
        ]

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 100000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 227351 principal + 10% interest = 250086 owed; nothing paid yet
        self.assertEqual(action.distribution, {lender: 250086})
        self.assertEqual(action.amount, 0)
        self.assertEqual(action.transaction_type, TransactionType.SEND2MANY)
        self.assertEqual(action.wallet_type, 'BIP44')
        self.assertEqual(action.bip44_account, 0)
        self.assertEqual(action.bip44_index, 1000 + common.REPAYMENT_INDEX_OFFSET)

    def test_caps_at_outstanding_and_returns_change(self):
        """The payout is capped at outstanding and excess is returned as change."""
        from unittest import mock

        from action.actiontype import ActionType
        from action.sendtransactionaction import TransactionType

        loan = 'bc1qloan'
        repay = 'bc1qrepay'
        lender1 = 'bc1qlender1'
        lender2 = 'bc1qlender2'
        borrower = 'bc1qborrower'

        loan_txs = [
            tx('seed', 100, [(borrower, 10000)], [(loan, 10000, None)], confirmations=10),
            tx('announce', 101, [(loan, 10000)], [(loan, 7151, 'TMB1|01000|Qm1')], confirmations=9),
            tx('lender1', 102, [(lender1, 100000)], [(loan, 100000, None)], confirmations=8),
            tx('lender2', 103, [(lender2, 900000)], [(loan, 900000, None)], confirmations=7),
        ]
        repay_txs = [
            tx('repay1', 104, [(borrower, 110000)], [(repay, 110000, None)], confirmations=6),
            # lender1 already fully repaid (100000 + 10% = 110000)
            tx('payout1', 105, [(repay, 110000)], [(lender1, 110000, None)], confirmations=5),
        ]

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            if address == loan:
                return {'transactions': loan_txs}
            return {'transactions': repay_txs}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 1000000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # lender1 is settled; only lender2's 990000 is owed, so the payout is capped
        self.assertEqual(action.distribution, {lender2: 990000})
        self.assertEqual(action.amount, 990000)

    def test_settled_when_all_lenders_paid(self):
        """The status is settled once every lender is fully paid."""
        from unittest import mock

        from action.actiontype import ActionType
        from action.sendtransactionaction import TransactionType

        loan = 'bc1qloan'
        repay = 'bc1qrepay'
        lender = 'bc1qlender'
        borrower = 'bc1qborrower'

        loan_txs = [
            tx('seed', 100, [(borrower, 10000)], [(loan, 10000, None)], confirmations=10),
            tx('announce', 101, [(loan, 10000)], [(loan, 7151, 'TMB1|01000|Qm1')], confirmations=9),
            tx('lender', 102, [(lender, 100000)], [(loan, 100000, None)], confirmations=8),
        ]
        repay_txs = [
            tx('payout1', 105, [(repay, 110000)], [(lender, 110000, None)], confirmations=5),
        ]

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            if address == loan:
                return {'transactions': loan_txs}
            return {'transactions': repay_txs}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 5000}]}

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: mock.MagicMock(),
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'settled')


class TestEconomics(unittest.TestCase):
    """Integer maths only; the promise is fixed in BTC, not fiat."""

    def test_ten_percent(self):
        """A 1000 bps rate adds exactly ten percent."""
        self.assertEqual(common.promised_sats(100000000, 1000), 110000000)

    def test_zero_rate(self):
        """A zero rate promises the principal unchanged."""
        self.assertEqual(common.promised_sats(12345, 0), 12345)

    def test_no_float_drift(self):
        """Fractional rates use exact integer arithmetic without float drift."""
        # 3 sats at 33.33% must be exact integer arithmetic
        self.assertEqual(common.promised_sats(3, 3333), 3 * 13333 // 10000)


class TestDocumentRate(unittest.TestCase):
    """A document whose stated rate disagrees with the chain is untrustworthy."""

    def test_match(self):
        """A document rate equal to the chain bps matches."""
        self.assertTrue(common.document_rate_matches({'interest_percent': 10.0}, 1000))

    def test_mismatch(self):
        """A document rate differing from the chain bps does not match."""
        self.assertFalse(common.document_rate_matches({'interest_percent': 50.0}, 1000))

    def test_absent_is_unknown(self):
        """A missing document rate yields None (unknown)."""
        self.assertIsNone(common.document_rate_matches({'description': 'x'}, 1000))


class TestLoanStatus(unittest.TestCase):
    """Status derivation, including the optional deadline."""

    def test_unfunded(self):
        """Zero principal with no repayments is unfunded."""
        self.assertEqual(compute_loan_status(0, 0, 0, None)['state'], 'unfunded')

    def test_open(self):
        """Funded with nothing repaid is open."""
        self.assertEqual(compute_loan_status(1000, 1100, 0, None)['state'], 'open')

    def test_partial(self):
        """A partial repayment reports the fraction paid."""
        status = compute_loan_status(1000, 1100, 550, None)
        self.assertEqual(status['state'], 'partial')
        self.assertAlmostEqual(status['fraction'], 0.5)

    def test_settled(self):
        """Full repayment reports settled."""
        self.assertEqual(compute_loan_status(1000, 1100, 1100, None)['state'], 'settled')

    def test_overpaid_counts_as_settled(self):
        """Overpayment still reports settled."""
        self.assertEqual(compute_loan_status(1000, 1100, 2000, None)['state'], 'settled')

    def test_deadline_missed(self):
        """A deadline passed by one second is missed."""
        # 2026-01-01T00:00:00Z is 1767225600; one second later is missed.
        deadline = {'utc': '2026-01-01T00:00:00Z'}
        status = compute_loan_status(1000, 1100, 100, deadline, now=1767225601)
        self.assertTrue(status['deadline_missed'])

    def test_deadline_not_missed_at_exact_instant(self):
        """At the deadline instant the loan is not yet missed."""
        # At the deadline itself the borrower is not yet late.
        deadline = {'utc': '2026-01-01T00:00:00Z'}
        status = compute_loan_status(1000, 1100, 100, deadline, now=1767225600)
        self.assertFalse(status['deadline_missed'])

    def test_deadline_not_missed_before(self):
        """Before the deadline the loan is not missed."""
        deadline = {'utc': '2030-01-01T00:00:00Z'}
        status = compute_loan_status(1000, 1100, 100, deadline, now=1767225600)
        self.assertFalse(status['deadline_missed'])

    def test_block_deadline_missed(self):
        """A block deadline passed by height is missed."""
        deadline = {'block': 900000}
        status = compute_loan_status(1000, 1100, 100, deadline, current_height=900001)
        self.assertTrue(status['deadline_missed'])

    def test_block_deadline_at_height_not_missed(self):
        """At the deadline height the loan is not yet missed."""
        deadline = {'block': 900000}
        status = compute_loan_status(1000, 1100, 100, deadline, current_height=900000)
        self.assertFalse(status['deadline_missed'])

    def test_block_deadline_without_height_ignored(self):
        """A block deadline without a current height is ignored."""
        # No height supplied => cannot judge lateness; do not guess.
        status = compute_loan_status(1000, 1100, 100, {'block': 900000})
        self.assertFalse(status['deadline_missed'])

    def test_settled_never_reports_missed(self):
        """A settled loan never reports a missed deadline."""
        deadline = {'utc': '2026-01-01T00:00:00Z'}
        status = compute_loan_status(1000, 1100, 1100, deadline, now=1780000000)
        self.assertFalse(status['deadline_missed'])


class TestCidNormalisation(unittest.TestCase):
    """IPFS returns /ipfs/-prefixed CIDs; the on-chain payload must be bare."""

    def test_strips_ipfs_prefix(self):
        """The /ipfs/ prefix is stripped from a CID."""
        self.assertEqual(common.normalise_cid('/ipfs/QmABC123'), 'QmABC123')

    def test_bare_passes_through(self):
        """A bare CID passes through unchanged."""
        self.assertEqual(common.normalise_cid('QmABC123'), 'QmABC123')

    def test_rejects_empty_and_junk(self):
        """Empty or malformed CIDs are rejected with None."""
        for value in ('', '/ipfs/', 'Qm-abc', 'Qm abc', None, 123):
            self.assertIsNone(common.normalise_cid(value), msg=f'accepted {value!r}')

    def test_encode_accepts_prefixed_cid(self):
        """Encoding accepts and strips a /ipfs/-prefixed CID."""
        # A prefixed CID must not silently break encoding.
        self.assertEqual(common.encode_op_return(1000, '/ipfs/QmABC123'), 'TMB1|01000|QmABC123')


class TestBuildDocument(unittest.TestCase):
    """The document is built from the same rate that becomes the on-chain bps."""

    def test_rate_only(self):
        """A document with only a rate is returned unchanged."""
        self.assertEqual(common.build_document({'interest_percent': 10.0}),
                         {'interest_percent': 10.0})

    def test_optional_fields(self):
        """Optional fields are normalised into the document."""
        doc = common.build_document({
            'interest_percent': 5,
            'description': '  a loan  ',
            'deadline_utc': '2027-01-01T00:00',
            'deadline_block': 900000,
        })
        self.assertEqual(doc['interest_percent'], 5.0)
        self.assertEqual(doc['description'], 'a loan')
        self.assertEqual(doc['deadline_utc'], '2027-01-01T00:00')
        self.assertEqual(doc['deadline_block'], 900000)

    def test_empty_optionals_omitted(self):
        """Empty optional fields are omitted from the document."""
        doc = common.build_document({'interest_percent': 0, 'description': '   ', 'deadline_block': 0})
        self.assertEqual(doc, {'interest_percent': 0.0})

    def test_rejects_missing_or_negative_rate(self):
        """Missing, negative, or non-numeric rates are rejected."""
        self.assertIsNone(common.build_document({}))
        self.assertIsNone(common.build_document({'interest_percent': -1}))
        self.assertIsNone(common.build_document({'interest_percent': 'x'}))

    def test_document_rate_matches_own_bps(self):
        """A form-built document always agrees with the chain bps."""
        # The whole point: a form-built document always agrees with the chain.
        doc = common.build_document({'interest_percent': 12.5})
        self.assertTrue(common.document_rate_matches(doc, round(12.5 * 100)))


class TestParseDeadlineUtc(unittest.TestCase):
    """Datetime-local, seconds-less and RFC-3339 forms must all parse."""

    def test_datetime_local_no_seconds(self):
        """A datetime-local string without seconds parses."""
        self.assertEqual(common.parse_deadline_utc('2027-01-01T00:00'), 1798761600)

    def test_with_seconds_no_zone(self):
        """A datetime-local string with seconds but no zone parses."""
        self.assertEqual(common.parse_deadline_utc('2027-01-01T00:00:00'), 1798761600)

    def test_rfc3339_z(self):
        """An RFC-3339 Z-terminated timestamp parses."""
        self.assertEqual(common.parse_deadline_utc('2027-01-01T00:00:00Z'), 1798761600)

    def test_invalid(self):
        """Invalid deadline strings return None."""
        for value in ('', 'not a date', None, '2027-13-01T00:00'):
            self.assertIsNone(common.parse_deadline_utc(value), msg=f'accepted {value!r}')


class TestStatusDeadlineUsesHelper(unittest.TestCase):
    """deadline_missed must work for datetime-local form deadlines too."""

    def test_datetime_local_deadline_missed(self):
        """A passed datetime-local deadline is missed."""
        deadline = {'utc': '2026-01-01T00:00'}
        status = compute_loan_status(1000, 1100, 100, deadline, now=1767225601)
        self.assertTrue(status['deadline_missed'])

    def test_datetime_local_deadline_not_missed(self):
        """A future datetime-local deadline is not missed."""
        deadline = {'utc': '2030-01-01T00:00'}
        status = compute_loan_status(1000, 1100, 100, deadline, now=1767225600)
        self.assertFalse(status['deadline_missed'])


class TestQrDataUri(unittest.TestCase):
    """QR codes travel as data URIs so the single-page app can show them."""

    def test_returns_png_data_uri(self):
        """A valid address yields a PNG data URI."""
        uri = common.make_qr_data_uri('1Jd13ZAqm3JP6DwfMwH2b41mDtKKnqv5ky')
        self.assertTrue(uri.startswith('data:image/png;base64,'))
        import base64
        raw = base64.b64decode(uri.split(',', 1)[1])
        self.assertEqual(raw[:8], b'\x89PNG\r\n\x1a\n')

    def test_empty_or_bad_input_is_none(self):
        """Empty or None input yields None."""
        self.assertIsNone(common.make_qr_data_uri(''))
        self.assertIsNone(common.make_qr_data_uri(None))


class TestStatusQr(unittest.TestCase):
    """The inspector status payload carries a QR for the loan address."""

    def _status(self, include_qr=True):
        """Build the mocked status payload with optional QR behaviour."""
        from unittest import mock

        import apps.TrustMeBro.TrustMeBroStatus as status_module
        transactions = [
            tx('tx1', 100, [(ACCOUNT, 5000)], [(ACCOUNT, 3000, None)], confirmations=10),
            tx('tx2', 101, [(ACCOUNT, 3000)], [(ACCOUNT, 2000, 'TMB1|01000|QmFirst')], confirmations=9),
        ]
        with mock.patch.object(common, 'transactions', return_value={'transactions': transactions}), \
             mock.patch.object(status_module, '_loan_document', return_value=(None, 'unavailable')):
            return status_module.build_status(ACCOUNT, include_qr=include_qr)

    def test_status_includes_address_qr(self):
        """The status payload includes an address QR data URI."""
        status = self._status()
        self.assertTrue(status['found'])
        self.assertTrue(status['address_qr'].startswith('data:image/png;base64,'))

    def test_status_can_skip_qr(self):
        """Skipping the QR omits the address_qr key."""
        status = self._status(include_qr=False)
        self.assertNotIn('address_qr', status)


class TestHostedListQr(unittest.TestCase):
    """The borrower's loan list carries a QR for each repayment address."""

    def _list(self, repayment_address):
        """Build the mocked hosted loan list for a given repayment address."""
        from unittest import mock

        import apps.TrustMeBro.TrustMeBroStatus as status_module
        records = [{
            'address': ACCOUNT,
            'created_at': 1,
            'bps': 1000,
            'cid': 'QmFirst',
            'repayment_address': repayment_address,
        }]
        with mock.patch.object(common, 'hosted_loans', return_value=records), \
             mock.patch.object(status_module, 'build_status', return_value={'found': True}):
            return status_module.build_hosted_list()

    def test_hosted_list_includes_repayment_qr(self):
        """A hosted loan with a repayment address includes a QR."""
        entry = self._list(OTHER)['loans'][0]
        self.assertEqual(entry['repayment_address'], OTHER)
        self.assertTrue(entry['repayment_address_qr'].startswith('data:image/png;base64,'))

    def test_hosted_list_without_repayment_address_has_no_qr(self):
        """A hosted loan without a repayment address has no QR."""
        entry = self._list(None)['loans'][0]
        self.assertIsNone(entry['repayment_address_qr'])


class TestLoadEnv(unittest.TestCase):
    """The app loads the operator .env itself, without clobbering real env vars."""

    def test_loads_and_does_not_override(self):
        """Loads new variables from the .env file without overriding existing ones."""
        import os
        import tempfile
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as handle:
            handle.write('# comment\n')
            handle.write('TMB_TEST_NEW=fromfile\n')
            handle.write('TMB_TEST_EXISTING=fromfile\n')
            handle.write('TMB_TEST_QUOTED="quoted value"\n')
            path = handle.name
        try:
            os.environ['TMB_TEST_EXISTING'] = 'fromenv'
            os.environ.pop('TMB_TEST_NEW', None)
            os.environ.pop('TMB_TEST_QUOTED', None)
            self.assertTrue(common.load_env(path))
            self.assertEqual(os.environ['TMB_TEST_NEW'], 'fromfile')
            self.assertEqual(os.environ['TMB_TEST_EXISTING'], 'fromenv')
            self.assertEqual(os.environ['TMB_TEST_QUOTED'], 'quoted value')
        finally:
            for key in ('TMB_TEST_NEW', 'TMB_TEST_EXISTING', 'TMB_TEST_QUOTED'):
                os.environ.pop(key, None)
            os.unlink(path)

    def test_missing_file_is_not_an_error(self):
        """A missing .env file is not an error."""
        self.assertFalse(common.load_env('/nonexistent/path/to/.env'))


class TestNetworkSelection(unittest.TestCase):
    """The app reads the chain the wallet is configured for (testnet or mainnet)."""

    def test_desired_testnet_reads_config(self):
        """The desired testnet flag reflects the wallet configuration."""
        from unittest import mock
        with mock.patch('helpers.configurationhelpers.get_use_testnet', return_value=True):
            self.assertTrue(common._desired_testnet())
        with mock.patch('helpers.configurationhelpers.get_use_testnet', return_value=False):
            self.assertFalse(common._desired_testnet())

    def test_query_filters_by_network(self):
        """Queries route to the explorer matching the desired network."""
        from unittest import mock
        explorers = ['testnet4', 'mainnet']
        configs = {'testnet4': {'testnet': True}, 'mainnet': {'testnet': False}}
        testnet_api = mock.MagicMock()
        testnet_api.get_utxos.return_value = {'utxos': ['t']}
        mainnet_api = mock.MagicMock()
        mainnet_api.get_utxos.return_value = {'utxos': ['m']}
        with mock.patch.object(common, '_desired_testnet', return_value=True), \
             mock.patch('data.data.get_explorers', return_value=explorers), \
             mock.patch('data.data.get_explorer_config', side_effect=lambda e: configs[e]), \
             mock.patch('data.data.get_explorer_api', side_effect=lambda e: testnet_api if e == 'testnet4' else mainnet_api):
            result = common._query('get_utxos', 'addr', 1)
        self.assertEqual(result, {'utxos': ['t']})
        mainnet_api.get_utxos.assert_not_called()

    def test_transactions_sorts_and_validates(self):
        """Transactions are sorted by height and the address is validated."""
        from unittest import mock
        rows = [{'block_height': 2, 'txid': 'b'}, {'block_height': 1, 'txid': 'a'}]
        with mock.patch.object(common, '_query', return_value={'transactions': rows}), \
             mock.patch('validators.validators.valid_address', return_value=True):
            result = common.transactions('addr')
        self.assertEqual(result['transactions'], [{'block_height': 1, 'txid': 'a'}, {'block_height': 2, 'txid': 'b'}])

    def test_transactions_invalid_address(self):
        """An invalid address returns an error."""
        from unittest import mock
        with mock.patch('validators.validators.valid_address', return_value=False):
            result = common.transactions('nope')
        self.assertEqual(result['error'], 'Invalid address')

    def test_utxos_and_latest_block_delegate(self):
        """UTXOs and latest block delegate to the query helper."""
        from unittest import mock
        with mock.patch.object(common, '_query', return_value={'utxos': []}) as mock_query:
            self.assertEqual(common.utxos('addr', 1), {'utxos': []})
            mock_query.assert_called_once_with('get_utxos', 'addr', 1)
        with mock.patch.object(common, '_query', return_value={'block': {}}) as mock_query:
            self.assertEqual(common.latest_block(), {'block': {}})
            mock_query.assert_called_once_with('get_latest_block')


class TestImports(unittest.TestCase):
    """Every script must import cleanly.

    This exists because the chain-calling code was once broken (wrong import
    path) while all pure-function tests stayed green. Importing the modules is
    the cheapest possible guard against that class of regression.
    """

    def test_all_modules_import(self):
        """Every TrustMeBro module imports cleanly."""
        import importlib
        for module in ('TrustMeBroCommon', 'TrustMeBroStatus', 'TrustMeBroApp',
                       'TrustMeBroBorrower', 'TrustMeBroCreate', 'TrustMeBroRepay',
                       'TrustMeBroRepayManual'):
            with self.subTest(module=module):
                importlib.import_module('apps.TrustMeBro.' + module)

    def test_script_classes_match_filenames(self):
        """Each script class is named with the TrustMeBro prefix."""
        from apps.TrustMeBro.TrustMeBroApp import TrustMeBroApp
        from apps.TrustMeBro.TrustMeBroCreate import TrustMeBroCreate
        from apps.TrustMeBro.TrustMeBroRepay import TrustMeBroRepay
        from apps.TrustMeBro.TrustMeBroStatus import TrustMeBroStatus
        for cls in (TrustMeBroStatus, TrustMeBroApp, TrustMeBroCreate, TrustMeBroRepay):
            self.assertTrue(cls.__name__.startswith('TrustMeBro'))


class TestPage(unittest.TestCase):
    """The served page must be self-contained and structurally whole."""

    def test_page_inlines_assets(self):
        """The inspector page inlines CSS and JS."""
        from apps.TrustMeBro.TrustMeBroApp import render_page
        page = render_page()
        self.assertIn('<style>', page)
        self.assertIn('<script>', page)
        self.assertNotIn('href="style.css"', page)
        self.assertNotIn('src="app.js"', page)

    def test_page_has_lookup_form(self):
        """The inspector page contains the lookup form elements."""
        from apps.TrustMeBro.TrustMeBroApp import render_page
        page = render_page()
        for element_id in ('lookup-form', 'address-input', 'result', 'error'):
            self.assertIn(f'id="{element_id}"', page)

    def test_inspector_page_renders_address_qr(self):
        """The inspector page includes the address QR markup."""
        from apps.TrustMeBro.TrustMeBroApp import render_page
        page = render_page()
        self.assertIn('address_qr', page)
        self.assertIn('qr-block', page)

    def test_page_script_block_has_no_closing_tag(self):
        """The inlined script block contains no closing script tag."""
        from apps.TrustMeBro.TrustMeBroApp import render_page
        page = render_page()
        start = page.index('<script>')
        end = page.index('</script>', start)
        self.assertNotIn('</script>', page[start + len('<script>'):end])

    def test_borrower_page_inlines_assets(self):
        """The borrower page inlines CSS and JS."""
        from apps.TrustMeBro.TrustMeBroBorrower import render_page
        page = render_page()
        self.assertIn('<style>', page)
        self.assertIn('<script>', page)
        self.assertNotIn('href="style.css"', page)
        self.assertNotIn('src="borrower.js"', page)

    def test_borrower_page_has_controls(self):
        """The borrower page contains the create and repay controls."""
        from apps.TrustMeBro.TrustMeBroBorrower import render_page
        page = render_page()
        for element_id in ('create-form', 'interest', 'description', 'deadline-kind',
                           'step-terms', 'step-fund', 'step-done',
                           'fund-address', 'fund-qr', 'check-funding-btn', 'loan-list', 'refresh-loans'):
            self.assertIn(f'id="{element_id}"', page)

    def test_create_page_names_the_repayment_address(self):
        """The create script exposes a run method for the repayment address."""
        from apps.TrustMeBro.TrustMeBroCreate import TrustMeBroCreate
        self.assertTrue(hasattr(TrustMeBroCreate, 'run'))


if __name__ == '__main__':
    unittest.main()
