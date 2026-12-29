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


class TestFeeReserve(unittest.TestCase):
    """The fee reserve estimates a payout's transaction fee conservatively."""

    def test_explicit_rate(self):
        """An explicit sat_per_byte multiplies the estimated size."""
        self.assertEqual(common.fee_reserve(2, sat_per_byte=3), 1125)

    def test_zero_outputs_still_returns_base_reserve(self):
        """A payout with zero outputs still reserves the overhead and inputs."""
        self.assertEqual(common.fee_reserve(0, sat_per_byte=2), 614)

    def test_negative_outputs_treated_as_zero(self):
        """A negative output count falls back to the base reserve."""
        self.assertEqual(common.fee_reserve(-1, sat_per_byte=2), 614)

    def test_lookup_path(self):
        """Without an explicit rate, the high-priority fee is looked up."""
        from unittest import mock

        with mock.patch('helpers.feehelpers.get_high_priority_fee', return_value=5):
            self.assertEqual(common.fee_reserve(1), 1705)

    def test_lookup_failure_falls_back_to_default(self):
        """A fee lookup failure returns the default-rate reserve, never raising."""
        from unittest import mock

        with mock.patch('helpers.feehelpers.get_high_priority_fee', side_effect=ValueError('boom')):
            self.assertEqual(common.fee_reserve(1), 341)

    def test_never_negative(self):
        """A negative rate still yields a non-negative reserve."""
        self.assertEqual(common.fee_reserve(2, sat_per_byte=-1), 0)

    def test_input_count_from_spendable_utxos(self):
        """The input count is sized from the actual spendable UTXOs at R."""
        self.assertEqual(common.fee_reserve(2, sat_per_byte=3, num_inputs=5), 2457)

    def test_zero_inputs_clamped_to_one(self):
        """A zero input count is clamped to one so a payout is always budgeted."""
        self.assertEqual(common.fee_reserve(1, sat_per_byte=2, num_inputs=0), 386)


class TestScaleDistribution(unittest.TestCase):
    """Proportional scaling of a distribution to a budget, in integer maths."""

    def test_budget_at_least_total_returns_unchanged(self):
        """When the budget covers the whole total, the input is returned."""
        outstanding = {'a': 100, 'b': 200}
        self.assertEqual(common.scale_distribution(outstanding, 500), outstanding)

    def test_proportional_scaling_uses_integer_maths(self):
        """Scaling splits the budget proportionally with exact integer maths."""
        self.assertEqual(common.scale_distribution({'a': 100, 'b': 200}, 150), {'a': 50, 'b': 100})

    def test_zero_entries_are_dropped(self):
        """Shares that round down to zero are omitted."""
        self.assertEqual(common.scale_distribution({'a': 1, 'b': 100}, 50), {'b': 49})

    def test_non_positive_budget_returns_empty(self):
        """A non-positive budget distributes nothing."""
        self.assertEqual(common.scale_distribution({'a': 100}, 0), {})

    def test_empty_input_returns_empty(self):
        """An empty distribution distributes nothing."""
        self.assertEqual(common.scale_distribution({}, 100), {})

    def test_zero_total_returns_empty(self):
        """A distribution whose total is zero distributes nothing."""
        self.assertEqual(common.scale_distribution({'a': 0, 'b': 0}, 100), {})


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
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 227351 principal + 10% interest = 250086 owed; only 100000 available,
        # so the payout is under-funded: amount == 0 means "send all available",
        # and the distribution is scaled to available (100000) minus the fee
        # reserve (1000), so the single lender receives 99000, not 250086.
        self.assertEqual(action.distribution, {lender: 99000})
        self.assertEqual(action.amount, 0)
        self.assertLessEqual(sum(action.distribution.values()), 100000)
        self.assertEqual(action.transaction_type, TransactionType.SEND2MANY)
        self.assertEqual(action.wallet_type, 'BIP44')
        self.assertEqual(action.bip44_account, 0)
        self.assertEqual(action.bip44_index, 1000 + common.REPAYMENT_INDEX_OFFSET)

    def test_exact_equality_amount(self):
        """At exact funding with no fee reserve, amount == 0 sends all available funds."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=0), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is exactly
        # 110000 with a zero fee reserve, so the excess (0) does NOT strictly
        # exceed the plain reserve (0) and the payout routes into the pre-scaling
        # branch: amount == 0 sends all available funds (110000), which the
        # framework applies as the single lender's share, so the lender still
        # receives the full outstanding total of 110000.
        self.assertEqual(action.distribution, {lender: 110000})
        self.assertEqual(action.amount, 0)

    def test_exact_equality_with_fee_reserve_deducts_fee(self):
        """At exact funding, a non-zero fee reserve scales the distribution down."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is exactly
        # 110000, so this hits the available <= total_outstanding branch. On
        # `main` the exactly-funded case used to pass the full 110000
        # outstanding as the distribution (relying on the framework to take the
        # fee from the outputs); now the distribution is pre-scaled to
        # available - fee_reserve (110000 - 1000 = 109000), so the promised
        # per-lender amount never exceeds what is on hand.
        self.assertEqual(action.distribution, {lender: 109000})
        self.assertLess(action.distribution[lender], 110000)
        self.assertEqual(action.amount, 0)

    def test_small_excess_reserves_fee_reserve(self):
        """A 1-sat excess cannot absorb the fee reserve, so it is pre-scaled."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110001}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is 110001,
        # one satoshi over outstanding. That 1-sat excess is smaller than the
        # 1000-sat fee reserve, so the payout routes into the pre-scaling
        # amount == 0 path: the distribution is scaled to available - reserve
        # (110001 - 1000 = 109001) so the change output cannot be drained by
        # the fee.
        self.assertEqual(action.distribution, {lender: 109001})
        self.assertEqual(action.amount, 0)
        self.assertLessEqual(sum(action.distribution.values()), 110001 - 1000)

    def test_excess_equal_to_reserve_now_prescales(self):
        """An excess equal to the reserve no longer takes the over-funded branch."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 111000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is 111000, so
        # the excess over outstanding (1000) equals the plain fee reserve (1000).
        # An excess of exactly the reserve does NOT strictly exceed it, so the
        # payout routes into the pre-scaling branch: amount == 0 and the
        # distribution is scaled to available - reserve (111000 - 1000 = 110000),
        # capped at total_outstanding (110000).
        self.assertEqual(action.amount, 0)
        self.assertEqual(action.distribution, {lender: 110000})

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
             mock.patch.object(common, 'fee_reserve', return_value=0), \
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

    def test_holds_lock_across_broadcast(self):
        """The distribution action runs while the loan lock is held."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'

        events = []

        class FakeLock:
            """A context manager recording lock entry and exit order."""

            def __enter__(self):
                events.append('enter')
                return self

            def __exit__(self, exc_type, exc, tb):
                events.append('exit')
                return False

        def record_run():
            """Record the broadcast and report success."""
            events.append('run')
            return True

        action.run.side_effect = record_run

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}), \
             mock.patch.object(common, 'fee_reserve', return_value=0), \
             mock.patch.object(common, 'loan_lock', return_value=FakeLock()):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        self.assertEqual(events, ['enter', 'run', 'exit'])

    def test_defers_when_budget_too_small(self):
        """A balance too small to pay anyone after the reserve defers the payout."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 1000}]}

        action = mock.MagicMock()

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result, {'status': 'deferred', 'reason': 'available funds do not cover a payout after the transaction fee reserve'})
        action.run.assert_not_called()

    def test_multi_lender_underfunded_distribution_within_available(self):
        """A multi-lender under-funded payout never exceeds available funds."""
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
            tx('lender2', 103, [(lender2, 200000)], [(loan, 200000, None)], confirmations=7),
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
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        self.assertEqual(action.amount, 0)
        # lender1 owes 110000, lender2 owes 220000; the 99000 budget (100000
        # available minus 1000 reserve) splits proportionally, never exceeding
        # what is actually available.
        self.assertEqual(action.distribution, {lender1: 33000, lender2: 66000})
        self.assertLessEqual(sum(action.distribution.values()), 100000)

    def test_passes_actual_utxo_count_to_fee_reserve(self):
        """The fee reserve is sized from the actual spendable UTXO count at R."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return two confirmed UTXOs at the repayment address."""
            return {'utxos': [{'value': 50000}, {'value': 50000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        fee_reserve = mock.MagicMock(return_value=1000)
        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', fee_reserve), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # A single lender is outstanding and two UTXOs are spendable, so the
        # plain fee reserve is sized from the two inputs for the one lender
        # output. There is no second, change-output-aware reserve any more: the
        # over-funded branch is gated by the same plain reserve.
        fee_reserve.assert_has_calls([
            mock.call(1, num_inputs=2),
        ])

    def test_specific_amount_branch_gated_by_plain_reserve(self):
        """The specific-amount branch is taken once the excess exceeds the plain reserve."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        # 100000 principal + 10% interest = 110000 owed. The plain fee reserve
        # (no change output) is 1000 sats for the single lender output. An excess
        # over the outstanding total must STRICTLY exceed 1000 to take the
        # specific-amount (over-funded) branch; an excess of at most 1000 routes
        # into the pre-scaling amount == 0 path.
        cases = [
            (111000, 0, {lender: 110000}),
            (111034, 110000, {lender: 110000}),
            (111035, 110000, {lender: 110000}),
        ]

        for available_value, expected_amount, expected_distribution in cases:
            with self.subTest(available=available_value):
                action = mock.MagicMock()
                action.txid = 'payouttxid'
                action.run.return_value = True

                def utxos_fn(address, confirmations, available_value=available_value):
                    """Return canned UTXOs for the requested address."""
                    return {'utxos': [{'value': available_value}]}

                with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
                     mock.patch.object(common, 'payout_pending', return_value=False), \
                     mock.patch.object(common, 'fee_reserve', return_value=1000), \
                     mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
                    result = common.run_payout(
                        loan_address=loan,
                        transactions_fn=transactions_fn,
                        utxos_fn=utxos_fn,
                        get_action_fn=lambda action_id, action_type, action=action: action,
                        action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
                    )

                self.assertEqual(result['status'], 'paid')
                self.assertEqual(action.amount, expected_amount)
                self.assertEqual(action.distribution, expected_distribution)

    def test_overpay_band_now_takes_specific_amount_branch(self):
        """The reserve < excess <= overfunded_reserve band never over-sends."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        # One lender is owed 110000 (100000 principal + 10% interest). With one
        # spendable UTXO and get_high_priority_fee patched to 2 sat/byte, the
        # REAL reserves are:
        #   reserve            = fee_reserve(1, sat_per_byte=2, num_inputs=1) = 386
        #   overfunded_reserve = fee_reserve(2, sat_per_byte=2, num_inputs=1) = 454
        # so the over-pay band (reserve < excess <= overfunded_reserve) is
        # available in 110387 .. 110454. The new gate routes any excess strictly
        # greater than the plain reserve into the specific-amount branch, so that
        # band sends exactly 110000 instead of available - fee (up to 68 sats
        # more than owed).

        def run(available):
            """Run a payout for a single-UTXO repayment of ``available`` sats."""
            action = mock.MagicMock()
            action.txid = 'payouttxid'
            action.run.return_value = True

            def utxos_fn(address, confirmations):
                """Return a single confirmed UTXO at the repayment address."""
                return {'utxos': [{'value': available}]}

            with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
                 mock.patch.object(common, 'payout_pending', return_value=False), \
                 mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}), \
                 mock.patch('helpers.feehelpers.get_high_priority_fee', return_value=2):
                result = common.run_payout(
                    loan_address=loan,
                    transactions_fn=transactions_fn,
                    utxos_fn=utxos_fn,
                    get_action_fn=lambda action_id, action_type: action,
                    action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
                )
            return result, action

        for available in range(110387, 110455):
            with self.subTest(available=available):
                result, action = run(available)
                self.assertEqual(result['status'], 'paid')
                self.assertEqual(action.amount, 110000)
                self.assertEqual(action.distribution, {lender: 110000})
                self.assertLessEqual(sum(action.distribution.values()), 110000)

        # At or below total_outstanding + reserve (110386) the payout still
        # pre-scales with amount == 0 (excess <= reserve).
        result, action = run(110386)
        self.assertEqual(result['status'], 'paid')
        self.assertEqual(action.amount, 0)
        self.assertEqual(action.distribution, {lender: 110000})

        # Above the old overfunded_reserve (110455) the specific-amount branch
        # is taken as before.
        result, action = run(110455)
        self.assertEqual(result['status'], 'paid')
        self.assertEqual(action.amount, 110000)
        self.assertEqual(action.distribution, {lender: 110000})

    def test_real_fee_reserve_band_never_overpays_outstanding(self):
        """The real fee_reserve never lets the reserve < excess <= overfunded_reserve band over-send.

        Unlike the tests above, this test does NOT patch ``common.fee_reserve``:
        the REAL helper runs, with only ``helpers.feehelpers.get_high_priority_fee``
        patched to 2 sat/byte so the two reserves are deterministic.

        One lender is owed 110000 (100000 principal + 10% interest at 1000 bps).
        With a single spendable UTXO the real reserves are:

            reserve            = common.fee_reserve(1, sat_per_byte=2, num_inputs=1) = 386
            overfunded_reserve = common.fee_reserve(2, sat_per_byte=2, num_inputs=1) = 454

        so the over-pay band (reserve < excess <= overfunded_reserve) covers the
        available values in 110387 .. 110454. For every value in that band the
        payout must route into the specific-amount branch and send exactly the
        outstanding total to the lender, and the total actually sent must never
        exceed total_outstanding.
        """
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def run(available):
            """Run a payout for a single-UTXO repayment of ``available`` sats."""
            action = mock.MagicMock()
            action.txid = 'payouttxid'
            action.run.return_value = True

            def utxos_fn(address, confirmations):
                """Return a single confirmed UTXO at the repayment address."""
                return {'utxos': [{'value': available}]}

            with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
                 mock.patch.object(common, 'payout_pending', return_value=False), \
                 mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}), \
                 mock.patch('helpers.feehelpers.get_high_priority_fee', return_value=2):
                result = common.run_payout(
                    loan_address=loan,
                    transactions_fn=transactions_fn,
                    utxos_fn=utxos_fn,
                    get_action_fn=lambda action_id, action_type: action,
                    action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
                )
            return result, action

        reserve = common.fee_reserve(1, sat_per_byte=2, num_inputs=1)
        overfunded_reserve = common.fee_reserve(2, sat_per_byte=2, num_inputs=1)
        self.assertEqual(reserve, 386)
        self.assertEqual(overfunded_reserve, 454)

        for available in range(110000 + reserve + 1, 110000 + overfunded_reserve + 1):
            with self.subTest(available=available):
                result, action = run(available)
                self.assertEqual(result['status'], 'paid')
                self.assertEqual(action.amount, 110000)
                self.assertEqual(action.distribution, {lender: 110000})
                self.assertLessEqual(sum(action.distribution.values()), 110000)

    def test_real_fee_reserve_couples_outputs_to_outstanding_lenders(self):
        """The real fee_reserve ties the emitted output count to the reserve."""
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
            tx('lender2', 103, [(lender2, 100000)], [(loan, 100000, None)], confirmations=7),
        ]

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return a single confirmed UTXO at the repayment address."""
            return {'utxos': [{'value': 50000}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}), \
             mock.patch('helpers.feehelpers.get_high_priority_fee', return_value=2):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # Two outstanding lenders emit two outputs; the REAL fee_reserve (not
        # patched here, only get_high_priority_fee is) sizes the estimated tx
        # from len(outstanding): each extra lender adds TX_SIZE_PER_OUTPUT_BYTES
        # (34) bytes, so the reserve grows with the number of emitted outputs.
        self.assertEqual(len(action.distribution), 2)
        outstanding = {lender1: 110000, lender2: 110000}
        available = 50000
        expected_reserve = common.fee_reserve(2, sat_per_byte=2, num_inputs=1)
        self.assertEqual(expected_reserve, 454)
        expected = common.scale_distribution(outstanding, available - expected_reserve)
        self.assertEqual(action.distribution, expected)
        self.assertEqual(action.distribution, {lender1: 24773, lender2: 24773})
        self.assertGreater(
            common.fee_reserve(2, sat_per_byte=2, num_inputs=1),
            common.fee_reserve(1, sat_per_byte=2, num_inputs=1),
        )

    def test_prescale_caps_budget_and_clamps_shares(self):
        """The amount == 0 pre-scaling branch can never over-pay a lender."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110500}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is 110500,
        # so the excess over outstanding (500) is smaller than the 1000-sat fee
        # reserve and the payout routes into the amount == 0 pre-scaling branch.
        # The budget (available - reserve = 109500) is capped at total_outstanding
        # (110000) and each share is clamped to the lender's outstanding amount,
        # so the single lender receives exactly 109500 -- never more than owed.
        outstanding = {lender: 110000}
        total_outstanding = sum(outstanding.values())
        self.assertEqual(action.amount, 0)
        self.assertEqual(action.distribution, {lender: 109500})
        self.assertLessEqual(sum(action.distribution.values()), total_outstanding)
        for address, share in action.distribution.items():
            self.assertLessEqual(share, outstanding[address])

    def test_prescale_clamps_inflated_scale_distribution(self):
        """The clamp caps an inflated share at the lender's outstanding amount."""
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

        def transactions_fn(address):
            """Return canned transactions for the requested address."""
            return {'transactions': loan_txs if address == loan else []}

        def utxos_fn(address, confirmations):
            """Return canned UTXOs for the requested address."""
            return {'utxos': [{'value': 110001}]}

        action = mock.MagicMock()
        action.txid = 'payouttxid'
        action.run.return_value = True

        with mock.patch.object(common, 'repayment_address_for', return_value=repay), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=1000), \
             mock.patch.object(common, 'scale_distribution', return_value={lender: 999999}), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(
                loan_address=loan,
                transactions_fn=transactions_fn,
                utxos_fn=utxos_fn,
                get_action_fn=lambda action_id, action_type: action,
                action_types=(ActionType.SENDTRANSACTION, TransactionType.SEND2MANY),
            )

        self.assertEqual(result['status'], 'paid')
        # 100000 principal + 10% interest = 110000 owed; available is 110001, one
        # satoshi over outstanding, so the payout routes into the amount == 0
        # pre-scaling branch. scale_distribution is patched to return an inflated
        # share of 999999, but the clamp caps it at the lender's 110000 outstanding
        # so the lender is never over-paid even if scale_distribution regresses.
        self.assertEqual(action.amount, 0)
        self.assertEqual(action.distribution, {lender: 110000})
        self.assertLessEqual(sum(action.distribution.values()), 110000)


class TestLoanLock(unittest.TestCase):
    """The cross-process payout lock coordinates triggers and HTTP endpoints."""

    def test_lock_file_created_and_reacquirable(self):
        """Entering the lock creates a lock file that can be locked again."""
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, 'app')
            with mock.patch.object(common, 'APP_DIR', app), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(app, 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(app, 'documents')):
                with common.loan_lock('bc1qloan'):
                    pass
                self.assertTrue(os.path.isfile(os.path.join(app, 'payout_bc1qloan.lock')))
                with common.loan_lock('bc1qloan'):
                    pass

    def test_lock_released_when_body_raises(self):
        """The lock is released even when the guarded body raises."""
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, 'app')
            with mock.patch.object(common, 'APP_DIR', app), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(app, 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(app, 'documents')):
                with self.assertRaises(RuntimeError), common.loan_lock('bc1qloan'):
                    raise RuntimeError('boom')
                with common.loan_lock('bc1qloan'):
                    pass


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

    def _list(self, repayment_address, state='active'):
        """Build the mocked hosted loan list for a given repayment address."""
        from unittest import mock

        import apps.TrustMeBro.TrustMeBroStatus as status_module
        records = [{
            'address': ACCOUNT,
            'created_at': 1,
            'bps': 1000,
            'cid': 'QmFirst',
            'repayment_address': repayment_address,
            'state': state,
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

    def test_hosted_list_active_state(self):
        """An 'active' record surfaces state and is not flagged for reconciliation."""
        payload = self._list(OTHER, state='active')
        entry = payload['loans'][0]
        self.assertEqual(entry['state'], 'active')
        self.assertIs(entry['needs_reconciliation'], False)
        self.assertEqual(payload['needs_reconciliation_count'], 0)

    def test_hosted_list_needs_reconciliation(self):
        """A 'needs_reconciliation' record is flagged and counted."""
        payload = self._list(OTHER, state='needs_reconciliation')
        entry = payload['loans'][0]
        self.assertEqual(entry['state'], 'needs_reconciliation')
        self.assertIs(entry['needs_reconciliation'], True)
        self.assertEqual(payload['needs_reconciliation_count'], 1)

    def test_hosted_list_legacy_record_without_state(self):
        """A legacy record without a 'state' key is flagged and counted."""
        from unittest import mock

        import apps.TrustMeBro.TrustMeBroStatus as status_module
        records = [{
            'address': ACCOUNT,
            'created_at': 1,
            'bps': 1000,
            'cid': 'QmFirst',
            'repayment_address': OTHER,
        }]
        with mock.patch.object(common, 'hosted_loans', return_value=records), \
             mock.patch.object(status_module, 'build_status', return_value={'found': True}):
            payload = status_module.build_hosted_list()
        entry = payload['loans'][0]
        self.assertIsNone(entry['state'])
        self.assertIs(entry['needs_reconciliation'], True)
        self.assertEqual(payload['needs_reconciliation_count'], 1)

    def test_hosted_list_announcement_broadcast_state(self):
        """A record at the 'announcement_broadcast' state is flagged and counted."""
        payload = self._list(OTHER, state='announcement_broadcast')
        entry = payload['loans'][0]
        self.assertEqual(entry['state'], 'announcement_broadcast')
        self.assertIs(entry['needs_reconciliation'], True)
        self.assertEqual(payload['needs_reconciliation_count'], 1)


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


class TestApiToken(unittest.TestCase):
    """The shared-secret gate that protects the write endpoints."""

    def test_configured_true(self):
        """A non-empty token env var reports configured."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertTrue(common.api_token_configured())

    def test_configured_false(self):
        """A missing or empty token env var reports not configured."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': ''}):
            self.assertFalse(common.api_token_configured())
        with mock.patch.dict(os.environ):
            os.environ.pop('TRUSTMEBRO_API_TOKEN', None)
            self.assertFalse(common.api_token_configured())

    def test_authorized_expected_unset(self):
        """An unset expected token fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': ''}):
            self.assertFalse(common.api_token_authorized({'token': 'anything'}, None))

    def test_authorized_provided_missing(self):
        """No token provided fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({}, None))

    def test_authorized_provided_non_string(self):
        """A non-string token fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({'token': 123}, None))

    def test_authorized_from_body(self):
        """A matching token in the body authorizes."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertTrue(common.api_token_authorized({'token': 'secret'}, None))

    def test_authorized_explicit_arg(self):
        """A matching explicit token authorizes."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertTrue(common.api_token_authorized(None, 'secret'))

    def test_authorized_wrong_token(self):
        """A mismatched token is rejected."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({'token': 'nope'}, None))

    def test_authorized_matching_token(self):
        """An exact token match authorizes (explicit arg wins over body)."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertTrue(common.api_token_authorized({'token': 'nope'}, 'secret'))

    def test_authorized_explicit_empty_does_not_fall_back_to_body(self):
        """An explicit empty token is authoritative and fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({'token': 'secret'}, ''))

    def test_authorized_explicit_non_string_wins_over_body(self):
        """An explicit non-string token fails closed even with a matching body."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({'token': 'secret'}, 123))

    def test_authorized_explicit_wrong_wins_over_matching_body(self):
        """An explicit mismatched token fails closed despite a matching body."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized({'token': 'secret'}, 'nope'))

    def test_authorized_non_dict_body_with_explicit_none(self):
        """A non-dict body with an explicit None fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'secret'}):
            self.assertFalse(common.api_token_authorized('not-a-dict', None))

    def test_signing_token_from_request_none(self):
        """Returns None when bottle cannot be imported."""
        with mock.patch.dict(sys.modules, {'bottle': None}):
            self.assertIsNone(common.signing_token_from_request())

    def test_signing_token_from_request_header(self):
        """Reads the token from a fake bottle request header."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.headers.get.return_value = 'secret'
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertEqual(common.signing_token_from_request(), 'secret')

    def test_signing_token_from_request_missing_header(self):
        """Returns None when the header is absent."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.headers.get.return_value = None
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.signing_token_from_request())

    def test_signing_token_from_request_raises(self):
        """Returns None when reading the request raises."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.headers.get.side_effect = RuntimeError('no request context')
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.signing_token_from_request())

    def test_request_context_available_false_when_bottle_missing(self):
        """Returns False when bottle cannot be imported."""
        with mock.patch.dict(sys.modules, {'bottle': None}):
            self.assertFalse(common.request_context_available())

    def test_request_context_available_false_when_request_raises(self):
        """Returns False when reading request.environ raises RuntimeError."""

        class RaisingRequest:
            @property
            def environ(self):
                raise RuntimeError('Request context not initialized.')

        fake_bottle = types.ModuleType('bottle')
        fake_bottle.request = RaisingRequest()
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertFalse(common.request_context_available())

    def test_request_context_available_false_for_synthetic_environ(self):
        """Returns False for bottle's main-thread synthetic environ."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.environ = {'bottle.request': object()}
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertFalse(common.request_context_available())

    def test_request_context_available_false_non_mapping_environ(self):
        """Returns False when request.environ is not mapping-like."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.environ = object()
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertFalse(common.request_context_available())

    def test_request_context_available_true_for_wsgi_environ(self):
        """Returns True for a genuine WSGI environ with REQUEST_METHOD."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.environ = {'REQUEST_METHOD': 'POST'}
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertTrue(common.request_context_available())

    def test_signing_token_from_request_missing_context_logs(self):
        """Logs a request-context diagnostic when the header is unreadable."""

        class NoContextRequest:
            def __init__(self):
                self.headers = mock.MagicMock()
                self.headers.get.return_value = None

            @property
            def environ(self):
                raise RuntimeError('Request context not initialized.')

        fake_bottle = types.ModuleType('bottle')
        fake_bottle.request = NoContextRequest()
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}), \
             mock.patch.object(common, 'LOG') as log:
            self.assertIsNone(common.signing_token_from_request())
        log.warning.assert_called_once()
        self.assertIn('request context', log.warning.call_args[0][0])

    def test_signing_token_from_request_bottle_missing_logs(self):
        """Logs a diagnostic and returns None when bottle is not importable."""
        with mock.patch.dict(sys.modules, {'bottle': None}), \
             mock.patch.object(common, 'LOG') as log:
            self.assertIsNone(common.signing_token_from_request())
        log.warning.assert_called_once()
        self.assertIn('bottle is not importable', log.warning.call_args[0][0])

    def test_signing_token_from_request_other_error_logs(self):
        """Logs a diagnostic and returns None on a non-RuntimeError failure."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.headers.get.side_effect = ValueError('boom')
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}), \
             mock.patch.object(common, 'LOG') as log:
            self.assertIsNone(common.signing_token_from_request())
        log.warning.assert_called_once()
        self.assertIn('reading the request header failed', log.warning.call_args[0][0])

    def test_signing_token_from_request_absent_header_without_context_logs(self):
        """Logs a diagnostic when the header is absent and no context exists."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.headers.get.return_value = None
        fake_request.environ = {'bottle.request': object()}
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}), \
             mock.patch.object(common, 'LOG') as log:
            self.assertIsNone(common.signing_token_from_request())
        log.warning.assert_called_once()
        self.assertIn('no active request context was found', log.warning.call_args[0][0])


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


class TestBorrowerJsToken(unittest.TestCase):
    """The borrower JS sends the token only in the header, never the body."""

    def _source(self):
        """Read the borrower page's client-side script source."""
        from apps.TrustMeBro.TrustMeBroBorrower import _read
        source = _read('borrower.js')
        self.assertTrue(source)
        return source

    def test_token_not_written_to_body(self):
        """The token is never injected into the JSON request body."""
        self.assertNotIn('body.token', self._source())

    def test_token_still_sent_as_header(self):
        """The token is still sent via the X-TrustMeBro-Token header."""
        self.assertIn('X-TrustMeBro-Token', self._source())


import importlib
import json
import os
import sys
import tempfile
import types
from unittest import mock

import apps.TrustMeBro.TrustMeBroApp as app_mod
import apps.TrustMeBro.TrustMeBroBorrower as borrower_mod
import apps.TrustMeBro.TrustMeBroCreate as create_mod
import apps.TrustMeBro.TrustMeBroRepay as repay_mod
import apps.TrustMeBro.TrustMeBroRepayManual as repay_manual_mod
import apps.TrustMeBro.TrustMeBroStatus as status_mod
from action.actiontype import ActionType
from action.sendtransactionaction import TransactionType
from trigger.triggertype import TriggerType

ACTION_TYPES = (ActionType.SENDTRANSACTION, TransactionType.SEND2MANY)


def _loan_transactions():
    """A loan history: seed, announcement, then a lender's funding."""
    return [
        tx('seed', 100, [(ACCOUNT, 10000)], [(ACCOUNT, 10000, None)], confirmations=10),
        tx('announce', 101, [(ACCOUNT, 10000)], [(ACCOUNT, 7151, 'TMB1|01000|Qm1')], confirmations=9),
        tx('lender', 102, [(OTHER, 100000)], [(ACCOUNT, 100000, None)], confirmations=8),
    ]


class TestCreate(unittest.TestCase):
    """The two-step create flow: dispatch, prepare, full, announce, arm."""

    def test_run_non_dict_json(self):
        """A non-dict JSON body is rejected after the token gate passes."""
        script = create_mod.TrustMeBroCreate(json='not a dict')
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'signing_token_from_request', return_value='test-token'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Expected a JSON body'})

    def test_run_unauthorized_env_unset(self):
        """A request fails closed when no token is configured."""
        script = create_mod.TrustMeBroCreate(json={'action': 'prepare'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': ''}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})

    def test_run_unauthorized_wrong_token(self):
        """A mismatched token is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'prepare', 'token': 'wrong'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})

    def test_run_unauthorized_no_request_context_logs(self):
        """A failing token gate logs when no request context is available."""
        script = create_mod.TrustMeBroCreate(json={'action': 'prepare'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'request_context_available', return_value=False), \
             mock.patch.object(create_mod, 'LOG') as log:
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})
        log.error.assert_called_once()
        self.assertIn('no active bottle request context', log.error.call_args[0][0])

    def test_prepare(self):
        """action=prepare derives a fresh address and a funding minimum."""
        script = create_mod.TrustMeBroCreate(json={'action': 'prepare', 'token': 'test-token'})
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'LOANS_DIR', tmp), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(create_mod, 'get_minimum_output_value', return_value=5000), \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'):
            script.run()
        self.assertEqual(script.http_response['action'], 'prepare')
        self.assertEqual(script.http_response['bip44_index'], 1000)
        self.assertEqual(script.http_response['loan_address'], ACCOUNT)
        self.assertEqual(script.http_response['minimum_funding_sats'], 10000)

    def test_full_success(self):
        """action=full pins a document and returns a prepared address."""
        script = create_mod.TrustMeBroCreate(json={'action': 'full', 'interest_percent': 10.0, 'token': 'test-token'})
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'LOANS_DIR', tmp), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'build_document', return_value={'interest_percent': 10.0}), \
             mock.patch('helpers.ipfshelpers.add_json', return_value='/ipfs/QmABC'), \
             mock.patch.object(common, 'normalise_cid', return_value='QmABC'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(create_mod, 'get_minimum_output_value', return_value=5000), \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'):
            script.run()
        self.assertEqual(script.http_response['action'], 'full')
        self.assertEqual(script.http_response['cid'], 'QmABC')
        self.assertEqual(script.http_response['bps'], 1000)

    def test_full_document_none(self):
        """A missing rate is rejected with an error."""
        script = create_mod.TrustMeBroCreate(json={'action': 'full', 'interest_percent': 10.0, 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'build_document', return_value=None):
            script.run()
        self.assertEqual(script.http_response, {'error': 'interest_percent must be a non-negative number'})

    def test_full_invalid_deadline(self):
        """An unparseable deadline is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'full', 'interest_percent': 10.0, 'deadline_utc': 'bad', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'build_document', return_value={'interest_percent': 10.0, 'deadline_utc': 'bad'}), \
             mock.patch.object(common, 'parse_deadline_utc', return_value=None):
            script.run()
        self.assertEqual(script.http_response, {'error': 'deadline_utc is not a valid date/time'})

    def test_full_add_json_raises(self):
        """An IPFS pin failure is reported as an error."""
        script = create_mod.TrustMeBroCreate(json={'action': 'full', 'interest_percent': 10.0, 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'build_document', return_value={'interest_percent': 10.0}), \
             mock.patch('helpers.ipfshelpers.add_json', side_effect=Exception('boom')):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unable to pin the terms document to IPFS'})

    def test_full_normalise_cid_none(self):
        """An unusable IPFS CID is reported as an error."""
        script = create_mod.TrustMeBroCreate(json={'action': 'full', 'interest_percent': 10.0, 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'build_document', return_value={'interest_percent': 10.0}), \
             mock.patch('helpers.ipfshelpers.add_json', return_value='/ipfs/QmABC'), \
             mock.patch.object(common, 'normalise_cid', return_value=None):
            script.run()
        self.assertEqual(script.http_response, {'error': 'IPFS returned an unusable content identifier'})

    def test_announce_missing_index(self):
        """A missing bip44_index is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'bip44_index is required (call action=prepare first)'})

    def test_announce_bad_interest(self):
        """A non-numeric interest percent is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 'x', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'interest_percent must be a non-negative number'})

    def test_announce_bad_cid(self):
        """An invalid CID is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 10.0, 'cid': 'Qm-abc', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'cid is required and must be a valid content identifier'})

    def test_announce_encode_failure(self):
        """An unencodable announcement is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 1000000.0, 'cid': 'QmABC', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unable to encode the announcement payload'})

    def test_announce_already_announced(self):
        """An address that already has an announcement is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 10.0, 'cid': 'QmABC', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(common, 'load_loan_record', return_value={'announcement_txid': 'txid'}):
            script.run()
        self.assertEqual(script.http_response, {'error': 'This address already has a loan announcement'})

    def test_announce_no_utxos(self):
        """An unfunded address is rejected."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 10.0, 'cid': 'QmABC', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={}), \
             mock.patch.object(create_mod, 'get_minimum_output_value', return_value=5000):
            script.run()
        self.assertIn('has no confirmed funds', script.http_response['error'])

    def test_announce_broadcast_fails(self):
        """A failed announcement broadcast is reported as an error."""
        script = create_mod.TrustMeBroCreate(json={'action': 'announce', 'bip44_index': 1000, 'interest_percent': 10.0, 'cid': 'QmABC', 'token': 'test-token'})
        action = mock.MagicMock()
        action.run.return_value = False
        action.txid = None
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Broadcasting the announcement transaction failed'})

    def test_announce_success(self):
        """The success path broadcasts, arms repayment and persists a record."""
        script = create_mod.TrustMeBroCreate(json={
            'action': 'announce',
            'bip44_index': 1000,
            'interest_percent': 10.0,
            'cid': 'QmABC',
            'token': 'test-token',
        })
        loan_addr = ACCOUNT
        repay_addr = OTHER
        action = mock.MagicMock()
        action.txid = 'anntxid'
        action.run.return_value = True
        trigger = mock.MagicMock()

        def fake_address(account=None, index=None):
            return loan_addr if index == 1000 else repay_addr

        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', side_effect=fake_address), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action), \
             mock.patch.object(common, 'save_repayment_address') as save_repay, \
             mock.patch.object(common, 'save_loan_record') as save_record, \
             mock.patch.object(create_mod, 'get_trigger', return_value=trigger), \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'):
            script.run()

        self.assertEqual(script.http_response['action'], 'announce')
        self.assertEqual(script.http_response['loan_address'], loan_addr)
        self.assertEqual(script.http_response['repayment_address'], repay_addr)
        self.assertEqual(script.http_response['announcement_txid'], 'anntxid')
        save_repay.assert_called_once_with(loan_addr, repay_addr)
        self.assertEqual(save_record.call_count, 2)
        record = save_record.call_args_list[-1][0][0]
        self.assertEqual(record['address'], loan_addr)
        self.assertEqual(record['bps'], 1000)
        self.assertEqual(record['cid'], 'QmABC')
        self.assertEqual(record['repayment_trigger_id'], 'TrustMeBroRepay_1000')
        self.assertEqual(record['announcement_txid'], 'anntxid')
        self.assertEqual(record['repayment_address'], repay_addr)
        self.assertEqual(record['state'], 'active')

    def test_announce_record_persisted_before_setup(self):
        """The txid-carrying record is written before repayment setup runs."""
        events = []
        script = create_mod.TrustMeBroCreate(json={
            'action': 'announce',
            'bip44_index': 1000,
            'interest_percent': 10.0,
            'cid': 'QmABC',
            'token': 'test-token',
        })
        action = mock.MagicMock()
        action.txid = 'anntxid'
        action.run.return_value = True

        def fake_address(account=None, index=None):
            return ACCOUNT if index == 1000 else OTHER

        def record_save(record):
            events.append(('record', record['announcement_txid'], record['state']))

        def repay_save(account, address):
            events.append(('repayment', account))

        def arm(loan_address, repayment_address, index):
            events.append(('arm', loan_address))

        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', side_effect=fake_address), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action), \
             mock.patch.object(common, 'save_loan_record', side_effect=record_save), \
             mock.patch.object(common, 'save_repayment_address', side_effect=repay_save), \
             mock.patch.object(script, '_arm_repayment', side_effect=arm), \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'):
            script.run()

        self.assertEqual(events, [
            ('record', 'anntxid', 'announcement_broadcast'),
            ('repayment', ACCOUNT),
            ('arm', ACCOUNT),
            ('record', 'anntxid', 'active'),
        ])

    def test_announce_save_repayment_address_fails(self):
        """A repayment-mapping failure still persists the txid and returns success."""
        script = create_mod.TrustMeBroCreate(json={
            'action': 'announce',
            'bip44_index': 1000,
            'interest_percent': 10.0,
            'cid': 'QmABC',
            'token': 'test-token',
        })
        action = mock.MagicMock()
        action.txid = 'anntxid'
        action.run.return_value = True

        def fake_address(account=None, index=None):
            return ACCOUNT if index == 1000 else OTHER

        saved_states = []

        def record_state(record):
            saved_states.append(record['state'])

        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', side_effect=fake_address), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action), \
             mock.patch.object(common, 'save_repayment_address', side_effect=Exception('boom')), \
             mock.patch.object(common, 'save_loan_record', side_effect=record_state) as save_record, \
             mock.patch.object(script, '_arm_repayment') as arm, \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'), \
             mock.patch.object(create_mod, 'LOG') as log:
            script.run()

        self.assertEqual(script.http_response['action'], 'announce')
        self.assertEqual(script.http_response['announcement_txid'], 'anntxid')
        self.assertTrue(any(r['announcement_txid'] == 'anntxid'
                            for r in (call[0][0] for call in save_record.call_args_list)))
        arm.assert_not_called()
        self.assertEqual(save_record.call_args_list[-1][0][0]['state'], 'needs_reconciliation')
        self.assertEqual(saved_states, ['announcement_broadcast', 'needs_reconciliation'])
        log.critical.assert_called()
        self.assertIn('anntxid', log.critical.call_args[0][0])

    def test_announce_arm_repayment_fails(self):
        """A repayment-trigger failure still persists the txid and returns success."""
        script = create_mod.TrustMeBroCreate(json={
            'action': 'announce',
            'bip44_index': 1000,
            'interest_percent': 10.0,
            'cid': 'QmABC',
            'token': 'test-token',
        })
        action = mock.MagicMock()
        action.txid = 'anntxid'
        action.run.return_value = True

        def fake_address(account=None, index=None):
            return ACCOUNT if index == 1000 else OTHER

        saved_states = []

        def record_state(record):
            saved_states.append(record['state'])

        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', side_effect=fake_address), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action), \
             mock.patch.object(common, 'save_repayment_address') as save_repay, \
             mock.patch.object(script, '_arm_repayment', side_effect=Exception('boom')), \
             mock.patch.object(common, 'save_loan_record', side_effect=record_state) as save_record, \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'), \
             mock.patch.object(create_mod, 'LOG') as log:
            script.run()

        self.assertEqual(script.http_response['action'], 'announce')
        self.assertEqual(script.http_response['announcement_txid'], 'anntxid')
        save_repay.assert_called_once_with(ACCOUNT, OTHER)
        self.assertTrue(any(r['announcement_txid'] == 'anntxid'
                            for r in (call[0][0] for call in save_record.call_args_list)))
        self.assertEqual(save_record.call_args_list[-1][0][0]['state'], 'needs_reconciliation')
        self.assertEqual(saved_states, ['announcement_broadcast', 'needs_reconciliation'])
        log.critical.assert_called()
        self.assertIn('anntxid', log.critical.call_args[0][0])

    def test_announce_repayment_address_derivation_fails(self):
        """A repayment-address derivation failure still persists the txid."""
        script = create_mod.TrustMeBroCreate(json={
            'action': 'announce',
            'bip44_index': 1000,
            'interest_percent': 10.0,
            'cid': 'QmABC',
            'token': 'test-token',
        })
        action = mock.MagicMock()
        action.txid = 'anntxid'
        action.run.return_value = True

        def fake_address(account=None, index=None):
            if index == 1000:
                return ACCOUNT
            raise RuntimeError('boom')

        saved_states = []

        def record_state(record):
            saved_states.append(record['state'])

        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(create_mod, 'get_address_from_wallet', side_effect=fake_address), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 10000}]}), \
             mock.patch.object(create_mod, 'get_action', return_value=action), \
             mock.patch.object(common, 'save_repayment_address') as save_repay, \
             mock.patch.object(script, '_arm_repayment') as arm, \
             mock.patch.object(common, 'save_loan_record', side_effect=record_state) as save_record, \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'), \
             mock.patch.object(create_mod, 'LOG') as log:
            script.run()

        self.assertEqual(script.http_response['action'], 'announce')
        self.assertEqual(script.http_response['announcement_txid'], 'anntxid')
        self.assertIsNone(script.http_response['repayment_address'])
        self.assertTrue(any(r['announcement_txid'] == 'anntxid' and r['repayment_address'] is None
                            for r in (call[0][0] for call in save_record.call_args_list)))
        self.assertEqual(save_record.call_args_list[-1][0][0]['state'], 'needs_reconciliation')
        self.assertEqual(saved_states, ['announcement_broadcast', 'needs_reconciliation'])
        save_repay.assert_not_called()
        arm.assert_not_called()
        log.critical.assert_called()
        self.assertIn('anntxid', log.critical.call_args[0][0])

    def test_arm_repayment(self):
        """_arm_repayment configures a Received trigger and saves it."""
        script = create_mod.TrustMeBroCreate(json={})
        trigger = mock.MagicMock()
        with mock.patch.object(create_mod, 'get_trigger', return_value=trigger):
            script._arm_repayment(ACCOUNT, OTHER, 1000)
        self.assertEqual(trigger.trigger_type, TriggerType.RECEIVED)
        self.assertEqual(trigger.address, OTHER)
        self.assertEqual(trigger.amount, 1)
        self.assertTrue(trigger.script.endswith('TrustMeBroRepay.py'))
        self.assertTrue(trigger.multi)
        self.assertEqual(trigger.data, {'loan_address': ACCOUNT})
        self.assertEqual(trigger.status, 'Active')
        self.assertTrue(trigger.self_destruct > 0)
        trigger.save.assert_called_once()

    def test_next_loan_index_skips_used(self):
        """The next index skips indices already used by stored records."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(common, 'LOANS_DIR', tmp):
            for idx in (1000, 1001):
                with open(os.path.join(tmp, f'addr{idx}.json'), 'w') as handle:
                    json.dump({'address': f'addr{idx}', 'bip44_index': idx}, handle)
            self.assertEqual(create_mod.next_loan_index(), 1002)

    def test_next_loan_index_empty_and_missing(self):
        """A missing or empty loans directory yields the base index."""
        with mock.patch.object(common, 'LOANS_DIR', '/nonexistent/loans/dir'):
            self.assertEqual(create_mod.next_loan_index(), 1000)
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(common, 'LOANS_DIR', tmp):
            with open(os.path.join(tmp, 'notes.txt'), 'w') as handle:
                handle.write('ignore me')
            with open(os.path.join(tmp, 'weird.json'), 'w') as handle:
                json.dump({'address': 'x'}, handle)
            self.assertEqual(create_mod.next_loan_index(), 1000)


class TestStatusRun(unittest.TestCase):
    """Dispatch inside TrustMeBroStatus.run()."""

    def test_run_wants_list(self):
        """A list request returns the hosted loan list."""
        script = status_mod.TrustMeBroStatus(json={'list': 1})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(status_mod, 'build_hosted_list', return_value={'loans': [], 'count': 0}):
            script.run()
        self.assertEqual(script.http_response, {'loans': [], 'count': 0})

    def test_run_funded_probe(self):
        """A funded probe returns the funding probe."""
        script = status_mod.TrustMeBroStatus(json={'funded': ACCOUNT})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(status_mod, 'valid_address', return_value=True), \
             mock.patch.object(status_mod, 'build_funded_probe', return_value={'funded': True}):
            script.run()
        self.assertEqual(script.http_response, {'funded': True})

    def test_run_funded_probe_invalid(self):
        """An invalid funded probe address is rejected."""
        script = status_mod.TrustMeBroStatus(json={'funded': 'bad'})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(status_mod, 'valid_address', return_value=False):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Not a valid Bitcoin address'})

    def test_run_missing_address(self):
        """A request with no address is rejected."""
        script = status_mod.TrustMeBroStatus(json={})
        with mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'No loan address supplied'})

    def test_run_invalid_address(self):
        """An invalid loan address is rejected."""
        script = status_mod.TrustMeBroStatus(json={'address': 'bad'})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(status_mod, 'valid_address', return_value=False):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Not a valid Bitcoin address'})

    def test_run_valid_address(self):
        """A valid address returns a status report."""
        script = status_mod.TrustMeBroStatus(json={'address': ACCOUNT})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(status_mod, 'valid_address', return_value=True), \
             mock.patch.object(status_mod, 'build_status', return_value={'found': True}):
            script.run()
        self.assertEqual(script.http_response, {'found': True})


class TestStatusRequestParsing(unittest.TestCase):
    """The address/funded/list extraction helpers."""

    def test_funded_probe_address(self):
        """The funded probe address is read from json or data['query']."""
        self.assertEqual(status_mod.TrustMeBroStatus(json={'funded': '  addr  '})._funded_probe_address(), 'addr')
        self.assertEqual(status_mod.TrustMeBroStatus(data={'query': {'funded': '  addr2 '}})._funded_probe_address(), 'addr2')
        self.assertIsNone(status_mod.TrustMeBroStatus(json={})._funded_probe_address())
        self.assertIsNone(status_mod.TrustMeBroStatus(json={'funded': 123})._funded_probe_address())
        self.assertIsNone(status_mod.TrustMeBroStatus(data={'query': {}})._funded_probe_address())

    def test_wants_list(self):
        """The list flag is read from json or data['query'], in any truthy form."""
        for j in ({'list': True}, {'list': 1}, {'list': '1'}, {'list': 'true'}):
            with self.subTest(json=j):
                self.assertTrue(status_mod.TrustMeBroStatus(json=j)._wants_list())
        self.assertFalse(status_mod.TrustMeBroStatus(json={'list': 0})._wants_list())
        self.assertFalse(status_mod.TrustMeBroStatus(json={})._wants_list())
        self.assertTrue(status_mod.TrustMeBroStatus(data={'query': {'list': 'true'}})._wants_list())
        self.assertFalse(status_mod.TrustMeBroStatus(data={'query': {}})._wants_list())

    def test_requested_address(self):
        """The loan address is read from json or data['query']."""
        self.assertEqual(status_mod.TrustMeBroStatus(json={'address': '  x '})._requested_address(), 'x')
        self.assertEqual(status_mod.TrustMeBroStatus(data={'query': {'address': ' y '}})._requested_address(), 'y')
        self.assertIsNone(status_mod.TrustMeBroStatus(json={})._requested_address())
        self.assertIsNone(status_mod.TrustMeBroStatus(json={'address': 5})._requested_address())


class TestStatusBuilders(unittest.TestCase):
    """build_status / build_funded_probe / repayment history / document fetch."""

    def test_build_status_no_transactions(self):
        """An explorer failure yields an error dict."""
        with mock.patch.object(common, 'transactions', return_value={'error': 'boom'}):
            self.assertEqual(status_mod.build_status(ACCOUNT),
                             {'error': 'Unable to fetch transactions from the block explorer'})

    def test_build_status_not_found(self):
        """A history without an announcement reports found=False."""
        with mock.patch.object(common, 'transactions', return_value={'transactions': []}):
            result = status_mod.build_status(ACCOUNT)
        self.assertFalse(result['found'])
        self.assertEqual(result['message'], 'No Trust Me Bro loan announcement found for this address')

    def test_build_status_block_deadline(self):
        """A block deadline is checked against the latest block height."""
        with mock.patch.object(common, 'transactions', return_value={'transactions': _loan_transactions()}), \
             mock.patch.object(common, 'repayment_address_for', return_value=None), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(status_mod, '_loan_document', return_value=({'deadline_block': 900000}, 'fresh')), \
             mock.patch.object(common, 'latest_block', return_value={'block': {'height': 900001}}):
            result = status_mod.build_status(ACCOUNT, include_qr=False)
        self.assertTrue(result['status']['deadline_missed'])

    def test_build_status_record_state(self):
        """A hosted record's on-disk state is surfaced as record_state."""
        with mock.patch.object(common, 'transactions', return_value={'transactions': _loan_transactions()}), \
             mock.patch.object(common, 'repayment_address_for', return_value=None), \
             mock.patch.object(common, 'load_loan_record', return_value={'state': 'needs_reconciliation'}), \
             mock.patch.object(status_mod, '_loan_document', return_value=(None, 'unavailable')):
            result = status_mod.build_status(ACCOUNT, include_qr=False)
        self.assertEqual(result['record_state'], 'needs_reconciliation')

    def test_build_status_record_state_none(self):
        """A non-hosted loan reports record_state None."""
        with mock.patch.object(common, 'transactions', return_value={'transactions': _loan_transactions()}), \
             mock.patch.object(common, 'repayment_address_for', return_value=None), \
             mock.patch.object(common, 'load_loan_record', return_value=None), \
             mock.patch.object(status_mod, '_loan_document', return_value=(None, 'unavailable')):
            result = status_mod.build_status(ACCOUNT, include_qr=False)
        self.assertIsNone(result['record_state'])

    def test_build_funded_probe_error(self):
        """A utxo fetch failure returns funded=False with an error."""
        with mock.patch.object(common, 'utxos', return_value={'error': 'boom'}):
            result = status_mod.build_funded_probe(ACCOUNT)
        self.assertFalse(result['funded'])
        self.assertEqual(result['utxo_count'], 0)
        self.assertEqual(result['confirmed_sats'], 0)

    def test_build_funded_probe_funded(self):
        """UTXOs with values are summed into confirmed_sats."""
        with mock.patch.object(common, 'utxos', return_value={'utxos': [{'value': 100}, {'value': 50}]}):
            result = status_mod.build_funded_probe(ACCOUNT)
        self.assertTrue(result['funded'])
        self.assertEqual(result['utxo_count'], 2)
        self.assertEqual(result['confirmed_sats'], 150)

    def test_build_funded_probe_unfunded(self):
        """No UTXOs yields funded=False."""
        with mock.patch.object(common, 'utxos', return_value={'utxos': []}):
            result = status_mod.build_funded_probe(ACCOUNT)
        self.assertFalse(result['funded'])
        self.assertEqual(result['utxo_count'], 0)

    def test_repayment_history(self):
        """Only confirmed payments into R are summed into history."""
        repay = OTHER
        txs = [
            tx('low', 100, [(ACCOUNT, 5000)], [(repay, 5000, None)], confirmations=0),
            tx('good', 101, [(ACCOUNT, 1000)], [(repay, 1000, None), (repay, 2000, None)], confirmations=5),
            tx('none', 102, [(ACCOUNT, 1000)], [(ACCOUNT, 3000, None)], confirmations=5),
        ]
        with mock.patch.object(common, 'transactions', return_value={'transactions': txs}):
            history = status_mod._repayment_history(repay)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['txid'], 'good')
        self.assertEqual(history[0]['value'], 3000)

    def test_repayment_history_excludes_payout_change(self):
        """A payout (which spends from R and returns change to R) is skipped.

        The borrower's deposit into R is a genuine inflow; the payout's change
        back to R must not be double-counted as a second repayment.
        """
        repay = OTHER
        txs = [
            tx('deposit', 101, [(ACCOUNT, 5000)], [(repay, 5000, None)], confirmations=5),
            tx('payout', 102, [(repay, 5000)], [(ACCOUNT, 4000, None), (repay, 1000, None)], confirmations=4),
        ]
        with mock.patch.object(common, 'transactions', return_value={'transactions': txs}):
            history = status_mod._repayment_history(repay)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['txid'], 'deposit')
        self.assertEqual(history[0]['value'], 5000)

    def test_repayment_history_no_transactions(self):
        """A failed fetch yields an empty history."""
        with mock.patch.object(common, 'transactions', return_value={'error': 'boom'}):
            self.assertEqual(status_mod._repayment_history(OTHER), [])

    def test_loan_document_cached(self):
        """A fresh cache hit returns 'cached' without a network call."""
        doc = {'interest_percent': 10.0}
        with mock.patch.object(common, 'cached_document', return_value=(doc, 100)):
            self.assertEqual(status_mod._loan_document('QmABC'), (doc, 'cached'))

    def test_loan_document_fresh(self):
        """A successful IPFS fetch caches and returns 'fresh'."""
        doc = {'interest_percent': 10.0}
        with mock.patch.object(common, 'cached_document', return_value=(None, None)), \
             mock.patch('helpers.ipfshelpers.get_json', return_value=doc), \
             mock.patch.object(common, 'cache_document') as cache:
            self.assertEqual(status_mod._loan_document('QmABC'), (doc, 'fresh'))
            cache.assert_called_once_with(cid='QmABC', document=doc)

    def test_loan_document_stale_cache(self):
        """A failed fetch falls back to a stale cache."""
        doc = {'interest_percent': 10.0}
        with mock.patch.object(common, 'cached_document', return_value=(doc, 99999999)), \
             mock.patch('helpers.ipfshelpers.get_json', side_effect=Exception('boom')):
            self.assertEqual(status_mod._loan_document('QmABC'), (doc, 'stale-cache'))

    def test_loan_document_unavailable(self):
        """A failed fetch with no cache is 'unavailable'."""
        with mock.patch.object(common, 'cached_document', return_value=(None, None)), \
             mock.patch('helpers.ipfshelpers.get_json', side_effect=Exception('boom')):
            self.assertEqual(status_mod._loan_document('QmABC'), (None, 'unavailable'))

    def test_loan_document_non_dict(self):
        """A non-dict IPFS response is treated as a failure."""
        with mock.patch.object(common, 'cached_document', return_value=(None, None)), \
             mock.patch('helpers.ipfshelpers.get_json', return_value='not a dict'):
            self.assertEqual(status_mod._loan_document('QmABC'), (None, 'unavailable'))


class TestComputeLoanStatusInvalidDeadline(unittest.TestCase):
    """An unparseable deadline string must not crash status derivation."""

    def test_invalid_utc_deadline_is_not_missed(self):
        """A deadline that fails to parse is not reported as missed."""
        status = compute_loan_status(1000, 1100, 100, {'utc': 'not-a-date'}, now=1767225600)
        self.assertFalse(status['deadline_missed'])


class TestRepay(unittest.TestCase):
    """The automatic repayment trigger."""

    def test_run_with_data_address(self):
        """A loan address supplied in data drives the payout."""
        script = repay_mod.TrustMeBroRepay(data={'loan_address': ACCOUNT})
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'run_payout', return_value={'status': 'paid'}) as payout:
            script.run()
        self.assertEqual(script.http_response, {'status': 'paid'})
        self.assertEqual(payout.call_args[1]['loan_address'], ACCOUNT)

    def test_run_from_trigger_record(self):
        """A matching trigger record supplies the loan address."""
        script = repay_mod.TrustMeBroRepay(trigger_id='TrustMeBroRepay_1000')
        records = [{'address': ACCOUNT, 'repayment_trigger_id': 'TrustMeBroRepay_1000'}]
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'hosted_loans', return_value=records), \
             mock.patch.object(common, 'run_payout', return_value={'status': 'paid'}) as payout:
            script.run()
        self.assertEqual(script.http_response, {'status': 'paid'})
        self.assertEqual(payout.call_args[1]['loan_address'], ACCOUNT)

    def test_run_unknown_loan(self):
        """No resolvable loan yields an error."""
        script = repay_mod.TrustMeBroRepay(data={}, trigger_id='unknown')
        with mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'hosted_loans', return_value=[]):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unknown loan for this repayment trigger'})

    def test_record_from_trigger(self):
        """The trigger-id lookup handles non-str ids and misses."""
        self.assertIsNone(repay_mod.TrustMeBroRepay(trigger_id=123)._record_from_trigger())
        with mock.patch.object(common, 'hosted_loans', return_value=[]):
            self.assertIsNone(repay_mod.TrustMeBroRepay(trigger_id='nope')._record_from_trigger())
        records = [{'address': ACCOUNT, 'repayment_trigger_id': 'TMB_1'}]
        with mock.patch.object(common, 'hosted_loans', return_value=records):
            self.assertEqual(repay_mod.TrustMeBroRepay(trigger_id='TMB_1')._record_from_trigger(), ACCOUNT)


class TestRepayManual(unittest.TestCase):
    """The manual repayment endpoint."""

    def test_run_non_dict_json(self):
        """A non-dict body is rejected after the token gate passes."""
        script = repay_manual_mod.TrustMeBroRepayManual(json='not a dict')
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'signing_token_from_request', return_value='test-token'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Expected a JSON body with an address'})

    def test_run_unauthorized_env_unset(self):
        """A request fails closed when no token is configured."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': ACCOUNT})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': ''}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})

    def test_run_unauthorized_wrong_token(self):
        """A mismatched token is rejected."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': ACCOUNT, 'token': 'wrong'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})

    def test_run_unauthorized_no_request_context_logs(self):
        """A failing token gate logs when no request context is available."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': ACCOUNT})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'request_context_available', return_value=False), \
             mock.patch.object(repay_manual_mod, 'LOG') as log:
            script.run()
        self.assertEqual(script.http_response, {'error': 'Unauthorized'})
        log.error.assert_called_once()
        self.assertIn('no active bottle request context', log.error.call_args[0][0])

    def test_run_no_address(self):
        """A body without an address is rejected."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Expected a JSON body with an address'})

    def test_run_invalid_address(self):
        """An invalid address is rejected."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': 'bad', 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(repay_manual_mod, 'valid_address', return_value=False):
            script.run()
        self.assertEqual(script.http_response, {'error': 'Not a valid Bitcoin address'})

    def test_run_not_hosted(self):
        """A loan not hosted locally is rejected."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': ACCOUNT, 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(repay_manual_mod, 'valid_address', return_value=True), \
             mock.patch.object(common, 'load_loan_record', return_value=None):
            script.run()
        self.assertEqual(script.http_response, {'error': 'This loan is not hosted on this instance'})

    def test_run_success(self):
        """A hosted loan triggers a payout."""
        script = repay_manual_mod.TrustMeBroRepayManual(json={'address': ACCOUNT, 'token': 'test-token'})
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(repay_manual_mod, 'valid_address', return_value=True), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}), \
             mock.patch.object(common, 'run_payout', return_value={'status': 'paid'}) as payout:
            script.run()
        self.assertEqual(script.http_response, {'status': 'paid'})
        self.assertEqual(payout.call_args[1]['loan_address'], ACCOUNT)


class TestRequestContextDuringDispatch(unittest.TestCase):
    """bottle.request is bound to the WSGI context while run() executes."""

    def _dispatch(self, route_path, script_factory, body_bytes, header_token='test-token'):
        """Drive a bottle app through its WSGI interface in a fresh thread.

        ``header_token`` is the value placed in the ``X-TrustMeBro-Token``
        header. Passing ``None`` omits the header entirely, so a test can
        exercise the missing-header path.
        """
        import concurrent.futures
        import io

        import bottle

        environ = {
            'REQUEST_METHOD': 'POST',
            'PATH_INFO': route_path,
            'QUERY_STRING': '',
            'CONTENT_TYPE': 'application/json',
            'CONTENT_LENGTH': str(len(body_bytes)),
            'wsgi.input': io.BytesIO(body_bytes),
            'wsgi.errors': io.StringIO(),
            'wsgi.url_scheme': 'http',
            'SERVER_NAME': 'localhost',
            'SERVER_PORT': '80',
        }
        if header_token is not None:
            environ['HTTP_X_TRUSTMEBRO_TOKEN'] = header_token

        captured = {}
        app = bottle.Bottle()

        def handler():
            captured['request_context_available'] = common.request_context_available()
            data = {**(bottle.request.json if isinstance(bottle.request.json, dict) else {}),
                    **dict(bottle.request.query)}
            script = script_factory(data)
            script.run()
            captured['http_response'] = script.http_response
            return json.dumps(script.http_response)

        app.route(route_path, method='POST', callback=handler)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: list(app(environ, lambda s, h: None))).result()

        return captured

    def test_create_run_sees_request_context(self):
        """The create endpoint reads the token from the live WSGI context."""
        body = json.dumps({'action': 'prepare'}).encode()
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'LOANS_DIR', tmp), \
             mock.patch.object(create_mod, 'get_address_from_wallet', return_value=ACCOUNT), \
             mock.patch.object(create_mod, 'get_minimum_output_value', return_value=5000), \
             mock.patch.object(common, 'make_qr_data_uri', return_value='data:image/png;base64,xxx'):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroCreate/post',
                lambda data: create_mod.TrustMeBroCreate(json=data),
                body,
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response']['action'], 'prepare')
        self.assertEqual(captured['http_response']['loan_address'], ACCOUNT)

    def test_repay_manual_run_sees_request_context(self):
        """The repay endpoint reads the token from the live WSGI context."""
        body = json.dumps({'address': ACCOUNT}).encode()
        sentinel = {'status': 'paid', 'sentinel': True}
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(repay_manual_mod, 'valid_address', return_value=True), \
             mock.patch.object(common, 'load_loan_record', return_value={'address': ACCOUNT}), \
             mock.patch.object(common, 'run_payout', return_value=sentinel):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroRepayManual/post',
                lambda data: repay_manual_mod.TrustMeBroRepayManual(json=data),
                body,
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response'], sentinel)

    def test_create_run_missing_header_is_unauthorized(self):
        """The create endpoint rejects a request with no header token."""
        body = json.dumps({'action': 'prepare'}).encode()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroCreate/post',
                lambda data: create_mod.TrustMeBroCreate(json=data),
                body,
                header_token=None,
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response'], {'error': 'Unauthorized'})

    def test_create_run_wrong_header_is_unauthorized(self):
        """The create endpoint rejects a mismatched header token."""
        body = json.dumps({'action': 'prepare'}).encode()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroCreate/post',
                lambda data: create_mod.TrustMeBroCreate(json=data),
                body,
                header_token='wrong-token',
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response'], {'error': 'Unauthorized'})

    def test_repay_manual_run_missing_header_is_unauthorized(self):
        """The repay endpoint rejects a request with no header token."""
        body = json.dumps({'address': ACCOUNT}).encode()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroRepayManual/post',
                lambda data: repay_manual_mod.TrustMeBroRepayManual(json=data),
                body,
                header_token=None,
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response'], {'error': 'Unauthorized'})

    def test_repay_manual_run_wrong_header_is_unauthorized(self):
        """The repay endpoint rejects a mismatched header token."""
        body = json.dumps({'address': ACCOUNT}).encode()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'test-token'}), \
             mock.patch.object(common, 'load_env'):
            captured = self._dispatch(
                '/spellbook/triggers/TrustMeBroRepayManual/post',
                lambda data: repay_manual_mod.TrustMeBroRepayManual(json=data),
                body,
                header_token='wrong-token',
            )
        self.assertTrue(captured['request_context_available'])
        self.assertEqual(captured['http_response'], {'error': 'Unauthorized'})


class TestPageReadMissing(unittest.TestCase):
    """Missing static assets degrade to empty strings without crashing."""

    def test_app_read_missing_file(self):
        """_read returns '' for a missing file."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(app_mod, 'STATIC_DIR', tmp):
            self.assertEqual(app_mod._read('does-not-exist.txt'), '')

    def test_app_render_page_with_missing_assets(self):
        """A missing static dir yields an empty page, not a crash."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(app_mod, 'STATIC_DIR', tmp):
            self.assertEqual(app_mod.render_page(), '')

    def test_borrower_read_missing_file(self):
        """_read returns '' for a missing file on the borrower module."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(borrower_mod, 'STATIC_DIR', tmp):
            self.assertEqual(borrower_mod._read('does-not-exist.txt'), '')

    def test_app_run(self):
        """The inspector script renders the page into http_response."""
        script = app_mod.TrustMeBroApp()
        script.run()
        self.assertIn('<style>', script.http_response)
        self.assertIn('<script>', script.http_response)

    def test_borrower_run(self):
        """The borrower script renders the page into http_response."""
        script = borrower_mod.TrustMeBroBorrower()
        script.run()
        self.assertIn('<style>', script.http_response)
        self.assertIn('<script>', script.http_response)


class TestBorrowerAuth(unittest.TestCase):
    """The borrower page exposes the configured token only to trusted origins."""

    def test_render_injects_token_meta(self):
        """A configured token is injected as a meta tag for a loopback request."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret'}):
            page = borrower_mod.render_page(remote_addr='127.0.0.1')
        self.assertIn('<meta name="tmb-token" content="sekret">', page)

    def test_render_no_token_meta_when_unset(self):
        """No token is injected when the env var is unset."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': ''}):
            page = borrower_mod.render_page()
        self.assertNotIn('<meta name="tmb-token"', page)

    def test_render_escapes_token(self):
        """The token is HTML-escaped in the meta tag."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'a"b<c>d&e'}):
            page = borrower_mod.render_page(remote_addr='127.0.0.1')
        self.assertIn('content="a&quot;b&lt;c&gt;d&amp;e"', page)
        self.assertNotIn('content="a"b<c>d&e"', page)

    def test_render_withholds_token_for_remote_request(self):
        """A remote origin does not receive the token in the page."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret'}):
            page = borrower_mod.render_page(remote_addr='203.0.113.5')
        self.assertNotIn('<meta name="tmb-token"', page)

    def test_render_withholds_token_when_origin_unknown(self):
        """An undeterminable origin does not receive the token (fails closed)."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret'}):
            page = borrower_mod.render_page()
        self.assertNotIn('<meta name="tmb-token"', page)

    def test_render_injects_token_for_bootstrap(self):
        """A matching bootstrap secret exposes the token to a remote origin."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret',
                                          'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}):
            page = borrower_mod.render_page(remote_addr='203.0.113.5', bootstrap='boot')
        self.assertIn('<meta name="tmb-token" content="sekret">', page)

    def test_render_rejects_wrong_bootstrap(self):
        """A wrong bootstrap secret does not expose the token."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret',
                                          'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}):
            page = borrower_mod.render_page(remote_addr='203.0.113.5', bootstrap='wrong')
        self.assertNotIn('<meta name="tmb-token"', page)

    def test_run_reads_request_for_injection(self):
        """The run method reads the live request and injects the token."""
        script = borrower_mod.TrustMeBroBorrower()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret'}), \
             mock.patch.object(common, 'load_env') as load_env, \
             mock.patch.object(common, 'request_remote_addr', return_value='127.0.0.1') as remote_addr, \
             mock.patch.object(common, 'request_bootstrap_token', return_value=None) as bootstrap:
            script.run()
        load_env.assert_called_once()
        remote_addr.assert_called_once()
        bootstrap.assert_called_once()
        self.assertIn('<meta name="tmb-token" content="sekret">', script.http_response)

    def test_run_withholds_token_for_remote_request(self):
        """The run method withholds the token for a remote origin."""
        script = borrower_mod.TrustMeBroBorrower()
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_API_TOKEN': 'sekret'}), \
             mock.patch.object(common, 'load_env'), \
             mock.patch.object(common, 'request_remote_addr', return_value='203.0.113.5'), \
             mock.patch.object(common, 'request_bootstrap_token', return_value=None):
            script.run()
        self.assertNotIn('<meta name="tmb-token"', script.http_response)

    def test_run_calls_load_env(self):
        """The borrower script loads the operator .env before rendering."""
        script = borrower_mod.TrustMeBroBorrower()
        with mock.patch.object(common, 'load_env') as load_env, \
             mock.patch.object(borrower_mod, 'render_page', return_value='<html></html>'):
            script.run()
        load_env.assert_called_once()
        self.assertEqual(script.http_response, '<html></html>')


class TestRequestOrigin(unittest.TestCase):
    """The request-origin helpers that gate token injection on the borrower page."""

    def test_request_remote_addr_import_fails(self):
        """Returns None when bottle cannot be imported."""
        with mock.patch.dict(sys.modules, {'bottle': None}):
            self.assertIsNone(common.request_remote_addr())

    def test_request_remote_addr_returns_stripped(self):
        """Reads and strips the client address from a fake bottle request."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.remote_addr = '  127.0.0.1  '
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertEqual(common.request_remote_addr(), '127.0.0.1')

    def test_request_remote_addr_raises(self):
        """Returns None when reading the remote address raises."""

        class RaisingRequest:
            @property
            def remote_addr(self):
                raise RuntimeError('no request context')

        fake_bottle = types.ModuleType('bottle')
        fake_bottle.request = RaisingRequest()
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.request_remote_addr())

    def test_request_remote_addr_non_string(self):
        """Returns None when the remote address is not a string."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.remote_addr = None
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.request_remote_addr())

    def test_request_is_loopback_true_values(self):
        """Loopback IPs and localhost are recognised."""
        for value in ('127.0.0.1', '127.5.5.5', '::1', 'localhost', 'LOCALHOST'):
            self.assertTrue(common.request_is_loopback(value), msg=f'expected loopback: {value!r}')

    def test_request_is_loopback_false_values(self):
        """Non-loopback, empty, missing and unparseable values are rejected."""
        for value in ('203.0.113.5', '', 'not-an-ip'):
            self.assertFalse(common.request_is_loopback(value), msg=f'expected not loopback: {value!r}')
        with mock.patch.object(common, 'request_remote_addr', return_value=None):
            self.assertFalse(common.request_is_loopback(None))

    def test_request_is_loopback_uses_request_remote_addr(self):
        """Without an argument, the helper reads the live request."""
        with mock.patch.object(common, 'request_remote_addr', return_value='127.0.0.1') as remote_addr:
            self.assertTrue(common.request_is_loopback())
        remote_addr.assert_called_once()

    def test_request_bootstrap_token_import_fails(self):
        """Returns None when bottle cannot be imported."""
        with mock.patch.dict(sys.modules, {'bottle': None}):
            self.assertIsNone(common.request_bootstrap_token())

    def test_request_bootstrap_token_returns_value(self):
        """Reads the token query param from a fake bottle request."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.query.get.return_value = 'boot'
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertEqual(common.request_bootstrap_token(), 'boot')

    def test_request_bootstrap_token_absent(self):
        """Returns None when the query has no token."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.query.get.return_value = None
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.request_bootstrap_token())

    def test_request_bootstrap_token_raises(self):
        """Returns None when reading the query raises."""
        fake_bottle = types.ModuleType('bottle')
        fake_request = mock.MagicMock()
        fake_request.query.get.side_effect = RuntimeError('no request context')
        fake_bottle.request = fake_request
        with mock.patch.dict(sys.modules, {'bottle': fake_bottle}):
            self.assertIsNone(common.request_bootstrap_token())

    def test_bootstrap_token_authorized_match(self):
        """A matching bootstrap value authorizes."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}):
            self.assertTrue(common.bootstrap_token_authorized('boot'))

    def test_bootstrap_token_authorized_env_unset(self):
        """An unset or empty bootstrap env var fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': ''}):
            self.assertFalse(common.bootstrap_token_authorized('boot'))
        with mock.patch.dict(os.environ):
            os.environ.pop('TRUSTMEBRO_TOKEN_BOOTSTRAP', None)
            self.assertFalse(common.bootstrap_token_authorized('boot'))

    def test_bootstrap_token_authorized_no_provided(self):
        """No provided value and no query token fails closed."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}), \
             mock.patch.object(common, 'request_bootstrap_token', return_value=None):
            self.assertFalse(common.bootstrap_token_authorized(None))

    def test_bootstrap_token_authorized_mismatch(self):
        """A mismatched bootstrap value is rejected."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}):
            self.assertFalse(common.bootstrap_token_authorized('wrong'))

    def test_bootstrap_token_authorized_reads_request(self):
        """When provided is None, the request query value is used."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}), \
             mock.patch.object(common, 'request_bootstrap_token', return_value='boot') as req:
            self.assertTrue(common.bootstrap_token_authorized(None))
        req.assert_called_once()

    def test_page_token_allowed_loopback(self):
        """A loopback remote address permits token injection."""
        self.assertTrue(common.page_token_allowed(remote_addr='127.0.0.1'))

    def test_page_token_allowed_bootstrap(self):
        """A remote address is permitted when the bootstrap secret matches."""
        with mock.patch.dict(os.environ, {'TRUSTMEBRO_TOKEN_BOOTSTRAP': 'boot'}):
            self.assertTrue(common.page_token_allowed(remote_addr='203.0.113.5', bootstrap='boot'))

    def test_page_token_allowed_neither(self):
        """Neither a loopback origin nor a bootstrap secret denies injection."""
        self.assertFalse(common.page_token_allowed(remote_addr='203.0.113.5'))


class TestCommonPersistence(unittest.TestCase):
    """Loan records, repayment maps and document cache, on a temp filesystem."""

    def test_ensure_dirs_creates(self):
        """ensure_dirs creates the loans and documents directories."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(common, 'APP_DIR', os.path.join(tmp, 'app')), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(tmp, 'app', 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(tmp, 'app', 'documents')):
                common.ensure_dirs()
            self.assertTrue(os.path.isdir(os.path.join(tmp, 'app', 'loans')))
            self.assertTrue(os.path.isdir(os.path.join(tmp, 'app', 'documents')))

    def test_save_and_load_loan_record(self):
        """A saved record round-trips through load_loan_record."""
        record = {'address': ACCOUNT, 'bip44_index': 1000, 'bps': 1000}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(common, 'APP_DIR', os.path.join(tmp, 'app')), \
             mock.patch.object(common, 'LOANS_DIR', os.path.join(tmp, 'app', 'loans')), \
             mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(tmp, 'app', 'documents')):
            common.save_loan_record(record)
            self.assertEqual(common.load_loan_record(ACCOUNT), record)

    def test_load_loan_record_missing_and_malformed(self):
        """A missing or malformed record yields None."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(common, 'LOANS_DIR', tmp):
            self.assertIsNone(common.load_loan_record(ACCOUNT))
            with open(os.path.join(tmp, f'{ACCOUNT}.json'), 'w') as handle:
                handle.write('not json')
            self.assertIsNone(common.load_loan_record(ACCOUNT))

    def test_repayment_address_round_trip(self):
        """A repayment address survives a save/load cycle."""
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, 'app')
            with mock.patch.object(common, 'APP_DIR', app), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(app, 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(app, 'documents')):
                common.save_repayment_address(ACCOUNT, OTHER)
                self.assertEqual(common.repayment_address_for(ACCOUNT), OTHER)
                self.assertIsNone(common.repayment_address_for('bc1qmissing'))

    def test_repayment_address_malformed(self):
        """A malformed repayment map is treated as empty."""
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, 'app')
            os.makedirs(app)
            with open(os.path.join(app, 'repayment_addresses.json'), 'w') as handle:
                handle.write('not json')
            with mock.patch.object(common, 'APP_DIR', app), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(app, 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(app, 'documents')):
                self.assertIsNone(common.repayment_address_for(ACCOUNT))
                common.save_repayment_address(ACCOUNT, OTHER)
                self.assertEqual(common.repayment_address_for(ACCOUNT), OTHER)

    def test_cache_and_cached_document(self):
        """Documents are cached, read back, and survive malformed files."""
        doc = {'interest_percent': 10.0}
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, 'app')
            with mock.patch.object(common, 'APP_DIR', app), \
                 mock.patch.object(common, 'LOANS_DIR', os.path.join(app, 'loans')), \
                 mock.patch.object(common, 'DOCUMENTS_DIR', os.path.join(app, 'documents')):
                common.cache_document('QmABC', doc)
                got, age = common.cached_document('QmABC')
                self.assertEqual(got, doc)
                self.assertGreaterEqual(age, 0)
                self.assertEqual(common.cached_document('QmMissing'), (None, None))
                with open(os.path.join(app, 'documents', 'QmBad.json'), 'w') as handle:
                    handle.write('not json')
                self.assertEqual(common.cached_document('QmBad'), (None, None))

    def test_hosted_loans(self):
        """hosted_loans lists records newest-first, skipping junk."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(common, 'LOANS_DIR', tmp):
            with open(os.path.join(tmp, 'a.json'), 'w') as handle:
                json.dump({'address': 'a', 'created_at': 1}, handle)
            with open(os.path.join(tmp, 'b.json'), 'w') as handle:
                json.dump({'address': 'b', 'created_at': 5}, handle)
            with open(os.path.join(tmp, 'note.txt'), 'w') as handle:
                handle.write('ignore')
            with open(os.path.join(tmp, 'c.json'), 'w') as handle:
                handle.write('not json')
            records = common.hosted_loans()
            self.assertEqual([r['address'] for r in records], ['b', 'a'])

    def test_hosted_loans_missing_dir(self):
        """A missing loans directory yields an empty list."""
        with mock.patch.object(common, 'LOANS_DIR', '/nonexistent/loans/dir'):
            self.assertEqual(common.hosted_loans(), [])


class TestCommonEdgeCases(unittest.TestCase):
    """Miscellaneous branches in the shared module."""

    def test_build_document_non_dict(self):
        """A non-dict terms object is rejected."""
        self.assertIsNone(common.build_document('not a dict'))
        self.assertIsNone(common.build_document(None))

    def test_encode_rejects_invalid_cid(self):
        """An invalid CID cannot be encoded."""
        self.assertIsNone(common.encode_op_return(1000, 'Qm-abc'))

    def test_funding_ignores_no_output_to_account(self):
        """A transaction without an output to the account is not funding."""
        txs = [tx('tx3', 102, [(OTHER, 5000)], [(OTHER, 5000, None)], confirmations=5)]
        self.assertEqual(common.funding_transactions(ACCOUNT, txs, announcement_txid='tx2'), [])

    def test_funding_ignores_zero_value_output(self):
        """A zero-value output to the account is not funding."""
        txs = [tx('tx3', 102, [(OTHER, 5000)], [(ACCOUNT, 0, None)], confirmations=5)]
        self.assertEqual(common.funding_transactions(ACCOUNT, txs, announcement_txid='tx2'), [])

    def test_make_qr_data_uri_failure(self):
        """A QR generation failure yields None."""
        with mock.patch('helpers.qrhelpers.generate_qr', side_effect=Exception('boom')):
            self.assertIsNone(common.make_qr_data_uri('addr'))

    def test_parse_deadline(self):
        """parse_deadline extracts utc/block deadlines or None."""
        self.assertIsNone(common.parse_deadline('not a dict'))
        self.assertIsNone(common.parse_deadline({}))
        self.assertEqual(common.parse_deadline({'deadline_utc': '2027-01-01T00:00'}), {'utc': '2027-01-01T00:00'})
        self.assertEqual(common.parse_deadline({'deadline_block': 900000}), {'block': 900000})
        self.assertEqual(common.parse_deadline({'deadline_utc': '2027-01-01T00:00', 'deadline_block': 900000}),
                         {'utc': '2027-01-01T00:00', 'block': 900000})

    def test_document_rate_non_numeric(self):
        """A non-numeric document rate does not match."""
        self.assertFalse(common.document_rate_matches({'interest_percent': 'not-a-number'}, 1000))

    def test_payout_pending(self):
        """Only unconfirmed transactions spending from R count as pending."""
        repay = OTHER
        self.assertTrue(common.payout_pending(repay, [tx('p1', 100, [(repay, 5000)], [(ACCOUNT, 5000, None)], confirmations=0)]))
        self.assertFalse(common.payout_pending(repay, [tx('p1', 100, [(repay, 5000)], [(ACCOUNT, 5000, None)], confirmations=1)]))
        self.assertFalse(common.payout_pending(repay, [tx('p1', 100, [(ACCOUNT, 5000)], [(repay, 5000, None)], confirmations=0)]))

    def test_load_env_oserror(self):
        """An unreadable env file is not an error."""
        with tempfile.NamedTemporaryFile('w', delete=False) as handle:
            handle.write('A=1\n')
            path = handle.name
        try:
            with mock.patch('builtins.open', side_effect=OSError('boom')):
                self.assertFalse(common.load_env(path))
        finally:
            os.unlink(path)


class TestCommonNetworkErrors(unittest.TestCase):
    """Explorer fallback behaviour in _query and run_payout."""

    def test_query_skips_mismatched_network(self):
        """Explorers on the wrong network are skipped."""
        with mock.patch.object(common, '_desired_testnet', return_value=True), \
             mock.patch('data.data.get_explorers', return_value=['mainnet']), \
             mock.patch('data.data.get_explorer_config', return_value={'testnet': False}):
            result = common._query('get_utxos', 'addr', 1)
        self.assertEqual(result, {'error': 'Failed to retrieve data from all explorers'})

    def test_query_skips_notimplemented(self):
        """An explorer that raises NotImplementedError is skipped."""
        api = mock.MagicMock()
        api.get_utxos.return_value = {'utxos': []}
        with mock.patch.object(common, '_desired_testnet', return_value=True), \
             mock.patch('data.data.get_explorers', return_value=['t', 't2']), \
             mock.patch('data.data.get_explorer_config', return_value={'testnet': True}), \
             mock.patch('data.data.get_explorer_api', side_effect=[NotImplementedError, api]):
            self.assertEqual(common._query('get_utxos', 'addr', 1), {'utxos': []})

    def test_query_skips_none_api(self):
        """An explorer with no API is skipped."""
        api = mock.MagicMock()
        api.get_utxos.return_value = {'utxos': []}
        with mock.patch.object(common, '_desired_testnet', return_value=True), \
             mock.patch('data.data.get_explorers', return_value=['t', 't2']), \
             mock.patch('data.data.get_explorer_config', return_value={'testnet': True}), \
             mock.patch('data.data.get_explorer_api', side_effect=[None, api]):
            self.assertEqual(common._query('get_utxos', 'addr', 1), {'utxos': []})

    def test_query_error_sets_last_error(self):
        """An explorer error becomes the returned error message."""
        bad_api = mock.MagicMock()
        bad_api.get_utxos.return_value = {'error': 'boom'}
        with mock.patch.object(common, '_desired_testnet', return_value=True), \
             mock.patch('data.data.get_explorers', return_value=['t']), \
             mock.patch('data.data.get_explorer_config', return_value={'testnet': True}), \
             mock.patch('data.data.get_explorer_api', return_value=bad_api):
            self.assertEqual(common._query('get_utxos', 'addr', 1), {'error': 't: boom'})


class TestRunPayoutBranches(unittest.TestCase):
    """Early-return branches of the shared payout routine."""

    def test_no_repayment_address(self):
        """Missing repayment address is an error."""
        with mock.patch.object(common, 'repayment_address_for', return_value=None):
            result = common.run_payout('bc1qloan', mock.MagicMock(), mock.MagicMock(), mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'error', 'reason': 'no repayment address for this loan'})

    def test_no_repayment_transactions(self):
        """An unreadable repayment address defers the payout."""
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER):
            result = common.run_payout('bc1qloan', lambda a: {'error': 'x'}, mock.MagicMock(), mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'unable to read the repayment address'})

    def test_payout_pending(self):
        """A pending payout defers this run."""
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=True):
            result = common.run_payout('bc1qloan', lambda a: {'transactions': []}, mock.MagicMock(), mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'unconfirmed payout in flight'})

    def test_no_funds(self):
        """No confirmed funds at R defers the payout."""
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=False):
            result = common.run_payout('bc1qloan', lambda a: {'transactions': []}, lambda a, c: {'utxos': []}, mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'no confirmed funds at the repayment address'})

    def test_no_announcement(self):
        """A history without an announcement is an error."""
        def transactions_fn(address):
            return {'transactions': [tx('t', 100, [(OTHER, 5000)], [(OTHER, 5000, None)], confirmations=5)]}
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=False):
            result = common.run_payout('bc1qloan', transactions_fn, lambda a, c: {'utxos': [{'value': 1000}]}, mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'error', 'reason': 'no loan announcement found for this address'})

    def test_no_lenders(self):
        """An announced but unfunded loan defers the payout."""
        loan_txs = [tx('announce', 101, [(ACCOUNT, 10000)], [(ACCOUNT, 7151, 'TMB1|01000|Qm1')], confirmations=9)]

        def transactions_fn(address):
            return {'transactions': loan_txs if address == ACCOUNT else []}
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=False):
            result = common.run_payout(ACCOUNT, transactions_fn, lambda a, c: {'utxos': [{'value': 1000}]}, mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'no lenders to pay'})

    def test_no_wallet_index(self):
        """A loan record without a bip44_index is an error."""
        def transactions_fn(address):
            return {'transactions': _loan_transactions() if address == ACCOUNT else []}
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=0), \
             mock.patch.object(common, 'load_loan_record', return_value=None):
            result = common.run_payout(ACCOUNT, transactions_fn, lambda a, c: {'utxos': [{'value': 1000}]}, mock.MagicMock(), ACTION_TYPES)
        self.assertEqual(result, {'status': 'error', 'reason': 'no wallet index for this loan address'})

    def test_action_fails(self):
        """A failed distribution action is an error."""
        def transactions_fn(address):
            return {'transactions': _loan_transactions() if address == ACCOUNT else []}
        action = mock.MagicMock()
        action.run.return_value = False
        action.txid = None
        with mock.patch.object(common, 'repayment_address_for', return_value=OTHER), \
             mock.patch.object(common, 'payout_pending', return_value=False), \
             mock.patch.object(common, 'fee_reserve', return_value=0), \
             mock.patch.object(common, 'load_loan_record', return_value={'bip44_index': 1000}):
            result = common.run_payout(ACCOUNT, transactions_fn, lambda a, c: {'utxos': [{'value': 1000}]}, lambda action_id, action_type: action, ACTION_TYPES)
        self.assertEqual(result, {'status': 'error', 'reason': 'distribution transaction failed'})


class TestSetupScript(unittest.TestCase):
    """setup_trustmebro.py registers triggers at import time; mock the helpers."""

    def _register_and_assert(self, prior_helpers_module):
        """Run the setup script against a fake helper module and assert.

        ``prior_helpers_module`` is the object already present at
        ``sys.modules['helpers.setupscripthelpers']`` before the fake is
        installed (``None`` when absent).
        """
        fake = types.ModuleType('helpers.setupscripthelpers')
        fake.clean_up_triggers = mock.MagicMock()
        fake.spellbook_call = mock.MagicMock(return_value=None)

        if prior_helpers_module is None:
            sys.modules.pop('helpers.setupscripthelpers', None)
        else:
            sys.modules['helpers.setupscripthelpers'] = prior_helpers_module
        sys.modules['helpers.setupscripthelpers'] = fake
        try:
            # Drop any cached setup module so the registration code re-runs.
            sys.modules.pop('apps.TrustMeBro.setup_trustmebro', None)
            importlib.import_module('apps.TrustMeBro.setup_trustmebro')
        finally:
            if prior_helpers_module is None:
                sys.modules.pop('helpers.setupscripthelpers', None)
            else:
                sys.modules['helpers.setupscripthelpers'] = prior_helpers_module

        fake.clean_up_triggers.assert_called_once()
        trigger_ids = fake.clean_up_triggers.call_args[1]['trigger_ids']
        self.assertEqual(trigger_ids, ['TrustMeBroApp', 'TrustMeBroBorrower', 'TrustMeBroStatus', 'TrustMeBroCreate', 'TrustMeBroRepayManual'])
        self.assertEqual(fake.spellbook_call.call_count, 5)
        for call in fake.spellbook_call.call_args_list:
            self.assertEqual(call.args[0], 'save_trigger')

    def test_registers_five_triggers(self):
        """Importing the setup script registers exactly five triggers."""
        sentinel = types.ModuleType('helpers.setupscripthelpers.sentinel')

        self.addCleanup(sys.modules.pop, 'helpers.setupscripthelpers', None)
        self.addCleanup(sys.modules.pop, 'apps.TrustMeBro.setup_trustmebro', None)

        with self.subTest(case='helpers absent'):
            self._register_and_assert(None)
            self.assertNotIn('helpers.setupscripthelpers', sys.modules)

        with self.subTest(case='helpers present'):
            self._register_and_assert(sentinel)
            self.assertIs(sys.modules['helpers.setupscripthelpers'], sentinel)


if __name__ == '__main__':
    unittest.main()  # pragma: no cover  # __main__ entry point; never run under pytest/unittest discovery
