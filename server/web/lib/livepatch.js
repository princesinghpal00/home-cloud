/* livepatch.js - live updates of a running page, one feature at a time, without reloading the page.
   Home Cloud v2 (H15.3 / H15.4). Plain ES module, no dependencies, no external assets.

   THE RULE (SERVER-APPS.md, APPLICATIONS-CLAUDE.md): a change to a running app never reloads the whole page; only the
   changed feature is swapped, without a visible flash.

   How a swap works (exactly H15.3):
     1. the server publishes a new manifest {hash, shell, features: {name: {hash, title, order, icon}}};
     2. for a CHANGED feature: import the new version, create a hidden container next to the old one, give the new
        version the old one's handover() (plus the form fields / scroll positions / focus the library carries over by
        itself), wait until its CSS is loaded, then swap the two containers inside ONE animation frame and unmount the
        old version afterwards;
     3. a new version that throws (import, CSS, mount) is NOT put in place: the old one keeps running and onProblem()
        is called (the shell writes it to the Activity list);
     4. ADDED -> mounted, nav entry appears; REMOVED -> unmounted, nav entry goes (the shell shows Home if it was open);
     5. a changed SHELL is only reported (onShellChange); the page decides when it may reload (only while hidden).
   location.reload() is never called by this library.

   Feature module contract (one ES module per feature version, e.g. /app/features/files/<hash>/index.js):
     export const meta = {title: 'Files', order: 20, icon: 'folder'};
     export function mount(el, api, prevState) {...}   // may return a Promise (awaited, max mountTimeoutMs)
     export function unmount() {...}
     export function handover() { return {...}; }       // what the next version needs: scroll, inputs, dialogs, data
   Each mount gets a FRESH module instance (the URL carries ?i=<n>), so module-level variables start clean.
   Mark inputs/scroll boxes with data-lp-key="<stable key>" and the library hands their value, selection, checked
   state and scroll position over by itself.
   If a new version needs a newer page shell, throw an Error with name 'NeedsNewerShell' from mount(): it is not a
   problem, the version simply waits until the page shell is updated.

   Usage:
     import {LivePatch} from '/lib/livepatch.js';
     const lp = new LivePatch({stage: document.getElementById('stage'), createApi: (name, inst) => ({...}),
                               onNav: list => {...}, onProblem: p => {...}, onShellChange: hash => {...}});
     await lp.start();             // fetches the manifest, mounts every feature, then watches for changes
     lp.activate('files');         // show one feature
*/

const DEFAULTS = {
  manifestUrl: '/api/ui/manifest',
  waitUrl: function (since) { return '/api/ui/wait?since=' + encodeURIComponent(since || ''); },
  moduleUrl: function (name, hash) { return '/app/features/' + name + '/' + hash + '/index.js'; },
  cssUrl: function (name, hash) { return '/app/features/' + name + '/' + hash + '/style.css'; },
  stage: null,                    // element that holds one container per feature
  isolate: true,                  // shadow DOM per feature container (CSS of one version never touches another)
  baseCss: [],                    // URLs of style sheets every feature gets (design tokens, buttons, ...)
  eager: true,                    // mount every feature at start (hidden ones stay display:none)
  mountTimeoutMs: 8000,
  createApi: null,                // (name, inst) -> api object handed to mount(); may have api._dispose()
  disposeApi: null,               // (api) -> void; default calls api._dispose()
  onNav: null,                    // (list of {name, hash, title, order, icon, mounted}) after every change
  onProblem: null,                // ({feature, hash, stage, error}) a version that was not put in place
  onShellChange: null,            // (newShellHash, manifest) the shell differs from the one this page started with
  onSwap: null,                   // ({feature, from, to, kind: 'added'|'changed'|'removed'}) after a change is in place
  onConnection: null,             // (ok: boolean) the watch loop reached / lost the server
  fetch: null                     // optional fetch replacement (tests)
};

let instanceCounter = 0;

function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function nextFrame() { return new Promise(function (r) { requestAnimationFrame(function () { r(); }); }); }
function errText(e) {
  if (!e) return 'unknown error';
  var s = (e && (e.stack || e.message)) || String(e);
  return String(s).slice(0, 1800);
}

export class LivePatch {
  constructor(opts) {
    this.o = Object.assign({}, DEFAULTS, opts || {});
    if (!this.o.stage) throw new Error('livepatch: opts.stage is required');
    this.features = new Map();        // name -> inst
    this.manifest = null;
    this.startShell = null;
    this.failed = new Map();          // name -> hash that failed (not retried until the hash changes)
    this.waitingShell = new Map();    // name -> hash that needs a newer shell
    this.activeName = null;
    this.activeParams = null;
    this.stopped = false;
    this._chain = Promise.resolve();
    this._baseSheets = null;
    this._fetch = this.o.fetch || window.fetch.bind(window);
    this.swaps = 0;
  }

  // ---- public ----------------------------------------------------------------------------------------------------
  async start() {
    await this._loadBase();
    var m = null, delay = 1000;
    while (!this.stopped) {
      m = await this._getJson(this.o.manifestUrl);
      if (m && m.features) break;
      if (this.o.onConnection) this.o.onConnection(false);
      await sleep(delay);
      delay = Math.min(delay * 2, 15000);
    }
    if (this.stopped) return;
    if (this.o.onConnection) this.o.onConnection(true);
    this.startShell = m.shell;
    await this._queue(m, true);
    this._watch();
  }

  stop() { this.stopped = true; }

  /** [{name, hash, title, order, icon, mounted}] sorted by order, then title. */
  list() {
    var out = [];
    var mf = (this.manifest && this.manifest.features) || {};
    this.features.forEach(function (inst, name) {
      var meta = Object.assign({}, mf[name] || {}, inst.meta || {});
      out.push({name: name, hash: inst.hash, title: meta.title || name, order: typeof meta.order === 'number' ? meta.order : 100,
        icon: meta.icon || '', mounted: !!inst.mounted});
    });
    out.sort(function (a, b) { return a.order - b.order || String(a.title).localeCompare(String(b.title)); });
    return out;
  }

  has(name) { var i = this.features.get(name); return !!(i && i.mounted); }
  instance(name) { return this.features.get(name) || null; }

  /** Show one feature (the others are display:none). Returns false when it is not mounted. */
  activate(name, params) {
    var inst = this.features.get(name);
    if (!inst || !inst.mounted) return false;
    var prev = this.activeName ? this.features.get(this.activeName) : null;
    this.activeParams = params || null;
    if (prev && prev !== inst) {
      prev.savedScroll = [prev.el.scrollTop, prev.el.scrollLeft];
      prev.el.style.display = 'none';
      prev.el.setAttribute('aria-hidden', 'true');
      this._hook(prev, 'hide');
    }
    this.activeName = name;
    inst.el.style.display = '';
    inst.el.removeAttribute('aria-hidden');
    if (inst.savedScroll) { inst.el.scrollTop = inst.savedScroll[0]; inst.el.scrollLeft = inst.savedScroll[1]; }
    if (inst.pendingBoxes) {
      var boxes = inst.pendingBoxes;
      inst.pendingBoxes = null;
      try { this._restoreBoxes(inst, boxes); } catch (e) { /* best effort */ }
    }
    this._hook(inst, 'show', params || null);
    return true;
  }

  /** Wait until every change queued so far is applied (tests, shell start-up). */
  settled() { return this._chain; }

  /** Apply a manifest now (tests / an app without a wait route). */
  apply(manifest) { return this._queue(manifest, false); }

  // ---- loading --------------------------------------------------------------------------------------------------
  async _getJson(url) {
    try {
      var res = await this._fetch(url, {cache: 'no-store', credentials: 'same-origin'});
      if (!res.ok) return null;
      return await res.json();
    } catch (e) { return null; }
  }

  async _getText(url) {
    var res = await this._fetch(url, {credentials: 'same-origin'});
    if (res.status === 404) return '';
    if (!res.ok) throw new Error('style sheet answered ' + res.status);
    return await res.text();
  }

  async _loadBase() {
    if (!this.o.isolate) { this._baseSheets = []; return; }
    var self = this, sheets = [];
    for (var i = 0; i < this.o.baseCss.length; i++) {
      try { sheets.push(await self._makeSheet(await self._getText(this.o.baseCss[i]))); } catch (e) { /* shell CSS missing: features still work */ }
    }
    this._baseSheets = sheets;
  }

  async _makeSheet(text) {
    if (typeof CSSStyleSheet === 'function' && 'replace' in CSSStyleSheet.prototype && document.adoptedStyleSheets) {
      var s = new CSSStyleSheet();
      await s.replace(text);
      return s;
    }
    return {text: text};            // fallback: a <style> element inside the shadow root
  }

  _adopt(root, sheets) {
    var real = sheets.filter(function (s) { return !s.text && s.text !== ''; });
    if (real.length === sheets.length && 'adoptedStyleSheets' in root) { root.adoptedStyleSheets = sheets; return; }
    sheets.forEach(function (s) {
      var st = document.createElement('style');
      st.textContent = s.text !== undefined ? s.text : Array.prototype.map.call(s.cssRules || [], function (r) { return r.cssText; }).join('\n');
      root.appendChild(st);
    });
  }

  // ---- watching -------------------------------------------------------------------------------------------------
  async _watch() {
    var backoff = 1000, down = false;
    while (!this.stopped) {
      var t0 = Date.now();
      var m = await this._getJson(this.o.waitUrl(this.manifest ? this.manifest.hash : ''));
      if (this.stopped) return;
      if (!m || !m.features) {
        if (!down && Date.now() - t0 < 30000) { down = true; if (this.o.onConnection) this.o.onConnection(false); }
        await sleep(backoff);
        backoff = Math.min(backoff * 2, 30000);
        continue;
      }
      if (down) { down = false; if (this.o.onConnection) this.o.onConnection(true); }
      backoff = 1000;
      if (!this.manifest || m.hash !== this.manifest.hash) await this._queue(m, false);
      else if (Date.now() - t0 < 1000) await sleep(m.retry_after_ms || 2000);    // the server answered at once
    }
  }

  _queue(m, first) {
    var self = this;
    this._latest = m;
    this._chain = this._chain.then(function () {
      if (self._latest !== m && !first) return;          // a newer manifest is queued after this one: skip
      return self._applyManifest(m, first);
    }).catch(function (e) {
      if (self.o.onProblem) self.o.onProblem({feature: '', hash: m && m.hash, stage: 'apply', error: errText(e)});
    });
    return this._chain;
  }

  async _applyManifest(m, first) {
    var old = this.manifest;
    this.manifest = m;
    var want = m.features || {};
    if (!first && m.shell && this.startShell && m.shell !== this.startShell && this.o.onShellChange) {
      try { this.o.onShellChange(m.shell, m); } catch (e) { /* shell hook failed: nothing to undo */ }
    }
    var self = this;
    // removed
    var gone = [];
    this.features.forEach(function (inst, name) { if (!want[name]) gone.push(name); });
    for (var g = 0; g < gone.length; g++) await this._remove(gone[g]);
    // added / changed, in nav order
    var names = Object.keys(want).sort(function (a, b) {
      return ((want[a].order || 100) - (want[b].order || 100)) || String(a).localeCompare(String(b));
    });
    for (var i = 0; i < names.length; i++) {
      var name = names[i], f = want[name], inst = this.features.get(name);
      if (inst && inst.hash === f.hash) continue;
      if (this.failed.get(name) === f.hash || this.waitingShell.get(name) === f.hash) continue;
      if (!inst || !inst.mounted) await this._add(name, f, first);
      else await this._swap(name, f);
    }
    if (this.o.onNav) this.o.onNav(this.list(), {first: first, previous: old});
    return self;
  }

  // ---- one version ------------------------------------------------------------------------------------------------
  _container(name, hash) {
    var el = document.createElement('section');
    el.className = 'lp-feature';
    el.setAttribute('data-feature', name);
    el.setAttribute('data-version', hash);
    el.setAttribute('role', 'region');
    el.setAttribute('aria-label', name);
    el.style.display = 'none';
    var root, mountEl;
    if (this.o.isolate && el.attachShadow) {
      root = el.attachShadow({mode: 'open'});
      mountEl = document.createElement('div');
      mountEl.className = 'feature-root';
      root.appendChild(mountEl);
    } else {
      root = el;
      mountEl = el;
    }
    return {el: el, root: root, mountEl: mountEl};
  }

  /** Builds and mounts a version in a container that is not visible. Throws {stage, error} when it fails. */
  async _build(name, f, prevState, stagingVisible) {
    var inst = {name: name, hash: f.hash, meta: null, mod: null, api: null, mounted: false, el: null, root: null,
      mountEl: null, sheet: null, hooks: {show: [], hide: []}};
    var stage = 'import';
    var c = this._container(name, f.hash);
    inst.el = c.el; inst.root = c.root; inst.mountEl = c.mountEl;
    try {
      instanceCounter++;
      var mod = await import(this.o.moduleUrl(name, f.hash) + '?i=' + instanceCounter);
      if (!mod || typeof mod.mount !== 'function') throw new Error('the module has no mount() function');
      inst.mod = mod;
      inst.meta = (mod.meta && typeof mod.meta === 'object') ? mod.meta : null;
      if (inst.meta) c.el.setAttribute('aria-label', String(inst.meta.title || name));
      stage = 'css';
      var cssText = await this._getText(this.o.cssUrl(name, f.hash));
      var sheets = (this._baseSheets || []).slice();
      if (cssText) { inst.sheet = await this._makeSheet(cssText); sheets.push(inst.sheet); }
      if (this.o.isolate && c.root !== c.el) this._adopt(c.root, sheets);
      else if (cssText) {
        // light DOM: the sheet waits in <head> switched off (media "not all") and is switched on in the swap frame
        var st = document.createElement('style');
        st.setAttribute('data-lp-feature', name);
        st.media = 'not all';
        st.textContent = cssText;
        document.head.appendChild(st);
        inst.headStyle = st;
      }
      stage = 'mount';
      if (stagingVisible) {               // laid out but invisible: scroll positions can be set during mount
        c.el.style.display = '';
        c.el.style.visibility = 'hidden';
        c.el.style.pointerEvents = 'none';
        c.el.style.zIndex = '-1';
        c.el.setAttribute('aria-hidden', 'true');
        c.el.inert = true;
      }
      this.o.stage.appendChild(c.el);
      inst.api = this.o.createApi ? this.o.createApi(name, inst) : {};
      var r = mod.mount(c.mountEl, inst.api, prevState === undefined ? null : prevState);
      if (r && typeof r.then === 'function') {
        var timeout = this.o.mountTimeoutMs, timer;
        await Promise.race([r, new Promise(function (_, rej) {
          timer = setTimeout(function () { rej(new Error('mount() did not finish within ' + timeout + ' ms')); }, timeout);
        })]).finally(function () { clearTimeout(timer); });
      }
      inst.mounted = true;
      return inst;
    } catch (e) {
      this._teardown(inst, true);
      throw {stage: stage, error: e};
    }
  }

  _teardown(inst, failed) {
    if (inst.mod && typeof inst.mod.unmount === 'function' && (inst.mounted || failed)) {
      try { inst.mod.unmount(); } catch (e) { /* the old version may fail on its way out: it is gone anyway */ }
    }
    if (inst.api) {
      try { if (this.o.disposeApi) this.o.disposeApi(inst.api); else if (typeof inst.api._dispose === 'function') inst.api._dispose(); } catch (e) { /* ignore */ }
    }
    if (inst.el && inst.el.parentNode) inst.el.parentNode.removeChild(inst.el);
    if (inst.headStyle && inst.headStyle.parentNode) inst.headStyle.parentNode.removeChild(inst.headStyle);
    inst.mounted = false;
  }

  _problem(name, hash, stage, err) {
    if (err && err.name === 'NeedsNewerShell') {
      this.waitingShell.set(name, hash);
      return;
    }
    this.failed.set(name, hash);
    if (this.o.onProblem) {
      try { this.o.onProblem({feature: name, hash: hash, stage: stage, error: errText(err)}); } catch (e) { /* ignore */ }
    }
  }

  async _add(name, f, first) {
    var saved = first ? this._initialState(name) : null;       // {state, auto} after a page reload (saveAll)
    try {
      var inst = await this._build(name, f, saved ? saved.state : null, false);
      if (saved && saved.auto) {
        try { this._restore(inst, saved.auto); } catch (e) { /* best effort */ }
        inst.savedScroll = [saved.auto.top || 0, saved.auto.left || 0];
        inst.pendingBoxes = saved.auto.keys || null;
      }
      if (inst.headStyle) inst.headStyle.media = 'all';
      this.features.set(name, inst);
      this.failed.delete(name);
      if (this.o.onSwap) this.o.onSwap({feature: name, from: null, to: f.hash, kind: 'added'});
      if (this.activeName === name) this.activate(name, this.activeParams);
    } catch (x) {
      this._problem(name, f.hash, x.stage || 'mount', x.error || x);
    }
  }

  async _remove(name) {
    var inst = this.features.get(name);
    if (!inst) return;
    var wasActive = this.activeName === name;
    if (wasActive) { this._hook(inst, 'hide'); this.activeName = null; }
    this.features.delete(name);
    this.failed.delete(name);
    this.waitingShell.delete(name);
    this._teardown(inst, false);
    if (this.o.onSwap) this.o.onSwap({feature: name, from: inst.hash, to: null, kind: 'removed', wasActive: wasActive});
  }

  async _swap(name, f) {
    var old = this.features.get(name);
    var active = this.activeName === name;
    var prev = null, auto = null;
    try { prev = typeof old.mod.handover === 'function' ? old.mod.handover() : null; } catch (e) { prev = null; }
    try { auto = this._capture(old, active); } catch (e) { auto = null; }
    var inst;
    try {
      inst = await this._build(name, f, prev, active);
    } catch (x) {
      this._problem(name, f.hash, x.stage || 'mount', x.error || x);
      return;
    }
    if (this.activeName === name && !active) {
      // became active while the new version was being built: make it laid out now
      inst.el.style.display = '';
      inst.el.style.visibility = 'hidden';
      active = true;
    }
    try { this._restore(inst, auto); } catch (e) { /* best effort */ }   // fields always; boxes scroll only when laid out
    if (active) await nextFrame();
    // ---- the swap: one synchronous block (= one frame) ----
    var nowActive = this.activeName === name;      // the owner may have switched sections meanwhile
    inst.el.style.visibility = '';
    inst.el.style.pointerEvents = '';
    inst.el.style.zIndex = '';
    inst.el.inert = false;
    if (inst.headStyle) inst.headStyle.media = 'all';
    if (nowActive) {
      old.el.style.display = 'none';
      inst.el.style.display = '';
      inst.el.removeAttribute('aria-hidden');
      if (auto) { inst.el.scrollTop = auto.top; inst.el.scrollLeft = auto.left; }
      try { this._refocus(inst, auto); } catch (e) { /* best effort */ }
    } else {
      inst.el.style.display = 'none';
      inst.el.setAttribute('aria-hidden', 'true');
      inst.savedScroll = old.savedScroll || (auto ? [auto.top, auto.left] : null);
      inst.pendingBoxes = auto ? auto.keys : null;    // inner scroll positions: applied when it is shown
    }
    active = nowActive;
    this.features.set(name, inst);
    this.failed.delete(name);
    this.waitingShell.delete(name);
    this.swaps++;
    // ---- after the swap: the old version leaves (its container is already invisible) ----
    this._teardown(old, false);
    if (active) this._hook(inst, 'show', this.activeParams, true);
    if (this.o.onSwap) this.o.onSwap({feature: name, from: old.hash, to: f.hash, kind: 'changed'});
  }

  _hook(inst, kind, params, afterSwap) {
    var list = (inst.hooks && inst.hooks[kind]) || [];
    list.forEach(function (fn) { try { fn(params, !!afterSwap); } catch (e) { /* a feature hook failed */ } });
  }

  _initialState(name) {
    try {
      var raw = sessionStorage.getItem('livepatch:state:' + name);
      if (!raw) return null;
      sessionStorage.removeItem('livepatch:state:' + name);
      var v = JSON.parse(raw);
      return v && typeof v === 'object' && v.lp === 1 ? {state: v.state === undefined ? null : v.state, auto: v.auto || null} : null;
    } catch (e) { return null; }
  }

  /** Before a page reload (shell update while hidden): every feature's handover() plus the fields, scroll positions
      and focus the library carries over by itself, into sessionStorage (read once by the next page). */
  saveAll() {
    var self = this, n = 0;
    this.features.forEach(function (inst, name) {
      var rec = {lp: 1, state: null, auto: null};
      try { rec.state = typeof inst.mod.handover === 'function' ? inst.mod.handover() : null; } catch (e) { rec.state = null; }
      try { rec.auto = self._capture(inst, self.activeName === name); } catch (e) { rec.auto = null; }
      var text;
      try { text = JSON.stringify(rec); } catch (e) {
        try { text = JSON.stringify({lp: 1, state: null, auto: rec.auto}); } catch (e2) { text = null; }  // state not serialisable
      }
      if (text) { try { sessionStorage.setItem('livepatch:state:' + name, text); n++; } catch (e) { /* storage full */ } }
    });
    return n;
  }

  // ---- automatic handover: data-lp-key fields, scroll boxes, focus ---------------------------------------------------
  _capture(inst, active) {
    var root = inst.root;
    var out = {top: inst.el.scrollTop, left: inst.el.scrollLeft, keys: {}, focus: null};
    if (!active && inst.savedScroll) { out.top = inst.savedScroll[0]; out.left = inst.savedScroll[1]; }
    var nodes = root.querySelectorAll('[data-lp-key]');
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i], k = n.getAttribute('data-lp-key'), rec = {top: n.scrollTop, left: n.scrollLeft};
      if ('value' in n && (n.tagName === 'INPUT' || n.tagName === 'TEXTAREA' || n.tagName === 'SELECT')) {
        if (n.type === 'checkbox' || n.type === 'radio') rec.checked = n.checked;
        else if (n.type !== 'file' && n.type !== 'password') rec.value = n.value;
        try { if (typeof n.selectionStart === 'number') { rec.selStart = n.selectionStart; rec.selEnd = n.selectionEnd; rec.selDir = n.selectionDirection; } } catch (e) { /* not selectable */ }
      }
      if (n.hasAttribute('open')) rec.open = true;
      out.keys[k] = rec;
    }
    var ae = root.activeElement || (root === inst.el ? document.activeElement : null);
    if (ae && ae.getAttribute && ae.getAttribute('data-lp-key') && (root.contains ? root.contains(ae) : true)) out.focus = ae.getAttribute('data-lp-key');
    return out;
  }

  _restore(inst, auto) {
    if (!auto) return;
    var nodes = inst.root.querySelectorAll('[data-lp-key]');
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i], rec = auto.keys[n.getAttribute('data-lp-key')];
      if (!rec) continue;
      if (rec.checked !== undefined) n.checked = rec.checked;
      if (rec.value !== undefined && n.value !== rec.value) n.value = rec.value;
      if (rec.open) n.setAttribute('open', '');
      if (rec.top) n.scrollTop = rec.top;
      if (rec.left) n.scrollLeft = rec.left;
    }
    inst.el.scrollTop = auto.top;
    inst.el.scrollLeft = auto.left;
  }

  _restoreBoxes(inst, keys) {
    var nodes = inst.root.querySelectorAll('[data-lp-key]');
    for (var i = 0; i < nodes.length; i++) {
      var rec = keys[nodes[i].getAttribute('data-lp-key')];
      if (!rec) continue;
      if (rec.top) nodes[i].scrollTop = rec.top;
      if (rec.left) nodes[i].scrollLeft = rec.left;
    }
  }

  _refocus(inst, auto) {
    if (!auto || !auto.focus) return;
    var n = inst.root.querySelector('[data-lp-key="' + String(auto.focus).replace(/["\\]/g, '') + '"]');
    if (!n || typeof n.focus !== 'function') return;
    n.focus({preventScroll: true});
    var rec = auto.keys[auto.focus];
    if (rec && typeof rec.selStart === 'number' && typeof n.setSelectionRange === 'function') {
      try { n.setSelectionRange(rec.selStart, rec.selEnd, rec.selDir || 'none'); } catch (e) { /* ignore */ }
    }
  }
}

/** Small helper for features: register show/hide hooks on the instance that owns `api` (used by page shells). */
export function addHook(inst, kind, fn) {
  if (!inst.hooks) inst.hooks = {show: [], hide: []};
  inst.hooks[kind].push(fn);
  return function () {
    var i = inst.hooks[kind].indexOf(fn);
    if (i >= 0) inst.hooks[kind].splice(i, 1);
  };
}
