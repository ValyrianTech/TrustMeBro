"""Shared helpers for the Trust Me Bro Protocol app.

A loan is a BTC-denominated promise, recorded on chain:

    TMB1|<bps>|<cid>

published in an OP_RETURN output of the first transaction that spends from
the loan address. ``bps`` is the interest in basis points (10000 = 100%),
``cid`` is an IPFS content identifier for the human-readable terms.

The blockchain is the loan register. This module contains no enforcement
logic: it reads the chain, measures honour, and reports it.
"""
import contextlib
import fcntl
import hmac
import ipaddress
import json
import os
import re
import time
from datetime import timezone

from helpers.configurationhelpers import get_app_data_dir
from helpers.loghelpers import LOG

APP_DIR = os.path.join(get_app_data_dir(), 'TrustMeBro')
LOANS_DIR = os.path.join(APP_DIR, 'loans')
DOCUMENTS_DIR = os.path.join(APP_DIR, 'documents')

# OP_RETURN prefix and encoding constants
PREFIX = 'TMB1|'
OP_RETURN_PATTERN = re.compile(r'^TMB1\|(\d{5})\|([A-Za-z0-9]+)$')
MAX_BPS = 99999

# Minimum confirmations before a funding tx or repayment is counted
MIN_CONFIRMATIONS = 1

# How long a fetched IPFS document remains usable before we refetch
DOCUMENT_TTL = 60 * 60 * 24

# Wallet coordinates for loan addresses. A loan address lives at the loan's
# BIP44 index; its repayment address lives REPAYMENT_INDEX_OFFSET above that.
WALLET_TYPE = 'BIP44'
BIP44_ACCOUNT = 0
REPAYMENT_INDEX_OFFSET = 500000

# Fee-reserve estimation. A payout spends whatever UTXOs have arrived at R and
# pays one output per lender, so the transaction size is estimated as a fixed
# overhead, one input per spendable UTXO at R, and 34 bytes per output,
# multiplied by the fee rate. The input count is sized from the actual number
# of spendable UTXOs at R, with TX_ESTIMATED_INPUTS as the fallback when the
# count is unknown. See fee_reserve below.
DEFAULT_FEE_RATE_SAT_PER_BYTE = 1
TX_SIZE_OVERHEAD_BYTES = 11
TX_SIZE_PER_INPUT_BYTES = 148
TX_SIZE_PER_OUTPUT_BYTES = 34
TX_ESTIMATED_INPUTS = 2


ENV_FILE = '/home/wouter/spellbook_data/.env'

# Name of the environment variable that holds the shared secret the write
# endpoints require. See api_token_configured / api_token_authorized below.
API_TOKEN_ENV = 'TRUSTMEBRO_API_TOKEN'

# Name of the optional environment variable an operator can set to allow the
# borrower page to expose the API token to a remote client that presents this
# value as a ``token`` query parameter. See bootstrap_token_authorized below.
TOKEN_BOOTSTRAP_ENV = 'TRUSTMEBRO_TOKEN_BOOTSTRAP'


def load_env(path=ENV_FILE):
    """Load the operator's .env file into the process environment, once.

    The spellbook server does not load ``spellbook_data/.env`` at startup, so
    settings the wallet and block explorer read from ``os.environ`` (the
    wallet password, the legacy-decrypt opt-in, explorer endpoints) are absent
    unless something loads them. This app loads them itself so it behaves the
    same whether started by the server or by a test harness.

    Existing environment variables are never overwritten: an explicit export in
    the shell always wins over the file. A missing or unreadable file is not an
    error, it simply leaves the environment unchanged.

    :param path: path to the dotenv file
    :return: True if the file was read, False otherwise
    """
    if not os.path.isfile(path):
        return False

    try:
        with open(path, encoding='utf-8') as handle:
            lines = handle.readlines()
    except OSError as ex:
        LOG.error(f'Unable to read env file {path}: {ex}')
        return False

    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value

    return True


def api_token_configured():
    """True when the operator has set a non-empty ``TRUSTMEBRO_API_TOKEN``.

    The write endpoints are gated on this shared secret. This helper reports
    whether one is configured, so a page can decide whether to expose it.
    """
    return bool(os.environ.get(API_TOKEN_ENV))


def api_token_authorized(data, token=None):
    """Return True only when the supplied token matches the configured secret.

    An explicit ``token`` argument (e.g. the ``X-TrustMeBro-Token`` header) is
    authoritative whenever it is not None, even if it is empty: an explicit
    empty string never matches and fails closed, it does NOT fall back to the
    body token. The ``token`` field of ``data`` is consulted only when the
    explicit argument is None and ``data`` is a dict (the parsed JSON request
    body).

    Fails closed when no ``TRUSTMEBRO_API_TOKEN`` is configured, when no usable
    (non-empty string) token is supplied, or when the supplied token does not
    match. Comparison uses ``hmac.compare_digest`` (constant time) so it does
    not leak timing information about the expected value.

    :param data: the parsed request body, or None / a non-dict
    :param token: optional explicit token (e.g. from a header); authoritative
        whenever it is not None
    :return: True only on an exact, constant-time match
    """
    expected = os.environ.get(API_TOKEN_ENV)
    if not expected:
        return False

    if token is not None:
        provided = token
    elif isinstance(data, dict):
        provided = data.get('token')
    else:
        provided = None

    if not isinstance(provided, str) or not provided:
        return False

    return hmac.compare_digest(provided, expected)


def request_context_available():
    """True only when ``bottle.request`` is bound to a genuine WSGI request.

    The write endpoints read the ``X-TrustMeBro-Token`` header off the live
    bottle request, which is only meaningful while the spellbook server is
    dispatching the script synchronously inside a bottle request handler.
    Bottle can fail to expose a usable request in two distinct ways:

    * In a worker thread with no bound request, reading ``request.environ``
      raises ``RuntimeError('Request context not initialized.')``.
    * In the main thread outside a request, ``request.environ`` falls back to
      the synthetic ``{'bottle.request': request}`` mapping bottle installs at
      import time, which has no ``REQUEST_METHOD`` key.

    A genuine WSGI request always carries ``REQUEST_METHOD`` in its environ, so
    this returns True only when ``environ`` is mapping-like (has a ``.get``) and
    its ``REQUEST_METHOD`` value is a string.

    :return: True only inside a real bottle request context
    """
    try:
        from bottle import request
    except Exception:  # noqa: BLE001 - bottle may not be installed in every host
        return False

    try:
        environ = request.environ
    except Exception:  # noqa: BLE001 - e.g. RuntimeError with no bound request
        return False

    if not hasattr(environ, 'get'):
        return False
    return isinstance(environ.get('REQUEST_METHOD'), str)


def signing_token_from_request():
    """Best-effort read of the ``X-TrustMeBro-Token`` request header.

    The spellbook server constructs ``SpellbookScript`` with ``json`` set to the
    merged body+query data only; HTTP headers are not passed into the script, so
    this is a convenience for deployments where the bottle ``request`` is in
    scope. It is defensive by design and fails closed: any failure returns None
    so the write endpoints still reject the request.

    Each failure mode is logged with a distinct diagnostic so a misconfigured
    deployment is debuggable, and a missing request context is distinguished
    from a simply absent header:

    * bottle is not importable,
    * no active request context (a ``RuntimeError`` while reading the header),
    * any other failure while reading the header,
    * the header is absent and no request context is available.

    When the header is absent but a request context is present, this returns
    None without an extra diagnostic, because an absent header is a normal
    unauthorised request rather than a misconfiguration.
    """
    try:
        from bottle import request
    except Exception:  # noqa: BLE001 - bottle may not be installed in every host
        LOG.warning('Unable to read X-TrustMeBro-Token header: bottle is not importable')
        return None

    try:
        value = request.headers.get('X-TrustMeBro-Token')
    except RuntimeError:
        LOG.warning('Unable to read X-TrustMeBro-Token header: no active request context')
        return None
    except Exception:  # noqa: BLE001 - header access is best-effort; fail closed
        LOG.warning('Unable to read X-TrustMeBro-Token header: reading the request header failed')
        return None

    if value is None and not request_context_available():
        LOG.warning('Unable to read X-TrustMeBro-Token header: no active request context was found when reading the header')
        return None

    return value


def request_remote_addr():
    """Best-effort read of the client IP of the current HTTP request.

    Used to decide whether the borrower page may inject the write token: the
    page is only trusted when it is being fetched from the loopback interface.
    Like ``signing_token_from_request`` this is defensive by design: if bottle
    is not importable, there is no active request context, or reading
    ``request.remote_addr`` raises, it returns None so the caller fails closed.

    :return: the stripped client address string, or None if unavailable
    """
    try:
        from bottle import request
        value = request.remote_addr
    except Exception:  # noqa: BLE001 - remote addr is best-effort; fail closed
        return None
    return value.strip() if isinstance(value, str) else None


def request_is_loopback(remote_addr=None):
    """Return True only when ``remote_addr`` is a loopback address.

    Accepts the IPv4 loopback range (``127.0.0.0/8``), the IPv6 loopback
    address ``::1``, and the hostname ``localhost``. When ``remote_addr`` is
    None it falls back to ``request_remote_addr()``. A value that cannot be
    parsed as an IP address is only treated as loopback if it is exactly
    ``localhost`` (case-insensitive). An empty or missing address is never
    loopback, so an undeterminable client IP fails closed.

    :param remote_addr: the client address string, or None to read the request
    :return: True only for a loopback address
    """
    value = remote_addr if remote_addr is not None else request_remote_addr()
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value:
        return False
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return value.lower() == 'localhost'


def request_bootstrap_token():
    """Best-effort read of the ``token`` query parameter of the current request.

    The optional bootstrap capability lets an operator expose the page token to
    a remote client via a secret URL such as ``?token=<bootstrap secret>``.
    Like ``signing_token_from_request`` this is defensive: if bottle is not
    importable, there is no active request, or reading the query raises, it
    returns None so callers fail closed.

    :return: the token query value, or None if unavailable
    """
    try:
        from bottle import request
        return request.query.get('token')
    except Exception:  # noqa: BLE001 - query access is best-effort; fail closed
        return None


def bootstrap_token_authorized(provided=None):
    """True when the optional bootstrap secret matches the supplied value.

    This is an OPTIONAL capability check for exposing the page token to a
    remote operator via a secret URL. When ``TRUSTMEBRO_TOKEN_BOOTSTRAP`` is
    unset or empty, no remote bootstrap is possible and this always returns
    False. Otherwise the supplied ``provided`` value (or, when None, the value
    from ``request_bootstrap_token()``) must be a non-empty string that matches
    the configured secret, compared with ``hmac.compare_digest``.

    :param provided: the bootstrap value, or None to read the request query
    :return: True only when a configured bootstrap secret matches exactly
    """
    expected = os.environ.get(TOKEN_BOOTSTRAP_ENV)
    if not expected:
        return False
    value = provided if provided is not None else request_bootstrap_token()
    if not isinstance(value, str) or not value:
        return False
    return hmac.compare_digest(value, expected)


def page_token_allowed(remote_addr=None, bootstrap=None):
    """The policy deciding whether the borrower page may inject the API token.

    The borrower page is served by the same reachable GET trigger as the
    read-only inspector, so injecting the shared write token into it for every
    visitor would leak the secret. The token is therefore only exposed when
    the request comes from the loopback interface (the operator's own machine)
    or when the operator has configured an optional bootstrap secret and the
    request presents it. Both checks fail closed.

    :param remote_addr: the client address, or None to read the request
    :param bootstrap: the bootstrap value, or None to read the request query
    :return: True when the page may expose the API token
    """
    if request_is_loopback(remote_addr):
        return True
    return bootstrap_token_authorized(bootstrap)


def _desired_testnet():
    """Return the network the wallet is configured for (True = testnet).

    The explorer configuration (``json/private/explorers.json``) carries its
    own ``testnet`` flag, which can disagree with the wallet's ``use_testnet``
    setting. The app follows the wallet, so it reads the same chain its
    addresses live on.
    """
    from helpers.configurationhelpers import get_use_testnet

    return get_use_testnet() is True


def _query(method, *args):
    """Call an explorer method across the configured explorers, with fallback.

    Only explorers matching the wallet's ``use_testnet`` setting are used, so
    the app reads the same chain its addresses live on. Each explorer's own
    ``url`` (e.g. a testnet4 Esplora endpoint) is honoured by the data layer.
    """
    from data import data

    testnet = _desired_testnet()
    last_error = None
    for explorer_id in data.get_explorers() or []:
        config = data.get_explorer_config(explorer_id) or {}
        if config.get('testnet', False) != testnet:
            continue
        try:
            api = data.get_explorer_api(explorer_id)
        except NotImplementedError:
            continue
        if api is None:
            continue
        result = getattr(api, method)(*args)
        if isinstance(result, dict) and 'error' not in result:
            return result
        if isinstance(result, dict):
            last_error = f'{explorer_id}: {result.get("error")}'
    return {'error': last_error or 'Failed to retrieve data from all explorers'}


def transactions(address):
    """Get an address's confirmed transactions, on the wallet's network."""
    from validators.validators import valid_address

    if not valid_address(address):
        return {'success': 0, 'error': 'Invalid address'}
    response = _query('get_transactions', address)
    if 'transactions' in response:
        response['transactions'] = sorted(response['transactions'], key=lambda k: (k['block_height'], k['txid']))
    return response


def utxos(address, confirmations):
    """Get an address's UTXOs with at least ``confirmations``, on the wallet's network."""
    return _query('get_utxos', address, confirmations)


def latest_block():
    """Get the latest block, on the wallet's network."""
    return _query('get_latest_block')


def ensure_dirs():
    """Create the app's data directories if they do not exist."""
    for path in (APP_DIR, LOANS_DIR, DOCUMENTS_DIR):
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)


@contextlib.contextmanager
def loan_lock(loan_address):
    """Hold an exclusive, cross-process lock for one loan's payout.

    The automatic ``Received`` repayment trigger and the manual repay HTTP
    endpoint run as separate OS processes, so a ``threading.Lock`` would not
    coordinate them. The lock is an advisory ``flock`` on a per-loan file
    under ``APP_DIR``, which is what lets two processes serialise the whole
    read-compute-broadcast payout sequence and stops both from passing the
    ``payout_pending`` check and double-paying lenders.

    The lock file is deliberately never deleted: removing a lock file that
    another process still holds open lets a third process lock a fresh inode,
    which is the classic flock race.
    """
    ensure_dirs()
    path = os.path.join(APP_DIR, f'payout_{loan_address}.lock')
    handle = open(path, 'w')  # noqa: SIM115 - flock needs the handle across the yield
    fcntl.flock(handle, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def normalise_cid(cid):
    """Return the bare CID for an IPFS identifier, or None if invalid.

    ``helpers.ipfshelpers.add_json`` returns a path-form CID
    (``/ipfs/Qm...``), but the on-chain payload only permits alphanumerics.
    This strips an optional ``/ipfs/`` prefix and validates the remainder, so
    every caller agrees on what a usable CID is.

    :param cid: a bare CID or an ``/ipfs/``-prefixed path
    :return: the bare CID string, or None if it is not a valid CID
    """
    if not isinstance(cid, str):
        return None

    bare = cid.strip()
    bare = bare.removeprefix('/ipfs/')

    if not bare or not re.match(r'^[A-Za-z0-9]+$', bare):
        return None

    return bare


def build_document(terms):
    """Assemble an IPFS terms document from form terms.

    The interest rate is supplied once (``interest_percent``) and the on-chain
    basis points are derived from it by the caller, so the document and the
    chain cannot disagree by construction. Optional fields are included only
    when present and non-empty.

    :param terms: dict with 'interest_percent' and optional 'description',
                  'deadline_utc', 'deadline_block'
    :return: a JSON-encodable dict, or None if the required rate is missing
    """
    if not isinstance(terms, dict):
        return None

    percent = terms.get('interest_percent')
    if not isinstance(percent, (int, float)) or percent < 0:
        return None

    document = {'interest_percent': float(percent)}

    description = terms.get('description')
    if isinstance(description, str) and description.strip():
        document['description'] = description.strip()

    deadline_utc = terms.get('deadline_utc')
    if isinstance(deadline_utc, str) and deadline_utc.strip():
        document['deadline_utc'] = deadline_utc.strip()

    deadline_block = terms.get('deadline_block')
    if isinstance(deadline_block, int) and deadline_block > 0:
        document['deadline_block'] = deadline_block

    return document


def parse_deadline_utc(value):
    """Parse a UTC deadline string into a POSIX timestamp, or None.

    Accepts the forms a web form or a document may realistically carry:

        '2027-01-01T00:00:00Z'   (RFC-3339, with seconds and Z)
        '2027-01-01T00:00Z'      (optionally without seconds)
        '2027-01-01T00:00'       (datetime-local, no seconds, no zone)

    Zone-less forms are interpreted as UTC, which is what the field name
    (``deadline_utc``) promises.

    :param value: the deadline string
    :return: a unix timestamp (int) or None if unparseable
    """
    if not isinstance(value, str) or not value.strip():
        return None

    from datetime import datetime

    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return int(parsed.timestamp())


def encode_op_return(bps, cid):
    """Build the OP_RETURN payload for a loan announcement.

    :param bps: interest in basis points, 0 <= bps <= MAX_BPS
    :param cid: IPFS content identifier string (bare or /ipfs/ prefixed)
    :return: the ASCII payload, or None if the inputs are invalid
    """
    if not isinstance(bps, int) or bps < 0 or bps > MAX_BPS:
        LOG.error(f'Invalid interest basis points: {bps}')
        return None

    cid = normalise_cid(cid)
    if cid is None:
        LOG.error('Invalid IPFS cid for OP_RETURN')
        return None

    payload = f'{PREFIX}{bps:05d}|{cid}'
    if len(payload) > 80:
        LOG.error(f'OP_RETURN payload exceeds 80 bytes ({len(payload)}): {payload}')
        return None

    return payload


def decode_op_return(payload):
    """Parse a loan announcement payload.

    :param payload: the OP_RETURN string as decoded from the script
    :return: dict with 'bps' (int) and 'cid' (str), or None if not ours
    """
    if not isinstance(payload, str):
        return None

    match = OP_RETURN_PATTERN.match(payload)
    if match is None:
        return None

    return {'bps': int(match.group(1)), 'cid': match.group(2)}


def find_announcement(account, transactions):
    """Locate the loan announcement on an address's chain history.

    The first transaction (by block height, then txid, as returned by
    ``data.transactions``) that spends from the address and carries an
    OP_RETURN matching our pattern is canonical. Later ones are ignored,
    which is what makes a loan address immutable once announced.

    :param account: the loan address to verify the announcement comes from
    :param transactions: the address's transactions, oldest first
    :return: dict with 'txid', 'block_height', 'bps', 'cid' or None
    """
    for tx in transactions:
        spends_from_account = any(
            tx_input.get('address') == account for tx_input in tx.get('inputs', [])
        )
        if not spends_from_account:
            continue

        for output in tx.get('outputs', []):
            terms = decode_op_return(output.get('op_return'))
            if terms is not None:
                return {
                    'txid': tx.get('txid'),
                    'block_height': tx.get('block_height'),
                    'bps': terms['bps'],
                    'cid': terms['cid'],
                }

    return None


def funding_transactions(account, transactions, announcement_txid=None):
    """Return transactions that funded a loan, per the funding window rule.

    A transaction counts as funding when it sends value to the account, has
    confirmed, and arrives after the announcement. The borrower seeds the
    address with their own funds so the announcement has a UTXO to spend;
    that seed (and the announcement's change) is not a loan, so anything at
    or before the announcement's block is excluded.

    :param account: the loan address
    :param transactions: the address's transactions, oldest first
    :param announcement_txid: txid of the announcement tx, excluded from funding
    :return: list of dicts with txid, block_height and value
    """
    announcement_height = None
    if announcement_txid is not None:
        for tx in transactions:
            if tx.get('txid') == announcement_txid:
                announcement_height = tx.get('block_height')
                break

    funders = []
    for tx in transactions:
        if announcement_txid is not None and tx.get('txid') == announcement_txid:
            continue
        if (tx.get('confirmations') or 0) < MIN_CONFIRMATIONS:
            continue
        if announcement_height is not None and (tx.get('block_height') or 0) <= announcement_height:
            continue
        receives = any(
            output.get('address') == account for output in tx.get('outputs', [])
        )
        if not receives:
            continue

        value = 0
        for output in tx.get('outputs', []):
            if output.get('address') == account:
                value += int(output.get('value') or 0)
        if value <= 0:
            continue

        funders.append({
            'txid': tx.get('txid'),
            'block_height': tx.get('block_height'),
            'value': value,
            'address': tx.get('prime_input_address'),
        })

    return funders


def principal_sats(funders):
    """Total principal in satoshis from a list of funding transactions."""
    return sum(funder['value'] for funder in funders)


def promised_sats(principal, bps):
    """Amount that must be repaid for a loan, in satoshis, integer maths."""
    return principal * (10000 + bps) // 10000


def repayment_address_for(account):
    """Deterministic repayment address for a loan address.

    The mapping is stored on disk under the app's data directory so a given
    loan always resolves to the same repayment address. This mapping is the
    app's memory, not the chain's: another instance cannot repay a loan it
    does not host, which is correct for a self-hosted borrower tool.
    """
    ensure_dirs()
    filename = os.path.join(APP_DIR, 'repayment_addresses.json')
    mapping = {}
    if os.path.isfile(filename):
        try:
            with open(filename, encoding='utf-8') as handle:
                mapping = json.load(handle)
        except (ValueError, OSError) as ex:
            LOG.error(f'Unable to read repayment address map: {ex}')
            mapping = {}

    if account in mapping:
        return mapping[account]

    return None


def save_repayment_address(account, address):
    """Persist the repayment address assigned to a loan address."""
    ensure_dirs()
    filename = os.path.join(APP_DIR, 'repayment_addresses.json')
    mapping = {}
    if os.path.isfile(filename):
        try:
            with open(filename, encoding='utf-8') as handle:
                mapping = json.load(handle)
        except (ValueError, OSError):
            mapping = {}

    mapping[account] = address
    with open(filename, 'w', encoding='utf-8') as handle:
        json.dump(mapping, handle, indent=2, sort_keys=True)


def make_qr_data_uri(text, box_size=6):
    """Render text as a QR code PNG and return it as a data URI.

    The borrower page is a single inlined HTML document served by a trigger
    that cannot also serve binary images, so QR codes travel inside the JSON
    responses as ``data:image/png;base64,...`` URIs the page drops straight
    into an ``<img>``. Rendering happens server-side so the page keeps its
    no-dependency, no-build character.

    :param text: the text to encode (an address, typically)
    :param box_size: pixels per QR module; 6 keeps an address QR small and crisp
    :return: a data URI string, or None if generation failed
    """
    if not isinstance(text, str) or not text:
        return None

    from helpers.qrhelpers import generate_qr
    try:
        image_bytes = generate_qr(text, box_size=box_size)
    except Exception as ex:  # noqa: BLE001 - QR generation can fail many ways
        LOG.error(f'Unable to generate QR code for {text}: {ex}')
        return None

    import base64
    return 'data:image/png;base64,' + base64.b64encode(image_bytes).decode('ascii')


def loan_record_path(account):
    """Path of the loan record file for an account."""
    return os.path.join(LOANS_DIR, f'{account}.json')


def load_loan_record(account):
    """Load a loan record, or None if this instance does not host the loan."""
    filename = loan_record_path(account)
    if not os.path.isfile(filename):
        return None

    try:
        with open(filename, encoding='utf-8') as handle:
            return json.load(handle)
    except (ValueError, OSError) as ex:
        LOG.error(f'Unable to read loan record for {account}: {ex}')
        return None


def save_loan_record(record):
    """Persist a loan record keyed by its address."""
    ensure_dirs()
    filename = loan_record_path(record['address'])
    with open(filename, 'w', encoding='utf-8') as handle:
        json.dump(record, handle, indent=2, sort_keys=True)


def cache_document(cid, document):
    """Store a fetched IPFS document on disk so terms survive unpinning."""
    ensure_dirs()
    filename = os.path.join(DOCUMENTS_DIR, f'{cid}.json')
    payload = {'fetched_at': int(time.time()), 'document': document}
    with open(filename, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)


def cached_document(cid):
    """Return the cached IPFS document and its age, or (None, None)."""
    filename = os.path.join(DOCUMENTS_DIR, f'{cid}.json')
    if not os.path.isfile(filename):
        return None, None

    try:
        with open(filename, encoding='utf-8') as handle:
            payload = json.load(handle)
    except (ValueError, OSError):
        return None, None

    age = int(time.time()) - int(payload.get('fetched_at', 0))
    return payload.get('document'), age


def parse_deadline(document):
    """Extract the optional deadline from a loan document.

    Supported forms are ``deadline_utc`` (ISO-8601) and ``deadline_block``
    (integer block height). Returns a dict describing whichever is present.
    """
    if not isinstance(document, dict):
        return None

    deadline = {}
    if isinstance(document.get('deadline_utc'), str):
        deadline['utc'] = document['deadline_utc']
    if isinstance(document.get('deadline_block'), int):
        deadline['block'] = document['deadline_block']

    return deadline or None


def document_rate_matches(document, bps):
    """Check that an IPFS document's stated interest agrees with the chain."""
    if not isinstance(document, dict):
        return None

    percent = document.get('interest_percent')
    if percent is None:
        return None

    try:
        doc_bps = round(float(percent) * 100)
    except (TypeError, ValueError):
        return False

    return abs(doc_bps - bps) <= 1


def payout_pending(repayment_address, transactions):
    """True if an unconfirmed payout from the repayment address exists.

    :param repayment_address: the loan's repayment address R
    :param transactions: the transactions of R
    :return: True when a payout is in flight
    """
    for tx in transactions:
        if (tx.get('confirmations') or 0) >= MIN_CONFIRMATIONS:
            continue
        sends_from_r = any(
            tx_input.get('address') == repayment_address
            for tx_input in tx.get('inputs', [])
        )
        if sends_from_r:
            return True

    return False


def paid_to_lenders(repayment_address, transactions):
    """Sum the amounts each lender has already received from R's payouts.

    Only transactions that spend from R are payouts; outputs back to R (change)
    and non-address outputs (OP_RETURN) are ignored.

    :param repayment_address: the loan's repayment address R
    :param transactions: the transactions of R
    :return: dict mapping lender address -> satoshis already paid
    """
    paid = {}
    for tx in transactions:
        spends_from_r = any(
            tx_input.get('address') == repayment_address
            for tx_input in tx.get('inputs', [])
        )
        if not spends_from_r:
            continue
        for output in tx.get('outputs', []):
            address = output.get('address')
            value = int(output.get('value') or 0)
            if address and address != repayment_address and value > 0:
                paid[address] = paid.get(address, 0) + value
    return paid


def outstanding_by_lender(funders, bps, paid):
    """Compute each lender's remaining amount owed (promised minus paid).

    :param funders: list of funding transactions (with 'address' and 'value')
    :param bps: the loan's interest in basis points
    :param paid: dict mapping lender address -> satoshis already paid
    :return: dict mapping lender address -> satoshis still owed (only positive)
    """
    contributions = {}
    for funder in funders:
        address = funder.get('address')
        if address:
            contributions[address] = contributions.get(address, 0) + funder['value']

    outstanding = {}
    for address, contribution in contributions.items():
        promised = promised_sats(principal=contribution, bps=bps)
        remaining = promised - paid.get(address, 0)
        if remaining > 0:
            outstanding[address] = remaining
    return outstanding


def fee_reserve(num_outputs, sat_per_byte=None, num_inputs=None):
    """Estimate the transaction fee, in satoshis, for a payout to ``num_outputs`` lenders.

    The estimate multiplies a rough transaction size by a satoshi-per-byte fee
    rate. The size is a fixed overhead (version, input and output counts,
    locktime, segwit marker) plus one input (``TX_SIZE_PER_INPUT_BYTES`` each)
    per input the payout is expected to spend, plus ``TX_SIZE_PER_OUTPUT_BYTES``
    per lender output. Callers should pass the actual number of spendable UTXOs
    at the repayment address R as ``num_inputs`` so the reserve is sized from
    the real transaction inputs; the default of ``TX_ESTIMATED_INPUTS`` (2) is
    only a fallback for callers that do not know the UTXO count. When
    ``sat_per_byte`` is None the current high-priority rate is fetched via
    ``helpers.feehelpers.get_high_priority_fee``, falling back to
    ``DEFAULT_FEE_RATE_SAT_PER_BYTE`` on ANY exception so a fee lookup or
    network failure can never break a payout.

    A ``num_outputs`` of 0 (or negative) still returns the base reserve for the
    overhead and the estimated inputs, so the helper always yields a positive
    reserve for a real payout. The result is never negative.

    :param num_outputs: number of lender outputs in the payout
    :param sat_per_byte: fee rate in satoshis per byte, or None to look it up
    :param num_inputs: number of inputs the payout is expected to spend (the
        number of spendable UTXOs at R), or None to use the conservative
        default of ``TX_ESTIMATED_INPUTS``
    :return: the estimated fee reserve in satoshis (non-negative)
    """
    if sat_per_byte is None:
        try:
            from helpers.feehelpers import get_high_priority_fee

            sat_per_byte = get_high_priority_fee()
        except Exception:  # noqa: BLE001 - a fee lookup failure must never break a payout
            sat_per_byte = DEFAULT_FEE_RATE_SAT_PER_BYTE

    if num_inputs is None:
        num_inputs = TX_ESTIMATED_INPUTS
    else:
        num_inputs = max(1, num_inputs)

    outputs = max(0, num_outputs)
    size = TX_SIZE_OVERHEAD_BYTES + num_inputs * TX_SIZE_PER_INPUT_BYTES + outputs * TX_SIZE_PER_OUTPUT_BYTES
    reserve = int(size * sat_per_byte)
    return max(reserve, 0)


def scale_distribution(outstanding, budget):
    """Scale a distribution down to a budget, proportionally, in integer maths.

    Used when a repayment is under-funded: the amount actually available (after
    reserving the transaction fee) is split across lenders in proportion to
    what they are still owed, without floats and without rounding up, so the
    sum of the scaled shares never exceeds ``budget``.

    :param outstanding: dict mapping lender address -> satoshis still owed
    :param budget: total satoshis available to distribute
    :return: a new dict with proportionally scaled shares (entries that round
        down to zero are dropped), or {} when there is nothing to distribute
    """
    if budget <= 0 or not outstanding:
        return {}

    total = sum(outstanding.values())
    if total <= 0:
        return {}

    if budget >= total:
        return dict(outstanding)

    return {
        address: amount * budget // total
        for address, amount in outstanding.items()
        if amount * budget // total > 0
    }


def run_payout(loan_address, transactions_fn, utxos_fn, get_action_fn, action_types):
    """Distribute whatever has arrived at R back to the loan's funders.

    Shared by the automatic repayment trigger and the manual repay endpoint.
    Each lender is owed their contribution plus interest; the payout pays down
    those outstanding amounts, so a lender who was already repaid is not paid
    again, and any excess beyond what is still owed stays at R. The borrower's
    own seed (which only exists to carry the announcement) is not a lender.

    The payout relies on the framework's Send2Many contract. With
    ``amount == 0`` the framework sends all available funds: the values in
    ``action.distribution`` are relative shares, normalised against their own
    total and applied to the whole input value (minus the spellbook fee), and
    the transaction fee is then subtracted from the receiving outputs, so there
    is no change output to absorb it. Because the fee is taken from the lender
    outputs in that mode, an under-funded payout pre-scales the distribution to
    ``available - fee_reserve`` so the promised per-lender schedule never
    exceeds what is actually available; the exact amounts the framework sends
    may still be a few satoshis lower once the fee is split across the outputs.

    When an under-funded (or exactly-funded) payout pre-scales the distribution
    via ``scale_distribution``, every lender share is computed with integer
    (floor) division as ``amount * budget // total``: shares always round DOWN,
    never up, and any entry whose scaled share rounds down to zero is DROPPED
    from the distribution entirely. The pre-scaling budget is capped at
    ``total_outstanding`` and each scaled share is then clamped to the lender's
    outstanding amount, so the never-over-pay invariant is explicit rather than
    inherited from ``scale_distribution`` returning the input unchanged when the
    budget covers the total. The sum of the scaled shares therefore never
    exceeds ``budget``, and because of that floor-rounding the total actually
    distributed may be slightly less than ``budget`` (the leftover remainder
    simply stays at R).

    In the over-funded case (``available > total_outstanding``) the payout sends
    exactly the outstanding total with a non-zero ``amount``, leaving the excess
    (``available - total_outstanding``) at R as a change output, and it is that
    change/excess which absorbs the transaction fee. The specific-amount branch is
    taken whenever the excess over the outstanding total strictly exceeds the
    plain fee reserve (``available - total_outstanding > reserve``, where
    ``reserve = fee_reserve(len(outstanding), ...)`` is the reserve for the payout
    outputs only, with no change output); otherwise — when the excess is at most
    the plain reserve (``available - total_outstanding <= reserve``) — the payout
    pre-scales to ``available - fee_reserve`` with ``amount == 0``. This is the
    only branch that can send exactly ``total_outstanding``: with ``amount == 0``
    the framework sends all available funds regardless of the distribution's
    magnitudes (which it treats as relative shares), so an ``amount == 0`` payout
    with an excess above the plain reserve would over-pay. (The pre-scaling
    branch has no change output, so it keeps the plain
    ``fee_reserve(len(outstanding), ...)`` reserve for its budget.)

    :param loan_address: the loan address A
    :param transactions_fn: callable(address) -> {'transactions': [...]}
    :param utxos_fn: callable(address, confirmations) -> {'utxos': [...]}
    :param get_action_fn: the framework's get_action function
    :param action_types: tuple of (ActionType, TransactionType)
    :return: dict with 'status' and either 'txid' or 'reason'
    """
    action_type, transaction_type = action_types

    repayment_address = repayment_address_for(loan_address)
    if not repayment_address:
        return {'status': 'error', 'reason': 'no repayment address for this loan'}

    with loan_lock(loan_address):
        repayment_response = transactions_fn(repayment_address)
        if not isinstance(repayment_response, dict) or 'transactions' not in repayment_response:
            return {'status': 'deferred', 'reason': 'unable to read the repayment address'}
        repayment_transactions = repayment_response['transactions']

        if payout_pending(repayment_address, repayment_transactions):
            return {'status': 'deferred', 'reason': 'unconfirmed payout in flight'}

        available_response = utxos_fn(repayment_address, MIN_CONFIRMATIONS)
        spendable = available_response.get('utxos') if isinstance(available_response, dict) else None
        if not spendable:
            return {'status': 'deferred', 'reason': 'no confirmed funds at the repayment address'}

        loan_response = transactions_fn(loan_address)
        loan_transactions = loan_response.get('transactions', []) if isinstance(loan_response, dict) else []
        announcement = find_announcement(account=loan_address, transactions=loan_transactions)
        if announcement is None:
            return {'status': 'error', 'reason': 'no loan announcement found for this address'}

        funders = funding_transactions(
            account=loan_address,
            transactions=loan_transactions,
            announcement_txid=announcement['txid'],
        )
        if not funders:
            return {'status': 'deferred', 'reason': 'no lenders to pay'}

        paid = paid_to_lenders(repayment_address, repayment_transactions)
        outstanding = outstanding_by_lender(funders, announcement['bps'], paid)
        total_outstanding = sum(outstanding.values())
        if total_outstanding == 0:
            return {'status': 'settled', 'reason': 'all lenders are fully repaid'}

        available = sum(int(utxo.get('value') or 0) for utxo in spendable)

        reserve = fee_reserve(len(outstanding), num_inputs=len(spendable))
        budget = available - reserve

        # The only way to send exactly total_outstanding is a non-zero amount:
        # with amount == 0 the framework sends ALL available funds regardless of
        # the distribution's magnitudes (it treats them as relative shares), so
        # the pre-scaling branch cannot cap the send at total_outstanding. The
        # specific-amount branch is therefore taken whenever the excess over what
        # is owed strictly exceeds the plain reserve (fee_reserve for the payout
        # outputs only, with no change output). Otherwise the excess is at most
        # the plain reserve, and the amount == 0 branch is safe because the
        # framework sends at most available - fee <= available - reserve <=
        # total_outstanding.
        if available - total_outstanding <= reserve:
            # Under-funded, exactly funded, or over-funded with an excess no
            # larger than the plain reserve (available - total_outstanding <=
            # reserve): amount == 0 means "send all available funds". A specific
            # amount equal to the whole balance would leave no change output to
            # absorb the transaction fee, so the framework aborts. The
            # distribution is pre-scaled to the budget (available minus the plain
            # reserve, which has no change output) so the framework never promises
            # more than what is actually on hand. The pre-scaling budget is capped
            # at total_outstanding and each scaled share is clamped to the
            # lender's outstanding amount, so this amount == 0 branch can never
            # pay a lender more than is still owed: the never-over-pay invariant
            # is enforced here rather than inherited from scale_distribution's
            # identity shortcut.
            scaled = scale_distribution(outstanding, min(budget, total_outstanding))
            distribution = {address: min(share, outstanding[address]) for address, share in scaled.items()}
            amount = 0
            if not distribution:
                return {'status': 'deferred', 'reason': 'available funds do not cover a payout after the transaction fee reserve'}
        else:
            # Over-funded with an excess strictly greater than the plain reserve
            # (available - total_outstanding > reserve): send exactly what is
            # still owed with a non-zero amount and leave the excess at R as
            # change, which absorbs the transaction fee.
            distribution = dict(outstanding)
            amount = total_outstanding

        record = load_loan_record(loan_address)
        if record is None or not isinstance(record.get('bip44_index'), int):
            return {'status': 'error', 'reason': 'no wallet index for this loan address'}

        action = get_action_fn(
            action_id=f'TrustMeBroRepay_{loan_address[-8:]}',
            action_type=action_type,
        )
        action.transaction_type = transaction_type
        action.sending_address = repayment_address
        action.wallet_type = WALLET_TYPE
        action.bip44_account = BIP44_ACCOUNT
        action.bip44_index = record['bip44_index'] + REPAYMENT_INDEX_OFFSET
        action.amount = amount
        action.distribution = distribution
        action.utxo_confirmations = MIN_CONFIRMATIONS

        success = action.run()
        if not success or not action.txid:
            return {'status': 'error', 'reason': 'distribution transaction failed'}

        return {'status': 'paid', 'txid': action.txid, 'loan_address': loan_address}


def hosted_loans():
    """List every loan record stored on this instance, newest first."""
    if not os.path.isdir(LOANS_DIR):
        return []

    records = []
    for name in os.listdir(LOANS_DIR):
        if not name.endswith('.json'):
            continue
        record = load_loan_record(name[:-5])
        if record is not None:
            records.append(record)

    records.sort(key=lambda record: record.get('created_at', 0), reverse=True)
    return records

