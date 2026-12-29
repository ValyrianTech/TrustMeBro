# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- **Write endpoints now require a shared secret.** The `TrustMeBroCreate` and
  `TrustMeBroRepayManual` HTTP POST endpoints were previously unauthenticated.
  They now fail closed unless the request carries a token — either as a `token`
  field in the JSON body or as the `X-TrustMeBro-Token` header — matching the
  `TRUSTMEBRO_API_TOKEN` environment variable (loaded from the operator's
  `.env`). A request without a matching token is rejected with `Unauthorized`.
  The borrower page injects the configured token into itself so the operator
  flow keeps working.
- **Borrower page no longer leaks the write token to arbitrary visitors.** The
  borrower page is served by the same unauthenticated GET trigger as the
  read-only inspector, so injecting the shared `TRUSTMEBRO_API_TOKEN` into it
  would hand the secret to anyone who can reach the page. The token is now
  injected only for loopback origins (`127.0.0.1`, `::1`, or `localhost`) or
  when the optional `TRUSTMEBRO_TOKEN_BOOTSTRAP` secret is presented as a
  `token` query parameter; every other visitor gets the page without the token.
  The threat model is documented in the module and in the README.

### Fixed

- **Loan records are persisted as soon as the announcement broadcasts.**
  `TrustMeBroCreate` previously derived the repayment address and armed the
  repayment trigger *before* writing the loan record, so a failure (or
  interruption) between the broadcast and the record write left the announcement
  permanently on chain while this instance had no loan record, no repayment
  address mapping and no repayment trigger — lenders could never be paid. The
  txid-carrying record is now saved immediately after a successful broadcast
  (with `state: 'announcement_broadcast'`), and the repayment derivation,
  address mapping and trigger arming are each guarded: a failure is logged as
  critical for manual reconciliation, but the record is still persisted and the
  request still succeeds. The record is finalised to `state: 'active'` when
  repayment setup succeeds, and to `state: 'needs_reconciliation'` when it did
  not (so partial loans remain identifiable on disk).
- **Under-funded payouts no longer promise more than what is available.**
  `TrustMeBroCommon.run_payout` previously passed the full per-lender
  outstanding amounts in `action.distribution` while setting `amount = 0`, which
  relied on the framework treating the values as relative shares and ignored
  the transaction fee, so distribution amounts could exceed available funds and
  per-lender accounting could silently diverge. The payout now reserves an
  estimated transaction fee (`fee_reserve`) and, when the repayment address `R`
  holds at most the total still owed, pre-scales the distribution to
  `available - fee_reserve` via `scale_distribution` (exact integer maths) so
  the sum of the shares never exceeds what is actually on hand. This also
  changes the exactly-funded boundary (`available == total_outstanding`): on
  `main` that case passed the full outstanding amounts to the distribution,
  relying on the framework to treat them as shares and take the fee from the
  outputs, whereas now it is pre-scaled to `available - fee_reserve`, so at
  exact funding lenders receive slightly less than the full outstanding
  schedule. When the scaled distribution is empty (the balance is too small to
  pay even one lender a non-zero amount after the reserve) the payout defers
  instead of broadcasting.
- **Payout amount is sent as all available funds.** `TrustMeBroCommon.run_payout`
  now passes `amount = 0` to `SendTransactionAction` to send all available
  funds, which is what an under-funded or exactly-funded repayment needs: the
  framework then subtracts the fee from the receiving outputs, so there is no
  change output required to absorb it. It passes the specific `total_outstanding`
  only when the repayment address `R` holds more than what is still owed and
  that excess exceeds the plain fee reserve (see below), leaving
  the excess as change back to `R`. The earlier
  `amount = min(available, total_outstanding)` change was reverted because a
  specific amount equal to the full available balance produces a zero/negative
  change output that cannot absorb the fee and aborts the payout.
- **A small over-funded excess no longer gets consumed by the fee.**
  `TrustMeBroCommon.run_payout` previously treated any over-funded loan the
  same way: it sent the exact `total_outstanding` and covered the fee from the
  excess left at `R`. When that excess was smaller than the estimated fee
  reserve, the change output back to `R` could be drained by the transaction
  fee (and the framework could abort the payout). The branch condition now
  distinguishes the two over-funded cases using the plain fee reserve
  (`reserve = fee_reserve(len(outstanding), ...)`, the reserve for the payout
  outputs only, with no change output). Only when the excess over the
  outstanding total strictly exceeds that plain reserve
  (`available - total_outstanding > reserve`) does the payout send exactly
  `total_outstanding` with the excess left at `R` as change; whenever the excess
  does not exceed the plain reserve (`available - total_outstanding <= reserve`),
  the payout instead routes into the pre-scaling path
  (`distribution = scale_distribution(outstanding, budget)` with `amount = 0`).
  With `amount == 0` the framework sends the whole available balance regardless
  of the distribution's magnitudes, so any excess above the plain reserve would
  otherwise over-pay; this threshold is therefore the plain reserve rather than
  a change-output-aware reserve. The pre-scaling branch has no change output, so
  it keeps the plain `fee_reserve(len(outstanding), ...)` reserve for its budget.
  The pre-scaling budget is capped at `total_outstanding` and each scaled share
  is clamped to the lender's outstanding amount, so this `amount == 0` branch
  can never over-pay a lender more than is still owed (rather than relying on
  `scale_distribution`'s identity shortcut when the budget covers the total).
- **Repayment history no longer double-counts payout change.** A payout spends
  *from* the repayment address `R` and returns change back to `R`, which the
  history was previously counting as a fresh repayment.
  `TrustMeBroStatus._repayment_history` now skips any transaction whose inputs
  spend from `R`, so only genuine inflows into `R` appear in the repayment
  history.
- **Payouts are serialised per loan to prevent double-payment.**
  `TrustMeBroCommon.run_payout` now holds a per-loan cross-process advisory
  `flock` (via a new `loan_lock` context manager) around the entire
  read-compute-broadcast sequence, so the automatic `Received` repayment
  trigger and the manual repay HTTP endpoint cannot both pass the
  `payout_pending` check and pay lenders twice. The lock file is deliberately
  never deleted, to avoid the classic lockfile replacement race.

### Added

- **Expanded test coverage.** `test_trustmebro.py` grew substantially (over
  1000 added lines of new test cases). The suite remains a `unittest` suite,
  run under pytest.
- **`conftest.py`** at the repo root: pytest configuration that locates the
  installed Valyrian Spellbook root whose `apps/TrustMeBro` symlinks to this
  checkout and puts it on `sys.path`, so the app's tests can be run directly
  from a repo checkout.
- **`mypy.ini`** at the repo root with `[mypy]` / `ignore_missing_imports =
  True`.
- **`pyproject.toml`** at the repo root with a `[tool.ruff]`
  `target-version = "py310"` config, so ruff no longer suggests the Python
  3.11-only `datetime.UTC` alias (UP017) on code that must stay compatible with
  Python 3.10.
- **Fee-reserve and distribution-scaling helpers** in `TrustMeBroCommon`:
  `fee_reserve(num_outputs, sat_per_byte=None, num_inputs=None)` estimates the
  payout transaction fee (fixed overhead plus an input count sized from the
  actual number of spendable UTXOs at the repayment address R — with a default
  of two inputs when the count is unknown — plus 34 bytes per lender output,
  multiplied by a satoshi-per-byte rate fetched from
  `helpers.feehelpers.get_high_priority_fee` with a fallback to
  `DEFAULT_FEE_RATE_SAT_PER_BYTE` on any failure — a fee lookup can never break
  a payout), and `scale_distribution(outstanding, budget)` splits a budget
  across lenders in proportion to what each is still owed using exact integer
  maths, dropping shares that round down to zero and never exceeding the
  budget. `run_payout` uses both to keep under-funded payouts solvent.
- **Payout lock coverage.** The test suite gained a `TestLoanLock` class
  (covering lock file creation/reacquisition and lock release on exception)
  plus a test that the lock is held across the broadcast.

### Changed

- **Lint/style cleanup:** ruff auto-fixes applied; legacy `%` formatting
  converted to f-strings and `str.format`; `str.removeprefix('/ipfs/')` replaces
  a manual slice; and the `# -*- coding: utf-8 -*-` file headers were removed.
- **`TrustMeBroCreate`** deadline validation was simplified (nested
  `deadline_utc` check flattened), and the repayment trigger id is now the
  f-string `TrustMeBroRepay_{index}` (cosmetic only; no behaviour change).
- **The token gate now logs a distinct diagnostic when no bottle request
  context is available.** `TrustMeBroCommon` gained a public
  `request_context_available()` helper (True only when `bottle.request` is bound
  to a genuine WSGI request) and `signing_token_from_request()` now logs a
  distinct warning per failure mode (bottle not importable, no active request
  context, header read failure, or an absent header with no context) instead of
  silently swallowing every exception into `None`. `TrustMeBroCreate` and
  `TrustMeBroRepayManual` log a distinct error when their token gate fails
  closed for lack of a request context. Authorization behaviour is unchanged;
  this only adds debuggability.
- **`.gitignore`** now ignores the `.SWE/` directory.
