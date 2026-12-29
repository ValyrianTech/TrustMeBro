# Trust Me Bro Protocol

A Bitcoin loan register. Not a lending protocol. Not escrow.

A loan here is a **promise**, recorded on chain and measured over time. The app
cannot make anyone repay. It records what was promised, what was lent, what was
repaid, and when — and it is honest that this is the whole of what it does.

Lending through it is exactly as risky as trusting the stranger behind an
address. The value it offers is a **public, chain-verifiable record of whether
that trust was honoured**. Everything else is up to the people involved.

All amounts are in Bitcoin. There is no fiat conversion anywhere in this app.


## How a loan works

1. **Announce.** The borrower runs this app, generates a fresh loan address `A`,
sends it a small amount, and the app spends that back to `A` in a transaction
carrying an OP_RETURN. Because the announcement is spent *from* `A`, it proves
the borrower controls `A`'s key at announcement time.

2. **Lend.** Anyone sends BTC to `A`. The total received is the principal.

3. **Repay.** The borrower sends BTC (full, partial, any time) to the loan's
   **repayment address** `R`, shown on the loan's page. The app automatically
   distributes whatever arrives at `R` back to the lenders, paying down what each
   is still owed (their contribution plus interest, minus anything already paid).
   A lender who has already been repaid in full is not paid again, and any excess
   beyond what is still owed stays at `R`. A partial repayment sends all
   available funds when they are at or below what is owed; when the balance at
   `R` exceeds what is owed, it sends exactly the total still outstanding and
   the excess stays at `R` as change, but only when that excess actually
   strictly exceeds the change-output-aware reserve — a reserve that, for this
   over-funded branch, accounts for the change output itself as an extra
   transaction output (`fee_reserve(len(outstanding) + 1, ...)`). If the excess
   is at most that change-output-aware reserve (`excess <= change-output-aware
   reserve`), the payout instead pre-scales the distribution to the available
   balance minus the plain (non-change) fee reserve (`fee_reserve(len(outstanding),
   ...)`, as in the under-funded case) so the change output cannot be drained
   by the fee. It never pays out more than
   what is owed. When `R` holds less than what is
   owed, the distribution to lenders is scaled proportionally to the available
   balance after reserving the transaction fee, so each lender still receives
   their fair share of what actually arrived. Automatic and manual payouts are
   serialised per loan, so a loan cannot be paid out twice concurrently.

4. **Observe.** Anyone can paste `A` into any instance of the app and see the
terms, the funding, the repayment progress and timeline. Read-only.


## The on-chain announcement

The OP_RETURN payload is ASCII:

```
TMB1|<bps>|<cid>
```

- `TMB1|` — a 5-byte prefix identifying a Trust Me Bro loan
- `<bps>` — interest in **basis points**, zero-padded to 5 digits (`01000` = 10%)
- `<cid>` — an IPFS content identifier for the human-readable terms

The economic term (the multiple) lives **on chain, immutably**. The prose
(description, optional deadline, contact details) lives in IPFS. A loan whose
IPFS document is lost is degraded, not broken: the chain still says what is
owed.

Only the **first** transaction on `A`'s history that carries this prefix counts.
Later announcements at the same address are ignored. Use a fresh address for
each loan; the app derives one and refuses to reuse it.


## The IPFS document

The document at `<cid>` is JSON. Known fields:

| Field | Meaning |
|---|---|
| `interest_percent` | human-readable rate; **must agree** with the on-chain bps or the document is suppressed |
| `description` | free text |
| `deadline_utc` | optional ISO-8601 deadline, shown prominently if missed |
| `deadline_block` | optional block-height deadline, alternative to `deadline_utc` |

If the document's stated rate disagrees with the chain, the app refuses to show
it (and says so). Mismatched terms are not a typo; they are an attempt to say
one thing on chain and another in prose.


## What this app is not

- **Not escrow.** There is no multisig, no collateral, no enforcement. The
  borrower holds the funds and the reputation.
- **Not a marketplace.** There is no central index and no discovery. The
  borrower advertises the loan address themselves; lenders arrive off-chain.
- **Not multi-tenant.** One hot wallet per instance. The person running the app
  is the borrower.
- **Not a fiat product.** No price oracles, no national currencies, ever.


## Known limitations (read these)

- **Unsecured credit risk is the product.** Lenders can lose everything. The
  app measures honour; it does not substitute for judgement.
- **Self-funding inflates reputation, not safety.** A borrower can lend to
  themselves to make a loan look well-funded. This raises the reputational cost
  of defaulting (they'd be burning their own money too) but does not make a
  default less likely. The app cannot cleanly distinguish funders on chain.
- **IPFS pinning is the borrower's job.** The document is fetched from the
  local IPFS node (in the Docker setup, a node is always running). The app
  caches what it has fetched, but a lender arriving after the borrower's node
  stops serving the document will see chain facts only. The terms are still
  enforced — the rate is on chain — but the prose is gone.
- **Repayment detects what reaches `R`.** If the borrower repays by any path
  other than the shown repayment address, the app will not see it, and lenders
  will not be paid by the automatic distribution. Using `R` is the only path
  the app understands.
- **A repayment too small to cover the fee is deferred, not broadcast.** A
  payout reserves an estimated transaction fee before distributing, so if the
  funds at `R` cannot cover that reserve plus at least one lender's share the
  payout is deferred rather than broadcast; the funds stay at `R` and a later
  repayment tops them up. The reserve is an estimate (a rough size model times
  the current high-priority fee rate), so the exact amounts lenders receive
  may be a few satoshis lower once the network fee is actually split across
  the outputs.
- **A loan whose instance is down still has its chain record.** Anyone can
  inspect the loan from another instance in read-only mode. Only the borrower's
  own instance can offer the repayment path (it knows `R`).
- **Announcement is broadcast before repayment setup, and the record is saved
  first.** The announcement is irreversible: its txid is persisted as soon as it
  broadcasts (with `state: 'announcement_broadcast'`). If deriving the repayment
  address or arming the repayment trigger then fails, the txid is still recorded
  and the request still succeeds — the response returns a null `repayment_address`
  when derivation fails — but the operator must reconcile the repayment path
  manually. The loan record's terminal state records the outcome:
  `state: 'active'` when repayment setup succeeded, or
  `state: 'needs_reconciliation'` when it did not, so a partially set up loan
  remains identifiable on disk.
- **Blockhash/manual verification only.** This app reads through the configured
  block explorer. It trusts that explorer to report the chain correctly.


## Components

| File | Role |
|---|---|
| `setup_trustmebro.py` | idempotent creation of all HTTP triggers |
| `TrustMeBroApp.py` | read-only inspector page at `/html/TrustMeBroApp` |
| `TrustMeBroBorrower.py` | borrower page at `/html/TrustMeBroBorrower` (create + payout) |
| `TrustMeBroStatus.py` | JSON status (`?address=`) or hosted loan list (`?list=1`) |
| `TrustMeBroCreate.py` | POST: two-step loan creation (prepare, then announce) |
| `TrustMeBroRepay.py` | Send2Many payout, fired automatically by the repayment `Received` trigger |
| `TrustMeBroRepayManual.py` | POST: trigger a payout on demand for a hosted loan |
| `TrustMeBroCommon.py` | shared encoding, chain analysis, payout, persistence |
| `static/` | `index.html`, `app.js`, `borrower.html`, `borrower.js`, `style.css` |
| `test_trustmebro.py` | tests for encoding, discovery, funding, maths, deadlines, pages, imports |
| `conftest.py` | pytest config that puts the installed Spellbook root on `sys.path` for tests |
| `mypy.ini` | mypy config (`ignore_missing_imports = True`) |

### Two pages, two roles

- **`/html/TrustMeBroApp`** is the inspector. Read-only. Safe to share, safe to
  paste a stranger's address into. It shows terms, funding, repayment progress.
- **`/html/TrustMeBroBorrower`** is the borrower's own page. It creates loans
  and triggers payouts. Keep it to yourself.

The two are deliberately separate so a shared loan link can never expose the
write path.


## Running it

```
python apps/TrustMeBro/setup_trustmebro.py
```

Then open `/html/TrustMeBroApp`. To create a loan:

1. `POST` to the create endpoint with `{"action": "prepare"}` — returns a
   fresh `loan_address` and `bip44_index`.
2. Send a small amount (ten thousand sats is plenty) to `loan_address`, wait
   for one confirmation.
3. `POST` `{"action": "announce", "bip44_index": ..., "interest_percent": 10.0, "cid": "..."}` —
   builds and broadcasts the announcement, creates the repayment trigger, and
   returns the `repayment_address` to display. The announcement is irreversible:
   once broadcast it is permanently on chain, and the app records its txid
   immediately, before setting up the repayment path.


## Environment variables

The write endpoints — `/spellbook/triggers/TrustMeBroCreate/post` and
`/spellbook/triggers/TrustMeBroRepayManual/post` — require a shared secret. Set
it in the operator's `.env` (which the app already loads):

    TRUSTMEBRO_API_TOKEN=<random secret>

Requests must carry the token either as a `token` field in the JSON body or as
the `X-TrustMeBro-Token` header. A request without it — or one made while the
environment variable is unset — is rejected with `Unauthorized`. When the token
gate fails because no active bottle request context is available (so the header
cannot be read at all), the write endpoints log a distinct diagnostic to make
that misconfiguration easy to spot; the request is still rejected exactly the
same way.

The borrower page is served by the same unauthenticated GET trigger as the
read-only inspector, so it does **not** hand the shared token to arbitrary
visitors. The token is injected into the page only for loopback requests
(`127.0.0.1`, `::1`, or `localhost`), or when the optional
`TRUSTMEBRO_TOKEN_BOOTSTRAP` secret is presented as a `token` query parameter:

    TRUSTMEBRO_TOKEN_BOOTSTRAP=<optional bootstrap secret>

Remote visitors always get the page *without* the token. The token gate on the
POST endpoints is what actually protects writes: a client that does not know
the secret cannot perform writes, and the page no longer hands the secret to
anyone who can reach it. The token is a single shared secret, not per-user
authentication, so these endpoints should only be reachable on a trusted
network.


## Running the tests

The suite is `test_trustmebro.py`, a `unittest` suite run under pytest.
`conftest.py` at the repo root locates the installed Valyrian Spellbook root
(whose `apps/TrustMeBro` symlinks to this checkout) and puts it on `sys.path`,
so the tests can be run directly from a checkout:

    python -m pytest test_trustmebro.py


## The honest pitch

If a borrower keeps their promise, this app builds them a public credit record
in the only currency that matters here: verifiable Bitcoin. If they do not, the
record says so, permanently. That is the whole feature.
