/**
 * GreenBay ops: staff sign-in, shared by the staff pages
 * (evaluations-ops.html and partners-ops.html). Load it before the page's own
 * script.
 *
 * Staff sign in with Google ("Sign in with Google", Google Identity Services).
 * The browser gets a Google ID token and posts it to /tradein/staff/session,
 * where the server verifies it and sets an HttpOnly session cookie. This
 * script never sees the cookie and never reads the token: the server decides
 * who is signed in, and GET /tradein/staff/me says who that is.
 *
 * When Google sign-in is not set up on the server (no client ID), the page
 * asks for the admin key exactly as it did before, with one line saying so.
 * The key stays in sessionStorage for this tab and travels in the
 * X-Admin-Key header: never in a URL.
 *
 * The page's Content-Security-Policy allows Google's script and frames from
 * accounts.google.com/gsi/ and nothing wider.
 *
 * A page uses it like this:
 *     GBStaff.boot({ start, gate });   // once, on DOMContentLoaded
 *     GBStaff.email()                  // the signed-in email, or ''
 *     GBStaff.keyHeader()              // { 'X-Admin-Key': key } in key mode, else {}
 *     GBStaff.sessionEnded()           // the server answered 403 to a session
 */
(function () {
    'use strict';

    const KEY = 'gb_ops_admin_key';   // the same storage key the pages use
    const GSI = 'https://accounts.google.com/gsi/client';
    const $ = (s) => document.querySelector(s);
    const keyStore = {
        get() { try { return sessionStorage.getItem(KEY) || ''; } catch (_) { return ''; } },
        del() { try { sessionStorage.removeItem(KEY); } catch (_) { /* ignore */ } },
    };

    let email = '';          // set only from the server's answer
    let config = null;       // GET /tradein/staff/config
    let hooks = { start() { }, gate() { } };
    let gsiLoading = null;
    let buttonDrawn = false;

    const show = (el, on) => { if (el) el.hidden = !on; };

    function setError(msg) {
        const e = $('#oGateErr');
        if (!e) return;
        e.hidden = !msg;
        e.textContent = msg || '';
    }

    /** The header strip: who is signed in, and the way out. The name box is
     *  for key mode only: with Google sign-in nobody types a name. */
    function paintWho() {
        const signedIn = !!email;
        const typed = !signedIn && (!(config && config.google_sign_in) || !!keyStore.get());
        show($('#oActorLabel'), typed);
        show($('#oActor'), typed);
        const who = $('#oWho');
        if (who) { who.hidden = !signedIn; who.textContent = email; }
        const out = $('#oSignOut');
        if (out) out.textContent = signedIn ? 'Sign out' : 'Lock';
    }

    function loadGsi() {
        if (window.google && window.google.accounts && window.google.accounts.id) return Promise.resolve();
        if (!gsiLoading) {
            gsiLoading = new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = GSI;
                s.async = true;
                s.onload = () => resolve();
                s.onerror = () => { gsiLoading = null; reject(new Error('blocked')); };
                document.head.appendChild(s);
            });
        }
        return gsiLoading;
    }

    /** Google hands back an ID token; the server checks it and signs us in. */
    async function onCredential(response) {
        setError('');
        try {
            const r = await fetch('/tradein/staff/session', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'same-origin',
                body: JSON.stringify({ credential: (response && response.credential) || '' }),
            });
            if (r.ok) {
                const me = await r.json();
                email = String(me.email || '');
                paintWho();
                hooks.start();
                return;
            }
            let msg = 'That sign-in did not work. Please try again.';
            try { const d = (await r.json()).detail; if (typeof d === 'string' && d) msg = d; } catch (_) { /* keep */ }
            setError(msg);
        } catch (_) {
            setError('We could not reach the server. Check your connection and try again.');
        }
    }

    async function drawGoogleButton() {
        const box = $('#oGoogleBtn');
        if (!box || buttonDrawn) return;
        try {
            await loadGsi();
            window.google.accounts.id.initialize({
                client_id: config.google_client_id,
                callback: onCredential,
                auto_select: false,
                ux_mode: 'popup',
            });
            window.google.accounts.id.renderButton(box, {
                type: 'standard', theme: 'outline', size: 'large', text: 'signin_with', shape: 'pill', width: 280,
            });
            buttonDrawn = true;
        } catch (_) {
            setError('Google sign-in could not load. Check your connection, then reload this page.');
        }
    }

    /** Decide what the gate shows. The page has already made it visible. */
    function paintGate() {
        const google = !!(config && config.google_sign_in);
        show($('#oGoogleBox'), google);
        show($('#oKeyBox'), !google);
        show($('#oNoGoogle'), !google);
        if (google) drawGoogleButton();
        else { const k = $('#oKey'); if (k) setTimeout(() => k.focus(), 30); }
    }

    async function fetchJson(path) {
        try {
            const r = await fetch('/tradein' + path, { credentials: 'same-origin', cache: 'no-store' });
            return r.ok ? await r.json() : null;
        } catch (_) { return null; }
    }

    const GBStaff = {
        /** The signed-in staff email ('' in key mode or when signed out). */
        email() { return email; },

        /** The key header for a request, or nothing when a session is in use. */
        keyHeader() {
            const key = keyStore.get();
            return !email && key ? { 'X-Admin-Key': key } : {};
        },

        /** True when a request can be made at all. */
        ready() { return !!email || !!keyStore.get(); },

        /** Called by the page whenever it shows its gate. */
        async gateShown() {
            paintWho();
            if (!config) config = (await fetchJson('/staff/config')) || { google_sign_in: false };
            paintGate();
        },

        /** The server refused a session (expired, or the secret changed). */
        sessionEnded() { email = ''; paintWho(); },

        async signOut() {
            if (email) {
                try {
                    await fetch('/tradein/staff/sign-out', { method: 'POST', credentials: 'same-origin' });
                } catch (_) { /* the cookie expires on its own */ }
                try { if (window.google && window.google.accounts) window.google.accounts.id.disableAutoSelect(); } catch (_) { /* ignore */ }
                email = '';
            }
            keyStore.del();
            paintWho();
            hooks.gate();
        },

        /**
         * Work out who is here and either start the page or show its gate.
         * start() loads the page's data; gate(message) shows the gate section.
         */
        async boot(pageHooks) {
            hooks = Object.assign(hooks, pageHooks || {});
            const me = await fetchJson('/staff/me');
            if (me && me.via === 'session' && me.email) {
                email = String(me.email);
                paintWho();
                hooks.start();
                return;
            }
            config = (await fetchJson('/staff/config')) || { google_sign_in: false };
            paintWho();
            // A key already typed into this tab keeps working (and needs a name).
            if (keyStore.get()) { hooks.start(); return; }
            hooks.gate();
        },
    };

    window.GBStaff = GBStaff;
})();
