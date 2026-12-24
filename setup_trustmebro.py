# -*- coding: utf-8 -*-
"""Idempotent setup for the Trust Me Bro Protocol app.

Creates the HTTP triggers that serve the app:

    TrustMeBroApp      GET  /html/TrustMeBroApp           read-only inspector
    TrustMeBroBorrower GET  /html/TrustMeBroBorrower      borrower page
    TrustMeBroStatus   GET  /spellbook/triggers/TrustMeBroStatus/get
    TrustMeBroCreate   POST /spellbook/triggers/TrustMeBroCreate/post
    TrustMeBroRepayManual POST /spellbook/triggers/TrustMeBroRepayManual/post

Per-loan repayment triggers (TrustMeBroRepay_<index>) are created later by
TrustMeBroCreate.py, one per loan.
"""
import os

from helpers.setupscripthelpers import clean_up_triggers, spellbook_call


##########################################################################################################
# Trust Me Bro Protocol triggers
##########################################################################################################

TRIGGERS = [
    {'id': 'TrustMeBroApp', 'type': 'HTTPGetRequest',
     'script': os.path.join('TrustMeBro', 'TrustMeBroApp.py'),
     'description': 'Serves the read-only Trust Me Bro inspector page'},
    {'id': 'TrustMeBroBorrower', 'type': 'HTTPGetRequest',
     'script': os.path.join('TrustMeBro', 'TrustMeBroBorrower.py'),
     'description': 'Serves the borrower page (create loans, trigger payouts)'},
    {'id': 'TrustMeBroStatus', 'type': 'HTTPGetRequest',
     'script': os.path.join('TrustMeBro', 'TrustMeBroStatus.py'),
     'description': 'Returns loan status, or the hosted loan list'},
    {'id': 'TrustMeBroCreate', 'type': 'HTTPPostRequest',
     'script': os.path.join('TrustMeBro', 'TrustMeBroCreate.py'),
     'description': 'Creates a loan announcement (prepare then announce)'},
    {'id': 'TrustMeBroRepayManual', 'type': 'HTTPPostRequest',
     'script': os.path.join('TrustMeBro', 'TrustMeBroRepayManual.py'),
     'description': 'Triggers a payout for a hosted loan on demand'},
]

##########################################################################################################

print('Setting up Trust Me Bro Protocol')
print('----------------------------------------------\n')

clean_up_triggers(trigger_ids=[trigger['id'] for trigger in TRIGGERS])

print('Creating triggers...')
for trigger in TRIGGERS:
    response = spellbook_call('save_trigger', trigger['id'],
                              '-t=%s' % trigger['type'],
                              '--multi',
                              '-sc=%s' % trigger['script'],
                              '-d=%s' % trigger['description'],
                              '-st=Active')
    assert response is None
    print('  %-22s %-14s -> %s' % (trigger['id'], trigger['type'], trigger['script']))

print('\nDone.')
print('Inspector:  /html/TrustMeBroApp')
print('Borrower:   /html/TrustMeBroBorrower')
print('Status:     /spellbook/triggers/TrustMeBroStatus/get?address=<address>')
print('List:       /spellbook/triggers/TrustMeBroStatus/get?list=1')
