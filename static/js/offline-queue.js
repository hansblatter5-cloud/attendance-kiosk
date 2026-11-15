// Offline clock-in queue.
// A scan made with no connection is saved on this phone and sent automatically when the phone is
// back online. The server decides whether each saved scan is accepted; this file only stores,
// sends and reports. Loaded on every page so a saved scan is sent as soon as any page is opened.
(function () {
  var KEY = 'mk.scanQueue.v1';      // the saved scans
  var UID_KEY = 'mk.uid';           // who last signed in on this phone (so the shell knows whose scan it is)
  var NAME_KEY = 'mk.name';
  var SYNC_URL = '/attendance/api/sync/';
  var BATCH = 25;                   // must not exceed the server's limit

  var store = (function () {
    try { var s = window.localStorage; s.setItem('mk.t', '1'); s.removeItem('mk.t'); return s; } catch (e) { return null; }
  })();
  var body = document.body;
  var pageUid = (body && body.dataset.uid) || '';   // set by base.html only when signed in
  if (store && pageUid) {
    store.setItem(UID_KEY, pageUid);
    store.setItem(NAME_KEY, body.dataset.name || '');
  }

  function uid() { return pageUid || (store && store.getItem(UID_KEY)) || ''; }
  function load() { try { return JSON.parse(store.getItem(KEY) || '[]'); } catch (e) { return []; } }
  function save(list) { try { store.setItem(KEY, JSON.stringify(list)); } catch (e) {} }
  function mine() { var me = uid(); return load().filter(function (i) { return i.uid === me; }); }
  function sendable() { return mine().filter(function (i) { return !i.err; }); }

  function newId() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var b = crypto.getRandomValues(new Uint8Array(16));
    b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
    var h = Array.prototype.map.call(b, function (x) { return ('0' + x.toString(16)).slice(-2); }).join('');
    return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
  }

  function csrf() {
    var m = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }

  // ---------------------------------------------------------------- banner
  var banner = null, bannerTimer = null, authNeeded = false;
  function ensureBanner() {
    if (banner) return banner;
    banner = document.createElement('div');
    banner.className = 'mk-queue-banner';
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-live', 'polite');
    banner.hidden = true;
    document.body.appendChild(banner);
    return banner;
  }
  function say(text, kind, linkText, linkHref) {
    var b = ensureBanner();
    b.className = 'mk-queue-banner ' + (kind || 'info');
    b.textContent = text;
    if (linkText) {
      b.appendChild(document.createTextNode(' '));
      var a = document.createElement('a'); a.href = linkHref; a.textContent = linkText; b.appendChild(a);
    }
    b.hidden = false;
  }
  function render() {
    if (bannerTimer) return;   // a result message is showing; it will call render() when it expires
    var waiting = sendable().length, stuck = mine().length - waiting;
    if (!waiting && !stuck) { if (banner) banner.hidden = true; return; }
    var text = '';
    if (waiting) {
      text = waiting + (waiting === 1 ? ' clock-in is' : ' clock-ins are') + ' saved on this phone. ';
      text += navigator.onLine === false ? 'It will be sent when you are back online.' : 'Sending...';
    }
    if (stuck) text += ' ' + stuck + ' could not be sent. Please tell HR.';
    if (authNeeded) say(text + ' Sign in to send.', 'warn', 'Sign in', '/login/?next=' + encodeURIComponent(location.pathname));
    else say(text, 'warn');
  }
  function announce(results) {
    var lines = [], bad = false;
    results.forEach(function (r) {
      if (r.ok) lines.push((r.action === 'check_out' ? 'Clocked out' : 'Clocked in') + ' at ' + r.time + ' (sent from offline).');
      else { bad = true; lines.push('Not recorded: ' + (r.error || 'unknown reason')); }
    });
    if (!lines.length) return;
    say(lines.join(' '), bad ? 'err' : 'ok');
    clearTimeout(bannerTimer);
    bannerTimer = setTimeout(function () { bannerTimer = null; render(); }, 9000);
  }

  // ---------------------------------------------------------------- sending
  var inflight = null;
  function flush() {
    var items = sendable().slice(0, BATCH);
    if (!uid() || !items.length || navigator.onLine === false) return Promise.resolve([]);
    if (inflight) return inflight;
    var ctl = window.AbortController ? new AbortController() : null;
    var timer = ctl ? setTimeout(function () { ctl.abort(); }, 20000) : null;
    var removed = 0;   // how many saved scans this round cleared; the loop below only continues if it made progress
    inflight = fetch(SYNC_URL, {
      method: 'POST', credentials: 'same-origin', signal: ctl ? ctl.signal : undefined,
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: JSON.stringify({
        sent_at: Date.now(),
        items: items.map(function (i) {
          return { id: i.id, code: i.code, mode: 'self', captured_at: i.captured_at, lat: i.lat, lng: i.lng, accuracy: i.accuracy };
        })
      })
    }).then(function (r) {
      if (r.status === 401 || r.redirected) { authNeeded = true; return []; }
      if (r.status === 400) {   // should never happen; stop re-sending these so they cannot block the queue
        var sentIds = items.map(function (i) { return i.id; });
        save(load().map(function (i) { if (sentIds.indexOf(i.id) >= 0) i.err = 'rejected'; return i; }));
        return [];
      }
      return r.json().then(function (j) { authNeeded = false; return j && j.ok ? j.results : []; });
    }).then(function (results) {
      // Every result, accepted or refused, is final: the server keeps the receipt, so drop our copy.
      var done = {}; results.forEach(function (r) { done[r.id] = true; });
      var before = load();
      var after = before.filter(function (i) { return !done[i.id]; });
      removed = before.length - after.length;
      if (removed) save(after);
      if (results.length) {
        announce(results);
        window.dispatchEvent(new CustomEvent('mk:synced', { detail: results }));
      }
      return results;
    }).catch(function () { return []; })   // offline, timeout or server hiccup: keep everything, try again later
      .then(function (results) {
        clearTimeout(timer); inflight = null; render();
        if (removed > 0 && sendable().length) return flush().then(function (more) { return results.concat(more); });
        return results;
      });
    return inflight;
  }

  // ---------------------------------------------------------------- public API
  window.MKQueue = {
    csrf: csrf,
    canQueue: function () { return !!store && !!uid(); },
    pending: function () { return sendable(); },
    // Save a scan. Returns { item, duplicate }. A second save within a minute is treated as an accidental re-scan.
    add: function (scan) {
      var list = load(), me = uid(), now = Date.now();
      var last = list.filter(function (i) { return i.uid === me; }).pop();
      if (last && now - last.captured_at < 60000) return { item: last, duplicate: true };
      var item = { id: newId(), uid: me, code: scan.code, captured_at: now,
                   lat: scan.lat, lng: scan.lng, accuracy: scan.accuracy };
      list.push(item); save(list); render();
      return { item: item, duplicate: false };
    },
    flush: flush
  };

  // ---------------------------------------------------------------- when to send
  window.addEventListener('online', function () { render(); flush(); });
  window.addEventListener('offline', render);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) flush(); });
  setInterval(function () { if (sendable().length) flush(); }, 30000);

  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('[data-queue-who]').forEach(function (el) {
      var name = store && store.getItem(NAME_KEY);
      el.textContent = uid()
        ? 'Saving scans for ' + (name || 'this account') + '. If this is not you, sign in again when you have a connection.'
        : 'Sign in once while you have a connection to turn on offline clock-in on this phone.';
    });
    render();
    flush();
  });
})();
