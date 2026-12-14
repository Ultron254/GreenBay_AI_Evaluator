/* Partner swap-credit shop: list, filter, product detail, pick.
   The partner comes from <html data-partner data-name data-home data-site>. */
(function () {
  'use strict';

  var ROOT = document.documentElement.dataset;
  var SLUG = ROOT.partner || 'vision-plus';
  var NAME = ROOT.name || 'Vision Plus';
  var HOME = ROOT.home || '/' + SLUG;
  var SITE = ROOT.site || 'https://visionplus.co.ke/shop/';
  var API = '/tradein/partners/' + SLUG;
  var PICK_KEY = SLUG === 'vision-plus' ? 'gb_vp_pick' : 'gb_pick_' + SLUG;
  var SYNONYMS = {
    fridge: ['refrigerator', 'freezer'], fridges: ['refrigerator', 'freezer'], tv: ['television', ' tv'],
    tvs: ['television', ' tv'], telly: ['television'], speaker: ['sound', 'speaker', 'audio'],
    washer: ['washing'], cooker: ['cooker', 'oven'], dispenser: ['dispenser'], earphones: ['ear', 'neckband'],
    headphones: ['headphone', 'neckband'], watch: ['watch'], phone: ['phone'], charger: ['charger', 'adaptor']
  };

  var params = new URLSearchParams(window.location.search);
  var REF = (params.get('ref') || '').trim().toUpperCase().replace(/[^A-Z0-9-]/g, '').slice(0, 32);

  var state = { products: [], menu: [], cat: '', sub: '', q: '', current: null };
  var $ = function (id) { return document.getElementById(id); };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function money(n, prefix) {
    if (n == null || isNaN(n)) return '';
    return (prefix || 'KSh ') + Number(n).toLocaleString('en-KE', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
  }
  function priceHtml(p) {
    var now = '<span class="now">' + esc(money(p.price, p.currency_prefix)) + '</span>';
    return p.was_price ? '<del>' + esc(money(p.was_price, p.currency_prefix)) + '</del> ' + now : now;
  }
  function inCat(p, id) {
    return (p.categories || []).some(function (c) { return String(c.id) === String(id); });
  }
  function group(slug) { return state.menu.filter(function (g) { return g.slug === slug; })[0]; }
  function inGroup(p, g) { return g.ids.some(function (id) { return inCat(p, id); }); }

  // ------------------------------------------------------------ list view
  function filtered() {
    var q = state.q.toLowerCase();
    return state.products.filter(function (p) {
      var g = state.cat && group(state.cat);
      if (g && !inGroup(p, g)) return false;
      if (state.sub && !inCat(p, state.sub)) return false;
      if (!q) return true;
      var hay = (p.name + ' ' + p.model + ' ' + (p.categories || []).map(function (c) { return c.name; }).join(' ') +
        ' ' + (p.tags || []).join(' ')).toLowerCase();
      return q.split(/\s+/).every(function (w) {
        var alts = [w].concat(SYNONYMS[w] || []);
        return alts.some(function (a) { return hay.indexOf(a) !== -1; });
      });
    });
  }

  function renderNav() {
    var cats = state.menu;
    var chips = ['<button type="button" role="tab" data-cat="" class="' + (state.cat ? '' : 'on') + '">All</button>'];
    var nav = [];
    cats.forEach(function (c) {
      var on = state.cat === c.slug ? 'on' : '';
      chips.push('<button type="button" role="tab" data-cat="' + esc(c.slug) + '" class="' + on + '">' + esc(c.name) + ' <span>' + c.count + '</span></button>');
      nav.push('<a href="?cat=' + esc(c.slug) + '" data-cat="' + esc(c.slug) + '" class="' + on + '">' + esc(c.name) + '</a>');
    });
    $('catChips').innerHTML = chips.join('');
    $('catNav').innerHTML = nav.join('');
    var cur = group(state.cat);
    var subs = cur && cur.children && cur.children.length ? cur.children : [];
    $('subChips').innerHTML = subs.length ? ['<button type="button" data-sub="" class="' + (state.sub ? '' : 'on') + '">All ' + esc(cur.name) + '</button>']
      .concat(subs.map(function (s) {
        return '<button type="button" data-sub="' + s.id + '" class="' + (String(state.sub) === String(s.id) ? 'on' : '') + '">' + esc(s.name) + ' <span>' + s.count + '</span></button>';
      })).join('') : '';
    $('listTitle').textContent = cur ? cur.name : (state.q ? 'Search results' : 'Shop');
    $('crumbCat').textContent = cur ? cur.name : 'Shop';
  }

  function card(p) {
    var badge = p.on_sale ? '<span class="vp-badge">Sale!</span>' : '';
    var stock = p.in_stock ? '' : '<span class="vp-badge out">Out of stock</span>';
    return '<a class="vp-card' + (p.in_stock ? '' : ' is-out') + '" href="#product-' + p.id + '" data-id="' + p.id + '">' +
      '<div class="vp-card-img">' + badge + stock +
      (p.image ? '<img loading="lazy" src="' + esc(p.thumbnail || p.image) + '" alt="' + esc(p.name) + '">' : '') + '</div>' +
      '<div class="vp-card-body"><h3>' + esc(p.name) + '</h3>' +
      (p.model ? '<p class="vp-card-model">' + esc(p.model) + '</p>' : '') +
      '<p class="vp-card-price">' + priceHtml(p) + '</p><span class="vp-card-cta">View Details</span></div></a>';
  }

  function renderGrid() {
    // In-stock first; out-of-stock items stay visible but cannot be picked.
    var list = filtered().map(function (p, i) { return [p, i]; }).sort(function (a, b) {
      return (b[0].in_stock ? 1 : 0) - (a[0].in_stock ? 1 : 0) || a[1] - b[1];
    }).map(function (x) { return x[0]; });
    $('resultCount').textContent = 'Showing ' + list.length + (list.length === 1 ? ' result' : ' results');
    $('grid').innerHTML = list.length ? list.map(card).join('')
      : '<p class="vp-empty">No products match. Try another word or category.</p>';
  }

  function renderList() { renderNav(); renderGrid(); }

  // ---------------------------------------------------------- detail view
  function specGrid(rows) {
    return rows.map(function (r) {
      return '<div class="vp-spec"><div class="k">' + esc(r.label) + '</div><div class="v">' + esc(r.value) + '</div></div>';
    }).join('');
  }

  function showDetail(p) {
    state.current = p;
    $('listView').hidden = true;
    $('detailView').hidden = false;
    var cat = (p.categories || [])[0];
    $('detailCrumb').textContent = p.name;
    $('pdpCat').textContent = (p.categories || []).map(function (c) { return c.name; }).join(', ');
    $('pdpName').textContent = p.name;
    $('pdpModel').textContent = p.model || 'Not listed';
    var save = p.was_price && p.price ? Math.round((1 - p.price / p.was_price) * 100) : 0;
    $('pdpPrice').innerHTML = (p.was_price ? '<del>' + esc(money(p.was_price, p.currency_prefix)) + '</del>' : '') +
      '<span class="big">' + esc(money(p.price, p.currency_prefix)) + '</span>' +
      (save > 0 ? '<span class="vp-save">Save ' + save + '%</span>' : '');
    $('pdpStock').textContent = p.stock_status || (p.in_stock ? 'In stock' : 'Out of stock');
    $('pdpStock').className = 'vp-stock ' + (p.in_stock ? 'in' : 'out');
    $('pdpIntro').textContent = p.summary || '';
    $('pdpHighlights').innerHTML = (p.highlights || []).map(function (h) {
      return '<li>' + (h.label ? '<strong>' + esc(h.label) + ':</strong> ' : '') + esc(h.value) + '</li>';
    }).join('');
    var img = $('pdpImage');
    img.src = p.image || '';
    img.alt = p.name;
    var gal = p.gallery || [];
    $('pdpThumbs').innerHTML = gal.length > 1 ? gal.map(function (src, i) {
      return '<button type="button" class="' + (i === 0 ? 'on' : '') + '" data-src="' + esc(src) + '"><img loading="lazy" src="' + esc(src) + '" alt=""></button>';
    }).join('') : '';
    var dimLabels = {};
    (p.dimensions || []).forEach(function (d) { dimLabels[d.label] = 1; });
    var specs = (p.specs || []).filter(function (s) { return !dimLabels[s.label]; });
    $('pdpSpecs').innerHTML = specGrid(specs);
    $('specsWrap').hidden = !specs.length;
    $('pdpDims').innerHTML = specGrid(p.dimensions || []);
    $('dimsWrap').hidden = !(p.dimensions || []).length;
    $('pdpSource').href = p.url || SITE;
    var pick = $('pickBtn');
    pick.disabled = !p.in_stock;
    pick.textContent = p.in_stock ? 'This is the one I want' : 'Out of stock, please pick another';
    $('pickNote').hidden = !!p.in_stock;
    document.title = p.name + ' | ' + NAME + ' x GreenBay';
    window.scrollTo(0, 0);
    if (cat) { /* keep list filter so "back" returns to the same place */ }
  }

  function showList() {
    state.current = null;
    $('detailView').hidden = true;
    $('listView').hidden = false;
    document.title = 'Shop with your swap credit | ' + NAME + ' x GreenBay';
  }

  function route() {
    var m = /^#product-(\d+)$/.exec(window.location.hash);
    if (m) {
      var p = state.products.filter(function (x) { return String(x.id) === m[1]; })[0];
      if (p) { showDetail(p); return; }
    }
    showList();
  }

  // -------------------------------------------------------------- confirm
  function openConfirm() {
    var p = state.current;
    if (!p || !p.in_stock) return;
    try { sessionStorage.setItem(PICK_KEY, String(p.id)); } catch (e) { /* private mode */ }
    $('cImage').src = p.image || '';
    $('cImage').alt = p.name;
    $('cName').textContent = p.name;
    $('cModel').textContent = p.model || 'Not listed';
    $('cPrice').innerHTML = priceHtml(p);
    $('cErr').hidden = true;
    $('cWithRef').hidden = !REF;
    $('cNoRef').hidden = !!REF;
    $('cRef').textContent = REF;
    $('confirm').hidden = false;
    document.body.classList.add('vp-lock');
    ($('confirmBtn').offsetParent ? $('confirmBtn') : $('confirmCancel')).focus();
  }
  function closeConfirm() {
    $('confirm').hidden = true;
    document.body.classList.remove('vp-lock');
    $('pickBtn').focus();
  }

  function confirmPick() {
    var p = state.current;
    if (!p || !REF) return;
    var btn = $('confirmBtn');
    btn.disabled = true;
    btn.textContent = 'Saving your pick...';
    var body = {
      reference: REF,
      product_id: p.id,
      product: {
        id: p.id, name: p.name, model: p.model, price: p.price, currency: p.currency,
        url: p.url, image: p.image, specs: p.specs || [], dimensions: p.dimensions || []
      }
    };
    fetch(API + '/selection', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (r.status === 409) {
          // Sold out since the page loaded: mark it and block the pick.
          p.in_stock = false;
          p.stock_status = 'Out of stock';
          var e = new Error(j.detail || 'This product is out of stock at ' + NAME + ' right now. Please pick another one.');
          e.soldOut = true;
          throw e;
        }
        if (!r.ok || j.ok === false) throw new Error(j.detail || j.error || 'We could not save your pick.');
        return j;
      });
    }).then(function (j) {
      try { sessionStorage.setItem(PICK_KEY, String(p.id)); } catch (e) { /* ignore */ }
      window.location.href = HOME + '?ref=' + encodeURIComponent(j.reference || REF) + '&picked=1';
    }).catch(function (e) {
      $('cErr').textContent = (typeof e.message === 'string' ? e.message : 'We could not save your pick.') + (e.soldOut ? '' : ' Please try again.');
      $('cErr').hidden = false;
      btn.disabled = !!e.soldOut;
      btn.textContent = 'Confirm my pick';
      if (e.soldOut) { showDetail(p); renderGrid(); }
    });
  }

  function loadCredit() {
    if (!REF) return;
    fetch(API + '/swap/' + encodeURIComponent(REF)).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (j) {
      if (!j) return;
      var amt = j.credit_amount != null ? j.credit_amount : (j.credit && j.credit.amount);
      if (amt == null || isNaN(amt)) return;
      var label = money(amt, 'KSh ');
      $('creditBadge').textContent = 'Your credit: ' + label;
      $('creditBadge').hidden = false;
      $('cCredit').textContent = label + (j.credit_status && j.credit_status !== 'confirmed' ? ' (' + String(j.credit_status).replace(/_/g, ' ') + ')' : '');
    }).catch(function () { /* the badge is optional */ });
  }

  // --------------------------------------------------------------- events
  function bind() {
    document.addEventListener('click', function (e) {
      var t = e.target.closest('[data-cat]');
      if (t) {
        e.preventDefault();
        state.cat = t.getAttribute('data-cat');
        state.sub = '';
        document.body.classList.remove('vp-menu-open');
        $('menuBtn').setAttribute('aria-expanded', 'false');
        if (window.location.hash) history.pushState(null, '', window.location.pathname + window.location.search);
        showList();
        renderList();
        return;
      }
      var s = e.target.closest('[data-sub]');
      if (s) { state.sub = s.getAttribute('data-sub'); renderList(); return; }
      var th = e.target.closest('#pdpThumbs button');
      if (th) {
        $('pdpImage').src = th.getAttribute('data-src');
        Array.prototype.forEach.call($('pdpThumbs').children, function (b) { b.classList.toggle('on', b === th); });
      }
    });
    $('searchForm').addEventListener('submit', function (e) { e.preventDefault(); });
    $('q').addEventListener('input', function () {
      state.q = this.value.trim();
      if (state.current) { history.pushState(null, '', window.location.pathname + window.location.search); showList(); }
      renderList();
    });
    $('backLink').addEventListener('click', function (e) { e.preventDefault(); history.pushState(null, '', window.location.pathname + window.location.search); showList(); });
    $('menuBtn').addEventListener('click', function () {
      var open = document.body.classList.toggle('vp-menu-open');
      this.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    $('pickBtn').addEventListener('click', openConfirm);
    $('confirmBtn').addEventListener('click', confirmPick);
    $('confirmClose').addEventListener('click', closeConfirm);
    $('confirmCancel').addEventListener('click', closeConfirm);
    $('confirm').addEventListener('click', function (e) { if (e.target === this) closeConfirm(); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !$('confirm').hidden) closeConfirm(); });
    window.addEventListener('hashchange', route);
    window.addEventListener('popstate', route);
  }

  function init() {
    bind();
    loadCredit();
    fetch(API + '/shop/products').then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      state.products = data.products || [];
      state.menu = data.menu || [];
      var checked = data.stock_checked_at || data.scraped_at;
      if (checked) {
        try { $('scrapedAt').textContent = new Date(checked).toLocaleString('en-KE', { day: 'numeric', month: 'long', hour: 'numeric', minute: '2-digit' }); } catch (e) { /* keep default */ }
      }
      var want = params.get('cat');
      if (want) {
        if (group(want)) state.cat = want;
      }
      renderList();
      route();
    }).catch(function () {
      $('grid').innerHTML = '<p class="vp-empty">The ' + NAME + ' range could not load just now. Please refresh in a moment.</p>';
    });
  }

  init();
})();
