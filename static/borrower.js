/* Trust Me Bro Protocol - borrower page.
 * A three-step wizard: terms -> fund (auto-wait) -> announced.
 * Also lists the instance's loans and allows manual payouts.
 */
(function () {
  'use strict';

  var body = document.body;
  var STATUS = body.getAttribute('data-status-endpoint') || '/spellbook/triggers/TrustMeBroStatus/get';
  var CREATE = body.getAttribute('data-create-endpoint') || '/spellbook/triggers/TrustMeBroCreate/post';
  var REPAY = body.getAttribute('data-repay-endpoint') || '/spellbook/triggers/TrustMeBroRepayManual/post';

  var tokenMeta = document.querySelector('meta[name="tmb-token"]');
  var API_TOKEN = tokenMeta ? tokenMeta.getAttribute('content') : null;

  var POLL_INTERVAL_MS = 15000;
  var MAX_POLLS = 120; // ~30 minutes, then stop and offer the manual check

  var wizard = null; // { bip44_index, cid, interest, loan_address, pollTimer, polls }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }

  function postJson(url, payload) {
    var headers = { 'Content-Type': 'application/json', 'Accept': 'application/json' };
    if (API_TOKEN) {
      headers['X-TrustMeBro-Token'] = API_TOKEN;
    }
    return fetch(url, {
      method: 'POST',
      headers: headers,
      body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().then(function (b) {
        if (!r.ok) { throw new Error(b && b.error ? b.error : 'Request failed'); }
        return b;
      });
    });
  }

  function getJson(url) {
    return fetch(url, { headers: { 'Accept': 'application/json' } }).then(function (r) {
      return r.json().then(function (b) {
        if (!r.ok) { throw new Error(b && b.error ? b.error : 'Request failed'); }
        return b;
      });
    });
  }

  // ---- Step visibility ----
  var stepTerms = document.getElementById('step-terms');
  var stepFund = document.getElementById('step-fund');
  var stepDone = document.getElementById('step-done');
  var createResult = document.getElementById('create-result');

  function showStep(which) {
    stepTerms.hidden = which !== 'terms';
    stepFund.hidden = which !== 'fund';
    stepDone.hidden = which !== 'done';
  }

  function showError(message) {
    createResult.textContent = '';
    createResult.appendChild(el('p', 'warn', message));
    createResult.hidden = false;
  }

  function clearError() {
    createResult.hidden = true;
    createResult.textContent = '';
  }

  // ---- Deadline selector ----
  var deadlineKind = document.getElementById('deadline-kind');
  var deadlineUtcWrap = document.getElementById('deadline-utc-wrap');
  var deadlineBlockWrap = document.getElementById('deadline-block-wrap');

  deadlineKind.addEventListener('change', function () {
    deadlineUtcWrap.hidden = deadlineKind.value !== 'utc';
    deadlineBlockWrap.hidden = deadlineKind.value !== 'block';
  });

  function collectTerms() {
    var interest = parseFloat(document.getElementById('interest').value);
    if (isNaN(interest) || interest < 0) {
      throw new Error('Enter a non-negative interest percentage');
    }

    var terms = { interest_percent: interest };

    var description = document.getElementById('description').value.trim();
    if (description) { terms.description = description; }

    if (deadlineKind.value === 'utc') {
      var raw = document.getElementById('deadline-utc').value;
      if (!raw) { throw new Error('Enter a deadline date/time, or choose No deadline'); }
      // datetime-local gives 'YYYY-MM-DDTHH:MM' (or with :SS); the backend treats
      // zone-less input as UTC, which matches the field name.
      terms.deadline_utc = raw.length === 16 ? raw + ':00' : raw;
    } else if (deadlineKind.value === 'block') {
      var block = document.getElementById('deadline-block').value;
      if (!block || isNaN(parseInt(block, 10))) {
        throw new Error('Enter a deadline block height, or choose No deadline');
      }
      terms.deadline_block = parseInt(block, 10);
    }

    return terms;
  }

  // ---- Step 1: create + pin ----
  var createForm = document.getElementById('create-form');
  createForm.addEventListener('submit', function (event) {
    event.preventDefault();
    clearError();

    var terms;
    try {
      terms = collectTerms();
    } catch (err) {
      showError(err.message);
      return;
    }

    var btn = document.getElementById('create-btn');
    btn.disabled = true;
    btn.textContent = 'Pinning terms\u2026';

    var payload = { action: 'full' };
    Object.keys(terms).forEach(function (k) { payload[k] = terms[k]; });

    postJson(CREATE, payload).then(function (res) {
      if (res.error) { throw new Error(res.error); }
      wizard = {
        bip44_index: res.bip44_index,
        cid: res.cid,
        interest: res.bps / 100,
        document: res.document,
        loan_address: res.loan_address,
        min_funding: res.minimum_funding_sats,
        pollTimer: null,
        polls: 0
      };
      beginFunding(res);
    }).catch(function (err) {
      showError(err.message);
    }).then(function () {
      btn.disabled = false;
      btn.textContent = '1. Create loan & pin terms';
    });
  });

  // ---- Step 2: fund + poll ----
  var fundAddressEl = document.getElementById('fund-address');
  var fundMinEl = document.getElementById('fund-min');
  var fundStatusEl = document.getElementById('fund-status');
  var checkBtn = document.getElementById('check-funding-btn');

  var fundQrEl = document.getElementById('fund-qr');

  function beginFunding(res) {
    fundAddressEl.textContent = res.loan_address;
    fundMinEl.textContent = Number(res.minimum_funding_sats || 10000).toLocaleString();
    fundStatusEl.textContent = 'Waiting for funding\u2026';
    if (res.loan_address_qr) {
      fundQrEl.src = res.loan_address_qr;
      fundQrEl.hidden = false;
    } else {
      fundQrEl.hidden = true;
    }
    showStep('fund');
    startPolling();
  }

  function startPolling() {
    stopPolling();
    checkFunding();
    wizard.pollTimer = setInterval(function () {
      wizard.polls += 1;
      if (wizard.polls > MAX_POLLS) {
        stopPolling();
        fundStatusEl.textContent = 'Still waiting for funding. Fund the address, then click the check button.';
        return;
      }
      checkFunding();
    }, POLL_INTERVAL_MS);
  }

  function stopPolling() {
    if (wizard && wizard.pollTimer) {
      clearInterval(wizard.pollTimer);
      wizard.pollTimer = null;
    }
  }

  function checkFunding() {
    var url = STATUS + '?funded=' + encodeURIComponent(wizard.loan_address);
    getJson(url).then(function (res) {
      if (res.error) {
        fundStatusEl.textContent = 'Could not check funding: ' + res.error;
        return;
      }
      if (res.funded) {
        stopPolling();
        announce();
      }
    }).catch(function (err) {
      fundStatusEl.textContent = 'Could not check funding: ' + err.message;
    });
  }

  checkBtn.addEventListener('click', function () {
    if (!wizard) { return; }
    fundStatusEl.textContent = 'Checking\u2026';
    checkFunding();
  });

  // ---- Step 3: announce + done ----
  function announce() {
    fundStatusEl.textContent = 'Funding confirmed. Publishing announcement\u2026';
    postJson(CREATE, {
      action: 'announce',
      bip44_index: wizard.bip44_index,
      interest_percent: wizard.interest,
      cid: wizard.cid
    }).then(function (res) {
      if (res.error) { throw new Error(res.error); }
      renderDone(res);
    }).catch(function (err) {
      fundStatusEl.textContent = 'Funding is confirmed but the announcement failed: ' + err.message;
      checkBtn.hidden = false;
    });
  }

  function renderDone(res) {
    var box = document.getElementById('done-details');
    box.textContent = '';

    function row(label, value, cls) {
      var w = el('div', 'row');
      w.appendChild(el('span', 'row-label', label));
      var v = el('span', cls || 'row-value', value);
      w.appendChild(v);
      box.appendChild(w);
    }

    row('Loan address', res.loan_address);
    row('Repayment address', res.repayment_address);

    if (res.repayment_address_qr) {
      var qrWrap = el('div', 'qr-block');
      var qrImg = el('img', 'qr');
      qrImg.src = res.repayment_address_qr;
      qrImg.alt = 'QR code for the repayment address';
      qrWrap.appendChild(qrImg);
      qrWrap.appendChild(el('p', 'meta', 'Scan to send a repayment to the lenders.'));
      box.appendChild(qrWrap);
    }

    row('Interest', res.interest_percent + '%');
    row('Terms CID', res.cid);
    row('Announcement txid', res.announcement_txid);

    var hint = el('p', 'hint',
      'Share the loan address with lenders. Repayments sent to the repayment ' +
      'address are distributed back to lenders automatically, proportional to ' +
      'what each contributed.');
    box.appendChild(hint);

    showStep('done');
    createForm.reset();
    deadlineKind.value = 'none';
    deadlineUtcWrap.hidden = true;
    deadlineBlockWrap.hidden = true;
    checkBtn.hidden = false;
    wizard = null;
    loadLoans();
  }

  // ---- Loan list ----
  var listBox = document.getElementById('loan-list');
  document.getElementById('refresh-loans').addEventListener('click', loadLoans);

  function loadLoans() {
    listBox.textContent = 'Loading\u2026';
    getJson(STATUS + '?list=1').then(function (payload) {
      if (!payload || !payload.loans) { throw new Error('Unexpected response'); }
      if (payload.loans.length === 0) {
        listBox.textContent = 'No loans yet. Create one above.';
        return;
      }
      listBox.textContent = '';
      payload.loans.forEach(renderLoan);
    }).catch(function (err) {
      listBox.textContent = 'Unable to load loans: ' + err.message;
    });
  }

  function renderLoan(entry) {
    var card = el('div', 'card');
    card.appendChild(el('h3', null, entry.address));
    card.appendChild(el('p', 'meta',
      'Interest ' + entry.interest_percent + '% \u00b7 CID ' + entry.cid));

    var st = entry.status && entry.status.status ? entry.status.status : null;
    var badge = el('span', 'badge' + (st ? ' badge-' + st.state : ''), st ? st.label : 'Unknown');
    card.appendChild(badge);

    if (entry.needs_reconciliation) {
      card.appendChild(el('span', 'badge badge-needs_reconciliation', 'Needs reconciliation — repayment setup incomplete'));
      card.appendChild(el('p', 'warn', 'Announcement is on chain but repayment setup did not finish. Reconcile this loan manually.'));
    }

    if (entry.repayment_address) {
      card.appendChild(el('p', null, 'Repayment address: ' + entry.repayment_address));
    }

    if (entry.repayment_address_qr) {
      var qrWrap = el('div', 'qr-block');
      var qrImg = el('img', 'qr');
      qrImg.src = entry.repayment_address_qr;
      qrImg.alt = 'QR code for the repayment address';
      qrWrap.appendChild(qrImg);
      qrWrap.appendChild(el('p', 'meta', 'Scan to send a repayment to the lenders.'));
      card.appendChild(qrWrap);
    }

    var repayBtn = el('button', null, 'Trigger payout now');
    repayBtn.addEventListener('click', function () {
      repayBtn.disabled = true;
      postJson(REPAY, { address: entry.address }).then(function (res) {
        var msg = res.status === 'paid'
          ? 'Paid. Transaction: ' + res.txid
          : 'No payout: ' + (res.reason || res.status);
        card.appendChild(el('p', 'meta', msg));
        repayBtn.disabled = false;
        loadLoans();
      }).catch(function (err) {
        card.appendChild(el('p', 'warn', 'Payout failed: ' + err.message));
        repayBtn.disabled = false;
      });
    });
    card.appendChild(repayBtn);

    listBox.appendChild(card);
  }

  loadLoans();
})();
