# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **Partial repayments paid lenders nothing.** `TrustMeBroCommon.run_payout`
  calculated the payout amount backwards:
  `amount = 0 if available <= total_outstanding else total_outstanding`. As a
  result, a partial repayment whose received amount was at or below the total
  still outstanding paid lenders nothing at all. The calculation is now
  `amount = min(available, total_outstanding)`, so a partial repayment
  distributes whatever has arrived at the repayment address `R`, pro-rata, up
  to what each lender is still owed.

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

### Changed

- **Lint/style cleanup:** ruff auto-fixes applied; legacy `%` formatting
  converted to f-strings and `str.format`; `str.removeprefix('/ipfs/')` replaces
  a manual slice; and the `# -*- coding: utf-8 -*-` file headers were removed.
- **`TrustMeBroStatus._loan_document`** now raises
  `TypeError('document is not a dict')` instead of `ValueError` when an IPFS
  document is not a dict.
- **`TrustMeBroCreate`** deadline validation was simplified (nested
  `deadline_utc` check flattened), and the repayment trigger id is now the
  f-string `TrustMeBroRepay_{index}` (cosmetic only; no behaviour change).
- **`.gitignore`** now ignores the `.SWE/` directory.
