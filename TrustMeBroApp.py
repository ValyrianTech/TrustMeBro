# -*- coding: utf-8 -*-
"""Serve the Trust Me Bro Protocol single-page app.

The page is assembled from the files in ./static and returned as one HTML
document with CSS and JS inlined. This keeps the app self-contained: it needs
no static mount on any other server and no second origin. The trigger API
returns exactly what this script puts in ``http_response``.
"""
import os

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
    """Build the single HTML document with inlined style and script."""
    html = _read('index.html')
    css = _read('style.css')
    js = _read('app.js')

    html = html.replace(
        '<link rel="stylesheet" href="style.css">',
        f'<style>\n{css}\n</style>',
    )
    html = html.replace(
        '<script src="app.js"></script>',
        f'<script>\n{js}\n</script>',
    )

    return html


class TrustMeBroApp(SpellbookScript):
    """Return the Trust Me Bro Protocol page."""

    def run(self, *args, **kwargs):
        """Serve the page."""
        LOG.info('Running Spellbook Script: %s' % os.path.splitext(os.path.basename(__file__))[0])
        self.http_response = render_page()
