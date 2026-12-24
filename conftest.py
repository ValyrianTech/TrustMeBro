"""Pytest configuration for the Trust Me Bro app.

The app modules import framework code as ``apps.TrustMeBro`` and
``helpers.*``, so tests must run with an installed Valyrian Spellbook
root on ``sys.path``.  Locate the workspace spellbook root that symlinks
``apps/TrustMeBro`` at this checkout and put it ahead of any other
spellbook installation (e.g. a stale checkout in ``PYTHONPATH``).
"""
import os
import sys

_REPO_REAL = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_ROOT = '/spellbook_data/Serendipity/swe/workspace/spellbook/TrustMeBro'


def _is_our_spellbook(root):
    """True if ``root/apps/TrustMeBro`` resolves to this checkout."""
    link = os.path.join(root, 'apps', 'TrustMeBro')
    return os.path.isdir(link) and os.path.realpath(link) == _REPO_REAL


def _find_spellbook_root():
    """Return the installed spellbook root whose apps/TrustMeBro is this repo."""
    for root in [os.environ.get('SPELLBOOK_ROOT'), _DEFAULT_ROOT, *sys.path]:
        if root and _is_our_spellbook(root):
            return root
    return None  # pragma: no cover - only when no spellbook install exists


_root = _find_spellbook_root()
if _root:  # pragma: no branch - always found in this environment
    while _root in sys.path:  # pragma: no cover - dedupe existing entry
        sys.path.remove(_root)
    sys.path.insert(0, _root)
