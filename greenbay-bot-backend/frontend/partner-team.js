/* Partner team pipeline (Vision Plus, Mika). The partner comes from
   <html data-partner data-name data-email-hint>; the access code from the
   last path segment (/{partner}/team/{code}). Renders
   GET /tradein/partners/{partner}/team/{code}/pipeline?days=N.
   No analytics, no storage of customer data. */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };
  var parts = location.pathname.replace(/\/+$/, '').split('/');
  var code = decodeURIComponent(parts[parts.length - 1] || '');
  var params = new URLSearchParams(location.search);
  var MOCK = params.get('mock') === '1' && /^(localhost|127\.0\.0\.1)$/.test(location.hostname);

  var state = { days: 90, filter: 'all', q: '', data: null, timer: null, busy: false, sig: '', email: '' };

  // Work-email sign-in. Only the email is kept on this device, never customer data.
  var ROOT = document.documentElement.dataset;
  var SLUG = ROOT.partner || 'vision-plus';
  var NAME = ROOT.name || 'Vision Plus';
  var EMAIL_HINT = ROOT.emailHint || 'name@kil.africa';
  var EMAIL_KEY = SLUG === 'vision-plus' ? 'gb_vp_team_email' : 'gb_team_email_' + SLUG;
  try { state.email = localStorage.getItem(EMAIL_KEY) || ''; } catch (e) { /* private mode */ }
  function rememberEmail(e) {
    state.email = e || '';
    try { if (e) localStorage.setItem(EMAIL_KEY, e); else localStorage.removeItem(EMAIL_KEY); } catch (x) { /* ignore */ }
  }

  // Photo links are signed afresh on every refresh, so the same photo gets a
  // new address each minute. Re-using the first link we saw for each photo
  // (until it nears expiry) stops the browser re-downloading every thumbnail,
  // which is what made the photos blank out for a moment.
  var PHOTO_REUSE_MS = 12 * 3600 * 1000;
  var photoLinks = {};
  function photoKey(u) { var i = String(u).indexOf('?'); return i < 0 ? String(u) : String(u).slice(0, i); }
  function stablePhoto(u) {
    if (!u || /^data:/.test(u)) return u;
    var k = photoKey(u), hit = photoLinks[k], now = Date.now();
    if (hit && now - hit.t < PHOTO_REUSE_MS) return hit.u;
    photoLinks[k] = { u: u, t: now };
    return u;
  }
  function stabilise(d) {
    (d.items || []).forEach(function (it) { it.photos = (it.photos || []).map(stablePhoto); });
    return d;
  }
  function signature(d) {
    var copy = {};
    Object.keys(d || {}).forEach(function (k) { if (k !== 'generated_at') copy[k] = d[k]; });
    return JSON.stringify(copy);
  }

  // ---------- formatting ----------
  var TZ = 'Africa/Nairobi';
  var dtFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
  var dFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short', year: 'numeric' });
  var tFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, hour: '2-digit', minute: '2-digit', hour12: false });

  function toDate(v) { if (!v) return null; var d = new Date(v); return isNaN(d) ? null : d; }
  function when(v) { var d = toDate(v); return d ? dtFmt.format(d) : ''; }
  function day(v) { var d = toDate(v); return d ? dFmt.format(d) : ''; }
  function num(n) { return Math.round(Number(n) || 0).toLocaleString('en-US'); }
  function kes(n) { return n == null || n === '' ? '' : 'KES ' + num(n); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function safeUrl(u) {
    if (!u) return '';
    try { var x = new URL(u, location.origin); return /^https?:$/.test(x.protocol) ? x.href : ''; } catch (e) { return ''; }
  }
  function safeImg(u) { return /^data:image\/(png|jpe?g|webp|gif|svg\+xml)[;,]/.test(String(u || '')) ? u : safeUrl(u); }
  function digits(p) { return String(p || '').replace(/\D/g, ''); }
  function waDigits(p) {
    var d = digits(p);
    if (/^0\d{9}$/.test(d)) d = '254' + d.slice(1);
    return d;
  }
  function title(s) {
    s = String(s || '').replace(/_/g, ' ').trim();
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : '';
  }
  var CATS = { tv_monitor: 'TV', tv: 'TV', refrigerator: 'Fridge', cooker_oven: 'Cooker', microwave: 'Microwave',
    washing_machine: 'Washing machine', small_kitchen: 'Small kitchen appliance', audio: 'Soundbar or speaker',
    water_dispenser: 'Water dispenser', other: 'Something else' };
  function cat(c) { return CATS[c] || title(c); }

  var DECISIONS = {
    accepted: { label: 'Accepted', cls: 'ok' },
    declined: { label: 'Declined', cls: 'bad' },
    disputed: { label: 'Disputed', cls: 'warn' },
    no_answer: { label: 'No answer yet', cls: 'muted' }
  };
  function creditWords(s) {
    s = String(s || '').toLowerCase();
    if (!s) return '';
    if (/^(pending|accepted|awaiting|reserved|new|created)/.test(s)) return 'Accepted, awaiting our check';
    if (/^(checked|verified|approved|inspected|validated)/.test(s)) return 'Checked, credit being issued';
    if (/^partially/.test(s)) return 'Partly used';
    if (/^offered/.test(s)) return 'Offer shown';
    if (/^(issued|active|sent)/.test(s)) return 'Credit issued';
    if (/^(used|redeemed|spent)/.test(s)) return 'Used';
    if (/^expired/.test(s)) return 'Expired';
    if (/^(cancel|void|revoked|rejected)/.test(s)) return 'Cancelled';
    return title(s);
  }

  // ---------- data ----------
  function api() {
    return '/tradein/partners/' + SLUG + '/team/' + encodeURIComponent(code) + '/pipeline?days=' + state.days;
  }

  function load() {
    if (state.busy) return;
    state.busy = true;
    $('refresh').setAttribute('aria-busy', 'true');
    var p = MOCK ? mockData() : fetch(api(), { headers: { Accept: 'application/json', 'X-Portal-Email': state.email }, cache: 'no-store', credentials: 'same-origin' })
      .then(function (r) {
        if (r.status === 401) throw { signin: true };
        if (r.status === 403 || r.status === 404) throw { inactive: true };
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      });
    p.then(function (d) {
      d = stabilise(d || {});
      var sig = signature(d);
      var same = sig === state.sig && !$('content').hidden;
      state.data = d;
      state.sig = sig;
      $('error').hidden = true;
      $('content').hidden = false;
      // Nothing changed: only the "last updated" line moves; the cards and
      // their photos stay exactly as they are on screen.
      if (same) updatedLine(); else render();
    }).catch(function (e) {
      if (e && e.signin) { rememberEmail(''); return showSignin('Please sign in again with your work email.'); }
      if (e && e.inactive) return showError('This link is not active. Ask GreenBay for the current link.', true);
      if (state.data) {
        $('updated').textContent = 'Could not refresh just now. Showing data from ' + when(state.data.generated_at) + '.';
      } else {
        showError('We could not load the pipeline. Check your connection and press Refresh.', false);
      }
    }).then(function () {
      state.busy = false;
      $('refresh').removeAttribute('aria-busy');
    });
  }

  function showError(msg, inactive) {
    var el = $('error');
    el.innerHTML = '<p class="t-state-title">' + esc(inactive ? 'Link not active' : 'Something went wrong') + '</p><p>' + esc(msg) + '</p>';
    el.hidden = false;
    $('content').hidden = true;
    $('updated').textContent = '';
    if (inactive) {
      document.querySelector('.t-controls').hidden = true;
      clearInterval(state.timer);
    }
  }

  // ---------- render ----------
  function updatedLine() {
    var gen = toDate((state.data || {}).generated_at) || new Date();
    $('updated').textContent = 'Last updated ' + tFmt.format(gen) + ' EAT, ' + dFmt.format(gen) + '. Refreshes every minute.';
  }

  function render() {
    var d = state.data || {};
    var s = d.summary || {};
    updatedLine();

    var tiles = [
      ['Evaluations', num(s.evaluations), ''],
      ['Offers shown', num(s.offers_shown), ''],
      ['Accepted', num(s.accepted), 'ok'],
      ['Declined or disputed', num((s.declined || 0) + (s.disputed || 0)), ''],
      ['Picked a ' + NAME + ' item', num(s.items_picked), 'accent'],
      ['Credit pending', kes(s.credit_pending_total || 0), ''],
      ['Credit issued', kes(s.credit_issued_total || 0), 'ok']
    ];
    $('tiles').innerHTML = tiles.map(function (t) {
      return '<div class="t-tile' + (t[2] ? ' t-tile--' + t[2] : '') + '"><p class="t-tile-k">' + esc(t[0]) + '</p><p class="t-tile-v">' + esc(t[1]) + '</p></div>';
    }).join('');

    var steps = [['Evaluations', s.evaluations], ['Offers shown', s.offers_shown], ['Accepted', s.accepted], ['Picked an item', s.items_picked]];
    var top = Math.max(1, Number(s.evaluations) || 0);
    $('funnel').innerHTML = steps.map(function (st, i) {
      var v = Number(st[1]) || 0;
      var pct = Math.round(v / top * 100);
      var prev = i ? Number(steps[i - 1][1]) || 0 : 0;
      var conv = i ? (prev ? Math.round(v / prev * 100) + '% of previous step' : '') : 'Started the check';
      return '<li><div class="t-fun-row"><span class="t-fun-k">' + esc(st[0]) + '</span><span class="t-fun-v">' + num(v) + '</span></div>' +
        '<div class="t-fun-track"><span style="width:' + Math.max(v ? 2 : 0, pct) + '%"></span></div>' +
        '<p class="t-fun-note">' + esc(conv) + '</p></li>';
    }).join('');

    renderRows();
  }

  function matches(it) {
    var f = state.filter;
    if (f === 'picked' && !it.selection) return false;
    if (f !== 'all' && f !== 'picked' && it.decision !== f) return false;
    if (state.q) {
      var q = state.q.toLowerCase();
      var qd = digits(q);
      var name = String(it.customer_name || '').toLowerCase();
      var ph = digits(it.customer_phone);
      var phLocal = ph.replace(/^254/, '0');
      if (name.indexOf(q) < 0 && !(qd && (ph.indexOf(qd) >= 0 || phLocal.indexOf(qd) >= 0))) return false;
    }
    return true;
  }

  function visible() {
    return ((state.data && state.data.items) || []).filter(matches);
  }

  function renderRows() {
    var all = (state.data && state.data.items) || [];
    var items = visible();
    $('count').textContent = items.length === all.length ? '(' + all.length + ')' : '(' + items.length + ' of ' + all.length + ')';
    if (!all.length) {
      $('rows').innerHTML = '<div class="t-state"><p class="t-state-title">No customers in the last ' + state.days + ' days</p>' +
        '<p>When a customer checks an appliance through the ' + NAME + ' swap page, they will show up here.</p></div>';
      return;
    }
    if (!items.length) {
      $('rows').innerHTML = '<div class="t-state"><p class="t-state-title">No matches</p><p>Try another filter or clear the search.</p></div>';
      return;
    }
    $('rows').innerHTML = items.map(card).join('');
  }

  function card(it, idx) {
    var item = it.item || {};
    var dec = DECISIONS[it.decision] || DECISIONS.no_answer;
    var ph = it.customer_phone || '';
    var wa = waDigits(ph);
    var ref = it.reference ? '<span class="t-ref">' + esc(it.reference) + '</span>' : '';

    var itemBits = [item.brand, item.model].filter(Boolean).join(' ');
    var facts = [];
    if (item.age_years != null && item.age_years !== '') facts.push(item.age_years + (Number(item.age_years) === 1 ? ' year old' : ' years old'));
    if (item.grade) facts.push('Grade ' + item.grade);

    var photos = (it.photos || []).map(safeImg).filter(Boolean);
    var photoHtml = photos.length ? '<div class="t-photos">' + photos.map(function (u, i) {
      return '<button type="button" class="t-thumb" data-row="' + esc(it.session_ref) + '" data-i="' + i + '" aria-label="Open photo ' + (i + 1) + ' of ' + photos.length + '">' +
        '<img src="' + esc(u) + '" alt="" loading="lazy" decoding="async"></button>';
    }).join('') + '</div>' : '<p class="t-muted t-small">No photos</p>';

    var credit = '';
    if (it.decision === 'accepted' || it.credit_status) {
      credit = '<div class="t-kv"><span>Credit</span><strong>' + esc(kes(it.credit_amount != null ? it.credit_amount : it.offer_amount)) +
        (it.credit_status ? ' <span class="t-credit">' + esc(creditWords(it.credit_status)) + '</span>' : '') + '</strong></div>';
    }

    var bi = it.buy_intent || {};
    var want = [cat(bi.category), bi.model].filter(Boolean).join(', ');
    var sel = it.selection;
    var selHtml = '';
    if (sel) {
      var credAmt = Number(it.credit_amount != null ? it.credit_amount : it.offer_amount) || 0;
      var price = Number(sel.price) || 0;
      var bal = Math.max(0, price - credAmt);
      var url = safeUrl(sel.url);
      var img = safeImg(sel.image);
      selHtml = '<div class="t-listing">' +
        (img ? '<img src="' + esc(img) + '" alt="" loading="lazy" decoding="async">' : '<div class="t-listing-ph" aria-hidden="true"></div>') +
        '<div class="t-listing-body"><p class="t-listing-name">' + esc(sel.name || 'Selected item') + '</p>' +
        (sel.model ? '<p class="t-small">Model <span class="t-mono">' + esc(sel.model) + '</span></p>' : '') +
        (sel.dimensions ? '<p class="t-small t-muted">' + esc(sel.dimensions) + '</p>' : '') +
        (price ? '<p class="t-listing-price">' + esc(kes(price)) + '</p>' : '') +
        (price ? '<p class="t-balance">Balance to pay about <strong>' + esc(kes(bal)) + '</strong></p>' : '') +
        (url ? '<a class="t-link" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Open listing<span class="t-sr"> (opens in a new tab)</span></a>' : '') +
        '</div></div>';
    }

    return '<article class="t-row">' +
      '<header class="t-row-head">' +
        '<div class="t-who"><h3>' + esc(it.customer_name || 'Name not given') + '</h3>' +
          '<p class="t-small t-muted">' + esc(when(it.created_at)) + ' EAT' + (it.session_ref ? ' <span aria-hidden="true">&middot;</span> ' + esc(it.session_ref) : '') + '</p></div>' +
        '<span class="t-badge t-badge--' + dec.cls + '">' + esc(dec.label) + '</span>' +
      '</header>' +
      (ph ? '<div class="t-contact">' +
        '<a class="t-pill" href="tel:+' + esc(wa) + '"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2"/></svg>' + esc(ph) + '</a>' +
        '<a class="t-pill t-pill--wa" href="https://wa.me/' + esc(wa) + '" target="_blank" rel="noopener noreferrer"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20l1.3-4A8 8 0 1 1 8 18.7z"/></svg>WhatsApp<span class="t-sr"> ' + esc(ph) + '</span></a>' +
        '</div>' : '<p class="t-small t-muted">No phone given</p>') +
      '<div class="t-grid">' +
        '<section class="t-block"><h4>Swapping in</h4>' +
          '<p class="t-strong">' + esc(cat(item.category) || 'Appliance') + (itemBits ? ', ' + esc(itemBits) : '') + '</p>' +
          (facts.length ? '<p class="t-small t-muted">' + esc(facts.join(', ')) + '</p>' : '') +
          photoHtml +
        '</section>' +
        '<section class="t-block"><h4>Offer</h4>' +
          '<p class="t-offer">' + esc(it.offer_amount != null ? kes(it.offer_amount) : 'No offer yet') + '</p>' +
          (it.decision_note ? '<p class="t-note">' + esc(it.decision_note) + '</p>' : '') +
          (it.decision_at ? '<p class="t-small t-muted">Decided ' + esc(when(it.decision_at)) + ' EAT</p>' : '') +
          (ref ? '<div class="t-kv"><span>Reference</span><strong>' + ref + '</strong></div>' : '') +
          credit +
        '</section>' +
        '<section class="t-block"><h4>Wants to buy</h4>' +
          (want ? '<p class="t-strong">' + esc(want) + '</p>' : '<p class="t-muted">Not said yet</p>') +
          (sel ? '<p class="t-small t-picked">Picked this ' + NAME + ' item</p>' + selHtml : '') +
        '</section>' +
      '</div>' +
    '</article>';
  }

  // ---------- lightbox ----------
  var lb = { photos: [], i: 0, cap: '', back: null };
  function openLb(ref, i, from) {
    var it = ((state.data && state.data.items) || []).filter(function (x) { return String(x.session_ref) === ref; })[0];
    if (!it) return;
    lb.photos = (it.photos || []).map(safeImg).filter(Boolean);
    lb.cap = it.customer_name || '';
    lb.i = i; lb.back = from;
    showLb();
    $('lightbox').hidden = false;
    document.body.classList.add('t-noscroll');
    $('lb-close').focus();
  }
  function showLb() {
    var n = lb.photos.length;
    $('lb-img').src = lb.photos[lb.i];
    $('lb-img').alt = 'Photo ' + (lb.i + 1) + ' of ' + n + (lb.cap ? ' from ' + lb.cap : '');
    $('lb-cap').textContent = (lb.cap ? lb.cap + ', ' : '') + 'photo ' + (lb.i + 1) + ' of ' + n;
    $('lb-prev').hidden = $('lb-next').hidden = n < 2;
  }
  function stepLb(d) { var n = lb.photos.length; lb.i = (lb.i + d + n) % n; showLb(); }
  function closeLb() {
    $('lightbox').hidden = true;
    $('lb-img').removeAttribute('src');
    document.body.classList.remove('t-noscroll');
    if (lb.back) lb.back.focus();
  }

  // ---------- events ----------
  document.querySelectorAll('.t-seg button').forEach(function (b) {
    b.addEventListener('click', function () {
      document.querySelectorAll('.t-seg button').forEach(function (x) { x.setAttribute('aria-pressed', String(x === b)); });
      state.days = Number(b.getAttribute('data-days'));
      load();
    });
  });
  $('chips').addEventListener('click', function (e) {
    var b = e.target.closest('button'); if (!b) return;
    $('chips').querySelectorAll('button').forEach(function (x) { x.setAttribute('aria-pressed', String(x === b)); });
    state.filter = b.getAttribute('data-f');
    renderRows();
  });
  var qt;
  $('q').addEventListener('input', function () {
    clearTimeout(qt);
    var v = this.value;
    qt = setTimeout(function () { state.q = v.trim(); renderRows(); }, 120);
  });
  $('refresh').addEventListener('click', load);
  $('rows').addEventListener('click', function (e) {
    var t = e.target.closest('.t-thumb'); if (!t) return;
    openLb(t.getAttribute('data-row'), Number(t.getAttribute('data-i')), t);
  });
  $('lb-close').addEventListener('click', closeLb);
  $('lb-prev').addEventListener('click', function () { stepLb(-1); });
  $('lb-next').addEventListener('click', function () { stepLb(1); });
  $('lightbox').addEventListener('click', function (e) { if (e.target === this) closeLb(); });
  document.addEventListener('keydown', function (e) {
    if ($('lightbox').hidden) return;
    if (e.key === 'Escape') closeLb();
    else if (e.key === 'ArrowLeft') stepLb(-1);
    else if (e.key === 'ArrowRight') stepLb(1);
    else if (e.key === 'Tab') {
      var f = Array.prototype.filter.call($('lightbox').querySelectorAll('button'), function (x) { return !x.hidden; });
      var i = f.indexOf(document.activeElement);
      if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus(); }
    }
  });
  document.addEventListener('visibilitychange', function () { if (!document.hidden && state.data) load(); });

  // ---------- mock (localhost only, ?mock=1) ----------
  function mockData() {
    var ph = function (c) { return 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"><rect width="400" height="300" fill="' + c + '"/><circle cx="200" cy="150" r="60" fill="#fff" opacity=".5"/></svg>'); };
    var now = Date.now(), h = 3600e3;
    var empty = params.get('empty') === '1';
    var items = empty ? [] : [
      { session_ref: 'S-1042', created_at: new Date(now - 2 * h).toISOString(), customer_name: 'Wanjiru Kamau', customer_phone: '+254712345678',
        item: { category: 'tv_monitor', brand: 'Samsung', model: 'UA43T5300', age_years: 6, grade: 'B' }, photos: [ph('#8a7fb3'), ph('#5f6f8f'), ph('#9c8a6a')],
        offer_amount: 6500, decision: 'accepted', decision_note: '', decision_at: new Date(now - 1.5 * h).toISOString(), reference: 'VP-7K2Q9',
        credit_status: 'pending', credit_amount: 6500, buy_intent: { category: 'tv', model: '55 inch smart TV' },
        selection: { name: 'Vision Plus 55" 4K UHD Google TV', model: 'VP8855G', price: 52999, url: 'https://visionplus.co.ke/', image: ph('#472F8F'), dimensions: '123 x 72 x 8 cm' } },
      { session_ref: 'S-1039', created_at: new Date(now - 26 * h).toISOString(), customer_name: 'Brian Otieno', customer_phone: '0722000111',
        item: { category: 'refrigerator', brand: 'LG', model: 'GN-B222', age_years: 11, grade: 'C' }, photos: [ph('#6b8f7a')],
        offer_amount: 4200, decision: 'disputed', decision_note: 'Says the fridge is newer than the photo suggests.', decision_at: new Date(now - 25 * h).toISOString(),
        reference: '', credit_status: '', credit_amount: null, buy_intent: { category: 'refrigerator', model: '' }, selection: null },
      { session_ref: 'S-1031', created_at: new Date(now - 80 * h).toISOString(), customer_name: 'Achieng Mwangi', customer_phone: '+254733222444',
        item: { category: 'microwave', brand: 'Ramtons', model: '', age_years: 3, grade: 'A' }, photos: [],
        offer_amount: 1500, decision: 'declined', decision_note: 'Expected more.', decision_at: new Date(now - 79 * h).toISOString(),
        reference: '', credit_status: '', credit_amount: null, buy_intent: { category: 'microwave', model: '' }, selection: null },
      { session_ref: 'S-1020', created_at: new Date(now - 200 * h).toISOString(), customer_name: 'Peter Njoroge', customer_phone: '+254701555666',
        item: { category: 'washing_machine', brand: 'Hisense', model: 'WFQA8014', age_years: 4, grade: 'B' }, photos: [ph('#7d8fa6'), ph('#a69a7d')],
        offer_amount: 9800, decision: 'accepted', decision_note: '', decision_at: new Date(now - 199 * h).toISOString(), reference: 'VP-3HX71',
        credit_status: 'issued', credit_amount: 9800, buy_intent: { category: 'washing_machine', model: 'front loader' },
        selection: { name: 'Vision Plus 8kg Front Load Washing Machine', model: 'VP-FL8KG', price: 41500, url: 'https://visionplus.co.ke/', image: '', dimensions: '60 x 56 x 85 cm' } },
      { session_ref: 'S-1011', created_at: new Date(now - 400 * h).toISOString(), customer_name: '', customer_phone: '+254799000123',
        item: { category: 'cooker_oven', brand: 'Von', model: '', age_years: 8, grade: 'C' }, photos: [ph('#8f7d6b')],
        offer_amount: 2100, decision: 'no_answer', decision_note: '', decision_at: null, reference: '', credit_status: '', credit_amount: null,
        buy_intent: { category: 'cooker_oven', model: '' }, selection: null }
    ];
    var c = function (k) { return items.filter(function (i) { return i.decision === k; }).length; };
    return Promise.resolve({ partner: 'vision-plus', name: 'Vision Plus', generated_at: new Date().toISOString(), summary: {
      evaluations: empty ? 0 : 12, offers_shown: items.length, accepted: c('accepted'), declined: c('declined'), disputed: c('disputed'),
      no_answer: c('no_answer'), items_picked: items.filter(function (i) { return i.selection; }).length,
      credit_pending_total: empty ? 0 : 6500, credit_issued_total: empty ? 0 : 9800 }, items: items });
  }

  // ---------- sign-in ----------
  function showSignin(msg) {
    state.data = null;
    state.sig = '';
    $('content').hidden = true;
    $('error').hidden = true;
    $('who').hidden = true;
    document.querySelector('.t-controls').hidden = true;
    $('updated').textContent = '';
    $('signin').hidden = false;
    $('si-err').hidden = !msg;
    $('si-err').textContent = msg || '';
    $('si-email').focus();
  }
  function signedIn() {
    $('signin').hidden = true;
    document.querySelector('.t-controls').hidden = false;
    $('who-email').textContent = state.email;
    $('who').hidden = MOCK || !state.email;
    load();
  }
  $('si-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var email = $('si-email').value.trim().toLowerCase();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
      $('si-err').textContent = 'Enter your work email, for example ' + EMAIL_HINT + '.';
      $('si-err').hidden = false;
      return;
    }
    $('si-go').disabled = true;
    fetch('/tradein/partners/' + SLUG + '/team/' + encodeURIComponent(code) + '/signin', {
      method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ email: email }), cache: 'no-store', credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (r.status === 404) throw { inactive: true };
        if (!r.ok) throw new Error(j.detail || 'We could not sign you in. Please try again.');
        return j;
      });
    }).then(function (j) {
      rememberEmail(j.email || email);
      signedIn();
    }).catch(function (e) {
      if (e && e.inactive) return showError('This link is not active. Ask GreenBay for the current link.', true);
      $('si-err').textContent = (e && e.message) || 'We could not sign you in. Please try again.';
      $('si-err').hidden = false;
    }).then(function () { $('si-go').disabled = false; });
  });
  $('signout').addEventListener('click', function () { rememberEmail(''); showSignin(''); });

  // ---------- start ----------
  if (!code || code === 'team') { showError('This link is not active. Ask GreenBay for the current link.', true); return; }
  if (MOCK || state.email) signedIn(); else showSignin('');
  state.timer = setInterval(function () { if (state.email && !document.hidden && $('lightbox').hidden) load(); }, 60000);
})();
