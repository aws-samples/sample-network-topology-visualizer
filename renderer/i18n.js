// UI string translation (`NT_T`). Keys are the Korean originals. A string that is not in the table is
// returned unchanged — nothing is hidden.
//
// - Language is chosen in this order: `?lang=` > localStorage (`nettopo.lang`) > `<html data-lang>` (installed
//   default) > ko. A code without a loaded table falls back to ko.
// - Sentences with values look like `NT_T('<original with {0}>', [n])`. `{n}` is substituted only when arguments are given.
// - `NT_T.both(s, a)` returns `{ t, ko }`: the display string and the Korean original built from the same
//   arguments (an argument may itself be a `{ t, ko }` pair). Code that classifies text by its wording reads `.ko`,
//   so classification does not depend on the language. There is no reverse lookup from a translation.
// - `NT_T.dom(root)` translates static HTML (flow.html): text nodes, title, placeholder and aria-label. No-op for ko.
// - Tables are added by `i18n-en.js` via `NT_T.add('en', {...})`. This file is the **first** script in flow.html —
//   the language must be settled before the other files are evaluated (module-level constants). That is why
//   switching the language means save + reload.
(() => {
  const KEY = 'nettopo.lang'
  const TABLES = {}            // code → { original: translation }
  const PATTERNS = {}          // code → [[regex, replacement]] — sentences with values that have no exact key (engine f-strings, adapter-built text)
  const HANGUL = /[가-힣]/
  const fill = (s, a) => (a ? s.replace(/\{(\d)\}/g, (m, i) => (a[i] === undefined ? m : String(a[i]))) : s)
  const pick = () => {
    let v = null
    try { v = new URLSearchParams(location.search).get('lang') } catch { /* file:// etc. */ }
    try { v = v || localStorage.getItem(KEY) } catch { /* storage blocked */ }
    v = v || document.documentElement.dataset.lang || 'ko'
    return /^[a-z]{2}$/.test(v) ? v : 'ko'
  }
  // The requested language becomes the current one only when its table is added (`add()` below). Until then — and
  // for a code that never gets a table — the page is Korean.
  const want = pick()
  let lang = 'ko'

  function NT_T (s, a) {
    if (typeof s !== 'string') return s
    const tb = TABLES[lang]
    let e = tb ? tb[s] : undefined
    if (e === undefined && tb && HANGUL.test(s)) {
      for (const [re, rep] of PATTERNS[lang] || []) if (re.test(s)) { e = s.replace(re, rep); break }
    }
    if (e === undefined) return fill(s, a)
    return a ? fill(e, a) : e
  }
  const isPair = (x) => !!x && typeof x === 'object' && typeof x.ko === 'string'
  NT_T.both = (s, a) => ({
    t: NT_T(s, a && a.map((x) => (isPair(x) ? x.t : x))),
    ko: fill(s, a && a.map((x) => (isPair(x) ? x.ko : x)))
  })
  NT_T.lang = () => lang
  NT_T.langs = () => ['ko', ...Object.keys(TABLES)]
  NT_T.has = (code) => code === 'ko' || !!TABLES[code]
  NT_T.add = (code, table) => {
    TABLES[code] = table
    if (code === want) { lang = code; document.documentElement.lang = lang }
  }
  NT_T.addPatterns = (code, list) => { PATTERNS[code] = (PATTERNS[code] || []).concat(list) }
  // Only saves; true when the choice was actually stored. The caller reloads (module-level constants are already fixed
  // in one language) — after a failed save a reload would come back in the same language.
  NT_T.save = (code) => {
    const c = NT_T.has(code) ? code : 'ko'
    try { localStorage.setItem(KEY, c); return localStorage.getItem(KEY) === c } catch { return false }
  }
  const ATTRS = ['title', 'placeholder', 'aria-label']
  NT_T.dom = (root) => {
    if (lang === 'ko') return
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT)
    for (let n = w.nextNode(); n; n = w.nextNode()) {
      if (n.nodeType === Node.TEXT_NODE) { const v = n.nodeValue; const s = v.trim(); if (s) { const k = s.replace(/\s+/g, ' '); const e = NT_T(k); if (e !== k) n.nodeValue = v.replace(s, () => e) } } else {
        for (const at of ATTRS) if (n.hasAttribute(at)) { const v = n.getAttribute(at); const e = NT_T(v); if (e !== v) n.setAttribute(at, e) }
      }
    }
  }
  document.documentElement.lang = lang
  globalThis.NT_T = NT_T
  // `?lang=` outranks the saved choice, so it is removed before the reload — otherwise the switch could never undo
  // it. Only that one parameter is cut out of the raw query string; the others keep their exact bytes and order
  // (signed links carry their signature in the query).
  function dropLangParam () {
    try {
      const q = location.search.replace(/^\?/, '')
      if (!q) return
      const keep = q.split('&').filter((kv) => { let k = kv.split('=')[0]; try { k = decodeURIComponent(k.replace(/\+/g, ' ')) } catch { /* keep raw */ } return k !== 'lang' })
      if (keep.length === q.split('&').length) return
      history.replaceState(history.state, '', location.pathname + (keep.length ? '?' + keep.join('&') : '') + location.hash)
    } catch { /* history blocked — the reload keeps the URL as it is */ }
  }
  // Static HTML text + the language switch. The table (i18n-en.js) is loaded **after** this file, so this runs
  // again at the end of `add()` — before that the table is empty and nothing changes. Dynamic text is built by
  // flow.js through NT_T.
  // Switch guard, set by flow.js: a function that returns a note while switching must not happen (the signed link has
  // expired — a reload would replace the diagram with the storage's error page), otherwise null.
  let guard = null
  NT_T.guard = (fn) => { guard = typeof fn === 'function' ? fn : null; paint() }
  const NAME = { ko: '한국어', en: 'English' }
  function paint () {
    const b = document.getElementById('btn-lang')
    if (!b) return
    const why = guard ? guard() : null
    b.classList.toggle('dis', !!why)
    if (why) b.setAttribute('aria-disabled', 'true'); else b.removeAttribute('aria-disabled')
    for (const sp of b.children) sp.title = why || NAME[sp.dataset.lang] || ''
  }
  // A short note under the switch for a few seconds (`#lang-note`, created on first use). The text comes translated.
  let noteT = null
  function note (msg) {
    let n = document.getElementById('lang-note')
    if (!n) { n = document.createElement('div'); n.id = 'lang-note'; n.setAttribute('role', 'status'); document.body.appendChild(n) }
    const b = document.getElementById('btn-lang'); const r = b ? b.getBoundingClientRect() : null
    if (r) { n.style.top = Math.round(r.bottom + 6) + 'px'; n.style.right = Math.round(Math.max(8, innerWidth - r.right)) + 'px' }
    n.textContent = msg; n.hidden = false
    clearTimeout(noteT); noteT = setTimeout(() => { n.hidden = true }, 6000)
  }
  function boot () {
    NT_T.dom(document.body)
    if (lang !== 'ko') { const t0 = document.title; const t1 = NT_T(t0); if (t1 !== t0) document.title = t1 }
    const b = document.getElementById('btn-lang')
    if (!b) return
    // KO | EN — the current language is bold (.on). Clicking the other one saves and reloads. A language without a table is hidden.
    b.innerHTML = ''
    for (const code of ['ko', 'en']) {
      if (!NT_T.has(code)) continue
      const sp = document.createElement('span'); sp.className = 'lg' + (code === lang ? ' on' : ''); sp.dataset.lang = code
      sp.textContent = code.toUpperCase(); sp.title = NAME[code]; sp.setAttribute('role', 'radio'); sp.setAttribute('aria-checked', String(code === lang)); sp.tabIndex = 0
      const go = (e) => {
        e.stopPropagation()
        if (code === lang) return
        const why = guard ? guard() : null
        if (why) { paint(); note(why); return }
        if (!NT_T.save(code)) { note(NT_T('언어 선택을 저장하지 못해 바꾸지 않았습니다 — 이 브라우저가 사이트 저장소를 막고 있습니다')); return }
        // flow.js keeps what has to survive this one reload (this window's live-monitoring role — `liveStash`)
        try { window.dispatchEvent(new Event('nettopo:lang-reload')) } catch { /* nothing to keep */ }
        dropLangParam(); location.reload()
      }
      sp.onclick = go; sp.onkeydown = (e) => { if (e.key === 'Enter' || e.key === ' ') go(e) }
      b.appendChild(sp)
    }
    b.hidden = b.children.length < 2
    paint()
  }
  const add0 = NT_T.add
  NT_T.add = (code, table) => { add0(code, table); boot() }
  boot()
})()

// Screen times (`NT_TIME`) — every time a person reads is the VIEWER's wall clock plus a zone label, e.g. Seoul
// `11/30 09:21 KST`, Seattle `11/29 16:21 PST`, Kolkata `11/30 05:51 UTC+5:30` (canvas-principles §17.43 ·
// user decision 2026-11-30, reversing 2026-09-27 "all screen times are KST"). Contract values, keys, sorting,
// replays and control documents stay UTC ISO — only the text changes. flow.js and aws-canvas.js both call this one
// implementation (two copies drift apart). It is here because this file runs first.
// - Wall clock = the instant shifted by the browser's own offset at that instant (`getTimezoneOffset`) — the same
//   zone `Date` uses, including daylight saving.
// - Label, first match wins — every candidate is checked against that same offset, so label and clock always agree:
//   1. the browser's **English** short name (`Intl.DateTimeFormat('en-US', { timeZoneName: 'short' })`) when it is
//      in ABBR with that offset. Fixed 'en-US', not the page language: KO and EN show the same label (ko-KR names
//      Los Angeles `GMT-8`). ABBR = the letter names Chromium's en-US data gives (North America) + UTC; one offset
//      per name, so a browser that spells another zone the same way (China `CST`) falls through.
//   2. HOME — the product's home zone keeps its old label (`Asia/Seoul` → KST). Nothing else is added: other
//      abbreviations are ambiguous (IST = India · Ireland · Israel) or unknown to the browser, and a number is clear.
//   3. `UTC±H[:MM]` from the offset (`UTC+9`, `UTC+5:30`, `UTC-3:30`; offset 0 = `UTC`). The browser's own
//      `GMT+9`-style names always end here.
// - Deterministic: the text depends only on the instant and the browser's zone (no wall clock, no page language).
//   The zone is read once when the page opens; if the machine's zone changes later, the label falls to step 3
//   rather than disagree with the clock.
;(() => {
  const ABBR = Object.freeze({ UTC: 0, PST: -480, PDT: -420, MST: -420, MDT: -360, CST: -360, CDT: -300, EST: -300,
    EDT: -240, AST: -240, ADT: -180, AKST: -540, AKDT: -480, HST: -600, HAST: -600, HADT: -540 })
  const HOME = Object.freeze({ 'Asia/Seoul': ['KST', 540] })
  let fmt = null; let zone = ''
  try { fmt = new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' }); zone = fmt.resolvedOptions().timeZone || '' } catch { fmt = null }
  const offOf = (ms) => -new Date(ms).getTimezoneOffset()   // minutes east of UTC at that instant
  const utcName = (m) => {
    if (m === 0) return 'UTC'
    const a = Math.abs(m)
    return `UTC${m < 0 ? '-' : '+'}${Math.floor(a / 60)}${a % 60 ? ':' + String(a % 60).padStart(2, '0') : ''}`
  }
  const label = (ms) => {
    const m = offOf(ms)
    let n = ''
    if (fmt) { try { n = (fmt.formatToParts(ms).find((p) => p.type === 'timeZoneName') || {}).value || '' } catch { n = '' } }
    if (Object.prototype.hasOwnProperty.call(ABBR, n) && ABBR[n] === m) return n
    const h = Object.prototype.hasOwnProperty.call(HOME, zone) ? HOME[zone] : null
    if (h && h[1] === m) return h[0]
    return utcName(m)
  }
  // the viewer's wall clock in the `…Z` shape of toISOString — only ever sliced into text
  const wall = (ms) => new Date(ms + offOf(ms) * 60000).toISOString()
  globalThis.NT_TIME = Object.freeze({
    zone: () => zone,
    label,
    clock: (ms) => wall(ms).slice(11, 16),                                        // HH:MM — only where the label is set beside it
    hm: (ms) => `${wall(ms).slice(11, 16)} ${label(ms)}`,                         // HH:MM <label>
    hms: (ms) => `${wall(ms).slice(11, 19)} ${label(ms)}`,                        // HH:MM:SS <label>
    full: (ms) => `${wall(ms).slice(0, 19).replace('T', ' ')} ${label(ms)}`,      // YYYY-MM-DD HH:MM:SS <label>
    fullMin: (ms) => `${wall(ms).slice(0, 16).replace('T', ' ')} ${label(ms)}`,   // YYYY-MM-DD HH:MM <label>
    day: (ms) => wall(ms).slice(5, 10).replace('-', '/'),                         // MM/DD
    date: (ms) => wall(ms).slice(0, 10)                                           // YYYY-MM-DD — same-day comparisons
  })
})()

// Screen colour (`NT_THEME`) — `dark` (default) or `light` (white background) · canvas-principles §17.44 · user request
// 2026-12-02. It is here because this file runs first: the stylesheet switches on `<html data-theme="light">`, and the
// drawing (aws-canvas.js · flow.js) asks for the theme when it puts colours into the page.
// - Choice order: the saved choice (localStorage `nettopo.theme`) > `<html data-theme>` (only on the history comparison
//   frame — the parent writes it there, a sandboxed frame has no storage) > dark. Anything else = dark.
// - The OS setting (`prefers-color-scheme`) is NOT followed (§17.44 「OS 설정」): most machines default to light, so the
//   approved dark picture would silently stop being the default, and one invisible setting would change exported files.
// - Dark sets no attribute — the document stays as it was before themes existed.
// - Switching does not reload (unlike the language — colours are chosen when drawing, not frozen in module constants):
//   `set(t)` saves, sets the attribute and calls the listeners (flow.js redraws the same layout in the other colours).
//   localStorage is browser storage — reading and writing it makes no request (file:// and signed links alike).
;(() => {
  const KEY = 'nettopo.theme'
  const NAMES = ['dark', 'light']
  const root = document.documentElement
  const norm = (v) => (NAMES.includes(v) ? v : null)
  let saved = null
  try { saved = norm(localStorage.getItem(KEY)) } catch { /* storage blocked (sandboxed comparison frame · policy) */ }
  let theme = saved || norm(root.getAttribute('data-theme')) || 'dark'
  const apply = () => { if (theme === 'light') root.setAttribute('data-theme', 'light'); else root.removeAttribute('data-theme') }
  apply()
  const subs = []
  const to = (t) => {
    if (t === theme) return
    theme = t; apply()
    for (const f of subs) { try { f(t) } catch (e) { console.error(e) } }
  }
  globalThis.NT_THEME = Object.freeze({
    KEY,
    get: () => theme,
    // Switch + save. Returns true when the choice was stored; the switch happens either way (no reload — the caller
    // tells the person when it was not stored, so the choice is not forgotten silently).
    set (t) {
      t = norm(t) || 'dark'
      let stored = false
      try { localStorage.setItem(KEY, t); stored = localStorage.getItem(KEY) === t } catch { stored = false }
      to(t)
      return stored
    },
    // Switch without saving — the comparison frame follows its parent (`cmp-theme`).
    follow (t) { to(norm(t) || 'dark') },
    on (f) { if (typeof f === 'function') subs.push(f) }
  })
})()
