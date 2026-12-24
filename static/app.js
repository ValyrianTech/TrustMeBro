/* Trust Me Bro Protocol - read-only loan inspector.
 * Vanilla JS, no dependencies. Talks to the TrustMeBroStatus trigger.
 */
(function () {
  'use strict';

  var STATUS_ENDPOINT = (document.body && document.body.getAttribute('data-status-endpoint'))
    || '/spellbook/triggers/TrustMeBroStatus/get';

  var form = document.getElementById('lookup-form');
  var input = document.getElementById('address-input');
  var resultBox = document.getElementById('result');
  var errorBox = document.getElementById('error');

  function formatSats(sats) {
    if (typeof sats !== 'number' || !isFinite(sats)) { return '\u2014'; }
    var btc = sats / 100000000;
    var btcStr = btc.toFixed(8).replace(/0+$/, '').replace(/\.$/, '');
    return btcStr + ' BTC (' + sats.toLocaleString() + ' sats)';
  }

  function formatPercent(fraction) {
    if (typeof fraction !== 'number' || !isFinite(fraction)) { return '0.00%'; }
    return (fraction * 100).toFixed(2) + '%';
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function row(label, valueNode) {
    var wrap = el('div', 'row');
    wrap.appendChild(el('span', 'row-label', label));
    var valueWrap = el('span', 'row-value');
    if (valueNode && typeof valueNode === 'object' && typeof valueNode.nodeType === 'number') {
      valueWrap.appendChild(valueNode);
    } else {
      valueWrap.textContent = valueNode === undefined || valueNode === null ? '' : String(valueNode);
    }
    wrap.appendChild(valueWrap);
    return wrap;
  }

  function clearBoxes() {
    resultBox.hidden = true;
    resultBox.textContent = '';
    errorBox.hidden = true;
    errorBox.textContent = '';
  }

  function showError(message) {
    clearBoxes();
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  function statusBadge(status) {
    var badge = el('span', 'badge badge-' + (status && status.state ? status.state : 'unknown'));
    badge.textContent = status && status.label ? status.label : 'Unknown';
    return badge;
  }

  function progressBar(fraction) {
    var bar = el('div', 'progress');
    var fill = el('div', 'progress-fill');
    var pct = Math.max(0, Math.min(1, fraction || 0)) * 100;
    fill.style.width = pct.toFixed(2) + '%';
    bar.appendChild(fill);
    return bar;
  }

  function renderTerms(terms) {
    var section = el('section', 'card');
    section.appendChild(el('h2', null, 'Terms'));

    if (!terms || terms.available === false) {
      var msg = el('p', 'warn',
        'The IPFS terms document is unavailable. The on-chain facts below still hold; ' +
        'the prose is missing. This is the documented risk of pinning your own document.');
      section.appendChild(msg);
    }

    if (terms && terms.rate_consistent === false) {
      section.appendChild(el('p', 'warn',
        'Warning: the document\u2019s stated interest does not match the on-chain rate. ' +
        'The document is being suppressed because it cannot be trusted.'));
    }

    if (terms && terms.document) {
      var doc = terms.document;
      var list = el('dl', 'doc');
      Object.keys(doc).forEach(function (key) {
        var dt = el('dt', null, key);
        var dd = el('dd', null, typeof doc[key] === 'object' ? JSON.stringify(doc[key]) : doc[key]);
        list.appendChild(dt);
        list.appendChild(dd);
      });
      section.appendChild(list);
    }

    if (terms && terms.status) {
      section.appendChild(el('p', 'meta', 'Document status: ' + terms.status));
    }

    return section;
  }

  function renderLoan(data) {
    clearBoxes();
    var fragment = document.createDocumentFragment();

    var header = el('section', 'card loan-header');
    header.appendChild(el('h2', null, 'Loan status'));
    header.appendChild(statusBadge(data.status));

    if (data.status && data.status.deadline_missed) {
      var banner = el('p', 'deadline-banner',
        'DEADLINE MISSED \u2014 only ' + formatPercent(data.status.fraction) + ' repaid.');
      header.appendChild(banner);
    }

    header.appendChild(row('Address', data.address));

    if (data.address_qr) {
      var qrWrap = el('div', 'qr-block');
      var qrImg = el('img', 'qr');
      qrImg.src = data.address_qr;
      qrImg.alt = 'QR code for the loan address';
      qrWrap.appendChild(qrImg);
      qrWrap.appendChild(el('p', 'meta', 'Scan to send funds to this loan address.'));
      header.appendChild(qrWrap);
    }

    fragment.appendChild(header);

    var econ = el('section', 'card');
    econ.appendChild(el('h2', null, 'Economics'));
    econ.appendChild(row('Interest (on chain)', data.announcement.interest_percent + '%'));
    econ.appendChild(row('Interest (basis points)', data.announcement.interest_bps));
    econ.appendChild(row('Principal funded', formatSats(data.funding.principal_sats)));
    econ.appendChild(row('Promised repayment', formatSats(data.repayment.promised_sats)));
    econ.appendChild(row('Repaid so far', formatSats(data.repayment.repaid_sats)));
    econ.appendChild(row('Repayment progress', progressBar(data.repayment.fraction)));
    econ.appendChild(row('Fraction repaid', formatPercent(data.repayment.fraction)));
    fragment.appendChild(econ);

    var repay = el('section', 'card');
    repay.appendChild(el('h2', null, 'To repay'));
    if (data.hosted && data.repayment.address) {
      repay.appendChild(el('p', null,
        'Send any amount (full or partial) to this address. The app distributes ' +
        'it back to the lenders proportionally, automatically.'));
      var addr = el('code', 'address', data.repayment.address);
      repay.appendChild(addr);
      var outstanding = Math.max(0, (data.repayment.promised_sats || 0) - (data.repayment.repaid_sats || 0));
      repay.appendChild(row('Still outstanding', formatSats(outstanding)));
    } else {
      repay.appendChild(el('p', 'meta',
        'This loan is not hosted on this instance, so no repayment address is known here. ' +
        'Only the borrower\u2019s own instance can offer a repayment path.'));
    }
    fragment.appendChild(repay);

    if (data.funding && data.funding.funders && data.funding.funders.length) {
      var funders = el('section', 'card');
      funders.appendChild(el('h2', null, 'Funding history (' + data.funding.funder_count + ')'));
      var table = el('table', 'tx-table');
      var thead = el('thead');
      var hr = el('tr');
      ['Transaction', 'Block', 'Amount'].forEach(function (h) { hr.appendChild(el('th', null, h)); });
      thead.appendChild(hr);
      table.appendChild(thead);
      var tbody = el('tbody');
      data.funding.funders.forEach(function (f) {
        var tr = el('tr');
        tr.appendChild(el('td', 'mono', f.txid));
        tr.appendChild(el('td', null, f.block_height));
        tr.appendChild(el('td', null, formatSats(f.value)));
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      funders.appendChild(table);
      fragment.appendChild(funders);
    }

    if (data.repayment && data.repayment.history && data.repayment.history.length) {
      var history = el('section', 'card');
      history.appendChild(el('h2', null, 'Repayment timeline'));
      var htable = el('table', 'tx-table');
      var hhead = el('thead');
      var hhr = el('tr');
      ['Transaction', 'Block', 'Amount'].forEach(function (h) { hhr.appendChild(el('th', null, h)); });
      hhead.appendChild(hhr);
      htable.appendChild(hhead);
      var hbody = el('tbody');
      data.repayment.history.forEach(function (entry) {
        var tr = el('tr');
        tr.appendChild(el('td', 'mono', entry.txid));
        tr.appendChild(el('td', null, entry.block_height));
        tr.appendChild(el('td', null, formatSats(entry.value)));
        hbody.appendChild(tr);
      });
      htable.appendChild(hbody);
      history.appendChild(htable);
      fragment.appendChild(history);
    }

    fragment.appendChild(renderTerms(data.terms));
    resultBox.appendChild(fragment);
    resultBox.hidden = false;
  }

  function inspect(address) {
    clearBoxes();
    resultBox.hidden = false;
    resultBox.textContent = 'Loading\u2026';

    fetch(STATUS_ENDPOINT + '?address=' + encodeURIComponent(address), { headers: { 'Accept': 'application/json' } })
      .then(function (response) {
        return response.json().then(function (body) {
          if (!response.ok) { throw new Error(body && body.error ? body.error : 'Request failed'); }
          return body;
        });
      })
      .then(function (payload) {
        if (payload && payload.error) { throw new Error(payload.error); }
        if (!payload || payload.found === false) {
          showError(payload && payload.message ? payload.message : 'No loan found for this address.');
          return;
        }
        renderLoan(payload);
      })
      .catch(function (err) {
        showError('Unable to inspect this address: ' + err.message);
      });
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    var address = input.value.trim();
    if (!address) { return; }
    if (window.history && window.history.replaceState) {
      window.history.replaceState(null, '', '?address=' + encodeURIComponent(address));
    }
    inspect(address);
  });

  var params = new URLSearchParams(window.location.search);
  var initial = params.get('address');
  if (initial) {
    input.value = initial;
    inspect(initial);
  }
})();
