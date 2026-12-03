/**
 * GreenBay ops: evaluations (the outcome ledger).
 *
 * Talks to the staff routes under /tradein/admin/outcomes/*. Staff sign in
 * with Google (staff-auth.js): the server sets a session cookie and records
 * every action under the signed-in email. While Google sign-in is not set up
 * the page asks for the admin key instead: asked for once, kept in
 * sessionStorage for this tab only, and sent in the X-Admin-Key header, never
 * in a URL; every action then needs the operator's name ("You are").
 *
 * The page exists for one habit: a team price on every evaluation. So the
 * queue puts a price box on each card and Enter saves it. Everything else
 * (photos, history, inspection, purchase, resale) is one tap further, in the
 * drawer. Amounts always carry the currency the server sent for that row.
 *
 * The Listings tab is the weekly check-in on items customers asked us to list
 * at their own price (/tradein/admin/listing-requests): what is open, what is
 * due, and one button for each thing a check-in can find.
 */
(function () {
    'use strict';

    // Same storage keys as partners-ops.js, so one unlock and one name serve both pages.
    const KEY = 'gb_ops_admin_key';
    const ACTOR = 'gb_ops_actor';
    const $ = (s, el) => (el || document).querySelector(s);
    const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));
    const store = {
        get(k, s) { try { return (s ? sessionStorage : localStorage).getItem(k) || ''; } catch (_) { return ''; } },
        set(k, v, s) { try { (s ? sessionStorage : localStorage).setItem(k, v); } catch (_) { /* private mode */ } },
        del(k, s) { try { (s ? sessionStorage : localStorage).removeItem(k); } catch (_) { /* ignore */ } },
    };
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    /** The currency always comes from the row or the market the server named. */
    const money = (n, cur, none) => (n == null || n === '' ? (none || 'Not set') : `${cur || ''} ${Math.round(Number(n) || 0).toLocaleString('en-KE')}`.trim());
    const when = (iso) => { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }); };
    const clock = (iso) => { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }); };
    const phone = (p) => { const d = String(p || '').replace(/\D/g, ''); return d.length === 12 && d.startsWith('254') ? `0${d.slice(3, 6)} ${d.slice(6, 9)} ${d.slice(9)}` : d; };
    const ago = (hours) => {
        if (hours == null) return '';
        if (hours < 1) return `${Math.max(1, Math.round(hours * 60))} min ago`;
        if (hours < 48) return `${Math.round(hours)} h ago`;
        return `${Math.round(hours / 24)} days ago`;
    };
    const pct = (ratio) => (ratio == null ? '' : `${Math.round(ratio * 100)}%`);
    const today = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };

    const CATS = { refrigerator: 'Fridge or freezer', washing_machine: 'Washing machine', tv_monitor: 'TV', cooker_oven: 'Cooker or oven', microwave: 'Microwave', small_kitchen: 'Small kitchen appliance' };
    const ENGINE = { accept: 'Offer shown', negotiate: 'Offer shown', decline: 'Offer shown, asking too high', review: 'Sent to a person', reject: 'Turned down', redirect_to_agents: 'Sent to our agents' };
    const DECIDED = { accepted: 'Accepted', rejected: 'Rejected the offer', countered: 'Counter-offer', talk_to_team: 'Wants to talk', no_response: 'No response' };
    const INSPECTED = { pass: 'Passed', repriced: 'Repriced', failed: 'Failed' };
    const EVENT = {
        wizard_start: 'Started the form', wizard_step: 'Reached a step', evaluate_submit: 'Engine priced it', offer_made: 'Offer made',
        offer_shown: 'Offer on screen', offer_accepted: 'Customer accepted', rejection_option: 'Customer chose another option',
        counter_offer: 'Customer counter-offer', talk_to_team: 'Customer asked to talk', no_response: 'No response after 48 hours',
        team_price: 'Team price', inspection: 'Inspection', purchase: 'Purchase', refurbishment: 'Refurbishment cost', resale: 'Resale',
        cx_contacted: 'CX contacted the customer', cx_outcome: 'CX outcome',
    };
    const DEFECT = {
        does_not_power_on: 'Does not power on', not_cooling: 'Not cooling', not_heating: 'Not heating', compressor_fault: 'Compressor fault',
        motor_fault: 'Motor fault', leak: 'Leak', noise: 'Noise', screen_damage: 'Screen damage', dead_pixels: 'Dead pixels',
        control_panel: 'Control panel', door_or_seal: 'Door or seal', rust: 'Rust', dents_scratches: 'Dents or scratches',
        missing_parts: 'Missing parts', other: 'Other',
    };
    const GUARD = {
        image_quality_penalty: 'Poor photos, 5% off', risk_ceiling_cut: 'Risk, ceiling cut', historical_floor: 'Raised to the team history floor',
        historical_ceiling: 'Capped by team history', new_price_ceiling: 'Capped as a share of new', new_price_floor: 'Raised to the new price floor',
        asking_cap: 'Capped at the asking price', margin_backstop: 'Capped to keep a margin', category_guess_confidence_cap: 'Priced from a category guess',
        // Value policy (Nov 2026). The first row above is from older evaluations.
        matrix_evidence: 'Matrix row for this model blended in', min_path_floor: 'Held at 85% of the value target',
        asking_lift: 'Lifted by the asking price', list_price_alert: 'Offer above 80% of our list price',
        new_price_conflict: 'Price sources far apart', new_price_needs_second_source: 'High price from one source', new_price_two_sources_required: 'Over 60,000 new without two agreeing sources',
        new_price_uncertain: 'Price sources differ', age_over_limit: 'Over 5 years old', category_without_evidence: 'No purchase history for this kind of item', premium_item: 'Dearer than anything we have bought', functional_fault: 'Fault reported',
        poor_photos: 'Poor photos', ask_under_half_value: 'Asking under half our value', auto_offer_limit: 'Over the auto-offer limit',
        // Dec 2026
        visible_wear: 'Dents, rust or stains', unused_over_two_years: 'New and unused, over 2 years old',
    };
    // Grade letters with their words. N (new, never used) is from Dec 2026.
    const GRADE = { N: 'new, never used', A: 'like new', B: 'used, works well', C: 'visible wear', D: 'not working' };
    const grade = (g) => (GRADE[g] ? `grade ${g}, ${GRADE[g]}` : `grade ${g}`);
    // The shadow offer is the figure of the asking-price rule that was NOT
    // live for that evaluation (services/outcome_service.py). Blend is live
    // since 30 Nov 2026, so new rows hold the cap-only figure; rows from before
    // then carry no "holds" and hold the blend.
    const SHADOW_HOLDS = {
        cap_only: 'asking price as a cap only',
        blend: 'asking price may lift the offer by up to 20%',
    };
    const shadowLabel = (holds) => `Shadow offer (${SHADOW_HOLDS[holds] || SHADOW_HOLDS.blend})`;
    let markets = [];

    /* ---------------- plumbing ---------------- */
    function toast(msg, bad) {
        const t = $('#oToast');
        t.textContent = msg;
        t.classList.toggle('bad', !!bad);
        t.hidden = false;
        clearTimeout(toast._t);
        toast._t = setTimeout(() => { t.hidden = true; }, 4200);
    }

    function actor() {
        // Signed in with Google: the server records the session's email,
        // whatever is sent here. With the admin key, a typed name is needed.
        if (GBStaff.email()) return GBStaff.email();
        const v = $('#oActor').value.trim();
        if (v.length < 2) {
            toast('Add your name at the top first. Every action is recorded with it.', true);
            $('#oActor').focus();
            return null;
        }
        return v;
    }

    async function api(path, opts) {
        // A staff session (the cookie the server set at Google sign-in) or,
        // while Google sign-in is not set up, the key typed into this tab.
        const key = store.get(KEY, true);
        const signedIn = !!GBStaff.email();
        if (!key && !signedIn) { gate(); throw new Error('locked'); }
        const o = Object.assign({ headers: {} }, opts || {});
        o.headers = Object.assign(signedIn ? {} : { 'X-Admin-Key': key }, o.headers);
        if (o.json !== undefined) { o.headers['Content-Type'] = 'application/json'; o.body = JSON.stringify(o.json); o.method = o.method || 'POST'; }
        const r = await fetch('/tradein' + path, o);
        if (r.status === 403) {
            if (signedIn) { GBStaff.sessionEnded(); gate('Your sign-in has ended. Please sign in again.'); }
            else { store.del(KEY, true); gate('That key was not accepted.'); }
            throw new Error('forbidden');
        }
        if (r.status === 503 && !signedIn) { gate('The admin key is not set on the server yet.'); throw new Error('unavailable'); }
        if (!r.ok) {
            let msg = `Something went wrong (${r.status}).`;
            try { const d = (await r.json()).detail; msg = (d && (d.message || d)) || msg; } catch (_) { /* keep */ }
            if (typeof msg !== 'string') msg = 'That was refused. Check the values and try again.';
            throw Object.assign(new Error(msg), { shown: true });
        }
        return r.json();
    }

    function fail(e) {
        if (e && ['locked', 'forbidden', 'unavailable'].includes(e.message)) return;
        toast((e && e.message) || 'Something went wrong.', true);
    }

    function gate(err) {
        $('#oGate').hidden = false;
        $$('.o-panel').forEach(p => { p.hidden = true; });
        $('.o-tabs').hidden = true;
        $('#oSignOut').hidden = true;
        const e = $('#oGateErr');
        e.hidden = !err;
        e.textContent = err || '';
        GBStaff.gateShown();   // Google button, or the key form when Google sign-in is not set up
    }

    const item = (v) => [v.brand, v.model, CATS[v.category] || String(v.category || '').replace(/_/g, ' ')].filter(Boolean).join(' ');
    const num = (v) => { const n = Number(String(v == null ? '' : v).replace(/[^0-9.]/g, '')); return n > 0 ? n : null; };
    const tag = (cls, text) => `<span class="o-badge ${esc(cls)}">${esc(text)}</span>`;
    function badges(v) {
        const out = [tag('', ENGINE[v.engine_decision] || 'Evaluated')];
        if (v.customer_decision) out.push(tag('d-' + v.customer_decision, DECIDED[v.customer_decision] || v.customer_decision));
        if (v.inspection_result) out.push(tag('d-' + v.inspection_result, INSPECTED[v.inspection_result] || v.inspection_result));
        if (v.purchase_price != null) out.push(tag('d-accepted', 'Bought'));
        if (v.partner) out.push(tag('p', v.partner));
        return out.join(' ');
    }

    /* ---------------- tabs ---------------- */
    function show(tab) {
        $$('.o-tabs [role=tab]').forEach(b => b.setAttribute('aria-selected', String(b.dataset.tab === tab)));
        $$('.o-panel').forEach(p => { p.hidden = p.dataset.panel !== tab; });
        store.set('gb_eval_ops_tab', tab, true);
        ({ queue: loadQueue, listings: loadListings, summary: loadSummary }[tab] || loadQueue)();
    }

    /* ---------------- queue ---------------- */
    async function loadQueue() {
        const el = $('#eQueue');
        el.innerHTML = '<p class="o-lede">Loading…</p>';
        try {
            const d = await api(`/admin/outcomes/queue?view=${encodeURIComponent($('#eView').value)}&days=${encodeURIComponent($('#eDays').value)}&limit=150`);
            setMarkets(d.markets);
            $('#cQueue').textContent = d.view === 'needs_price' ? (d.items.length || '') : '';
            if (!d.items.length) { el.innerHTML = '<div class="o-empty">Nothing here. New evaluations appear as customers finish the form.</div>'; return; }
            el.innerHTML = `<div class="o-list">${d.items.map(card).join('')}</div>`;
            wireQueue(el);
        } catch (e) { fail(e); el.innerHTML = ''; }
    }

    function card(v) {
        const cur = v.currency;
        const facts = [`${v.photos || 0} ${v.photos === 1 ? 'photo' : 'photos'}`];
        if (v.age_years != null) facts.push(`${esc(v.age_years)} years old`);
        if (v.condition_grade) facts.push(esc(grade(v.condition_grade)));
        if (v.size) facts.push(esc(v.size));
        return `<article class="o-item e-item" data-id="${esc(v.session_id)}" data-cur="${esc(cur)}">
            <div>
                <div class="o-item-title">${esc(item(v))}</div>
                <div class="o-item-sub"><span class="o-mono">${esc(v.session_ref)}</span> · ${esc(ago(v.age_hours))} · ${facts.join(' · ')}</div>
                <div class="o-item-sub">${badges(v)}</div>
            </div>
            <div class="e-figs">
                <div class="e-fig"><span>Engine offer</span><b>${esc(money(v.engine_offer, cur))}</b></div>
                <div class="e-fig"><span>Asking</span><b>${esc(money(v.asking_price, cur, 'Not given'))}</b></div>
                <div class="e-fig team"><span>Team price</span><b data-team>${esc(money(v.team_price, cur))}</b></div>
            </div>
            <form class="e-price" data-price-form novalidate>
                <label class="sr" for="tp-${esc(v.session_ref)}">Team price in ${esc(cur)}</label>
                <input id="tp-${esc(v.session_ref)}" type="number" inputmode="numeric" min="1" step="any" placeholder="Price, ${esc(cur)}" data-price autocomplete="off">
                <button class="o-btn" type="submit">Save</button>
                <button class="o-btn o-btn--line" type="button" data-open>Open</button>
            </form>
        </article>`;
    }

    function wireQueue(root) {
        $$('[data-open]', root).forEach(b => b.addEventListener('click', () => openOne(b.closest('[data-id]').dataset.id)));
        $$('[data-price-form]', root).forEach(form => form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const cardEl = form.closest('[data-id]');
            const input = $('[data-price]', form);
            const price = num(input.value);
            if (!price) { toast('Type the team price first.', true); input.focus(); return; }
            const who = actor();
            if (!who) return;
            const btn = $('button[type=submit]', form);
            btn.disabled = true;
            try {
                const d = await api(`/admin/outcomes/${encodeURIComponent(cardEl.dataset.id)}/team-price`, { json: { actor: who, price } });
                $('[data-team]', cardEl).textContent = money(d.outcome.team_price, cardEl.dataset.cur);
                input.value = '';
                toast(`Saved. Team price ${money(d.outcome.team_price, cardEl.dataset.cur)}.`);
                // Straight to the next card that still needs a price.
                const next = $$('[data-price]', root).find(i => i !== input && $('[data-team]', i.closest('[data-id]')).textContent === 'Not set');
                if (next) next.focus();
            } catch (err) { fail(err); }
            btn.disabled = false;
        }));
    }

    /* ---------------- one evaluation ---------------- */
    async function openOne(id) {
        const body = $('#dBody');
        $('#oDrawer').hidden = false;
        body.innerHTML = '<p>Loading…</p>';
        try {
            render(await api(`/admin/outcomes/${encodeURIComponent(id)}`));
            $('#dClose').focus();
        } catch (e) { fail(e); $('#oDrawer').hidden = true; }
    }

    function knew(s, cur) {
        if (!s) return '<p class="o-item-sub">This evaluation is older than the ledger, so there is no record of what the engine knew.</p>';
        const src = s.price_sources || {};
        const ratio = s.acquisition_ratio || {};
        const t = s.timings_ms || {};
        const seconds = (ms) => (ms == null ? '' : `${(ms / 1000).toFixed(1)} s`);
        const stages = [['vision', 'Photos read'], ['gemini', 'Gemini price'], ['sonar', 'Sonar price'], ['lens', 'Product match'],
            ['reference_lookups', 'Our sheets'], ['engine', 'Engine'], ['persistence', 'Saving'], ['total', 'Whole evaluation']]
            .filter(([k]) => t[k] != null).map(([k, label]) => `${label} ${seconds(t[k])}`).join(' · ');
        const guards = (s.guardrails_fired || []).map(g => tag('', GUARD[g] || g)).join(' ') || 'None';
        // Value policy (Nov 2026): absent on older evaluations.
        const pol = s.policy || {};
        const why = (pol.review_reasons || []).map(r => `<li>${esc(r)}</li>`).join('');
        const level = pol.preset ? [pol.preset, pol.tv_preset && pol.tv_preset !== pol.preset ? `TVs ${pol.tv_preset}` : '',
            pol.asking_price_mode === 'blend' ? 'asking price lifts the offer' : 'asking price as a cap only'].filter(Boolean).join(', ') : '';
        return `<dl class="o-kv">
                ${level ? `<dt>Pricing level</dt><dd>${esc(level)}</dd>` : ''}
                ${pol.value_target != null ? `<dt>Value target</dt><dd>${esc(money(pol.value_target, cur))}</dd>` : ''}
                ${why ? `<dt>Why a person decides</dt><dd><ul>${why}</ul></dd>` : ''}
                <dt>Base value</dt><dd>${esc(money((s.base_value || {}).value, cur))} from ${esc(String((s.base_value || {}).source || 'unknown').replace(/_/g, ' '))}</dd>
                <dt>New price used</dt><dd>${esc(money(src.new_price_estimate, cur))}</dd>
                <dt>Gemini</dt><dd>${esc(money((src.gemini || {}).new_price, cur, 'No price'))}</dd>
                <dt>Sonar</dt><dd>${esc(money((src.sonar || {}).new_price, cur, 'No price'))}</dd>
                <dt>Price matrix</dt><dd>${esc(money((src.matrix || {}).new_price, cur, 'No match'))}</dd>
                <dt>Our sales</dt><dd>${esc(money((src.stock || {}).median_selling_price, cur, 'No match'))}</dd>
                <dt>Buying ratio</dt><dd>${esc(ratio.used != null ? ratio.used : '')} (${esc(ratio.source || 'unknown')})</dd>
                <dt>Rules that fired</dt><dd class="e-tags">${guards}</dd>
                <dt>Engine</dt><dd>${esc(s.engine_version || '')}</dd>
                ${stages ? `<dt>Time taken</dt><dd>${esc(stages)}</dd>` : ''}
            </dl>`;
    }

    function render(d) {
        const v = d.evaluation, o = d.outcome || {}, cur = v.currency;
        const defects = (d.defect_options || []).map(k => `<label><input type="checkbox" name="defects" value="${esc(k)}"> ${esc(DEFECT[k] || k)}</label>`).join('');
        $('#dBody').innerHTML = `
            <h3 id="dTitle">${esc(item(v))}</h3>
            <p class="o-item-sub"><span class="o-mono">${esc(v.session_ref)}</span> · ${esc(when(v.created_at))} ${esc(clock(v.created_at))}</p>
            <p>${badges(Object.assign({}, v, { customer_decision: o.customer_decision, inspection_result: o.inspection_result, purchase_price: o.purchase_price }))}</p>
            ${(d.photos || []).length ? `<div class="e-photos">${d.photos.map((u, i) => `<a href="${esc(u)}" target="_blank" rel="noopener"><img src="${esc(u)}" alt="Photo ${i + 1}" loading="lazy"></a>`).join('')}</div>`
                : `<p class="o-item-sub">${v.photos ? `${esc(v.photos)} photos were sent. Links are not available right now.` : 'No photos were sent.'}</p>`}
            <div class="e-figs">
                <div class="e-fig"><span>Engine offer</span><b>${esc(money(v.engine_offer, cur))}</b></div>
                <div class="e-fig"><span>Asking</span><b>${esc(money(v.asking_price, cur, 'Not given'))}</b></div>
                <div class="e-fig team"><span>Team price</span><b>${esc(money(o.team_price, cur))}</b></div>
            </div>
            <dl class="o-kv">
                <dt>Customer saw</dt><dd>${v.offer_shown != null ? esc(money(v.offer_shown, cur)) : 'No figure. Sent to a person.'}</dd>
                <dt>${esc(shadowLabel(((d.snapshot || {}).shadow || {}).holds))}</dt><dd>${esc(money(v.shadow_offer, cur))} <span class="o-item-sub">(never shown to the customer)</span></dd>
                <dt>New price</dt><dd>${esc(money(v.new_price, cur))}</dd>
                <dt>Item</dt><dd>${esc([v.age_years != null ? v.age_years + ' years old' : '', v.condition_grade ? grade(v.condition_grade) : '', v.size || ''].filter(Boolean).join(', '))}</dd>
                <dt>Confidence</dt><dd>${v.confidence != null ? Math.round(v.confidence) : ''}</dd>
                <dt>Customer</dt><dd>${esc(v.customer_name || '')}${v.customer_phone ? `, <a href="tel:+${esc(v.customer_phone)}">${esc(phone(v.customer_phone))}</a>` : ''}</dd>
                ${o.accepted_amount != null ? `<dt>Accepted at</dt><dd>${esc(money(o.accepted_amount, cur))}</dd>` : ''}
                ${o.counter_amount != null ? `<dt>Counter-offer</dt><dd>${esc(money(o.counter_amount, cur))}</dd>` : ''}
                ${o.team_price_by ? `<dt>Priced by</dt><dd>${esc(o.team_price_by)}, ${esc(when(o.team_price_at))}</dd>` : ''}
                ${o.inspection_result ? `<dt>Inspection</dt><dd>${esc(INSPECTED[o.inspection_result] || o.inspection_result)}${o.inspection_final_price != null ? ', ' + esc(money(o.inspection_final_price, cur)) : ''} by ${esc(o.inspected_by || '')}</dd>` : ''}
                ${o.purchase_price != null ? `<dt>Bought for</dt><dd>${esc(money(o.purchase_price, cur))}${o.stock_serial ? `, serial <span class="o-mono">${esc(o.stock_serial)}</span>` : ''}</dd>` : ''}
                ${o.refurb_cost != null ? `<dt>Refurbishment</dt><dd>${esc(money(o.refurb_cost, cur))}</dd>` : ''}
                ${o.list_price != null ? `<dt>Listed at</dt><dd>${esc(money(o.list_price, cur))}</dd>` : ''}
                ${o.sold_price != null ? `<dt>Sold for</dt><dd>${esc(money(o.sold_price, cur))}, ${esc(when(o.sold_at))}</dd>` : ''}
            </dl>

            <details class="e-section" open>
                <summary>Team price <small>What GreenBay would pay, from this evaluation alone</small></summary>
                <form class="o-form" data-act="team-price" novalidate>
                    <label for="aPrice">Team price (${esc(cur)})</label>
                    <input id="aPrice" name="price" type="number" inputmode="numeric" min="1" step="any" value="${o.team_price != null ? esc(o.team_price) : ''}">
                    <label for="aPriceNote">Why (optional)</label>
                    <input id="aPriceNote" name="note" type="text" maxlength="1000" value="${esc(o.team_price_note || '')}">
                    <button class="o-btn" type="submit">Save team price</button>
                </form>
            </details>

            <details class="e-section">
                <summary>Inspection <small>What the technician or shop found</small></summary>
                <form class="o-form" data-act="inspection" novalidate>
                    <div class="e-two">
                        <div><label for="aResult">Result</label>
                            <select id="aResult" name="result"><option value="pass">Passed</option><option value="repriced">Passed at a new price</option><option value="failed">Failed</option></select></div>
                        <div><label for="aGrade">Grade as inspected</label>
                            <select id="aGrade" name="grade"><option value="">Not graded</option><option value="N">N, new and unused</option><option>A</option><option>B</option><option>C</option><option>D</option></select></div>
                        <div><label for="aWorking">Does it work?</label>
                            <select id="aWorking" name="working"><option value="">Not checked</option><option value="yes">Yes</option><option value="no">No</option></select></div>
                        <div><label for="aModel">Is the model as stated?</label>
                            <select id="aModel" name="model_confirmed"><option value="">Not checked</option><option value="yes">Yes</option><option value="no">No</option></select></div>
                    </div>
                    <label>Defects found</label>
                    <div class="e-checks">${defects}</div>
                    <label for="aFinal">Final price (${esc(cur)})</label>
                    <input id="aFinal" name="final_price" type="number" inputmode="numeric" min="1" step="any" placeholder="Needed when the price changed">
                    <label for="aInspNote">Note (optional)</label>
                    <textarea id="aInspNote" name="note" maxlength="1000"></textarea>
                    <button class="o-btn" type="submit">Save inspection</button>
                </form>
            </details>

            <details class="e-section">
                <summary>Purchase <small>GreenBay bought the item</small></summary>
                <form class="o-form" data-act="purchase" novalidate>
                    <label for="aPaid">Price paid (${esc(cur)})</label>
                    <input id="aPaid" name="price" type="number" inputmode="numeric" min="1" step="any" value="${o.purchase_price != null ? esc(o.purchase_price) : ''}">
                    <label for="aPaidOn">Date bought</label>
                    <input id="aPaidOn" name="purchased_on" type="date" value="${esc((o.purchased_at || '').slice(0, 10) || today())}" max="${today()}">
                    <label for="aSerial">Stock serial number</label>
                    <input id="aSerial" name="stock_serial" type="text" maxlength="60" value="${esc(o.stock_serial || '')}" placeholder="As in the stock sheet" autocomplete="off">
                    <button class="o-btn" type="submit">Save purchase</button>
                </form>
            </details>

            <details class="e-section">
                <summary>Refurbishment and resale <small>Fill in what you know now</small></summary>
                <form class="o-form" data-act="resale" novalidate>
                    <div class="e-two">
                        <div><label for="aRefurb">Refurbishment cost (${esc(cur)})</label>
                            <input id="aRefurb" name="refurb_cost" type="number" inputmode="numeric" min="0" step="any" value="${o.refurb_cost != null ? esc(o.refurb_cost) : ''}"></div>
                        <div><label for="aList">List price (${esc(cur)})</label>
                            <input id="aList" name="list_price" type="number" inputmode="numeric" min="1" step="any" value="${o.list_price != null ? esc(o.list_price) : ''}"></div>
                        <div><label for="aSold">Sold price (${esc(cur)})</label>
                            <input id="aSold" name="sold_price" type="number" inputmode="numeric" min="1" step="any" value="${o.sold_price != null ? esc(o.sold_price) : ''}"></div>
                        <div><label for="aSoldOn">Date sold</label>
                            <input id="aSoldOn" name="sold_on" type="date" value="${esc((o.sold_at || '').slice(0, 10))}" max="${today()}"></div>
                    </div>
                    <button class="o-btn" type="submit">Save</button>
                </form>
            </details>

            <details class="e-section">
                <summary>What the engine knew</summary>
                <div class="e-knew">${knew(d.snapshot, cur)}</div>
            </details>

            <h4 class="e-h3">History</h4>
            <ol class="o-trail">${(d.events || []).map(h => `<li><b>${esc(EVENT[h.type] || String(h.type || '').replace(/_/g, ' '))}</b>${h.amount != null ? ' · ' + esc(money(h.amount, cur)) : ''}
                <small>${esc(h.actor)} · ${esc(when(h.at))} ${esc(clock(h.at))}${h.data && h.data.option ? ' · option ' + esc(h.data.option) : ''}${h.data && h.data.result ? ' · ' + esc(INSPECTED[h.data.result] || h.data.result) : ''}${h.data && h.data.note ? ' · ' + esc(h.data.note) : ''}</small></li>`).join('') || '<li>Nothing recorded yet.</li>'}</ol>`;
        $$('form[data-act]', $('#dBody')).forEach(f => f.addEventListener('submit', (e) => { e.preventDefault(); act(v.session_id, f); }));
    }

    const yesNo = (v) => (v === 'yes' ? true : v === 'no' ? false : null);

    async function act(id, form) {
        const who = actor();
        if (!who) return;
        const f = new FormData(form);
        const kind = form.dataset.act;
        const json = { actor: who };
        const note = String(f.get('note') || '').trim();
        if (note) json.note = note;
        if (kind === 'team-price') {
            json.price = num(f.get('price'));
            if (!json.price) { toast('Type the team price first.', true); return; }
        }
        if (kind === 'inspection') {
            json.result = f.get('result');
            json.grade = f.get('grade') || null;
            json.working = yesNo(f.get('working'));
            json.model_confirmed = yesNo(f.get('model_confirmed'));
            json.defects = f.getAll('defects');
            json.final_price = num(f.get('final_price'));
            if (json.result === 'repriced' && !json.final_price) { toast('Add the final price for a repriced item.', true); return; }
        }
        if (kind === 'purchase') {
            json.price = num(f.get('price'));
            if (!json.price) { toast('Type the price paid first.', true); return; }
            json.purchased_on = f.get('purchased_on') || null;
            json.stock_serial = String(f.get('stock_serial') || '').trim() || null;
        }
        if (kind === 'resale') {
            const refurb = String(f.get('refurb_cost') || '').trim();
            json.refurb_cost = refurb === '' ? null : Math.max(0, Number(refurb) || 0);
            json.list_price = num(f.get('list_price'));
            json.sold_price = num(f.get('sold_price'));
            json.sold_on = f.get('sold_on') || null;
            if (json.refurb_cost == null && !json.list_price && !json.sold_price) { toast('Enter at least one figure.', true); return; }
        }
        const btn = $('button[type=submit]', form);
        btn.disabled = true;
        try {
            render(await api(`/admin/outcomes/${encodeURIComponent(id)}/${kind}`, { json }));
            toast('Saved.');
            loadQueue();
        } catch (e) { fail(e); btn.disabled = false; }
    }

    /* ---------------- engine versus team ---------------- */
    function setMarkets(list) {
        if (!list || !list.length || markets.length) return;
        markets = list;
        $('#sCountry').innerHTML = markets.map(m => `<option value="${esc(m.country)}">${esc(m.country)} (${esc(m.currency)})</option>`).join('');
        $('#lCountry').innerHTML = '<option value="">Every market</option>' + markets.map(m => `<option value="${esc(m.country)}">${esc(m.country)} (${esc(m.currency)})</option>`).join('');
    }

    /* ---------------- listings: the weekly check-in ---------------- */
    // What a check-in can find: the outcomes the check-in route accepts.
    // "closes" ends the listing, so those buttons ask for a second tap.
    const CHECKIN = [
        { outcome: 'still_available', label: 'Still available' },
        { outcome: 'no_answer', label: 'No answer' },
        { outcome: 'price_changed', label: 'Price changed', price: true },
        { outcome: 'sold_on_greenbay', label: 'Sold on GreenBay', closes: true },
        { outcome: 'sold_elsewhere', label: 'Sold elsewhere', closes: true },
        { outcome: 'withdrawn', label: 'Withdrawn', closes: true },
    ];
    const CHECKIN_WORDS = {
        still_available: 'Still available', price_changed: 'Price changed', no_answer: 'No answer',
        sold_on_greenbay: 'Sold on GreenBay', sold_elsewhere: 'Sold elsewhere', withdrawn: 'Withdrawn',
    };
    const LISTING_STATUS = { open: 'Open', stale: 'No answer three times', sold: 'Sold on GreenBay', sold_elsewhere: 'Sold elsewhere', withdrawn: 'Withdrawn' };
    const CLOSED = ['sold', 'sold_elsewhere', 'withdrawn'];

    function dueText(l) {
        if (!l.next_checkin_due) return '';
        if (l.days_overdue > 0) return `Check-in overdue by ${l.days_overdue} ${l.days_overdue === 1 ? 'day' : 'days'}`;
        return l.due ? 'Check-in due today' : `Next check-in ${when(l.next_checkin_due)}`;
    }

    function listingCard(l) {
        const cur = l.currency_code;
        const open = l.status === 'open' || l.status === 'stale';
        const last = l.last_checkin_at
            ? `${CHECKIN_WORDS[l.last_checkin_outcome] || 'Recorded'}, ${when(l.last_checkin_at)}${l.last_checkin_by ? ', by ' + l.last_checkin_by : ''}`
            : 'No check-in yet';
        const log = (l.checkin_log || []).slice(-3).reverse().map(c =>
            `<li>${esc(when(c.at))}: ${esc(CHECKIN_WORDS[c.outcome] || c.outcome)}${c.price != null ? ', ' + esc(money(c.price, cur)) : ''}${c.by ? ', by ' + esc(c.by) : ''}${c.note ? '. ' + esc(c.note) : ''}</li>`).join('');
        const badge = l.due ? tag('l-late', l.days_overdue > 0 ? 'Overdue' : 'Due')
            : tag(CLOSED.includes(l.status) ? 'l-closed' : 'l-open', LISTING_STATUS[l.status] || l.status);
        const ref = esc(l.reference);
        // Kenyan numbers read as local ones; any other market keeps its country code.
        const shown = phone(l.contact_phone);
        const dial = shown.startsWith('0') ? shown : '+' + shown;
        return `<article class="o-item e-item l-item" data-ref="${ref}" data-cur="${esc(cur)}">
            <div>
                <div class="o-item-title">${esc(l.item_summary)}</div>
                <div class="o-item-sub"><span class="o-mono">${ref}</span> · ${esc(l.country)} · listed ${esc(when(l.created_at))} · ${esc(l.checkin_count || 0)} ${l.checkin_count === 1 ? 'check-in' : 'check-ins'}</div>
                <div class="o-item-sub">${badge} <span class="l-due${l.due ? ' late' : ''}">${esc(dueText(l))}</span></div>
                <div class="o-item-sub">${esc(l.contact_name)}${l.contact_phone ? `, <a href="tel:+${esc(l.contact_phone)}">${esc(dial)}</a>` : ''}${l.contact_area ? ', ' + esc(l.contact_area) : ''}</div>
                <div class="o-item-sub">Last check-in: ${esc(last)}</div>
            </div>
            <div class="e-figs l-figs">
                <div class="e-fig team"><span>Customer's price</span><b>${esc(money(l.customer_price, cur))}</b></div>
                <div class="e-fig"><span>They receive (${esc(100 - l.commission_pct)}%)</span><b>${esc(money(l.customer_receives, cur))}</b></div>
            </div>
            ${open ? `<div class="l-act">
                <label class="sr" for="ln-${ref}">Note for this check-in</label>
                <input id="ln-${ref}" type="text" maxlength="1000" placeholder="Note (optional)" data-note autocomplete="off">
                <div class="l-act-row">${CHECKIN.map(c => `<button class="o-btn${c.closes ? ' o-btn--line' : ''}" type="button" data-outcome="${esc(c.outcome)}">${esc(c.label)}</button>`).join('')}</div>
                <div class="l-price" data-price-row hidden>
                    <label class="sr" for="lp-${ref}">New price in ${esc(cur)}</label>
                    <input id="lp-${ref}" type="number" inputmode="numeric" min="1" step="any" placeholder="New price, ${esc(cur)}" data-new-price autocomplete="off">
                    <button class="o-btn" type="button" data-save-price>Save the new price</button>
                </div>
            </div>` : ''}
            ${log ? `<ul class="l-log">${log}</ul>` : ''}
        </article>`;
    }

    async function checkIn(cardEl, outcome, extra) {
        const who = actor();
        if (!who) return;
        const json = Object.assign({ outcome, staff_name: who }, extra || {});
        const note = $('[data-note]', cardEl).value.trim();
        if (note) json.note = note;
        $$('button', cardEl).forEach(b => { b.disabled = true; });
        try {
            const l = await api(`/admin/listing-requests/${encodeURIComponent(cardEl.dataset.ref)}/check-in`, { json });
            toast(`Saved: ${CHECKIN_WORDS[outcome] || outcome}. ${CLOSED.includes(l.status) ? 'The listing is closed.' : l.status === 'stale' ? 'No answer three times, so it is set aside.' : 'Next check-in ' + when(l.next_checkin_due) + '.'}`);
            loadListings();
        } catch (e) {
            fail(e);
            $$('button', cardEl).forEach(b => { b.disabled = false; });
        }
    }

    function wireListings(root) {
        $$('[data-outcome]', root).forEach(btn => btn.addEventListener('click', () => {
            const cardEl = btn.closest('[data-ref]');
            const spec = CHECKIN.find(c => c.outcome === btn.dataset.outcome);
            if (spec.price) {
                const row = $('[data-price-row]', cardEl);
                row.hidden = false;
                $('[data-new-price]', row).focus();
                return;
            }
            // A closing outcome needs a second tap on the same button.
            if (spec.closes && btn.dataset.armed !== '1') {
                $$('[data-armed]', cardEl).forEach(b => { b.removeAttribute('data-armed'); b.textContent = CHECKIN.find(c => c.outcome === b.dataset.outcome).label; });
                btn.dataset.armed = '1';
                btn.textContent = `Tap again to close: ${spec.label}`;
                return;
            }
            checkIn(cardEl, spec.outcome);
        }));
        $$('[data-save-price]', root).forEach(btn => btn.addEventListener('click', () => {
            const cardEl = btn.closest('[data-ref]');
            const price = num($('[data-new-price]', cardEl).value);
            if (!price) { toast('Type the new price first.', true); $('[data-new-price]', cardEl).focus(); return; }
            checkIn(cardEl, 'price_changed', { new_price: price });
        }));
    }

    async function loadListings() {
        const el = $('#lList');
        const sum = $('#lSummary');
        el.innerHTML = '<p class="o-lede">Loading…</p>';
        try {
            if (!markets.length) setMarkets((await api('/admin/outcomes/queue?view=all&days=1&limit=1')).markets);
            const view = $('#lView').value;
            const country = $('#lCountry').value;
            const q = country ? `&country=${encodeURIComponent(country)}` : '';
            // The server decides what is due; the open list gives the totals.
            const [due, open] = await Promise.all([
                api(`/admin/listing-requests/due?limit=500${q}`),
                api(`/admin/listing-requests?status=open&limit=500${q}`),
            ]);
            let rows = view === 'due' ? due.listing_requests : open.listing_requests;
            if (view === 'stale') rows = (await api(`/admin/listing-requests?status=stale&limit=500${q}`)).listing_requests;
            if (view === 'closed') rows = (await api(`/admin/listing-requests?status=all&limit=500${q}`)).listing_requests.filter(l => CLOSED.includes(l.status));
            const overdue = due.listing_requests.filter(l => l.days_overdue > 0).length;
            $('#cListings').textContent = due.count || '';
            sum.innerHTML = `<div class="o-sum">
                <div class="o-stat"><b>${open.count}</b><span>Open listings</span></div>
                <div class="o-stat due"><b>${due.count}</b><span>Due a check-in now</span></div>
                <div class="o-stat"><b>${overdue}</b><span>Overdue by a day or more</span></div>
                <div class="o-stat"><b>${esc(due.checkin_interval_days)}</b><span>Days between check-ins</span></div>
            </div>`;
            if (!rows.length) {
                el.innerHTML = `<div class="o-empty">${view === 'due' ? 'No check-ins are due. Each open listing comes back here 7 days after its last check-in.' : 'Nothing here.'}</div>`;
                return;
            }
            el.innerHTML = `<div class="o-list">${rows.map(listingCard).join('')}</div>`;
            wireListings(el);
        } catch (e) { fail(e); el.innerHTML = ''; sum.innerHTML = ''; }
    }

    function versusRows(rows, labelKey, labelText, target, cur) {
        const key = `median_${target}`;
        const body = rows.filter(r => (r[`vs_${target}`] || {}).n).map(r => {
            const x = r[`vs_${target}`];
            const closer = x.closer === 'shadow' ? 'Shadow' : x.closer === 'engine' ? 'Engine' : x.closer === 'tie' ? 'Same' : '';
            return `<tr><td>${esc(labelText(r[labelKey]))}</td><td class="num">${x.n}</td>
                <td class="num">${esc(money(x[key], cur))}</td>
                <td class="num">${esc(money(x.median_engine_offer, cur))}</td><td class="num">${esc(pct(x.engine_to_target))}</td>
                <td class="num">${esc(money(x.median_shadow_offer, cur))}</td><td class="num">${esc(pct(x.shadow_to_target))}</td>
                <td class="e-closer">${esc(closer)}</td></tr>`;
        }).join('');
        return body;
    }

    function versusTable(title, rows, labelKey, labelText, target, targetLabel, cur) {
        const body = versusRows(rows, labelKey, labelText, target, cur);
        if (!body) return `<h3 class="e-h3">${esc(title)}</h3><div class="o-empty">No evaluations with a ${esc(targetLabel.toLowerCase())} yet. They appear here as the team records them.</div>`;
        return `<h3 class="e-h3">${esc(title)}</h3><div class="e-scroll"><table class="o-table e-table"><thead><tr>
            <th></th><th class="num">Items</th><th class="num">${esc(targetLabel)}</th><th class="num">Engine offer</th><th class="num">Engine as % of it</th>
            <th class="num">Shadow offer</th><th class="num">Shadow as % of it</th><th>Closer</th></tr></thead><tbody>${body}</tbody></table></div>`;
    }

    /** One plain line saying which figure the shadow column holds. */
    function shadowNote(s) {
        const live = s.live_asking_price_mode === 'cap_only' ? 'cap_only' : 'blend';
        const holds = s.holds || (live === 'blend' ? 'cap_only' : 'blend');
        const rows = s.rows_by_live_mode || {};
        const older = rows[holds] || 0;   // rows made while the other rule was live
        const now = `The engine offer uses the rule that is live: ${SHADOW_HOLDS[live]}. The shadow offer is the other rule: ${SHADOW_HOLDS[holds]}.`;
        return older ? `${now} ${older} ${older === 1 ? 'evaluation' : 'evaluations'} in this period ${older === 1 ? 'was' : 'were'} priced before the rules were swapped, so there the two columns are the other way round.` : now;
    }

    async function loadSummary() {
        const el = $('#eSummary');
        el.innerHTML = '<p class="o-lede">Loading…</p>';
        try {
            if (!markets.length) setMarkets((await api('/admin/outcomes/queue?view=all&days=1&limit=1')).markets);
            const d = await api(`/admin/outcomes/summary?days=${encodeURIComponent($('#sDays').value)}&country=${encodeURIComponent($('#sCountry').value || '')}`);
            const cur = d.currency, o = d.overall, c = o.decisions;
            const all = [Object.assign({ label: 'All categories' }, o)];
            const cat = (k) => CATS[k] || String(k || '').replace(/_/g, ' ');
            const week = (w) => `Week of ${when(w)}`;
            el.innerHTML = `
                <div class="o-sum">
                    <div class="o-stat"><b>${o.evaluations}</b><span>Evaluations</span></div>
                    <div class="o-stat"><b>${o.offers_shown}</b><span>Shown an offer</span></div>
                    <div class="o-stat due"><b>${o.team_priced}</b><span>With a team price</span></div>
                    <div class="o-stat"><b>${o.purchased}</b><span>Bought</span></div>
                </div>
                <div class="o-sum">
                    <div class="o-stat"><b>${c.accepted}</b><span>Accepted</span></div>
                    <div class="o-stat"><b>${c.rejected}</b><span>Rejected the offer</span></div>
                    <div class="o-stat"><b>${c.countered + c.talk_to_team}</b><span>Countered or asked to talk</span></div>
                    <div class="o-stat"><b>${c.no_response + c.undecided}</b><span>No decision</span></div>
                </div>
                <p class="o-item-sub">Median figures in ${esc(cur)}. 100% means the offer matched. Below 100% the offer was lower.</p>
                <p class="o-item-sub">${esc(shadowNote(d.shadow || {}))}</p>
                ${versusTable('Against the team price', all.concat(d.by_category.map(r => Object.assign({ label: cat(r.category) }, r))), 'label', x => x, 'team_price', 'Team price', cur)}
                ${versusTable('Against the price paid', all.concat(d.by_category.map(r => Object.assign({ label: cat(r.category) }, r))), 'label', x => x, 'purchase_price', 'Price paid', cur)}
                ${versusTable('Week by week, against the team price', d.by_week, 'week_start', week, 'team_price', 'Team price', cur)}
                ${versusTable('Week by week, against the price paid', d.by_week, 'week_start', week, 'purchase_price', 'Price paid', cur)}`;
        } catch (e) { fail(e); el.innerHTML = ''; }
    }

    /* ---------------- start ---------------- */
    function start() {
        $('#oGate').hidden = true;
        $('.o-tabs').hidden = false;
        $('#oSignOut').hidden = false;
        show(store.get('gb_eval_ops_tab', true) || 'queue');
        // How many listings are due a check-in, on the tab, whichever tab opens first.
        api('/admin/listing-requests/due?limit=500').then(d => { $('#cListings').textContent = d.count || ''; }).catch(() => { });
    }

    document.addEventListener('DOMContentLoaded', () => {
        $('#oActor').value = store.get(ACTOR);
        $('#oActor').addEventListener('input', () => store.set(ACTOR, $('#oActor').value.trim()));
        $('#oGateForm').addEventListener('submit', (e) => {
            e.preventDefault();
            store.set(KEY, $('#oKey').value.trim(), true);
            $('#oKey').value = '';
            start();
        });
        $('#oSignOut').addEventListener('click', () => GBStaff.signOut());
        $$('.o-tabs [role=tab]').forEach(b => b.addEventListener('click', () => show(b.dataset.tab)));
        $('#eFilter').addEventListener('submit', (e) => {
            e.preventDefault();
            const ref = $('#eFind').value.trim();
            if (ref) { openOne(ref); return; }
            loadQueue();
        });
        $('#eView').addEventListener('change', loadQueue);
        $('#eDays').addEventListener('change', loadQueue);
        $('#sFilter').addEventListener('submit', (e) => { e.preventDefault(); loadSummary(); });
        $('#lFilter').addEventListener('submit', (e) => { e.preventDefault(); loadListings(); });
        $('#lView').addEventListener('change', loadListings);
        $('#lCountry').addEventListener('change', loadListings);
        $('#dClose').addEventListener('click', () => { $('#oDrawer').hidden = true; });
        $('#oDrawer').addEventListener('click', (e) => { if (e.target.id === 'oDrawer') $('#oDrawer').hidden = true; });
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape') $('#oDrawer').hidden = true; });
        GBStaff.boot({ start, gate });
    });
})();
