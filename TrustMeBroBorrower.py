"""Serve the Trust Me Bro borrower page.

The borrower page is for the person running this instance: it can create loans
and trigger payouts. It is served separately from the read-only inspector so a
shareable loan link never exposes the write path.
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


def render_page():
    """Build the borrower page with inlined style, script and auth token."""
    html = _read('borrower.html')
    css = _read('style.css')
    js = _read('borrower.js')

    token = os.environ.get(common.API_TOKEN_ENV)
    if token:
        html = html.replace('</head>', f'<meta name="tmb-token" content="{escape(token, quote=True)}">\n</head>')

    html = html.replace('<link rel="stylesheet" href="style.css">', f'<style>\n{css}\n</style>')
    html = html.replace('<script src="borrower.js"></script>', f'<script>\n{js}\n</script>')
    return html


class TrustMeBroBorrower(SpellbookScript):
    """Return the borrower page."""

    def run(self, *args, **kwargs):
        """Serve the borrower page."""
        LOG.info(f'Running Spellbook Script: {os.path.splitext(os.path.basename(__file__))[0]}')
        common.load_env()
        self.http_response = render_page()
