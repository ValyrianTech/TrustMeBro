"""Serve the Trust Me Bro borrower page.

The borrower page is for the person running this instance: it can create loans
and trigger payouts. It is served separately from the read-only inspector so a
shareable loan link never exposes the write path.

THREAT MODEL
------------

The borrower page is served by the same reachable, unauthenticated GET trigger
as the read-only inspector. Injecting the shared write token
(``TRUSTMEBRO_API_TOKEN``) into the page for every request would therefore leak
that secret to anyone who can reach the page. To avoid this, the token is only
injected when the request comes from a loopback origin (``127.0.0.1``, ``::1``
or ``localhost``) or when the optional ``TRUSTMEBRO_TOKEN_BOOTSTRAP`` secret is
presented as a ``token`` query parameter. Every other visitor gets the page
WITHOUT the token. The token gate on the POST endpoints still protects writes
against clients that do not know the secret: it fails closed, and the page no
longer hands the secret to arbitrary visitors.
"""
import os
from html import escape

from apps.TrustMeBro import TrustMeBroCommon as common
from helpers.loghelpers import LOG
from spellbookscripts.spellbookscript import SpellbookScript

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')


def _read(name):
    """Read a static file, returning an empty string if it is missing."""
    path = os.path.join(STATIC_DIR, name)
    if not os.path.isfile(path):
        LOG.error(f'Missing static file: {path}')
        return ''

    with open(path, encoding='utf-8') as handle:
        return handle.read()


def render_page(remote_addr=None, bootstrap=None):
    """Build the borrower page with inlined style, script and auth token.

    The API token is only injected when a token is configured AND the request
    origin is permitted by ``common.page_token_allowed`` (loopback or an
    authorised bootstrap). Otherwise the page is rendered without the token and
    a message is logged so the operator can debug why the page has no token.

    THREAT MODEL
    ------------
    The borrower page is served by the same reachable GET trigger as the
    read-only inspector; injecting the shared write token into it would leak
    that secret to anyone who can reach the page. The token is therefore only
    injected for loopback requests or when a bootstrap secret is presented. The
    token gate on the POST endpoints still protects writes against clients that
    do not know the secret.

    :param remote_addr: the client address, or None to read the request
    :param bootstrap: the bootstrap value, or None to read the request query
    :return: the assembled HTML document
    """
    html = _read('borrower.html')
    css = _read('style.css')
    js = _read('borrower.js')

    if common.api_token_configured():
        token = os.environ.get(common.API_TOKEN_ENV)
        if common.page_token_allowed(remote_addr=remote_addr, bootstrap=bootstrap):
            html = html.replace('</head>', f'<meta name="tmb-token" content="{escape(token, quote=True)}">\n</head>')
        else:
            LOG.info('API token withheld: request is not a local or authorised bootstrap origin')

    html = html.replace('<link rel="stylesheet" href="style.css">', f'<style>\n{css}\n</style>')
    html = html.replace('<script src="borrower.js"></script>', f'<script>\n{js}\n</script>')
    return html


class TrustMeBroBorrower(SpellbookScript):
    """Return the borrower page."""

    def run(self, *args, **kwargs):
        """Serve the borrower page, injecting the token only for trusted origins."""
        LOG.info(f'Running Spellbook Script: {os.path.splitext(os.path.basename(__file__))[0]}')
        common.load_env()
        self.http_response = render_page(
            remote_addr=common.request_remote_addr(),
            bootstrap=common.request_bootstrap_token(),
        )
