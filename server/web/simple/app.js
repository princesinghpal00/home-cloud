/* Home Cloud - the simple app (the owner, 2026-12-10).
   Browser-style tabs: the first tab (Home) is fixed and lists the apps that can be launched (one Launch button each),
   the issues that need the owner (numbered) and a pause button for a PC that is uploading. Claude and Settings open as
   tabs from the buttons on the right. Apps open in their own tabs (the desktop app draws each app over the content
   area and keeps it alive); tabs can be dragged to a new place and closed.
   Data is updated in place. New page code is taken by itself, like Reverse Trading's page (the owner, 2026-12-22): at
   once while the window is hidden, else as soon as the owner is not using this page (takeNewCode). */
(function () {
  'use strict';

  var HOST = (window.chrome && window.chrome.webview) ? window.chrome.webview : null;
  var LS = window.localStorage;
  var $ = function (id) { return document.getElementById(id); };

  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      for (var k in attrs) {
        if (!Object.prototype.hasOwnProperty.call(attrs, k)) continue;
        var v = attrs[k];
        if (v == null || v === false) continue;
        if (k === 'text') el.textContent = v;
        else if (k === 'class') el.className = v;
        else if (k.slice(0, 2) === 'on' && typeof v === 'function') el.addEventListener(k.slice(2), v);
        else el.setAttribute(k, v === true ? '' : v);
      }
    }
    for (var i = 2; i < arguments.length; i++) {
      var c = arguments[i];
      if (c == null || c === false) continue;
      el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    }
    return el;
  }
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function loadJSON(key, dflt) { try { var v = JSON.parse(LS.getItem(key)); return v == null ? dflt : v; } catch (e) { return dflt; } }
  function saveJSON(key, v) { try { LS.setItem(key, JSON.stringify(v)); } catch (e) { /* full or blocked */ } }

  function api(method, url, body) {
    var init = { method: method, cache: 'no-store', headers: {} };
    if (method === 'POST') {
      init.headers['X-HUB'] = '1';
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body || {});
    }
    return fetch(url, init).then(function (r) {
      return r.text().then(function (t) {
        var data = null;
        try { data = t ? JSON.parse(t) : null; } catch (e) { data = null; }
        if (!r.ok) {
          var err = new Error((data && (data.error || data.message)) || ('the server answered ' + r.status));
          err.status = r.status;
          throw err;
        }
        return data || {};
      });
    });
  }
  function post(msg) { if (HOST) { try { HOST.postMessage(msg); } catch (e) { /* host gone */ } } }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1e12) return (n / 1e12).toFixed(1) + ' TB';
    if (n >= 1e9) return (n / 1e9).toFixed(1) + ' GB';
    if (n >= 1e6) return (n / 1e6).toFixed(0) + ' MB';
    if (n >= 1e3) return (n / 1e3).toFixed(0) + ' KB';
    return n + ' bytes';
  }
  function fmtEta(s) {
    s = Number(s);
    if (!s || !isFinite(s) || s <= 0) return '';
    if (s < 90) return 'less than 2 minutes';
    if (s < 5400) return 'about ' + Math.round(s / 60) + ' minutes';
    if (s < 172800) return 'about ' + Math.round(s / 3600) + ' hours';
    return 'about ' + Math.round(s / 86400) + ' days';
  }

  // ------------------------------------------------------------------ state
  var KNOWN = {
    'reverse-trading': { title: 'Reverse Trading', ico: 'RT', cls: 'rt' },
    'chart-tabs': { title: 'Strategy Charts', ico: 'SC', cls: '', text: 'Your strategy tabs and their price charts (Chart Tabs).' },
    'trading-view-copy': { title: 'Trading View Copy', ico: 'TV', cls: '', text: 'Price charts, for viewing only.' },
    'hankotrade': { title: 'Hankotrade', ico: 'HT', cls: '', text: 'Your Hankotrade demo trading app.' },
    'file-explorer': { title: 'File Explorer', ico: 'FE', cls: '', text: 'Browse and organise the files in your cloud.' }
  };
  var PORTS = {};          // app id -> port, for the apps the server runs (serverApps)
  var PAGE_TABS = {
    home: { kind: 'home', title: 'Home', pinned: true },
    claude: { kind: 'claude', title: 'Claude' },
    settings: { kind: 'settings', title: 'Settings' }
  };
  var S = {
    tabs: [{ key: 'home', kind: 'home', title: 'Home', pinned: true }],
    active: 'home',
    device: null,          // this PC's device (from the desktop app)
    hidden: false,
    version: null,
    codeWaiting: false,
    hostApps: null,        // ids the desktop app reported last time
    apps: []
  };
  var saved = loadJSON('hc.tabs', []);       // [{key, kind, title, appId}] in the owner's order
  var savedActive = LS.getItem('hc.active') || 'home';

  function tab(key) { for (var i = 0; i < S.tabs.length; i++) if (S.tabs[i].key === key) return S.tabs[i]; return null; }
  function persist() {
    saveJSON('hc.tabs', S.tabs.filter(function (t) { return !t.pinned; })
      .map(function (t) { return { key: t.key, kind: t.kind, title: t.title, appId: t.appId || null }; }));
    try { LS.setItem('hc.active', S.active); } catch (e) { /* ignore */ }
  }
  function savedIndex(key) { for (var i = 0; i < saved.length; i++) if (saved[i] && saved[i].key === key) return i; return -1; }
  function insertBySaved(t) {
    // put a tab back where the owner had it (between the tabs that came before and after it)
    var want = savedIndex(t.key);
    if (want < 0) { S.tabs.push(t); return; }
    var pos = S.tabs.length;
    for (var i = 1; i < S.tabs.length; i++) {
      var si = savedIndex(S.tabs[i].key);
      if (si > want) { pos = i; break; }
    }
    S.tabs.splice(pos, 0, t);
  }

  // page tabs (Claude, Settings) come back at once; app tabs only when the desktop app still has them open
  saved.forEach(function (t) {
    if (t && (t.kind === 'claude' || t.kind === 'settings') && !tab(t.key)) insertBySaved({ key: t.key, kind: t.kind, title: PAGE_TABS[t.kind].title });
  });

  // ------------------------------------------------------------------ tabs: drawing
  var tabEls = {};
  var drag = null;

  function tabIcon(t) {
    if (t.kind === 'home') return h('span', { class: 'ico', text: '⌂' });
    if (t.kind === 'claude') return h('span', { class: 'ico claude', text: '✳' });
    if (t.kind === 'settings') return h('span', { class: 'ico', text: '⚙' });
    var k = KNOWN[t.appId];
    if (k) return h('span', { class: 'ico ' + k.cls, text: k.ico });
    return h('span', { class: 'ico', text: (t.title || '?').charAt(0).toUpperCase() });
  }

  function makeTabEl(t) {
    var el = h('div', { class: 'tab', role: 'tab', title: t.title });
    el.appendChild(tabIcon(t));
    el.appendChild(h('span', { class: 'title', text: t.title }));
    if (!t.pinned) {
      el.appendChild(h('button', { type: 'button', class: 'x', title: 'Close', 'aria-label': 'Close ' + t.title,
        onclick: function (e) { e.stopPropagation(); closeTab(t.key); } }, '×'));
    }
    el.addEventListener('pointerdown', function (e) { onTabDown(e, t.key); });
    el.addEventListener('auxclick', function (e) { if (e.button === 1 && !t.pinned) { e.preventDefault(); closeTab(t.key); } });
    el.addEventListener('mousedown', function (e) { if (e.button === 1) e.preventDefault(); });
    return el;
  }

  function renderTabs() {
    var box = $('tabs');
    var keep = {};
    S.tabs.forEach(function (t, i) {
      var el = tabEls[t.key];
      if (!el) { el = tabEls[t.key] = makeTabEl(t); }
      keep[t.key] = true;
      var title = el.querySelector('.title');
      if (title.textContent !== t.title) { title.textContent = t.title; el.title = t.title; }
      el.classList.toggle('active', t.key === S.active);
      el.classList.toggle('pinned', !!t.pinned);
      el.setAttribute('aria-selected', t.key === S.active ? 'true' : 'false');
      var spin = el.querySelector('.spin');
      if (t.loading && !spin) el.insertBefore(h('span', { class: 'spin' }), el.querySelector('.title'));
      if (!t.loading && spin) spin.remove();
      if (!drag && box.children[i] !== el) box.insertBefore(el, box.children[i] || null);
    });
    Object.keys(tabEls).forEach(function (k) { if (!keep[k]) { tabEls[k].remove(); delete tabEls[k]; } });
    $('claudeBtn').classList.toggle('on', S.active === 'claude');
    $('settingsBtn').classList.toggle('on', S.active === 'settings');
  }

  // dragging a tab to a new place (the Home tab stays first)
  function onTabDown(e, key) {
    if (e.button !== 0 || (e.target.closest && e.target.closest('.x'))) return;
    var t = tab(key);
    if (!t) return;
    activate(key);
    if (t.pinned) return;
    var el = tabEls[key];
    drag = { key: key, el: el, x0: e.clientX, moved: false, id: e.pointerId };
    try { el.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
  }
  document.addEventListener('pointermove', function (e) {
    if (!drag || e.pointerId !== drag.id) return;
    var dx = e.clientX - drag.x0;
    if (!drag.moved && Math.abs(dx) < 5) return;
    drag.moved = true;
    var el = drag.el;
    el.classList.add('dragging');
    el.style.transform = 'translateX(' + dx + 'px)';
    var r = el.getBoundingClientRect(), mid = r.left + r.width / 2;
    var idx = S.tabs.findIndex(function (t) { return t.key === drag.key; });
    if (idx < 0) return;
    var moving = S.tabs[idx], next = S.tabs[idx + 1], prev = S.tabs[idx - 1];
    if (next) {
      var ne = tabEls[next.key], nr = ne.getBoundingClientRect();
      if (mid > nr.left + nr.width / 2) {
        S.tabs.splice(idx, 1);
        S.tabs.splice(idx + 1, 0, moving);
        ne.after(el);
        drag.x0 += nr.width + 2;
        el.style.transform = 'translateX(' + (e.clientX - drag.x0) + 'px)';
        return;
      }
    }
    if (prev && !prev.pinned) {
      var pe = tabEls[prev.key], pr = pe.getBoundingClientRect();
      if (mid < pr.left + pr.width / 2) {
        S.tabs.splice(idx, 1);
        S.tabs.splice(idx - 1, 0, moving);
        pe.before(el);
        drag.x0 -= pr.width + 2;
        el.style.transform = 'translateX(' + (e.clientX - drag.x0) + 'px)';
      }
    }
  });
  function endDrag(e) {
    if (!drag || (e && e.pointerId !== drag.id)) return;
    var el = drag.el;
    el.classList.remove('dragging');
    el.style.transform = '';
    var moved = drag.moved;
    drag = null;
    if (moved) { persist(); renderTabs(); }
  }
  document.addEventListener('pointerup', endDrag);
  document.addEventListener('pointercancel', endDrag);
  $('tabs').addEventListener('wheel', function (e) {
    var box = $('tabs');
    if (box.scrollWidth > box.clientWidth) { box.scrollLeft += (e.deltaY || e.deltaX); e.preventDefault(); }
  }, { passive: false });

  // ------------------------------------------------------------------ tabs: behaviour
  function showView(name) {
    ['home', 'claude', 'settings', 'app'].forEach(function (v) { $('view-' + v).hidden = (v !== name); });
  }

  function activate(key, opts) {
    var t = tab(key);
    if (!t) t = tab('home');
    S.active = t.key;
    if (t.kind === 'app') {
      showView('app');
      $('appWait').textContent = 'Opening ' + t.title + '...';
      sendRect();
      if (!(opts && opts.noHostShow)) post({ cmd: 'showApp', id: t.appId });
    } else {
      post({ cmd: 'showApp', id: null });
      showView(t.kind);
      if (t.kind === 'claude') { chatOpened(); }
      if (t.kind === 'settings') { loadSettings(); }
      if (t.kind === 'home') { refreshHome(); }
    }
    persist();
    renderTabs();
    var el = tabEls[S.active];
    if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  function openPageTab(kind) {
    var key = kind;
    if (!tab(key)) S.tabs.push({ key: key, kind: kind, title: PAGE_TABS[kind].title });
    activate(key);
  }

  function closeTab(key) {
    var i = S.tabs.findIndex(function (t) { return t.key === key; });
    if (i < 0 || S.tabs[i].pinned) return;
    var t = S.tabs[i];
    S.tabs.splice(i, 1);
    if (t.kind === 'app') post({ cmd: 'closeApp', id: t.appId });
    if (S.active === key) activate((S.tabs[i] || S.tabs[i - 1] || S.tabs[0]).key);
    else { persist(); renderTabs(); }
  }

  function appUrl(id) {
    var host = location.hostname;
    if (id === 'reverse-trading') {
      if (host === '127.0.0.1' || host === 'localhost') return 'http://127.0.0.1:8770/';
      return 'http://' + host + '/';
    }
    if (PORTS[id]) return 'http://' + host + ':' + PORTS[id] + '/';
    return null;
  }

  function launch(app) {
    var key = 'app:' + app.id;
    if (tab(key)) { activate(key); return; }
    var url = appUrl(app.id);
    if (!url) return;
    if (!HOST) { window.open(url, '_blank'); return; }       // a plain web browser: no in-app tabs there
    S.tabs.push({ key: key, kind: 'app', appId: app.id, title: app.title, loading: true });
    knownHostIds[app.id] = true;
    activate(key, { noHostShow: true });
    var r = $('content').getBoundingClientRect();
    post({ cmd: 'openApp', id: app.id, url: url, title: app.title, show: true,
      rect: { x: r.left, y: r.top, w: r.width, h: r.height, dpr: window.devicePixelRatio || 1 } });
  }

  function sendRect() {
    var r = $('content').getBoundingClientRect();
    post({ cmd: 'contentRect', x: r.left, y: r.top, w: r.width, h: r.height, dpr: window.devicePixelRatio || 1 });
  }
  if (window.ResizeObserver) new ResizeObserver(sendRect).observe($('content'));
  window.addEventListener('resize', sendRect);

  // the desktop app tells us which app tabs it has (it keeps them alive even when this page is reloaded)
  var knownHostIds = {};
  function syncAppTabs(hostTabs, shown) {
    var ids = {};
    var newShown = null;
    (hostTabs || []).forEach(function (ht) {
      if (!ht || !ht.id) return;
      ids[ht.id] = true;
      var key = 'app:' + ht.id;
      var t = tab(key);
      var title = KNOWN[ht.id] ? KNOWN[ht.id].title : (ht.title || hostOf(ht.url) || 'Page');
      if (!t) {
        t = { key: key, kind: 'app', appId: ht.id, title: title };
        insertBySaved(t);
        if (!knownHostIds[ht.id] && ht.id === shown && S.hostApps !== null) newShown = key;   // a window an app opened
      } else if (!KNOWN[ht.id] && ht.title) {
        t.title = title;
      }
      t.loading = !!ht.loading;
      knownHostIds[ht.id] = true;
    });
    S.tabs = S.tabs.filter(function (t) { return t.kind !== 'app' || ids[t.appId]; });
    var first = S.hostApps === null;
    S.hostApps = ids;
    if (newShown) { activate(newShown, { noHostShow: true }); return; }
    if (first) {
      // just started (or this page was refreshed while hidden): go back to the tab the owner had open
      var want = tab(savedActive) ? savedActive : 'home';
      activate(want);
      return;
    }
    if (!tab(S.active)) { activate('home'); return; }
    renderTabs();
  }
  function hostOf(u) { try { return new URL(u).hostname; } catch (e) { return ''; } }

  if (HOST) {
    HOST.addEventListener('message', function (ev) {
      var m = ev.data;
      if (typeof m === 'string') { try { m = JSON.parse(m); } catch (e) { return; } }
      if (!m || typeof m !== 'object') return;
      switch (m.event) {
        case 'hello':
          S.device = m.device || null;
          S.hidden = !!m.hidden;
          sendRect();
          refreshHome();
          break;
        case 'apps':
          syncAppTabs(m.tabs, m.shown);
          break;
        case 'appTitle':
          var t = tab('app:' + m.id);
          if (t && !KNOWN[m.id] && m.title) { t.title = m.title; renderTabs(); }
          break;
        case 'visibility':
          S.hidden = !!m.hidden;
          if (S.hidden && S.codeWaiting) location.reload();     // new page code, taken while nobody looks
          break;
        case 'navigate':
          var f = m.feature || m.section;
          if (f === 'claude' || f === 'settings') openPageTab(f); else activate('home');
          break;
      }
    });
  }

  // ------------------------------------------------------------------ Home: apps, needs, uploads
  // Every app the server runs is listed under Reverse Trading by itself (the owner, 2026-12-22: "make sure all apps are
  // able to be launched"), so an app added later needs no change here. When the list cannot be read, the
  // last one stays.
  var lastServerApps = [];
  function serverApps() {
    return api('GET', '/api/apps').then(function (d) {
      lastServerApps = (d.apps || []).filter(function (a) {
        return a && a.id && a.port && a.release && a.state !== 'retired';
      }).map(function (a) {
        PORTS[a.id] = a.port;
        var k = KNOWN[a.id] || {};
        return { id: a.id, title: k.title || a.name || a.id, text: k.text || '' };
      });
      return lastServerApps;
    }, function () { return lastServerApps; });
  }

  var homeBusy = false;
  function refreshHome() {
    if (homeBusy) return;
    homeBusy = true;
    Promise.all([api('GET', '/api/simple/home'), serverApps()]).then(function (r) {
      var d = r[0], first = d.apps || [];
      renderApps(first.concat(r[1].filter(function (a) { return !first.some(function (f) { return f.id === a.id; }); })));
      renderNeeds(d.needs || []);
      renderUploads(d.uploads || []);
      renderSync(d.sync);
      checkVersion(d.version);
    }).catch(function () { /* the desktop app shows its own offline page */ })
      .then(function () { homeBusy = false; });
  }

  var appsSig = '';
  function renderApps(apps) {
    S.apps = apps;
    var sig = JSON.stringify(apps);
    if (sig === appsSig) return;
    appsSig = sig;
    var box = $('apps');
    clear(box);
    apps.forEach(function (a) {
      var k = KNOWN[a.id] || { ico: a.title.charAt(0) };
      box.appendChild(h('div', { class: 'app-card' },
        h('div', { class: 'badge', text: k.ico }),
        h('div', { class: 'info' }, h('div', { class: 'name', text: a.title }), h('div', { class: 'desc', text: a.text || '' })),
        h('button', { type: 'button', onclick: function () { launch(a); } }, 'Launch')));
    });
  }

  var needsSig = '';
  function renderNeeds(needs) {
    var sig = JSON.stringify(needs);
    if (sig === needsSig) return;
    needsSig = sig;
    var box = $('needs');
    clear(box);
    $('needsNone').hidden = needs.length > 0;
    needs.forEach(function (n) {
      var acts = h('div', { class: 'need-actions' });
      (n.actions || []).forEach(function (a) {
        acts.appendChild(h('button', { type: 'button', class: a.style === 'danger' ? 'danger' : (a.style === 'primary' ? 'primary' : 'small'),
          onclick: function (ev) {
            var btn = ev.currentTarget;
            if (a.confirm && !window.confirm(a.confirm)) return;
            btn.disabled = true;
            api('POST', a.url, a.body || {}).then(refreshHome, function (e) { window.alert(e.message); })
              .then(function () { btn.disabled = false; });
          } }, a.label || 'OK'));
      });
      // the owner (2026-12-11): an issue with no choice of its own gets "Talk to Claude", which opens a chat that
      // explains the problem and the options (one chat per issue, kept with the other past chats)
      if (!acts.childNodes.length) {
        acts.appendChild(h('button', { type: 'button', class: 'primary', onclick: function () { talkAbout(n); } },
          h('span', { class: 'spark', text: '✳ ' }), 'Talk to Claude'));
      }
      box.appendChild(h('li', { class: n.level === 'red' ? 'red' : '' },
        h('div', { class: 'need-title', text: n.title }),
        n.text ? h('div', { class: 'need-text', text: n.text }) : null,
        acts.childNodes.length ? acts : null));
    });
  }

  var upRows = {};
  function renderUploads(ups) {
    $('uploadsBox').hidden = ups.length === 0;
    var box = $('uploads');
    var keep = {};
    ups.forEach(function (u, i) {
      keep[u.device] = true;
      var r = upRows[u.device];
      if (!r) {
        r = upRows[u.device] = {};
        r.name = h('span', { class: 'up-name' });
        r.btn = h('button', { type: 'button', class: 'small', onclick: function () { togglePause(r); } });
        r.text = h('div', { class: 'up-text' });
        r.fill = h('div', { class: 'up-fill' });
        r.el = h('div', { class: 'up' }, h('div', { class: 'up-top' }, r.name, r.btn), r.text, h('div', { class: 'up-bar' }, r.fill));
      }
      r.u = u;
      if (box.children[i] !== r.el) box.insertBefore(r.el, box.children[i] || null);
      var me = S.device && S.device.id && S.device.id === u.device;
      clear(r.name);
      r.name.appendChild(document.createTextNode(u.name));
      if (me) r.name.appendChild(h('span', { class: 'me', text: '(this PC)' }));
      r.el.classList.toggle('paused', !!u.paused);
      if (!r.busy) r.btn.textContent = u.paused ? 'Resume uploading' : 'Pause uploading';
      var parts = [];
      if (u.paused) parts.push('Paused');
      else if (!u.online) parts.push('PC is off or not connected');
      parts.push(fmtBytes(u.bytes_left) + ' left' + (u.items_left ? ' (' + u.items_left.toLocaleString() + ' files)' : ''));
      if (!u.paused && u.online && u.eta_s) parts.push(fmtEta(u.eta_s));
      r.text.textContent = parts.join(' · ');
      var pct = typeof u.pct === 'number' ? Math.max(0, Math.min(100, u.pct)) : 0;
      r.fill.style.width = pct + '%';
    });
    Object.keys(upRows).forEach(function (k) { if (!keep[k]) { upRows[k].el.remove(); delete upRows[k]; } });
  }

  // the sync icon in the top bar (the owner, 2026-12-14): green = all synced, blue spinning = syncing,
  // amber = paused, red = a sync problem; hover or tap it for one line per PC
  var SYNC_ICO = { synced: '✓', syncing: '↻', paused: '⏸', error: '!' };
  var PC_DOT = { synced: '✓', syncing: '↻', paused: '⏸', error: '!', off: '–' };
  var syncSig = '';
  function renderSync(s) {
    var el = $('syncInd');
    if (!s || !s.state) { el.hidden = true; return; }
    var sig = JSON.stringify(s);
    if (sig === syncSig) return;
    syncSig = sig;
    el.hidden = false;
    el.className = 'sync-ind ' + s.state;
    el.querySelector('.sync-ico').textContent = SYNC_ICO[s.state] || '?';
    el.querySelector('.sync-label').textContent = s.text || '';
    var pop = el.querySelector('.sync-pop');
    clear(pop);
    if (s.server_error) pop.appendChild(h('div', { class: 'sync-row error', text: '! the server: sync problem' }));
    (s.pcs || []).forEach(function (p) {
      pop.appendChild(h('div', { class: 'sync-row ' + p.state, text: (PC_DOT[p.state] || '') + ' ' + p.name + ': ' + p.text }));
    });
    if (!pop.children.length) pop.appendChild(h('div', { class: 'sync-row', text: 'No computers joined yet.' }));
    el.setAttribute('aria-label', (s.text || '') + '. ' + Array.prototype.map.call(pop.children, function (c) { return c.textContent; }).join('. '));
  }
  $('syncInd').addEventListener('click', function () { $('syncInd').classList.toggle('open'); });

  function togglePause(r) {
    if (!r.u || r.busy) return;
    r.busy = true;
    r.btn.disabled = true;
    r.btn.textContent = r.u.paused ? 'Resuming...' : 'Pausing...';
    api('POST', '/api/simple/pause', { device: r.u.device, paused: !r.u.paused })
      .then(function () { r.busy = false; refreshHome(); }, function (e) { r.busy = false; window.alert(e.message); refreshHome(); })
      .then(function () { r.btn.disabled = false; });
  }

  // New page code: the look (CSS) is swapped at once without a flash. New code is taken when the same version was seen
  // twice in a row (files are often saved a few seconds apart) and the owner is not busy here: never while they type,
  // have unsent text, drag a tab, or Claude is answering, and never while an app's tab is open over this page (a
  // trading app must not blink): then it happens when they are back on Home.
  var QUIET_MS = 5000, BOX_MS = 60000, SCROLL_KEY = 'hc.scroll';
  var lastUse = 0;
  ['pointerdown', 'keydown', 'wheel', 'touchmove'].forEach(function (ev) {
    window.addEventListener(ev, function () { lastUse = Date.now(); }, { capture: true, passive: true });
  });
  function ownerBusy() {
    if (drag || C.running || S.active === 'app' || (tab(S.active) || {}).kind === 'app') return true;
    if (['chatInput', 'liveToken', 'practiceToken'].some(function (id) { return $(id).value.trim(); })) return true;
    if (!C.session && C.app !== undefined) return true;         // a new chat whose app was just picked
    if ($('syncInd').classList.contains('open')) return true;
    var a = document.activeElement, still = Date.now() - lastUse;
    var box = S.active === 'settings' || (a && a.matches && a.matches('input, select, textarea') && a.id !== 'chatInput');
    return still < (box ? BOX_MS : QUIET_MS);
  }
  function takeNewCode() {
    if (!S.codeWaiting || (!S.hidden && ownerBusy())) return;
    try { sessionStorage.setItem(SCROLL_KEY, JSON.stringify([S.active, $('view-' + S.active).scrollTop])); } catch (e) { /* ignore */ }
    S.codeWaiting = false;
    location.reload();
  }
  function backToScroll() {
    var k = null;
    try { k = JSON.parse(sessionStorage.getItem(SCROLL_KEY)); sessionStorage.removeItem(SCROLL_KEY); } catch (e) { k = null; }
    if (k && k[1] && k[0] !== 'claude' && $('view-' + k[0])) setTimeout(function () { $('view-' + k[0]).scrollTop = k[1]; }, 600);
  }
  backToScroll();
  function checkVersion(v) {
    if (!v) return;
    if (S.version === null) { S.version = v; return; }
    if (v === S.version) { takeNewCode(); return; }
    S.version = v;
    var old = $('css');
    var link = h('link', { rel: 'stylesheet', href: '/web/simple/app.css?v=' + v });
    link.onload = function () { old.remove(); link.id = 'css'; };
    old.after(link);
    S.codeWaiting = true;
    if (S.hidden && HOST) location.reload();
  }

  // ------------------------------------------------------------------ Claude
  var C = { session: LS.getItem('hc.claude.session') || null, after: 0, gen: 0, running: false, turns: {}, started: false,
    app: undefined, sessApps: {} };

  // Which app a chat is about (the owner, 2026-12-14: "make it so whenever a new claude chat is started i am told to
  // select an app to make changes on"). A new chat asks first; the choice goes with every message of that chat as
  // `app`, so Claude gets the app's folders and status. undefined = not chosen yet, '' = no app.
  var CHAT_APPS = 'hc.chatApps';
  function chatAppOf(sid) {
    if (!sid) return C.app;
    var m = loadJSON(CHAT_APPS, {});
    if (Object.prototype.hasOwnProperty.call(m, sid)) return m[sid];
    return Object.prototype.hasOwnProperty.call(C.sessApps, sid) ? C.sessApps[sid] || '' : undefined;
  }
  function keepChatApp(sid, app) { var m = loadJSON(CHAT_APPS, {}); m[sid] = app || ''; saveJSON(CHAT_APPS, m); }
  var appNames = {};
  function loadApps() {
    return api('GET', '/api/apps').then(function (d) {
      var list = ((d && d.apps) || []).filter(function (a) { return a && a.id && a.state !== 'retired'; })
        .map(function (a) { return { id: a.id, name: a.name || a.id }; });
      list.forEach(function (a) { appNames[a.id] = a.name; });
      return list;
    }, function () { return []; });
  }
  function chatAppLabel() {
    var el = $('chatApp');
    if (!el) {
      el = h('span', { id: 'chatApp', class: 'chat-app' });
      var tools = document.querySelector('#view-claude .chat-head-tools');
      if (tools) tools.insertBefore(el, tools.firstChild);
    }
    var a = chatAppOf(C.session);
    el.hidden = a === undefined;
    el.textContent = a ? 'App: ' + (appNames[a] || a) : 'No app';
    el.title = a ? 'This chat is about ' + (appNames[a] || a) + ': Claude gets its folders and status with each message' : 'This chat is not about one app';
  }
  function appPicker() {
    var row = h('div', { class: 'chat-pick-row' });
    var box = h('div', { class: 'chat-pick' }, h('div', { class: 'chat-pick-q', text: 'Which app do you want to make changes on?' }), row);
    function choose(id, btn) {
      C.app = id;
      Array.prototype.forEach.call(row.children, function (b) { b.classList.toggle('on', b === btn); });
      box.classList.remove('need');
      chatAppLabel();
      $('chatInput').focus();
    }
    loadApps().then(function (list) {
      list.forEach(function (a) {
        var b = h('button', { type: 'button', class: 'small', text: a.name, onclick: function () { choose(a.id, b); } });
        row.appendChild(b);
      });
      var none = h('button', { type: 'button', class: 'small', text: 'No app (just a question)', onclick: function () { choose('', none); } });
      row.appendChild(none);
      chatAppLabel();
    });
    return box;
  }

  // Claude's plan usage, one small line under the chat's head (the owner, 2026-12-15). The hub reads the amounts by
  // itself (hub/usage.py); this shows its latest reading: the 5-hour and the weekly window (every window in the tooltip).
  function usageWhen(ts) {
    var d = new Date(ts * 1000);
    var t = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    return d.toDateString() === new Date().toDateString() ? t : d.toLocaleDateString([], { weekday: 'short' }) + ' ' + t;
  }
  function usageAge(s) {
    if (s < 90) return 'just now';
    if (s < 5400) return Math.round(s / 60) + ' min ago';
    return Math.round(s / 3600) + ' h ago';
  }
  var usageSig = '';
  function renderUsage(u) {
    var el = $('claudeUsage');
    if (!el) return;                          // an older page that has not taken the new HTML yet
    var wins = (u && u.windows) || {};
    var shown = [], tips = [];
    ((u && u.order) || []).forEach(function (k) {
      var w = wins[k];
      if (!w) return;
      var has = typeof w.pct === 'number';
      var text = (w.label || k) + ' ' + (has ? Math.round(w.pct) + '% used' : 'no reading') +
        (w.resets_at ? (w.expired ? ' (reset ' : ' (resets ') + usageWhen(w.resets_at) + ')' : '');
      tips.push(text);
      if (has && (k === 'five_hour' || k === 'seven_day')) shown.push({ text: text, cls: w.pct >= 95 ? 'over' : w.pct >= 80 ? 'warn' : '' });
    });
    if (!shown.length || u.age_s == null) { el.hidden = true; usageSig = ''; return; }
    var age = 'read ' + usageAge(u.age_s) + (u.stale ? ' (old)' : '');
    var sig = JSON.stringify([shown, age, tips]);
    if (sig === usageSig) return;
    usageSig = sig;
    clear(el);
    el.appendChild(document.createTextNode('Claude usage: '));
    shown.forEach(function (s) { el.appendChild(h('span', { class: s.cls, text: s.text })); el.appendChild(document.createTextNode(' · ')); });
    el.appendChild(document.createTextNode(age));
    el.title = tips.join('\n');
    el.hidden = false;
  }
  var usageBusy = false;
  function refreshUsage() {
    if (usageBusy) return;
    usageBusy = true;
    api('GET', '/api/usage').then(renderUsage).catch(function () { /* the line is a convenience */ })
      .then(function () { usageBusy = false; });
  }
  setInterval(function () { if (S.active === 'claude' && !S.hidden) refreshUsage(); }, 60000);

  function chatOpened() {
    if (!C.started) { C.started = true; startChat(); loadPastChats(); }
    refreshUsage();
    setTimeout(function () { $('chatInput').focus(); }, 0);
  }
  function startChat() {
    clear($('chatLog'));
    C.turns = {};
    C.after = 0;
    if (!C.session) { emptyChat(); return; }
    pollChat(++C.gen);
  }
  function emptyChat() {
    C.app = undefined;
    $('chatLog').appendChild(h('div', { class: 'chat-empty' }, h('span', { class: 'spark', text: '✳' }),
      'Ask Claude anything. It can look at your server, your apps and your files, and it remembers this whole chat.',
      appPicker()));
    chatAppLabel();
  }

  // Messages while Claude is still answering (the owner, 2026-12-14: "queueing messages or sending messages whilst one
  // is still being answered"): Send (Enter) queues the message, Claude answers it next; "Send now" stops the answer
  // (and anything queued) and sends the message straight away. A queued message is marked until Claude starts on it.
  var IDLE_HINT = 'Message Claude... (Enter sends, Shift+Enter for a new line)';
  var BUSY_HINT = 'Claude is answering. Enter queues your message for after it; Send now cuts in.';
  function nowButton() {
    var b = $('nowBtn');
    if (b) return b;
    b = h('button', { type: 'button', id: 'nowBtn', class: 'small', text: 'Send now', hidden: true,
      title: 'Stop the answer Claude is writing (and any queued messages) and send this message straight away' });
    $('stopBtn').parentNode.insertBefore(b, $('stopBtn'));
    b.addEventListener('click', sendNow);
    return b;
  }
  function setRunning(on) {
    C.running = on;
    $('stopBtn').hidden = !on;
    nowButton().hidden = !on;
    $('sendBtn').textContent = on ? 'Queue' : 'Send';
    $('sendBtn').title = on ? 'Claude answers this message as soon as the current answer is done' : '';
    $('chatInput').placeholder = on ? BUSY_HINT : IDLE_HINT;
  }
  function markQueued(turn, on) {
    var u = $('chatLog').querySelector('.msg-user[data-turn="' + turn + '"]');
    if (!u) return;
    u.classList.toggle('queued', on);
    var tag = u.querySelector('.queued-tag');
    if (on && !tag) u.appendChild(h('span', { class: 'queued-tag', text: 'Queued' }));
    if (!on && tag) tag.remove();
  }
  function scrollChat(force) {
    var log = $('chatLog');
    if (force || log.scrollHeight - log.scrollTop - log.clientHeight < 140) log.scrollTop = log.scrollHeight;
  }

  function turnBlock(turn) {
    var b = C.turns[turn];
    if (b) return b;
    b = C.turns[turn] = { text: '', acts: [] };
    b.actsEl = h('div', { class: 'acts' });
    b.body = h('div', { class: 'body' });
    b.work = h('div', { class: 'working' }, h('span', { class: 'spin' }), h('span', { text: 'Working...' }));
    b.el = h('div', { class: 'msg-claude' }, h('div', { class: 'who', text: 'Claude' }), b.actsEl, b.body, b.work);
    $('chatLog').appendChild(b.el);
    return b;
  }
  function drawActs(b) {
    clear(b.actsEl);
    var show = b.showAll ? b.acts : b.acts.slice(-3);
    if (!b.showAll && b.acts.length > 3) {
      b.actsEl.appendChild(h('div', { class: 'more', text: '+ ' + (b.acts.length - 3) + ' earlier steps',
        onclick: function () { b.showAll = true; drawActs(b); } }));
    }
    show.forEach(function (a) { b.actsEl.appendChild(h('div', { class: 'act', text: a, title: a })); });
  }

  function chatEvent(ev) {
    var log = $('chatLog');
    var empty = log.querySelector('.chat-empty');
    if (empty) empty.remove();
    var b;
    switch (ev.type) {
      case 'user':
        var pend = log.querySelector('.msg-user.pending');
        if (pend) pend.remove();
        log.appendChild(h('div', { class: 'msg-user', 'data-turn': ev.turn, text: ev.text || '' }));
        break;
      case 'turn_queued':
        markQueued(ev.turn, true);
        b = turnBlock(ev.turn);
        b.work.lastChild.textContent = 'Queued: Claude answers this after the answer before it...';
        break;
      case 'turn_start':
        markQueued(ev.turn, false);
        b = turnBlock(ev.turn);
        b.work.lastChild.textContent = 'Working...';
        break;
      case 'status':
        b = turnBlock(ev.turn);
        if (ev.text) b.work.lastChild.textContent = String(ev.text).charAt(0).toUpperCase() + String(ev.text).slice(1);
        break;
      case 'text':
        b = turnBlock(ev.turn);
        b.text += ev.text || '';
        renderMd(b.body, b.text);
        break;
      case 'tool':
        b = turnBlock(ev.turn);
        b.acts.push(ev.summary || ev.name || 'step');
        drawActs(b);
        break;
      case 'result':
        b = turnBlock(ev.turn);
        if (ev.text) { b.text = ev.text; renderMd(b.body, b.text); }
        break;
      case 'error':
        b = turnBlock(ev.turn);
        b.el.appendChild(h('div', { class: 'chat-err', text: ev.text || 'Something went wrong.' }));
        break;
      case 'turn_end':
        markQueued(ev.turn, false);
        b = turnBlock(ev.turn);
        if (b.work.parentNode) b.work.remove();
        if (ev.state === 'stopped') b.el.appendChild(h('div', { class: 'chat-note', text: 'Stopped.' }));
        else if (ev.state === 'timeout') b.el.appendChild(h('div', { class: 'chat-note', text: 'Stopped after 30 minutes.' }));
        else if (ev.state === 'interrupted') b.el.appendChild(h('div', { class: 'chat-note', text: 'Interrupted (the server restarted).' }));
        refreshUsage();                     // the answer just used some of the plan
        break;
    }
  }

  function pollChat(gen) {
    if (gen !== C.gen || !C.session) return;
    var url = '/api/assistant/poll?session=' + encodeURIComponent(C.session) + '&after=' + C.after + '&wait=' + (S.hidden ? 25 : 20);
    api('GET', url).then(function (r) {
      if (gen !== C.gen) return;
      if (r.reset) { clear($('chatLog')); C.turns = {}; C.after = 0; }
      (r.events || []).forEach(function (ev) {
        if (typeof ev.seq === 'number') C.after = Math.max(C.after, ev.seq);
        chatEvent(ev);
      });
      setRunning(!!(r.running || r.queued));
      if ((r.events || []).length) scrollChat(false);
      setTimeout(function () { pollChat(gen); }, r.more ? 0 : 150);
    }, function (e) {
      if (gen !== C.gen) return;
      if (e.status === 404) {             // the chat was deleted on the server: start a new one
        C.session = null;
        LS.removeItem('hc.claude.session');
        clear($('chatLog'));
        emptyChat();
        setRunning(false);
        return;
      }
      setTimeout(function () { pollChat(gen); }, 5000);
    });
  }

  // past chats: every chat stays on the server (only a delete removes one); this list switches between them
  function loadPastChats() {
    api('GET', '/api/assistant/sessions').then(function (d) {
      var sel = $('pastChats');
      clear(sel);
      sel.appendChild(h('option', { value: '', text: 'Past chats...' }));
      (d.sessions || []).forEach(function (s) {
        C.sessApps[s.id] = s.app || '';
        var when = s.updated ? new Date(s.updated * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '';
        var o = h('option', { value: s.id, text: (s.title || 'Conversation') + (when ? '  -  ' + when : '') });
        if (s.id === C.session) o.selected = true;
        sel.appendChild(o);
      });
      chatAppLabel();
    }).catch(function () { /* the list is a convenience */ });
  }
  function switchChat(sid) {
    C.session = sid || null;
    if (C.session) { try { LS.setItem('hc.claude.session', C.session); } catch (e) { /* ignore */ } }
    else LS.removeItem('hc.claude.session');
    C.started = true;
    C.gen++;
    setRunning(false);
    startChat();
    loadPastChats();
    chatAppLabel();
  }
  $('pastChats').addEventListener('change', function (e) { if (e.target.value) switchChat(e.target.value); });

  // "Talk to Claude" on an issue: reopen that issue's chat, or start one that explains it
  function talkAbout(n) {
    openPageTab('claude');
    var map = loadJSON('hc.needChats', {});
    if (map[n.key]) { switchChat(map[n.key]); return; }
    switchChat(null);
    var text = 'This came up under "Needs your input" in my Home Cloud app:\n\n' + n.title + (n.text ? '\n' + n.text : '') +
      '\n\nLook into it first, then explain in plain words what it is and why it happened, and list my options ' +
      '(with the one you recommend). Do not change anything until I pick one.';
    sendText(text, 'Problem: ' + n.title, function (sid) { map[n.key] = sid; saveJSON('hc.needChats', map); });
  }

  /** A new chat needs its app picked first (or "No app"): the picker is shown again and the message stays typed. */
  function needsApp() {
    if (C.session || C.app !== undefined) return false;
    var pick = $('chatLog').querySelector('.chat-pick');
    if (!pick) { clear($('chatLog')); emptyChat(); pick = $('chatLog').querySelector('.chat-pick'); }
    pick.classList.remove('need');
    void pick.offsetWidth;                            // restart the attention flash
    pick.classList.add('need');
    return true;
  }
  function sendChat() {
    var input = $('chatInput');
    var text = input.value.trim();
    if (!text || needsApp()) return;
    input.value = '';
    autoGrow();
    sendText(text, null, null, input);
  }
  /** "Send now": the answer being written (and anything queued) is stopped, then this message goes at once. */
  function sendNow() {
    var input = $('chatInput');
    var text = input.value.trim();
    if (!text) { input.focus(); return; }
    if (!C.session) { sendChat(); return; }
    input.value = '';
    autoGrow();
    $('nowBtn').disabled = true;
    api('POST', '/api/assistant/stop', { session: C.session }).catch(function () { /* it ends anyway */ })
      .then(function () { sendText(text, null, null, input); })
      .then(function () { $('nowBtn').disabled = false; });
  }
  function sendText(text, title, onSession, input) {
    var log = $('chatLog');
    var empty = log.querySelector('.chat-empty');
    if (empty) empty.remove();
    log.appendChild(h('div', { class: 'msg-user pending', text: text }));
    scrollChat(true);
    var app = chatAppOf(C.session);
    var body = { session: C.session, text: text, origin: 'owner' };
    if (app) body.app = app;                          // every message, so Claude always has the app's status now
    if (!C.session) body.title = (title || text).slice(0, 60);
    $('sendBtn').disabled = true;
    api('POST', '/api/assistant/send', body).then(function (r) {
      if (!C.session || C.session !== r.session) {
        C.session = r.session;
        try { LS.setItem('hc.claude.session', r.session); } catch (e) { /* ignore */ }
        keepChatApp(r.session, app);
        pollChat(++C.gen);
        loadPastChats();
      }
      if (onSession) onSession(r.session);
      setRunning(true);
    }, function (e) {
      var pend = log.querySelector('.msg-user.pending');
      if (pend) pend.remove();
      if (input) input.value = text;
      log.appendChild(h('div', { class: 'chat-err', text: 'Not sent: ' + e.message }));
    }).then(function () { $('sendBtn').disabled = false; });
  }

  function autoGrow() {
    var t = $('chatInput');
    t.style.height = 'auto';
    t.style.height = Math.min(200, t.scrollHeight + 2) + 'px';
  }
  $('chatForm').addEventListener('submit', function (e) { e.preventDefault(); sendChat(); });
  $('chatInput').addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendChat(); }
  });
  $('chatInput').addEventListener('input', autoGrow);
  $('stopBtn').addEventListener('click', function () {
    if (!C.session) return;
    api('POST', '/api/assistant/stop', { session: C.session }).catch(function () { /* it ends anyway */ });
  });
  $('newChat').addEventListener('click', function () {
    C.session = null;
    LS.removeItem('hc.claude.session');
    C.gen++;
    setRunning(false);
    clear($('chatLog'));
    C.turns = {};
    C.after = 0;
    emptyChat();
    loadPastChats();
    $('chatInput').focus();
  });

  // a small, safe Markdown subset for Claude's answers (everything is escaped first)
  function esc(s) { return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
  function inline(s) {
    s = esc(s);
    s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return s;
  }
  function renderMd(el, text) {
    var out = [], lines = String(text).replace(/\r/g, '').split('\n'), i = 0, list = null;
    function closeList() { if (list) { out.push('</' + list + '>'); list = null; } }
    while (i < lines.length) {
      var ln = lines[i];
      if (/^```/.test(ln)) {
        closeList();
        var code = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i])) { code.push(lines[i]); i++; }
        i++;
        out.push('<pre><code>' + esc(code.join('\n')) + '</code></pre>');
        continue;
      }
      var m;
      if ((m = /^\s*[-*]\s+(.*)$/.exec(ln))) { if (list !== 'ul') { closeList(); out.push('<ul>'); list = 'ul'; } out.push('<li>' + inline(m[1]) + '</li>'); i++; continue; }
      if ((m = /^\s*\d+[.)]\s+(.*)$/.exec(ln))) { if (list !== 'ol') { closeList(); out.push('<ol>'); list = 'ol'; } out.push('<li>' + inline(m[1]) + '</li>'); i++; continue; }
      closeList();
      if ((m = /^#{1,6}\s+(.*)$/.exec(ln))) { out.push('<p><strong>' + inline(m[1]) + '</strong></p>'); i++; continue; }
      if (!ln.trim()) { i++; continue; }
      var para = [ln];
      i++;
      while (i < lines.length && lines[i].trim() && !/^```|^\s*[-*]\s+|^\s*\d+[.)]\s+|^#{1,6}\s+/.test(lines[i])) { para.push(lines[i]); i++; }
      out.push('<p>' + para.map(inline).join('<br>') + '</p>');
    }
    closeList();
    el.innerHTML = out.join('');
  }

  // ------------------------------------------------------------------ Settings (trading apps)
  function fillAccounts(sel, current, accounts) {
    clear(sel);
    sel.appendChild(h('option', { value: '', text: '— none —' }));
    var seen = {};
    accounts.forEach(function (a) { seen[a.id] = true; });
    if (current && !seen[current]) sel.appendChild(h('option', { value: current, text: current }));
    accounts.forEach(function (a) {
      sel.appendChild(h('option', { value: a.id, text: a.id + (a.alias ? '  (' + a.alias + ')' : '') + (a.currency ? '  ' + a.currency : '') }));
    });
    sel.value = current || '';
  }
  function setMsg(text, cls) { var m = $('rtMsg'); m.textContent = text || ''; m.className = 'msg' + (cls ? ' ' + cls : ''); }
  function showRt(rt) {
    var st = [];
    if (rt.error) st.push(rt.error);
    else {
      st.push(rt.live_token_set ? 'Live token saved.' : 'No live token saved yet.');
      if (rt.data_source) st.push('Prices from: ' + rt.data_source + (rt.simulated ? ' (simulated)' : '') + '.');
      if (rt.feed_error) st.push(rt.feed_error);
    }
    $('rtStatus').textContent = st.join(' ');
    ['live', 'practice'].forEach(function (env) {
      var tok = $(env + 'Token');
      tok.value = '';
      tok.placeholder = rt[env + '_token_set'] ? 'saved — paste a new token to replace it' : 'paste your ' + env + ' API token';
      var sel = $(env + 'Account');
      if (!sel.dataset.loaded) fillAccounts(sel, rt[env + '_account'], []);
      else if (rt[env + '_account']) sel.value = rt[env + '_account'];
    });
  }
  function loadSettings() {
    api('GET', '/api/simple/settings').then(function (d) {
      var rt = (d.apps || [])[0];
      if (rt) showRt(rt);
    }, function (e) { $('rtStatus').textContent = e.message; });
    loadRemote();
  }

  // ------------------------------------------------------------------ Settings (remote access to the PCs)
  function remoteMsg(text, cls) { var m = $('remoteMsg'); m.textContent = text || ''; m.className = 'msg' + (cls ? ' ' + cls : ''); }
  function whenText(at) {
    var d = new Date((Number(at) || 0) * 1000);
    return isNaN(d.getTime()) ? '' : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }
  function showRemote(d) {
    $('remoteAll').checked = !!d.enabled;
    var box = $('remotePcs');
    clear(box);
    (d.pcs || []).forEach(function (pc) {
      var cb = h('input', { type: 'checkbox' });
      cb.checked = !!pc.enabled;
      cb.disabled = !d.enabled;
      cb.addEventListener('change', function () { setRemote({ device: pc.device_id, enabled: cb.checked }); });
      box.appendChild(h('label', { class: 'switch sub' + (d.enabled ? '' : ' off') }, cb, h('span', { text: pc.name || pc.computer || pc.device_id })));
    });
    var ul = $('remoteLog');
    clear(ul);
    var rows = d.log || [];
    if (!rows.length) ul.appendChild(h('li', { class: 'when', text: 'Nothing yet.' }));
    rows.forEach(function (r) {
      var what, cls = '';
      if (r.event === 'setting') what = (r.by || 'owner') + ' switched ' + (r.what || '');
      else {
        what = (r.by || '?') + ' → ' + (r.pc || r.device_id || '?') + ': ' + (r.summary || r.action || '');
        if (r.event === 'queued') what += '  (sent)';
        else if (r.event === 'refused') { what += '  — refused: ' + (r.why || ''); cls = 'bad'; }
        else if (r.event === 'result') { what += r.ok ? '  — done' : '  — failed'; cls = r.ok ? 'good' : 'bad'; if (r.result) what += ': ' + r.result; }
      }
      ul.appendChild(h('li', {}, h('span', { class: 'when', text: whenText(r.at) + '  ' }), h('span', { class: cls, text: what })));
    });
  }
  function loadRemote() {
    api('GET', '/api/remote?limit=200').then(showRemote, function (e) { remoteMsg(e.message, 'err'); });
  }
  function setRemote(body) {
    remoteMsg('Saving...');
    api('POST', '/api/remote/settings', body).then(function (d) {
      showRemote(d);
      remoteMsg('Saved. Computers follow it within 15 s.', 'ok');
    }, function (e) { remoteMsg(e.message, 'err'); loadRemote(); });
  }
  $('remoteAll').addEventListener('change', function () {
    var on = $('remoteAll').checked;
    if (!on || window.confirm('Allow Claude in this app to reach your computers again?')) setRemote({ enabled: on });
    else $('remoteAll').checked = false;
  });
  $('remoteLogBox').addEventListener('toggle', function () { if ($('remoteLogBox').open) loadRemote(); });
  Array.prototype.forEach.call(document.querySelectorAll('[data-load]'), function (b) {
    b.addEventListener('click', function () {
      var env = b.dataset.load;
      var tok = $(env + 'Token').value.trim();
      b.disabled = true;
      setMsg('Loading ' + env + ' accounts...');
      var first = tok ? api('POST', '/api/simple/settings', (function () { var o = { app: 'reverse-trading' }; o[env + '_token'] = tok; return o; })())
        : Promise.resolve(null);
      first.then(function () { return api('GET', '/api/simple/accounts?app=reverse-trading&env=' + env); })
        .then(function (r) {
          var sel = $(env + 'Account');
          fillAccounts(sel, sel.value, r.accounts || []);
          sel.dataset.loaded = '1';
          if (tok) { $(env + 'Token').value = ''; $(env + 'Token').placeholder = 'saved — paste a new token to replace it'; }
          setMsg('Found ' + (r.accounts || []).length + ' ' + env + ' account(s). Pick one and press Save.', 'ok');
        }, function (e) { setMsg(e.message, 'err'); })
        .then(function () { b.disabled = false; });
    });
  });
  $('saveRt').addEventListener('click', function () {
    var body = { app: 'reverse-trading', live_account: $('liveAccount').value, practice_account: $('practiceAccount').value };
    var lt = $('liveToken').value.trim(), pt = $('practiceToken').value.trim();
    if (lt) body.live_token = lt;
    if (pt) body.practice_token = pt;
    var b = $('saveRt');
    b.disabled = true;
    setMsg('Saving...');
    api('POST', '/api/simple/settings', body).then(function (d) {
      var rt = (d.apps || [])[0];
      if (rt) showRt(rt);
      setMsg('Saved. Reverse Trading uses it right away.', 'ok');
    }, function (e) { setMsg(e.message, 'err'); }).then(function () { b.disabled = false; });
  });

  // ------------------------------------------------------------------ start
  $('claudeBtn').addEventListener('click', function () { openPageTab('claude'); });
  $('settingsBtn').addEventListener('click', function () { openPageTab('settings'); });

  renderTabs();
  if (!HOST) activate(tab(savedActive) && tab(savedActive).kind !== 'app' ? savedActive : 'home');
  else showView((tab(savedActive) || {}).kind === 'claude' || (tab(savedActive) || {}).kind === 'settings' ? tab(savedActive).kind : 'home');
  refreshHome();
  (function loop() {
    setTimeout(function () { if (S.active === 'home' || S.hidden === false) refreshHome(); loop(); }, S.hidden ? 15000 : 3000);
  })();
  post({ cmd: 'hello', page: 'homecloud', api: 1 });
})();
