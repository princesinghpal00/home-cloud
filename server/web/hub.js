/* Home Cloud dashboard (U6). Plain JavaScript, no external assets.
   Rules: every text that comes from the server is shown with textContent (never as HTML); every POST sends
   "X-HUB: 1"; polls /api/overview and /api/chat?since= every 3 s. */
(function () {
  'use strict';

  var POLL_MS = 3000;
  var CHUNK = 4 * 1024 * 1024;              // spec 7: raw upload body <= 4 MB
  var MAX_DOWNLOAD = 100 * 1024 * 1024;     // spec 7: downloads are capped at 100 MB
  var TABS = ['home', 'computers', 'apps', 'files', 'chat', 'activity', 'storage'];
  var GLYPH = {idle: '✓', syncing: '↻', error: '✕', needs_you: '!', unknown: '…'};
  var STATE_LABEL = {idle: 'All synced', syncing: 'Syncing', error: 'Problem', needs_you: 'Needs you',
    offline: 'Offline', paused: 'Paused'};

  // ---- small helpers ------------------------------------------------------------------------------------------
  function $(id) { return document.getElementById(id); }

  function append(el, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) { c.forEach(function (x) { append(el, x); }); return; }
    if (c instanceof Node) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }

  // h('div', {class: 'x', text: 'shown as text', onclick: fn}, child, ...): builds DOM, never parses HTML
  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') el.className = v;
        else if (k === 'text') el.textContent = String(v);
        else if (k.slice(0, 2) === 'on' && typeof v === 'function') el.addEventListener(k.slice(2), v);
        else if (k === 'hidden' || k === 'disabled' || k === 'checked' || k === 'readOnly') el[k] = !!v;
        else el.setAttribute(k, v === true ? '' : String(v));
      });
    }
    for (var i = 2; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }

  function setText(el, s) { s = s === null || s === undefined ? '' : String(s); if (el.textContent !== s) el.textContent = s; }
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }
  function num(v) { return typeof v === 'number' && isFinite(v) ? v : null; }
  function plural(n, w) { n = n || 0; return n + ' ' + (n === 1 ? w : (w === 'copy' ? 'copies' : w + 's')); }
  function enc(s) { return encodeURIComponent(s); }
  function qs(o) {
    return Object.keys(o).filter(function (k) { return o[k] !== undefined && o[k] !== null; })
      .map(function (k) { return enc(k) + '=' + enc(o[k]); }).join('&');
  }
  function sig(x) { try { return JSON.stringify(x); } catch (e) { return String(Math.random()); } }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function fmtBytes(n) {
    n = Number(n) || 0;
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0;
    while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    if (i === 0) return Math.round(n) + ' B';
    return (n >= 10 ? Math.round(n) : Math.round(n * 10) / 10) + ' ' + u[i];
  }
  function fmtDur(s) {
    s = Math.max(0, Math.round(Number(s) || 0));
    if (s < 60) return s + ' s';
    if (s < 3600) { var m = Math.floor(s / 60), r = s % 60; return m + ' min' + (m < 10 && r ? ' ' + r + ' s' : ''); }
    if (s < 86400) { var hh = Math.floor(s / 3600), mm = Math.round((s % 3600) / 60); return hh + ' h' + (mm ? ' ' + mm + ' min' : ''); }
    return Math.round(s / 86400) + ' days';
  }
  function nowS() { return Date.now() / 1000; }
  function ago(t) {
    if (!t) return 'never';
    var s = nowS() - t;
    if (s < 15) return 'just now';
    return fmtDur(s) + ' ago';
  }
  function fmtTime(t) {
    if (!t) return '';
    var d = new Date(t * 1000), today = new Date();
    var hm = d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
    if (d.toDateString() === today.toDateString()) return hm;
    return d.toLocaleDateString([], {month: 'short', day: 'numeric'}) + ' ' + hm;
  }

  // ---- HTTP ---------------------------------------------------------------------------------------------------
  // api('GET'|'POST', url, body) -> {ok, status, data, error}. Every POST sends X-HUB: 1.
  // A text/plain answer (the deployer's GET /api/apps/<id>/log) arrives as data = {text: <body>}.
  function api(method, url, body) {
    var init = {method: method, cache: 'no-store', credentials: 'same-origin', headers: {}};
    if (method === 'POST') {
      init.headers['X-HUB'] = '1';
      if (body instanceof ArrayBuffer || body instanceof Blob) {
        init.body = body;
        init.headers['Content-Type'] = 'application/octet-stream';
      } else {
        init.body = JSON.stringify(body || {});
        init.headers['Content-Type'] = 'application/json';
      }
    }
    return fetch(url, init).then(function (res) {
      var ct = res.headers.get('Content-Type') || '';
      var p = ct.indexOf('json') >= 0 ? res.json().catch(function () { return null; })
        : (res.ok && ct.indexOf('text/plain') === 0 ? res.text().then(function (t) { return {text: t}; }, function () { return null; })
          : Promise.resolve(null));
      return p.then(function (data) {
        var err = res.ok ? '' : ((data && data.error) || ('The server answered ' + res.status));
        return {ok: res.ok, status: res.status, data: data, error: String(err)};
      });
    }, function (e) {
      return {ok: false, status: 0, data: null, error: 'The server did not answer (' + ((e && e.message) || 'network error') + ')'};
    });
  }

  // ---- toasts, modal, pop-up ----------------------------------------------------------------------------------
  function toast(text, bad) {
    var t = h('div', {class: 'toast' + (bad ? ' bad' : ''), text: text, role: bad ? 'alert' : 'status'});
    $('toasts').appendChild(t);
    setTimeout(function () { t.remove(); }, bad ? 7000 : 3500);
  }

  var modalResolve = null;
  // modal({title, text, ok, cancel, danger, input: {value, placeholder}, extra: Node, noCancel}) -> Promise
  // resolves true / the input text when OK, null when cancelled
  function modal(o) {
    if (modalResolve) modalResolve(null);
    setText($('modal-title'), o.title || 'Home Cloud');
    setText($('modal-text'), o.text || '');
    var extra = $('modal-extra');
    clear(extra);
    var input = null;
    if (o.input) {
      input = h('input', {type: 'text', maxlength: '255', spellcheck: 'false', placeholder: o.input.placeholder || '',
        'aria-label': o.title || 'value'});
      input.value = o.input.value || '';
      extra.appendChild(input);
    }
    if (o.extra) extra.appendChild(o.extra);
    var ok = $('modal-ok'), cancel = $('modal-cancel');
    setText(ok, o.ok || 'OK');
    ok.className = o.danger ? 'danger' : 'primary';
    setText(cancel, o.cancel || 'Cancel');
    cancel.hidden = !!o.noCancel;
    $('modal').hidden = false;
    setTimeout(function () { (input || ok).focus(); }, 30);
    return new Promise(function (resolve) {
      modalResolve = function (v) {
        modalResolve = null;
        $('modal').hidden = true;
        resolve(v);
      };
      ok.onclick = function () { modalResolve(input ? input.value : true); };
      cancel.onclick = function () { modalResolve(null); };
      if (input) input.onkeydown = function (e) { if (e.key === 'Enter') { e.preventDefault(); ok.click(); } };
    });
  }
  function confirmBox(title, text, okText, danger) { return modal({title: title, text: text, ok: okText || 'OK', danger: danger}); }
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && modalResolve) modalResolve(null);
  });
  $('modal').addEventListener('click', function (e) { if (e.target === $('modal') && modalResolve) modalResolve(null); });

  // POST an action and report the result; returns the api result
  function post(url, body, okText) {
    return api('POST', url, body).then(function (r) {
      if (r.ok) { if (okText) toast(okText); }
      else if (r.status === 404 && /not found/i.test(r.error)) toast('That function is not installed on this hub yet.', true);
      else toast(r.error, true);
      if (r.ok) pollOverviewSoon();
      return r;
    });
  }

  // ---- progress bars ------------------------------------------------------------------------------------------
  function setBar(fill, pct, state) {
    var p = num(pct);
    p = p === null ? 0 : Math.max(0, Math.min(100, p));
    var w = p.toFixed(1) + '%';
    if (fill.style.width !== w) fill.style.width = w;
    fill.classList.toggle('done', state === 'done');
    fill.classList.toggle('active', state === 'active');
    var bar = fill.parentNode;
    if (bar && bar.getAttribute('role') === 'progressbar') bar.setAttribute('aria-valuenow', String(Math.round(p)));
  }
  // "12 files, 38 MB left, 72%, ~15 s"
  function progressText(items, bytes, pct, eta, opts) {
    opts = opts || {};
    var bits = [];
    if (items !== null) bits.push(plural(items, 'file'));
    if (bytes !== null) bits.push(fmtBytes(bytes) + ' left');
    var p = num(pct);
    if (p !== null && !opts.noPct) bits.push(Math.floor(p) + '%');
    if (opts.waiting) bits.push(opts.waiting);
    else if (num(eta) !== null) bits.push('~' + fmtDur(eta));
    else if (!opts.noEta) bits.push('estimating time left...');
    return bits.join(', ');
  }

  // ---- tabs ---------------------------------------------------------------------------------------------------
  var tabHooks = {};
  function currentTab() { var t = location.hash.replace(/^#/, ''); return TABS.indexOf(t) >= 0 ? t : 'home'; }
  function showTab() {
    var t = currentTab();
    TABS.forEach(function (n) { $('tab-' + n).hidden = n !== t; });
    Array.prototype.forEach.call(document.querySelectorAll('.tabs a'), function (a) {
      var on = a.getAttribute('data-tab') === t;
      a.classList.toggle('active', on);
      a.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if (t === 'chat') hidePopup();
    if (tabHooks[t]) tabHooks[t]();
    renderAll();
  }
  function goTab(t) { if (location.hash !== '#' + t) location.hash = '#' + t; else showTab(); }
  window.addEventListener('hashchange', showTab);

  // ---- overview polling ---------------------------------------------------------------------------------------
  var ov = null, ovOkAt = 0, ovErr = '', pollTimer = null, ovBusy = false;

  function pollOverview() {
    if (ovBusy) return Promise.resolve();
    ovBusy = true;
    return api('GET', '/api/overview').then(function (r) {
      ovBusy = false;
      if (r.ok && r.data) { ov = r.data; ovOkAt = Date.now(); ovErr = ''; }
      else ovErr = r.error || 'no answer';
      renderAll();
    });
  }
  function pollLoop() {
    pollOverview().then(function () { pollTimer = setTimeout(pollLoop, POLL_MS); });
  }
  function pollOverviewSoon() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(pollLoop, 300);
  }

  function renderAll() {
    renderConn();
    if (!ov) return;
    renderIndicator();
    renderTotal(ov.upload_total);
    renderBanners(ov.alarms || []);
    renderTitle();
    var t = currentTab();
    if (t === 'home') {
      renderNeeds(ov.needs_you || []);
      renderDevices($('home-devices'), ov.devices || [], false);
      renderNotes(ov.notes || []);
    } else if (t === 'computers') {
      renderDevices($('comp-devices'), ov.devices || [], true);
      renderPending(ov.pending_devices || []);
      initAddDefaults();
    } else if (t === 'apps') {
      renderApps(ov.apps || []);
    }
  }

  function renderConn() {
    var c = $('conn');
    var stale = ovErr && (!ovOkAt || Date.now() - ovOkAt > 10000);
    c.hidden = !stale;
    if (stale) setText(c, 'Not connected to the server - retrying' + (ovOkAt ? ' (last answer ' + ago(ovOkAt / 1000) + ')' : ''));
    if (stale && !ov) {
      $('indicator').className = 'indicator st-unknown';
      setText($('ind-glyph'), GLYPH.unknown);
      setText($('ind-text'), "Can't reach Home Cloud on the server");
      setText($('ind-detail'), ovErr);
    }
  }

  function renderIndicator() {
    var ind = ov.indicator || {};
    var st = ind.state || 'unknown';
    var stale = ovErr && Date.now() - ovOkAt > 10000;
    $('indicator').className = 'indicator st-' + (stale ? 'unknown' : st);
    setText($('ind-glyph'), stale ? GLYPH.unknown : (GLYPH[st] || GLYPH.unknown));
    setText($('ind-text'), ind.text || STATE_LABEL[st] || '');
    var detail = ind.detail || '';
    if (ind.since && st !== 'idle') detail = (detail ? detail + ' - ' : '') + 'since ' + fmtTime(ind.since);
    setText($('ind-detail'), detail);
    var doc = ov.doctor || {};
    var dEl = $('ind-doctor');
    dEl.hidden = !doc.running;
    if (doc.running) setText(dEl, 'Claude is looking into it' + (doc.issue ? ': ' + doc.issue : '') + (doc.since ? ' (since ' + fmtTime(doc.since) + ')' : ''));
  }

  function renderTotal(t) {
    var box = $('upload-total');
    if (!t || !t.active) { box.hidden = true; return; }
    box.hidden = false;
    var pct = num(t.batch_pct) !== null ? t.batch_pct : t.pct;
    // every PC that still has something to send is offline: say so instead of "estimating time left..." forever
    var waiting = (t.waiting_for && t.waiting_for.length) ? 'waiting for ' + t.waiting_for.join(', ') + ' to come online' : '';
    setBar($('total-fill'), pct, waiting ? '' : 'active');
    setText($('total-text'), progressText(t.items, t.bytes, pct, t.eta_s, {waiting: waiting}));
    var sub = (t.devices && t.devices.length ? 'From ' + t.devices.join(', ') : '');
    if (num(t.rate_bps)) sub += (sub ? ' - ' : '') + fmtBytes(t.rate_bps) + '/s';
    setText($('total-sub'), sub);
  }

  function renderBanners(alarms) {
    var box = $('banners');
    var s = sig(alarms);
    if (box._sig === s) return;
    box._sig = s;
    clear(box);
    alarms.forEach(function (a) {
      box.appendChild(h('div', {class: 'banner ' + (a.level === 'red' ? 'red' : 'amber'), role: a.level === 'red' ? 'alert' : 'status'},
        h('strong', {text: a.level === 'red' ? 'Alarm: ' : 'Warning: '}), a.text || a.key,
        a.since ? h('span', {class: 'muted small', text: ' (since ' + fmtTime(a.since) + ')'}) : null));
    });
  }

  var openQuestions = 0;
  function renderTitle() {
    var n = chatAvailable ? openQuestions : ((ov && ov.chat && ov.chat.open_questions) || 0);
    var title = (n > 0 ? '(' + n + ') ' : '') + 'Home Cloud';
    if (document.title !== title) document.title = title;
    var b = $('chat-badge');
    b.hidden = !(n > 0);
    setText(b, n > 0 ? String(n) : '');
  }

  // ---- Needs you cards ----------------------------------------------------------------------------------------
  function renderNeeds(cards) {
    var box = $('needs');
    var s = sig(cards);
    if (box._sig === s) return;
    box._sig = s;
    clear(box);
    cards.forEach(function (c) {
      var actions = h('div', {class: 'actions'});
      (c.actions || []).forEach(function (a) {
        if (typeof a.url !== 'string' || a.url.indexOf('/api/') !== 0) return;
        actions.appendChild(h('button', {type: 'button', class: a.style === 'danger' ? 'danger' : (a.style === 'primary' ? 'primary' : ''),
          text: a.label || 'OK', onclick: function (ev) {
            var btn = ev.currentTarget;
            var go = a.confirm ? confirmBox(c.title || 'Home Cloud', a.confirm, a.label, a.style === 'danger') : Promise.resolve(true);
            go.then(function (yes) {
              if (!yes) return;
              btn.disabled = true;
              post(a.url, a.body || {}, 'Done').then(function () { btn.disabled = false; });
            });
          }}));
      });
      if (c.link && c.link.tab) {
        actions.appendChild(h('button', {type: 'button', text: c.link.label || 'Open', onclick: function () { openLink(c.link); }}));
      }
      box.appendChild(h('div', {class: 'card' + (c.level === 'red' ? ' red' : ''), role: 'group'},
        h('div', {class: 'card-title', text: c.title || 'Home Cloud needs you'}),
        c.text ? h('div', {class: 'card-text', text: c.text}) : null,
        actions.childNodes.length ? actions : null));
    });
  }
  function openLink(link) {
    if (link.tab === 'files') {
      if (link.root) { F.root = String(link.root); F.path = String(link.path || ''); F.loadedKey = ''; }
    }
    goTab(TABS.indexOf(link.tab) >= 0 ? link.tab : 'home');
  }

  function renderNotes(notes) {
    var box = $('home-notes');
    var s = sig(notes);
    if (box._sig === s) return;
    box._sig = s;
    clear(box);
    notes.slice(0, 5).forEach(function (n) { box.appendChild(h('div', {text: fmtTime(n.at) + ' - ' + n.text})); });
  }

  // ---- computers (rows are updated in place so the bars animate between polls) ----------------------------------
  function progBlock(dir) {
    var title = h('span', {class: 'prog-title'}), text = h('span', {class: 'prog-text'});
    var fill = h('div', {class: 'fill'});
    var bar = h('div', {class: 'bar' + (dir === 'down' ? ' thin' : ''), role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100'}, fill);
    return {el: h('div', {class: 'prog ' + dir}, h('div', {class: 'prog-label'}, title, text), bar), title: title, text: text, fill: fill, bar: bar};
  }

  function deviceRow(detailed) {
    var r = {};
    r.dot = h('span', {class: 'dot'});
    r.name = h('span', {class: 'dev-name'});
    r.tag = h('span', {class: 'tag'});
    r.seen = h('span', {class: 'dev-seen muted'});
    r.detail = h('div', {class: 'dev-detail'});
    r.up = progBlock('up');
    r.down = progBlock('down');
    r.folders = h('div', {class: 'dev-folders'});
    r.meta = h('div', {class: 'dev-meta muted'});
    r.el = h('div', {class: 'dev'}, h('div', {class: 'dev-head'}, r.dot, r.name, r.tag, r.seen), r.detail, r.up.el, r.down.el, r.folders, r.meta);
    if (detailed) {
      r.more = h('dl', {class: 'dev-more'});
      r.errors = h('ul', {class: 'dev-errors'});
      r.actions = h('div', {class: 'dev-actions actions'});
      r.el.appendChild(r.more);
      r.el.appendChild(r.errors);
      r.el.appendChild(r.actions);
    }
    return r;
  }

  function pick(p, dir) {
    return {items: num(p[dir + '_items']), bytes: num(p[dir + '_bytes']), pct: num(p[dir + '_pct']),
      batch: num(p[dir + '_batch_pct']), eta: num(p[dir + '_eta_s']), rate: num(p[dir + '_rate_bps'])};
  }

  function fillProg(b, title, x, d) {
    setText(b.title, title);
    if (x.items === null && x.bytes === null) {
      setText(b.text, d.online ? 'not known yet' : 'not known while ' + d.name + ' is offline');
      setBar(b.fill, 0, '');
      return;
    }
    var pending = (x.bytes || 0) > 0 || (x.items || 0) > 0;
    if (!pending) {
      setText(b.text, 'Up to date');
      setBar(b.fill, 100, 'done');
      return;
    }
    var pct = x.batch !== null ? x.batch : (x.pct !== null ? x.pct : 0);
    var waiting = (!d.is_server && !d.online) ? 'waiting for ' + d.name + ' to come online' : '';
    setText(b.text, progressText(x.items, x.bytes, pct, x.eta, {waiting: waiting}));
    setBar(b.fill, pct, waiting ? '' : 'active');
  }

  function updateDeviceRow(r, d, detailed) {
    var server = (ov.devices || []).filter(function (x) { return x.is_server; })[0];
    var sname = server ? server.name : 'the server';
    r.dot.className = 'dot st-' + (d.state || 'offline');
    r.dot.title = STATE_LABEL[d.state] || d.state || '';
    setText(r.name, d.name || '?');
    var tag = d.is_server ? 'server' : (d.computer && d.computer.toLowerCase() !== String(d.name).toLowerCase() ? d.computer : '');
    setText(r.tag, tag);
    r.tag.hidden = !tag;
    setText(r.seen, d.is_server ? 'this server' : (d.connected ? 'connected' : (d.last_seen ? 'last seen ' + ago(d.last_seen) : 'not seen yet')));
    setText(r.detail, d.detail || '');
    var p = d.progress || {};
    var view = (!d.is_server && p.source === 'server') ? ' (server view)' : '';
    if (d.is_server) {
      fillProg(r.up, 'Receiving from computers', pick(p, 'download'), d);
      fillProg(r.down, 'Sending to computers', pick(p, 'upload'), d);
    } else {
      fillProg(r.up, 'Upload to ' + sname + view, pick(p, 'upload'), d);
      fillProg(r.down, 'Download from ' + sname + view, pick(p, 'download'), d);
    }
    var fs = sig(d.folders);
    if (r.folders._sig !== fs) {
      r.folders._sig = fs;
      clear(r.folders);
      (d.folders || []).forEach(function (f) {
        var bits = [(f.label || f.id) + ':'];
        if (num(f.completion_pct) !== null) bits.push(Math.floor(f.completion_pct) + '%');
        else if (f.state) bits.push(f.state);
        if (f.need_bytes) bits.push(fmtBytes(f.need_bytes) + ' left');
        var u = f.upload || {};
        if (!d.is_server && num(u.need_bytes)) bits.push('↑ ' + fmtBytes(u.need_bytes) + ' to upload');
        if (f.state && f.state !== 'idle' && num(f.completion_pct) !== null) bits.push('(' + f.state + ')');
        r.folders.appendChild(h('span', {text: bits.join(' ')}));
      });
    }
    var meta;
    if (d.is_server) meta = 'Home Cloud ' + (ov.version || '') + (d.syncthing_version ? ' - Syncthing ' + d.syncthing_version : '');
    else if (d.agent) meta = 'Agent ' + (d.agent.version || '?') + (num(d.agent.report_age_s) !== null ? ' - last report ' + fmtDur(d.agent.report_age_s) + ' ago' : '');
    else meta = 'No report from the Home Cloud agent yet';
    setText(r.meta, meta);
    if (!detailed) return;
    var more = [];
    if (d.device_id) more.push(['Device ID', d.device_id]);
    if (d.computer) more.push(['Computer', d.computer]);
    if (d.address) more.push(['Address', d.address]);
    if (d.client_version) more.push(['Sync program', d.client_version]);
    if (d.paired_at) more.push(['Joined', typeof d.paired_at === 'number' ? fmtTime(d.paired_at) : String(d.paired_at)]);
    if (!d.is_server && (d.in_bytes || d.out_bytes)) more.push(['Data', fmtBytes(d.in_bytes) + ' received, ' + fmtBytes(d.out_bytes) + ' sent']);
    var a = d.agent || {};
    if (a.disk_free_gb && typeof a.disk_free_gb === 'object') {
      var disks = Object.keys(a.disk_free_gb).map(function (k) { return k + ' ' + a.disk_free_gb[k] + ' GB free'; });
      if (disks.length) more.push(['Disk', disks.join(', ')]);
    }
    if (!d.is_server && a.state) more.push(['Agent says', (STATE_LABEL[a.state] || a.state) + (a.since ? ' since ' + fmtTime(a.since) : '')]);
    if (d.is_server && ov.storage && num(ov.storage.disk_free_gb) !== null) more.push(['Disk', ov.storage.disk_free_gb + ' GB free']);
    var ms = sig(more);
    if (r.more._sig !== ms) {
      r.more._sig = ms;
      clear(r.more);
      more.forEach(function (kv) { r.more.appendChild(h('dt', {text: kv[0]})); r.more.appendChild(h('dd', {text: kv[1]})); });
    }
    var errs = (a.errors || []).slice(0, 10);
    var es = sig(errs);
    if (r.errors._sig !== es) {
      r.errors._sig = es;
      clear(r.errors);
      errs.forEach(function (e) { r.errors.appendChild(h('li', {text: e})); });
    }
    if (!r.actions.childNodes.length && !d.is_server && d.device_id) {
      r.actions.appendChild(h('button', {type: 'button', class: 'danger small', text: 'Remove', onclick: function () { removeDevice(r._dev); }}));
    }
    r._dev = d;
  }

  function renderDevices(container, devices, detailed) {
    if (!container._rows) container._rows = new Map();
    var rows = container._rows, seen = {};
    if (devices.length && container._empty) { container._empty.remove(); container._empty = null; }
    devices.forEach(function (d, i) {
      var key = d.device_id || ('server-' + d.name);
      var r = rows.get(key);
      if (!r) { r = deviceRow(detailed); rows.set(key, r); }
      updateDeviceRow(r, d, detailed);
      seen[key] = true;
      if (container.children[i] !== r.el) container.insertBefore(r.el, container.children[i] || null);
    });
    rows.forEach(function (r, k) { if (!seen[k]) { r.el.remove(); rows.delete(k); } });
    if (!devices.length && !container._empty) {
      container._empty = h('div', {class: 'muted', text: 'No computers yet.'});
      container.appendChild(container._empty);
    }
  }

  function removeDevice(d) {
    if (!d) return;
    confirmBox('Remove ' + d.name + '?', 'Remove ' + d.name + ' from Home Cloud? It stops syncing with the server. ' +
      'The files on that computer stay where they are.', 'Remove', true).then(function (yes) {
      if (!yes) return;
      post('/api/devices/' + enc(d.device_id) + '/remove', {}, d.name + ' was removed');
    });
  }

  function renderPending(list) {
    var box = $('pending-box');
    var s = sig(list);
    if (box._sig === s) return;
    box._sig = s;
    clear(box);
    if (!list.length) return;
    var panel = h('div', {class: 'panel'}, h('h3', {text: 'Unknown computers that tried to connect'}),
      h('p', {class: 'muted small', text: 'They are never accepted. Add computers only with [Add a computer].'}));
    list.forEach(function (p) {
      panel.appendChild(h('div', {class: 'vrow'},
        h('span', {text: (p.name || 'unnamed') + ' - ' + p.device_id + (p.address ? ' (' + p.address + ')' : '')}),
        h('button', {type: 'button', class: 'small', text: 'Ignore', onclick: function () {
          post('/api/pending/ignore', {device_id: p.device_id}, 'Ignored');
        }})));
    });
    box.appendChild(panel);
  }

  // ---- Add a computer (H2 / H8) -------------------------------------------------------------------------------
  var addAppsTouched = false;
  function initAddDefaults() {
    if (addAppsTouched || !ov) return;
    var hasApps = (ov.devices || []).some(function (d) {
      return !d.is_server && (d.folders || []).some(function (f) { return f.id === 'apps'; });
    });
    $('add-apps').checked = !hasApps;
    $('add-path-row').hidden = !$('add-apps').checked;
  }
  $('add-apps').addEventListener('change', function () {
    addAppsTouched = true;
    $('add-path-row').hidden = !$('add-apps').checked;
  });
  $('add-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var files = $('add-files').checked, apps = $('add-apps').checked;
    var err = $('add-error');
    err.hidden = true;
    if (!files && !apps) { setText(err, 'Tick Files, Apps or both.'); err.hidden = false; return; }
    var btn = $('add-submit');
    btn.disabled = true;
    api('POST', '/api/join/new-code', {files: files, apps: apps, apps_path: apps ? $('add-path').value.trim() : ''}).then(function (r) {
      btn.disabled = false;
      if (!r.ok || !r.data || typeof r.data.line !== 'string') {
        setText(err, r.status === 404 ? 'Adding computers is not installed on this hub yet.' : (r.error || 'No join line came back.'));
        err.hidden = false;
        $('add-result').hidden = true;
        return;
      }
      $('add-line').value = r.data.line;
      var exp = num(r.data.expires_at);
      setText($('add-valid'), 'Valid 30 minutes, once' + (exp ? ' (until ' + fmtTime(exp) + ').' : '.'));
      $('add-result').hidden = false;
      $('add-line').focus();
      $('add-line').select();
    });
  });
  $('add-copy').addEventListener('click', function () {
    var input = $('add-line');
    var done = function () { toast('Copied. Paste it into PowerShell on the new computer.'); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(input.value).then(done, function () { legacyCopy(input) ? done() : toast('Select the line and copy it by hand.', true); });
    } else if (legacyCopy(input)) done();
    else toast('Select the line and copy it by hand.', true);
  });
  function legacyCopy(input) {
    input.focus();
    input.select();
    input.setSelectionRange(0, input.value.length);
    try { return document.execCommand('copy'); } catch (e) { return false; }
  }

  // ---- Apps (spec 7 Apps; U5 routes) --------------------------------------------------------------------------
  function appUrl(a) {
    var host = location.hostname;
    var local = host === '127.0.0.1' || host === 'localhost' || host === '[::1]' || host === '::1';
    var port = local ? a.port : a.tailnet_port;
    if (typeof port !== 'number' || port % 1 !== 0 || port <= 0 || port > 65535) return null;
    if (host.indexOf(':') >= 0 && host.charAt(0) !== '[') host = '[' + host + ']';
    return 'http://' + host + (port === 80 ? '' : ':' + port) + '/';
  }

  function appAction(a, verb, body, question, danger) {
    var name = a.name || a.id;
    var go = question ? confirmBox(name, question, 'Yes', danger) : Promise.resolve(true);
    return go.then(function (yes) {
      if (!yes) return null;
      return post('/api/apps/' + enc(a.id) + '/' + verb, body || {}, name + ': ' + verb + ' requested');
    });
  }

  function appSummary(a) {
    var url = appUrl(a);
    var state = String(a.state || 'unknown');
    var head = h('div', {class: 'app-head'},
      h('span', {class: 'app-name', text: a.name || a.id}),
      h('span', {class: 'state ' + state.replace(/[^a-z_]/g, ''), text: state.replace(/_/g, ' ')}),
      a.trades ? h('span', {class: 'tag', text: 'trades'}) : null,
      a.held ? h('span', {class: 'tag', text: 'held'}) : null);
    var lines = [];
    if (a.reason) lines.push(h('div', {class: 'app-line', text: a.reason}));
    var info = [];
    if (a.port) info.push('port ' + a.port);
    if (a.mode) info.push('updates: ' + a.mode);
    if (a.release) info.push('release ' + a.release);
    if (a.health && a.health.engine && typeof a.health.engine === 'object' && 'is_engine' in a.health.engine) {
      info.push(a.health.engine.is_engine ? 'trading engine: this server' : 'trading engine: NOT active');
    }
    if (info.length) lines.push(h('div', {class: 'app-line', text: info.join(' - ')}));
    var ld = a.last_deploy;
    if (ld && typeof ld === 'object') {
      lines.push(h('div', {class: 'app-line', text: 'Last deploy: ' + (ld.result || '?') +
        (ld.changed !== undefined ? ', ' + ld.changed + ' changed' : '') + (ld.tests ? ', tests ' + ld.tests : '')}));
    }
    var acts = h('div', {class: 'actions'});
    if (url) acts.appendChild(h('a', {href: url, target: '_blank', rel: 'noopener noreferrer', class: 'linkish', text: 'Open'}));
    var warn = a.trades ? ' This app trades real money: it restarts only after all checks pass and never while an order is being sent.' : '';
    acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Deploy now', onclick: function () {
      appAction(a, 'deploy', {approve: true}, 'Deploy the newest version of ' + (a.name || a.id) + ' now? It goes through all the checks first.' + warn, false);
    }}));
    if (a.held) acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Resume', onclick: function () { appAction(a, 'resume'); }}));
    else acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Hold', onclick: function () {
      appAction(a, 'hold', {}, 'Hold automatic updates of ' + (a.name || a.id) + '?');
    }}));
    acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Rollback', onclick: function () {
      appAction(a, 'rollback', {}, 'Go back to the previous version of ' + (a.name || a.id) + '?' + warn, true);
    }}));
    var sel = h('select', {'aria-label': 'Update mode', class: 'small'});
    ['auto', 'ask', 'off'].forEach(function (m) {
      var o = h('option', {value: m, text: m === 'auto' ? 'Auto' : (m === 'ask' ? 'Ask' : 'Off')});
      if (a.mode === m) o.selected = true;
      sel.appendChild(o);
    });
    sel.addEventListener('change', function () {
      var m = sel.value;
      var q = m === 'auto' && a.trades ? 'Let ' + (a.name || a.id) + ' update automatically?' + warn : null;
      var p = appAction(a, 'mode', {mode: m}, q, false);
      p.then(function (r) { if (!r || !r.ok) sel.value = a.mode || 'ask'; });
    });
    acts.appendChild(sel);
    if (state === 'retired') acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Restore', onclick: function () {
      appAction(a, 'restore', {}, 'Bring ' + (a.name || a.id) + ' back?');
    }}));
    else if (a.kind !== 'legacy' && !a.protected) acts.appendChild(h('button', {type: 'button', class: 'small danger', text: 'Retire', onclick: function () {
      appAction(a, 'retire', {}, 'Stop ' + (a.name || a.id) + ' and move it to the retired folder? Its data is kept.', true);
    }}));
    if (state === 'needs_manifest') acts.appendChild(h('button', {type: 'button', class: 'small', text: 'Use suggested manifest', onclick: function () {
      appAction(a, 'use-suggested');
    }}));
    if (a.trades && a.kind !== 'legacy') acts.appendChild(h('button', {type: 'button', class: 'small danger', text: 'Allow this app to trade', onclick: function () {
      appAction(a, 'allow-trading', {}, 'Allow ' + (a.name || a.id) + ' to place real orders from this server? Only do this for an app you trust.', true);
    }}));
    return [head, lines, acts];
  }

  function renderApps(apps) {
    var box = $('apps-list');
    if (!box._rows) box._rows = new Map();
    var rows = box._rows, seen = {};
    if (apps.length && box._empty) { box._empty.remove(); box._empty = null; }
    apps.forEach(function (a, i) {
      var r = rows.get(a.id);
      if (!r) {
        r = {summary: h('div'), details: h('div', {class: 'app-details', hidden: true}), open: false};
        r.toggle = h('button', {type: 'button', class: 'linkish small', text: 'Details', onclick: function () {
          r.open = !r.open;
          r.details.hidden = !r.open;
          setText(r.toggle, r.open ? 'Hide details' : 'Details');
          if (r.open) loadAppDetails(r._app, r.details);
        }});
        r.el = h('div', {class: 'app'}, r.summary, r.toggle, r.details);
        rows.set(a.id, r);
      }
      r._app = a;
      var s = sig(a);
      if (r._sig !== s) { r._sig = s; clear(r.summary); append(r.summary, appSummary(a)); }
      seen[a.id] = true;
      if (box.children[i] !== r.el) box.insertBefore(r.el, box.children[i] || null);
    });
    rows.forEach(function (r, k) { if (!seen[k]) { r.el.remove(); rows.delete(k); } });
    if (!apps.length && !box._empty) { box._empty = h('div', {class: 'muted', text: 'No apps yet.'}); box.appendChild(box._empty); }
  }

  function loadAppDetails(a, box) {
    clear(box);
    box.appendChild(h('div', {class: 'muted small', text: 'Loading...'}));
    Promise.all([api('GET', '/api/deploys?' + qs({app: a.id})),
      api('GET', '/api/apps/' + enc(a.id) + '/log?which=deploy'),
      api('GET', '/api/apps/' + enc(a.id) + '/log?which=app')]).then(function (rs) {
      clear(box);
      var d = rs[0];
      if (d.ok && d.data) {
        var list = Array.isArray(d.data) ? d.data : (d.data.deploys || []);
        if (list.length) {
          var t = h('table', null, h('tr', null, h('th', {text: 'When'}), h('th', {text: 'Result'}), h('th', {text: 'Steps'}), h('th', {text: 'Note'})));
          list.slice(0, 10).forEach(function (x) {
            var steps = (x.steps || []).map(function (s) { return s.name + (s.ok ? ' ok' : ' FAILED') + (num(s.s) !== null ? ' ' + s.s + ' s' : ''); }).join(', ');
            t.appendChild(h('tr', null, h('td', {text: fmtTime(x.at)}), h('td', {class: 'res-' + String(x.result || ''), text: x.result || ''}),
              h('td', {text: steps}), h('td', {text: x.error || (x.changed ? plural(x.changed.length, 'file') + ' changed' : '')})));
          });
          box.appendChild(h('h3', {text: 'Last deploys'}));
          box.appendChild(t);
        }
      }
      [[rs[1], 'Deploy log'], [rs[2], 'App log (last lines)']].forEach(function (x) {
        var r = x[0];
        if (!r.ok || !r.data) return;
        var text = typeof r.data.text === 'string' ? r.data.text : (Array.isArray(r.data.lines) ? r.data.lines.join('\n') : '');
        if (!text) return;
        box.appendChild(h('h3', {text: x[1]}));
        box.appendChild(h('pre', {text: text}));
      });
      if (!box.childNodes.length) box.appendChild(h('div', {class: 'muted small', text: 'No details from the deployer yet.'}));
    });
  }

  function loadEngine() {
    api('GET', '/api/engine').then(function (r) {
      var box = $('engine');
      clear(box);
      box.appendChild(h('h3', {text: 'Trading engine'}));
      if (!r.ok || !r.data) { box.appendChild(h('div', {class: 'muted', text: r.error})); return; }
      var m = r.data.marker || {};
      box.appendChild(h('div', {class: m.ok && m.enabled ? 'ok-text' : 'error',
        text: m.ok ? (m.enabled ? 'This server is the only computer that places orders.' : 'Standby: no orders are placed. ' + (m.standby_reason || m.why || ''))
          : 'Engine marker problem: ' + (m.why || 'unknown') + '. No orders are placed until it is fixed.'}));
      var apps = r.data.apps || [];
      if (apps.length) {
        var t = h('table', null, h('tr', null, h('th', {text: 'App'}), h('th', {text: 'Answers'}), h('th', {text: 'Engine'}), h('th', {text: 'In flight / unsure'})));
        apps.forEach(function (a) {
          var e = a.engine;
          t.appendChild(h('tr', null, h('td', {text: a.name}), h('td', {text: a.ok ? 'yes' : (a.checked_at ? 'no' : 'not checked yet')}),
            h('td', {text: e ? (e.is_engine ? 'engine' : 'not engine') + (e.mode ? ' (' + e.mode + ')' : '') : 'no engine info'}),
            h('td', {text: e ? (e.inflight || 0) + ' / ' + (e.unsure || 0) : ''})));
        });
        box.appendChild(t);
      }
    });
  }
  var engineTimer = null;
  tabHooks.apps = function () {
    loadEngine();
    clearInterval(engineTimer);
    engineTimer = setInterval(function () { if (currentTab() === 'apps') loadEngine(); else clearInterval(engineTimer); }, 15000);
  };

  // ---- Files (spec 7) -----------------------------------------------------------------------------------------
  var F = {roots: [], root: 'files', path: '', listing: null, loadedKey: '', side: ''};

  function rootInfo(id) { return F.roots.filter(function (r) { return r.id === id; })[0] || null; }
  function joinPath(a, b) { return a ? (b ? a + '/' + b : a) : (b || ''); }

  tabHooks.files = function () {
    if (!F.roots.length) {
      api('GET', '/api/files/roots').then(function (r) {
        if (!r.ok) { setText($('f-note'), r.error); return; }
        F.roots = r.data.roots || [];
        renderRoots();
        loadList();
      });
    } else if (F.loadedKey !== F.root + '|' + F.path) {
      renderRoots();
      loadList();
    }
  };

  function renderRoots() {
    var box = $('roots');
    clear(box);
    F.roots.forEach(function (r) {
      box.appendChild(h('button', {type: 'button', class: r.id === F.root ? 'active' : '', text: r.label, 'aria-pressed': r.id === F.root ? 'true' : 'false',
        onclick: function () { F.root = r.id; F.path = ''; renderRoots(); loadList(); }}));
    });
    var ri = rootInfo(F.root) || {};
    $('f-mkdir').disabled = !ri.rw;
    $('f-upload').disabled = !ri.rw;
    $('f-upload-dir').disabled = !ri.rw;
    $('f-versions').disabled = !ri.versions_folder;
  }

  function renderCrumbs() {
    var box = $('crumbs');
    clear(box);
    var ri = rootInfo(F.root) || {label: F.root};
    box.appendChild(h('button', {type: 'button', text: ri.label, onclick: function () { F.path = ''; loadList(); }}));
    var parts = F.path ? F.path.split('/') : [];
    parts.forEach(function (p, i) {
      box.appendChild(h('span', {class: 'sep', text: ' / '}));
      var to = parts.slice(0, i + 1).join('/');
      box.appendChild(h('button', {type: 'button', text: p, onclick: function () { F.path = to; loadList(); }}));
    });
    $('f-up').disabled = !F.path;
  }

  function loadList() {
    renderCrumbs();
    var key = F.root + '|' + F.path;
    F.loadedKey = key;
    var list = $('f-list');
    return api('GET', '/api/files/list?' + qs({root: F.root, path: F.path})).then(function (r) {
      if (F.loadedKey !== key) return;
      clear(list);
      if (!r.ok) {
        F.listing = null;
        list.appendChild(h('div', {class: 'fempty error', text: r.error}));
        return;
      }
      F.listing = r.data;
      var ri = rootInfo(F.root) || {};
      setText($('f-note'), ri.rw ? 'Drop files here to upload them to this folder. Deleted items go to the server trash.' :
        'Read-only. Live apps run from here; edit apps in Cloud Apps instead.');
      var es = r.data.entries || [];
      if (!es.length) list.appendChild(h('div', {class: 'fempty', text: 'This folder is empty.'}));
      es.forEach(function (e) { list.appendChild(fileRow(e, ri)); });
      if (r.data.truncated) list.appendChild(h('div', {class: 'fempty', text: 'Only the first ' + es.length + ' items are shown.'}));
    });
  }

  function fileRow(e, ri) {
    var path = joinPath(F.path, e.name);
    var nameEl;
    if (e.link) nameEl = h('span', {class: 'plain', text: e.name + ' (link - not followed)'});
    else if (e.dir) nameEl = h('button', {type: 'button', text: e.name, onclick: function () { F.path = path; loadList(); }});
    else nameEl = h('button', {type: 'button', text: e.name, title: 'Preview ' + e.name, onclick: function () { preview(path, e); }});
    var acts = h('div', {class: 'factions'});
    if (!e.dir && !e.link) {
      if ((e.size || 0) > MAX_DOWNLOAD) acts.appendChild(h('span', {class: 'muted small', title: 'Over 100 MB: use the Cloud folder on your PC', text: 'too big'}));
      else acts.appendChild(h('a', {href: '/api/files/get?' + qs({root: F.root, path: path}), download: e.name, class: 'small',
        text: 'Download', 'aria-label': 'Download ' + e.name}));
    }
    if (ri.rw && !e.link) {
      acts.appendChild(h('button', {type: 'button', class: 'small danger', text: 'Delete', 'aria-label': 'Delete ' + e.name,
        onclick: function () { deleteItem(path, e); }}));
    }
    return h('div', {class: 'frow'},
      h('span', {class: 'ico', 'aria-hidden': 'true', text: e.dir ? '▸' : '•'}),
      h('span', {class: 'fname'}, nameEl, e.partial ? h('span', {class: 'muted small', text: ' (unfinished upload)'}) : null),
      h('span', {class: 'fsize', text: e.dir ? '' : fmtBytes(e.size)}),
      h('span', {class: 'ftime', text: e.mtime ? fmtTime(e.mtime) : ''}),
      acts);
  }

  function deleteItem(path, e) {
    confirmBox('Delete ' + e.name + '?', (e.dir ? 'The folder and everything in it' : 'The file') +
      ' moves to the server trash (you can restore it from Trash). The delete also syncs to your other computers.',
      'Delete', true).then(function (yes) {
      if (!yes) return;
      post('/api/files/delete', {root: F.root, path: path}, e.name + ' moved to the trash').then(function (r) { if (r.ok) loadList(); });
    });
  }

  $('f-up').addEventListener('click', function () {
    var p = F.path.split('/');
    p.pop();
    F.path = p.join('/');
    loadList();
  });
  $('f-refresh').addEventListener('click', function () { loadList(); });
  $('f-mkdir').addEventListener('click', function () {
    modal({title: 'New folder', text: 'Name of the new folder:', ok: 'Create', input: {value: '', placeholder: 'Folder name'}}).then(function (name) {
      if (!name || !name.trim()) return;
      post('/api/files/mkdir', {root: F.root, path: joinPath(F.path, name.trim())}, 'Folder created').then(function (r) { if (r.ok) loadList(); });
    });
  });
  $('f-upload').addEventListener('click', function () { $('f-input').click(); });
  $('f-upload-dir').addEventListener('click', function () { $('f-input-dir').click(); });
  $('f-input').addEventListener('change', function (e) { enqueue(Array.prototype.slice.call(e.target.files || [])); e.target.value = ''; });
  $('f-input-dir').addEventListener('change', function (e) { enqueue(Array.prototype.slice.call(e.target.files || [])); e.target.value = ''; });

  var drop = $('drop');
  ['dragenter', 'dragover'].forEach(function (t) {
    drop.addEventListener(t, function (e) {
      var ri = rootInfo(F.root) || {};
      if (!ri.rw) return;
      e.preventDefault();
      drop.classList.add('over');
    });
  });
  ['dragleave', 'drop'].forEach(function (t) { drop.addEventListener(t, function () { drop.classList.remove('over'); }); });
  drop.addEventListener('drop', function (e) {
    var ri = rootInfo(F.root) || {};
    if (!ri.rw) return;
    e.preventDefault();
    var dt = e.dataTransfer;
    if (!dt) return;
    var files = [], skipped = 0;
    if (dt.items && dt.items.length) {
      Array.prototype.forEach.call(dt.items, function (it) {
        if (it.kind !== 'file') return;
        var en = it.webkitGetAsEntry ? it.webkitGetAsEntry() : null;
        if (en && en.isDirectory) { skipped++; return; }
        var f = it.getAsFile();
        if (f) files.push(f);
      });
    } else {
      files = Array.prototype.slice.call(dt.files || []);
    }
    if (skipped) toast('To upload a folder, use [Upload a folder]. Dropped folders were skipped.', true);
    enqueue(files);
  });

  // preview / versions / trash share one side panel
  function openSide(title) {
    $('f-side').hidden = false;
    setText($('f-side-title'), title);
    var b = $('f-side-body');
    clear(b);
    b.appendChild(h('div', {class: 'muted small', text: 'Loading...'}));
    $('f-side').scrollIntoView({behavior: 'smooth', block: 'nearest'});
    return b;
  }
  $('f-side-close').addEventListener('click', function () { $('f-side').hidden = true; });

  var lastBlobUrl = null;
  function preview(path, e) {
    var body = openSide(e.name);
    var isImg = /\.(png|jpe?g|gif|webp|bmp|ico)$/i.test(e.name);
    var tail = /\.log$/i.test(e.name);
    fetch('/api/files/get?' + qs({root: F.root, path: path, preview: '1', tail: tail ? '1' : '0'}), {cache: 'no-store'}).then(function (res) {
      clear(body);
      if (!res.ok) {
        return res.json().catch(function () { return {}; }).then(function (d) {
          body.appendChild(h('div', {class: 'muted', text: (d && d.error) || ('No preview (' + res.status + ').')}));
        });
      }
      if (isImg) {
        return res.blob().then(function (b) {
          if (lastBlobUrl) URL.revokeObjectURL(lastBlobUrl);
          lastBlobUrl = URL.createObjectURL(b);
          body.appendChild(h('img', {class: 'preview-img', src: lastBlobUrl, alt: e.name}));
        });
      }
      var trunc = res.headers.get('X-Truncated') === '1';
      return res.text().then(function (t) {
        if (trunc) body.appendChild(h('div', {class: 'muted small', text: tail ? 'Showing the end of the file only.' : 'Showing the start of the file only.'}));
        body.appendChild(h('pre', {text: t}));
      });
    }).catch(function () { clear(body); body.appendChild(h('div', {class: 'error', text: 'The server did not answer.'})); });
  }

  $('f-versions').addEventListener('click', function () {
    var ri = rootInfo(F.root) || {};
    if (!ri.versions_folder) return;
    var body = openSide('Old versions' + (F.path ? ' in ' + F.path : ''));
    api('GET', '/api/versions?' + qs({folder: ri.versions_folder, path: F.path})).then(function (r) {
      clear(body);
      if (!r.ok) { body.appendChild(h('div', {class: 'error', text: r.error})); return; }
      var vs = r.data.versions || [];
      if (!vs.length) { body.appendChild(h('div', {class: 'muted', text: 'No old versions here.'})); return; }
      body.appendChild(h('p', {class: 'muted small', text: 'The server keeps old versions of files your computers changed or deleted. Restoring puts the old version back on every computer.'}));
      vs.forEach(function (v) {
        body.appendChild(h('div', {class: 'vrow'},
          h('span', {text: v.path + ' - ' + String(v.version_time || '').replace('T', ' ').slice(0, 19) + ' - ' + fmtBytes(v.size)}),
          h('button', {type: 'button', class: 'small', text: 'Restore', onclick: function () {
            confirmBox('Restore old version?', 'Put this version of ' + v.path + ' back? The current file is kept as an old version.', 'Restore').then(function (yes) {
              if (!yes) return;
              post('/api/versions/restore', {folder: ri.versions_folder, path: v.path, version_time: v.version_time}, 'Restored').then(function (x) { if (x.ok) loadList(); });
            });
          }})));
      });
      if (r.data.total > vs.length) body.appendChild(h('div', {class: 'muted small', text: 'Showing the newest ' + vs.length + ' of ' + r.data.total + '.'}));
    });
  });

  function showTrash(target) {
    var body = target || openSide('Trash (on the server)');
    api('GET', '/api/files/trash').then(function (r) {
      clear(body);
      if (!r.ok) { body.appendChild(h('div', {class: 'error', text: r.error})); return; }
      var items = r.data.items || [];
      body.appendChild(h('p', {class: 'muted small', text: plural(r.data.count || 0, 'item') + ', ' + fmtBytes(r.data.total_bytes) + '. Items deleted from the dashboard stay here until you restore them.'}));
      items.forEach(function (it) {
        body.appendChild(h('div', {class: 'vrow'},
          h('span', {text: (rootInfo(it.root) || {label: it.root}).label + ' / ' + it.path + ' - ' + fmtTime(it.deleted_at) + ' - ' + fmtBytes(it.size)}),
          h('button', {type: 'button', class: 'small', text: 'Restore', onclick: function () {
            post('/api/files/trash/restore', {id: it.id}, 'Restored ' + it.name).then(function (x) { if (x.ok) { showTrash(body); loadList(); } });
          }})));
      });
    });
  }
  $('f-trash').addEventListener('click', function () { showTrash(null); });

  // ---- chunked, resumable uploads -----------------------------------------------------------------------------
  var U = {jobs: [], running: false};

  function enqueue(files) {
    var ri = rootInfo(F.root) || {};
    if (!ri.rw || !files.length) return;
    files.forEach(function (f) {
      var rel = (f.webkitRelativePath || f.name).replace(/\\/g, '/');
      var job = {root: F.root, dir: F.path, path: joinPath(F.path, rel), file: f, done: 0, state: 'queued', overwrite: false, cancelled: false, msg: ''};
      job.ui = progBlock('up');
      job.ui.el.classList.add('up-item');
      job.cancelBtn = h('button', {type: 'button', class: 'small linkish', text: 'Cancel', onclick: function () { job.cancelled = true; job.state = 'cancelled'; updateUploads(); }});
      job.ui.el.appendChild(job.cancelBtn);
      $('up-list').appendChild(job.ui.el);
      U.jobs.push(job);
    });
    $('uploads').hidden = false;
    updateUploads();
    runQueue();
  }

  function updateUploads() {
    var total = 0, done = 0, n = 0, left = 0;
    U.jobs.forEach(function (j) {
      setText(j.ui.title, j.path);
      var pct = j.file.size ? 100 * j.done / j.file.size : (j.state === 'done' ? 100 : 0);
      var txt;
      if (j.state === 'done') txt = 'Done';
      else if (j.state === 'failed') txt = 'Failed: ' + j.msg;
      else if (j.state === 'cancelled') txt = 'Cancelled';
      else if (j.state === 'skipped') txt = 'Skipped (kept the file on the server)';
      else txt = fmtBytes(j.done) + ' of ' + fmtBytes(j.file.size) + ', ' + Math.floor(pct) + '%' + (j.msg ? ' - ' + j.msg : '');
      setText(j.ui.text, txt);
      setBar(j.ui.fill, pct, j.state === 'done' ? 'done' : (j.state === 'running' ? 'active' : ''));
      j.cancelBtn.hidden = !(j.state === 'queued' || j.state === 'running');
      if (j.state !== 'cancelled' && j.state !== 'skipped') { total += j.file.size; done += j.done; n++; }
      if (j.state === 'queued' || j.state === 'running') left++;
    });
    var pct = total ? 100 * done / total : 100;
    setBar($('up-total-fill'), pct, left ? 'active' : 'done');
    setText($('up-total-text'), left ? plural(left, 'file') + ' left, ' + fmtBytes(total - done) + ' left, ' + Math.floor(pct) + '%' :
      'Finished: ' + plural(n, 'file') + ', ' + fmtBytes(total));
  }

  function runQueue() {
    if (U.running) return;
    var job = U.jobs.filter(function (j) { return j.state === 'queued'; })[0];
    if (!job) {
      if (U.jobs.length && U.jobs.every(function (j) { return j.state !== 'failed'; })) {
        setTimeout(function () {
          if (U.jobs.every(function (j) { return j.state !== 'queued' && j.state !== 'running'; })) {
            U.jobs.forEach(function (j) { j.ui.el.remove(); });
            U.jobs = [];
            $('uploads').hidden = true;
          }
        }, 8000);
      }
      return;
    }
    U.running = true;
    job.state = 'running';
    updateUploads();
    uploadOne(job).then(function () {
      if (job.state === 'running') job.state = 'done';
    }, function (err) {
      if (job.state === 'running') { job.state = 'failed'; job.msg = String((err && err.message) || err); }
    }).then(function () {
      U.running = false;
      updateUploads();
      if (F.root === job.root && F.path === job.dir) loadList();
      runQueue();
    });
  }

  function uploadUrl(job, offset) {
    return '/api/files/upload?' + qs({root: job.root, path: job.path, offset: offset, total: job.file.size,
      fmod: String(job.file.lastModified || ''), overwrite: job.overwrite ? '1' : undefined});
  }

  function uploadStatus(job) {
    return api('GET', '/api/files/upload-status?' + qs({root: job.root, path: job.path, total: job.file.size, fmod: String(job.file.lastModified || '')}));
  }

  function uploadOne(job) {
    var total = job.file.size, offset = 0, tries = 0;
    function fail(msg) { throw new Error(msg); }
    function step() {
      if (job.cancelled) return Promise.resolve();
      var end = Math.min(total, offset + CHUNK);
      return job.file.slice(offset, end).arrayBuffer().then(function (buf) {
        return api('POST', uploadUrl(job, offset), buf);
      }).then(function (r) {
        if (r.ok && r.data) {
          tries = 0;
          job.msg = '';
          offset = r.data.have;
          job.done = offset;
          updateUploads();
          if (r.data.done) { job.done = total; return null; }
          return step();
        }
        if (r.status === 409 && r.data && r.data.exists) {
          return askReplace(job).then(function (yes) {
            if (!yes) { job.state = 'skipped'; return null; }
            job.overwrite = true;
            return step();
          });
        }
        if (r.status === 409 && r.data && typeof r.data.have === 'number') {      // resume where the server is
          offset = r.data.have;
          job.done = offset;
          return step();
        }
        if (r.status === 0 || (r.status >= 500 && r.status !== 507)) {             // network / server trouble: retry
          tries++;
          if (tries > 8) fail(r.error);
          job.msg = 'connection trouble, retrying...';
          updateUploads();
          return sleep(Math.min(30000, 1000 * Math.pow(2, tries))).then(function () { return uploadStatus(job); }).then(function (s) {
            if (s.ok && s.data) offset = s.data.have || 0;
            job.done = offset;
            return step();
          });
        }
        fail(r.error);
      });
    }
    return uploadStatus(job).then(function (s) {
      if (!s.ok) fail(s.error);
      offset = (s.data && s.data.have) || 0;
      job.done = offset;
      if (s.data && s.data.is_dir) fail('a folder with that name exists');
      if (s.data && s.data.exists && !job.overwrite) {
        return askReplace(job).then(function (yes) {
          if (!yes) { job.state = 'skipped'; return null; }
          job.overwrite = true;
          return step();
        });
      }
      if (offset > 0) job.msg = 'resuming';
      return step();
    });
  }

  function askReplace(job) {
    return confirmBox('Replace ' + job.file.name + '?', job.path + ' already exists on the server. Replace it? The old one goes to the server trash.', 'Replace', true);
  }

  window.addEventListener('beforeunload', function (e) {
    if (U.jobs.some(function (j) { return j.state === 'running' || j.state === 'queued'; })) {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  // ---- Chat (H5) ----------------------------------------------------------------------------------------------
  var chatSeq = 0, chatAvailable = false, chatLoaded = false, chatTimer = null;
  var msgEls = new Map(), shownPopups = {};

  function senderLabel(from) { return from === 'owner' ? 'You' : (from === 'claude' ? 'Claude' : 'Home Cloud'); }

  function markAnswered(el) {
    if (!el || el._answered) return;
    el._answered = true;
    if (el._controls) el._controls.remove();
    el.appendChild(h('div', {class: 'answered', text: 'Answered'}));
  }

  function addMessage(m, isNew) {
    if (!m || typeof m !== 'object') return;
    var id = String(m.id || ('seq-' + m.seq));
    var existing = msgEls.get(id);
    if (existing) { if (m.answered) markAnswered(existing); return; }
    var from = ['owner', 'claude', 'hub'].indexOf(m.from) >= 0 ? m.from : 'hub';
    var kind = String(m.kind || 'info').replace(/[^a-z_]/g, '');
    var el = h('div', {class: 'msg from-' + from + ' kind-' + kind},
      h('div', {class: 'msg-head', text: senderLabel(from) + ' - ' + fmtTime(m.at) + (kind === 'working' ? ' - working on it' : '')}),
      h('div', {class: 'msg-text', text: m.text || ''}));
    if (kind === 'question') {
      if (m.answered) markAnswered(el);
      else {
        var controls = h('div');
        var acts = h('div', {class: 'actions'});
        (Array.isArray(m.choices) ? m.choices : []).slice(0, 6).forEach(function (c) {
          acts.appendChild(h('button', {type: 'button', class: 'small', text: String(c), onclick: function () { answer(id, {choice: String(c)}, el); }}));
        });
        if (acts.childNodes.length) controls.appendChild(acts);
        var input = h('input', {type: 'text', maxlength: '4000', placeholder: 'Or type your answer', 'aria-label': 'Your answer'});
        var send = h('button', {type: 'button', class: 'small', text: 'Reply', onclick: function () {
          var t = input.value.trim();
          if (t) answer(id, {text: t}, el);
        }});
        input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); send.click(); } });
        controls.appendChild(h('div', {class: 'reply'}, input, send));
        el.appendChild(controls);
        el._controls = controls;
        if (isNew && !shownPopups[id]) { shownPopups[id] = true; newQuestion(m); }
      }
    }
    if (m.reply_to) markAnswered(msgEls.get(String(m.reply_to)));
    msgEls.set(id, el);
    var log = $('chat-log');
    var nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
    if (log._empty) { log._empty.remove(); log._empty = null; }
    log.appendChild(el);
    if (nearBottom || isNew) log.scrollTop = log.scrollHeight;
  }

  function answer(id, body, el) {
    body.id = id;
    var btns = el.querySelectorAll('button');
    Array.prototype.forEach.call(btns, function (b) { b.disabled = true; });
    api('POST', '/api/chat/answer', body).then(function (r) {
      if (r.ok) { markAnswered(el); hidePopup(); pollChatSoon(); }
      else { toast(r.error, true); Array.prototype.forEach.call(btns, function (b) { b.disabled = false; }); }
    });
  }

  function newQuestion(m) {
    setText($('popup-text'), m.text || 'Home Cloud has a question for you.');
    // show the pop-up where the owner is (switching to the chat tab would hide it at once and pull the owner away
    // from what they were doing); [Open chat] goes there
    if (currentTab() === 'chat') hidePopup();
    else $('popup').hidden = false;
  }
  function hidePopup() { $('popup').hidden = true; }
  $('popup-open').addEventListener('click', function () { hidePopup(); goTab('chat'); $('chat-log').scrollTop = $('chat-log').scrollHeight; });
  $('popup-close').addEventListener('click', hidePopup);

  function renderChatStatus(d) {
    var st = $('chat-status');
    var doc = (d && d.doctor) || {};
    if (doc.running) {
      st.className = 'chat-status working';
      setText(st, 'Claude is looking into it' + (doc.issue ? ': ' + doc.issue : '') + (doc.since ? ' (since ' + fmtTime(doc.since) + ')' : '') + '...');
    } else {
      st.className = 'chat-status';
      setText(st, openQuestions ? plural(openQuestions, 'question') + ' waiting for your answer.' : 'Messages from Home Cloud and Claude appear here.');
    }
  }

  function pollChat() {
    return api('GET', '/api/chat?' + qs({since: chatSeq})).then(function (r) {
      if (r.status === 404) {
        chatAvailable = false;
        setText($('chat-status'), 'The chat is not installed on this hub yet.');
        $('chat-send').disabled = true;
        renderTitle();
        return 60000;
      }
      if (!r.ok || !r.data) return POLL_MS;
      chatAvailable = true;
      $('chat-send').disabled = false;
      var d = r.data;
      var msgs = Array.isArray(d.messages) ? d.messages : [];
      msgs.sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); });
      msgs.forEach(function (m) {
        addMessage(m, chatLoaded);
        if (num(m.seq) !== null && m.seq > chatSeq) chatSeq = m.seq;
      });
      if (num(d.last_seq) !== null && d.last_seq > chatSeq) chatSeq = d.last_seq;
      openQuestions = num(d.open_questions) || 0;
      var log = $('chat-log');
      if (!msgEls.size && !log._empty) { log._empty = h('div', {class: 'chat-empty', text: 'No messages yet.'}); log.appendChild(log._empty); }
      if (!chatLoaded) log.scrollTop = log.scrollHeight;
      chatLoaded = true;
      renderChatStatus(d);
      renderTitle();
      return POLL_MS;
    });
  }
  function chatLoop() { pollChat().then(function (wait) { chatTimer = setTimeout(chatLoop, wait || POLL_MS); }); }
  function pollChatSoon() { clearTimeout(chatTimer); chatTimer = setTimeout(chatLoop, 300); }

  $('chat-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var input = $('chat-input');
    var text = input.value.trim();
    if (!text) return;
    var btn = $('chat-send');
    btn.disabled = true;
    api('POST', '/api/chat/send', {text: text.slice(0, 4000)}).then(function (r) {
      btn.disabled = false;
      if (r.ok) { input.value = ''; pollChatSoon(); pollOverviewSoon(); }
      else toast(r.error, true);
    });
  });
  $('chat-input').addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('chat-form').requestSubmit ? $('chat-form').requestSubmit() : $('chat-send').click(); }
  });
  tabHooks.chat = function () {
    var log = $('chat-log');
    setTimeout(function () { log.scrollTop = log.scrollHeight; }, 0);
  };

  // ---- Activity -----------------------------------------------------------------------------------------------
  var actTimer = null;
  function loadActivity() {
    api('GET', '/api/activity').then(function (r) {
      var box = $('activity');
      if (!r.ok || !r.data) { clear(box); box.appendChild(h('div', {class: 'error', text: r.error})); return; }
      var s = sig(r.data);
      if (box._sig === s) return;
      box._sig = s;
      clear(box);
      var d = r.data;
      if ((d.notes || []).length) {
        box.appendChild(h('h2', {text: 'Computers'}));
        d.notes.slice(0, 10).forEach(function (n) { box.appendChild(h('div', {class: 'small', text: fmtTime(n.at) + ' - ' + n.text})); });
      }
      box.appendChild(h('h2', {text: 'Deploys'}));
      if (!(d.deploys || []).length) box.appendChild(h('div', {class: 'muted', text: 'No deploys yet.'}));
      else {
        var t = h('table', null, h('tr', null, h('th', {text: 'When'}), h('th', {text: 'App'}), h('th', {text: 'Result'}), h('th', {text: 'Why'}), h('th', {text: 'Note'})));
        d.deploys.slice(0, 30).forEach(function (x) {
          t.appendChild(h('tr', null, h('td', {text: fmtTime(x.at)}), h('td', {text: x.app || ''}),
            h('td', {class: 'res-' + String(x.result || ''), text: x.result || ''}), h('td', {text: x.trigger || ''}),
            h('td', {text: x.error || (Array.isArray(x.changed) ? plural(x.changed.length, 'file') + ' changed' : '')})));
        });
        box.appendChild(t);
      }
      box.appendChild(h('h2', {text: 'Versions'}));
      var vt = h('table', null, h('tr', null, h('th', {text: 'What'}), h('th', {text: 'Version'}), h('th', {text: 'State'})));
      vt.appendChild(h('tr', null, h('td', {text: 'Home Cloud (server)'}), h('td', {text: (d.hub && d.hub.version) || ''}),
        h('td', {text: d.hub && d.hub.started ? 'running since ' + fmtTime(d.hub.started) : ''})));
      (d.agents || []).forEach(function (a) {
        vt.appendChild(h('tr', null, h('td', {text: 'Agent on ' + a.name}), h('td', {text: a.version || 'no report yet'}),
          h('td', {text: a.last_seen ? 'computer seen ' + ago(a.last_seen) : ''})));
      });
      (d.versions || []).forEach(function (a) {
        vt.appendChild(h('tr', null, h('td', {text: a.name || a.id}), h('td', {text: a.release || '-'}), h('td', {text: a.state || ''})));
      });
      box.appendChild(vt);
      box.appendChild(h('h2', {text: 'Recent changes'}));
      if (!(d.events || []).length) box.appendChild(h('div', {class: 'muted', text: 'Nothing recent.'}));
      else {
        var et = h('table', null, h('tr', null, h('th', {text: 'When'}), h('th', {text: 'What'}), h('th', {text: 'Folder'}), h('th', {text: 'File'})));
        d.events.slice(0, 60).forEach(function (x) {
          var plain = {RemoteChangeDetected: 'changed on ' + (x.device || 'a PC'), LocalChangeDetected: 'changed on the server',
            ItemFinished: 'synced', DeviceConnected: (x.device || 'a PC') + ' connected',
            DeviceDisconnected: (x.device || 'a PC') + ' disconnected', FolderErrors: 'sync problem',
            FolderPaused: 'folder paused', FolderResumed: 'folder resumed'};
          var what = plain[x.type] || 'sync event';
          if (x.action) what += ' (' + x.action + ')';
          if (x.error) what += ' - ' + x.error;
          et.appendChild(h('tr', null, h('td', {text: fmtTime(x.at)}), h('td', {text: what}), h('td', {text: x.folder}), h('td', {text: x.path})));
        });
        box.appendChild(et);
      }
    });
  }
  tabHooks.activity = function () {
    loadActivity();
    clearInterval(actTimer);
    actTimer = setInterval(function () { if (currentTab() === 'activity') loadActivity(); else clearInterval(actTimer); }, 10000);
  };

  // ---- Storage ------------------------------------------------------------------------------------------------
  var stoTimer = null;
  function stat(label, value, sub) {
    return h('div', {class: 'stat'}, h('div', {class: 'label', text: label}), h('div', {class: 'big-num', text: value}), sub ? h('div', {class: 'muted small', text: sub}) : null);
  }
  function gb(v) { return num(v) === null ? '-' : (v >= 100 ? Math.round(v) : Math.round(v * 10) / 10) + ' GB'; }
  function loadStorage() {
    Promise.all([api('GET', '/api/storage'), api('GET', '/api/retired'), api('GET', '/api/files/trash')]).then(function (rs) {
      var box = $('storage');
      var s = rs[0].ok && rs[0].data ? rs[0].data : ((ov && ov.storage) || {});
      var key = sig([s, rs[1].data, rs[2].data]);
      if (box._sig === key) return;
      box._sig = key;
      clear(box);
      box.appendChild(h('h2', {text: 'Space on the server'}));
      var stats = h('div', {class: 'stats'},
        stat('Free disk space', gb(s.disk_free_gb)),
        stat('Cloud (as your files)', gb(s.cloud_logical_gb)),
        stat('Cloud (on the server disk)', gb(s.cloud_on_disk_gb), num(s.saved_pct) !== null ? 'saved ' + s.saved_pct + '% by compression' : 'not measured yet'),
        stat('Old versions kept', gb(s.versions_gb)));
      box.appendChild(stats);
      box.appendChild(h('p', {class: 'muted small', text: 'Files on the server are compressed by Windows (they stay normal files). Your other computers keep their own layout.' +
        (s.measured_at ? ' Measured ' + fmtTime(s.measured_at) + '.' : '')}));
      if (Array.isArray(s.dirs) && s.dirs.length) {
        var t = h('table', null, h('tr', null, h('th', {text: 'Folder'}), h('th', {text: 'Size'}), h('th', {text: 'On disk'}), h('th', {text: 'Files'})));
        s.dirs.forEach(function (d) { t.appendChild(h('tr', null, h('td', {text: d.path}), h('td', {text: gb(d.logical_gb)}), h('td', {text: gb(d.on_disk_gb)}), h('td', {text: String(d.files || 0)}))); });
        box.appendChild(t);
      }
      if (s.lzx && typeof s.lzx === 'object') {
        box.appendChild(h('p', {class: 'muted small', text: 'Night-time strong compression: ' + (s.lzx.enabled ? 'on' : 'off') +
          (Array.isArray(s.lzx.window) ? ' (' + s.lzx.window.join(' - ') + ')' : '') + (s.lzx.files_done ? ', ' + s.lzx.files_done + ' files done' : '') +
          (s.lzx.running ? ', running now' : '')}));
      }
      box.appendChild(h('h2', {text: 'Retired apps'}));
      var ret = (rs[1].ok && rs[1].data && rs[1].data.retired) || [];
      if (!ret.length) box.appendChild(h('div', {class: 'muted', text: 'None. Retired apps are kept here (never deleted automatically).'}));
      ret.forEach(function (a) {
        box.appendChild(h('div', {class: 'vrow'}, h('span', {text: a.name + ' - ' + gb(a.size_gb) + ', ' + plural(a.files, 'file')}),
          h('button', {type: 'button', class: 'small', text: 'Restore', onclick: function () {
            confirmBox('Restore ' + a.id + '?', 'Bring ' + a.id + ' back and run it on the server again?', 'Restore').then(function (yes) {
              if (yes) post('/api/apps/' + enc(a.id) + '/restore', {}, 'Restore requested');
            });
          }})));
      });
      var tr = rs[2].ok && rs[2].data ? rs[2].data : null;
      box.appendChild(h('h2', {text: 'Server trash'}));
      box.appendChild(h('div', {class: 'muted', text: tr ? plural(tr.count || 0, 'item') + ', ' + fmtBytes(tr.total_bytes) + ' (deleted from the dashboard; restore them in Files > Trash)' : 'Not available.'}));
    });
  }
  tabHooks.storage = function () {
    loadStorage();
    clearInterval(stoTimer);
    stoTimer = setInterval(function () { if (currentTab() === 'storage') loadStorage(); else clearInterval(stoTimer); }, 30000);
  };

  // ---- Help ---------------------------------------------------------------------------------------------------
  $('help-btn').addEventListener('click', function () {
    api('GET', '/api/help').then(function (r) {
      var text = r.ok && r.data && r.data.text ? r.data.text :
        'Home Cloud keeps your Cloud and APPLICATIONS folders the same on every computer, runs your apps on the server and shows here what it is doing.\n\n' +
        'Green = all synced, blue = syncing, red = a problem (Claude looks into it), amber = Home Cloud needs you (see Chat).';
      modal({title: 'Help', text: '', extra: h('pre', {text: text}), ok: 'Close', noCancel: true});
    });
  });

  // ---- start --------------------------------------------------------------------------------------------------
  showTab();
  pollLoop();
  chatLoop();
  setInterval(function () { if (ov) renderAll(); }, 15000);      // keep "last seen ... ago" texts fresh
})();
