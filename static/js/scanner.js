// QR attendance scanner: camera (jsQR), manual/USB-scanner entry, GPS capture, result display.
(function () {
  var root = document.getElementById('scanner');
  if (!root) return;
  var mode = root.dataset.mode;            // 'self' or 'kiosk'
  var endpoint = root.dataset.endpoint;
  var csrf = root.dataset.csrf;
  var afterUrl = root.dataset.after || '';   // set on the offline shell page: where to go after a live scan
  var Q = mode === 'self' ? window.MKQueue : null;   // offline queue (office-QR scans on a phone only)
  var SITE_PREFIX = 'MKSITE:';
  var video = document.getElementById('scan-video');
  var canvas = document.createElement('canvas');
  var ctx = canvas.getContext('2d', { willReadFrequently: true });
  var overlay = document.getElementById('scan-overlay');
  var overlayText = document.getElementById('scan-overlay-text');
  var resultBox = document.getElementById('scan-result');
  var gpsLabel = document.getElementById('gps-status');
  var startBtn = document.getElementById('scan-start');
  var manual = document.getElementById('manual-code');
  var manualForm = document.getElementById('manual-form');
  var stream = null, busy = false, lastCode = '', lastAt = 0, pos = null;

  function esc(s) { var d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }

  function watchGps() {
    if (!navigator.geolocation) { gpsLabel.textContent = 'Location is not supported on this device'; return; }
    navigator.geolocation.watchPosition(function (p) {
      pos = { lat: p.coords.latitude, lng: p.coords.longitude, accuracy: p.coords.accuracy };
      gpsLabel.textContent = 'Location ready (\u00b1' + Math.round(p.coords.accuracy) + ' m)';
      gpsLabel.className = 'text-success small';
    }, function (e) {
      pos = null;
      gpsLabel.textContent = e.code === 1 ? 'Location blocked: allow location for this site' : 'Location unavailable';
      gpsLabel.className = 'text-warning small';
    }, { enableHighAccuracy: true, maximumAge: 15000, timeout: 20000 });
  }

  function beep(ok) {
    try {
      var a = new (window.AudioContext || window.webkitAudioContext)();
      var o = a.createOscillator(), g = a.createGain();
      o.frequency.value = ok ? 880 : 220; g.gain.value = 0.08; o.connect(g); g.connect(a.destination);
      o.start(); setTimeout(function () { o.stop(); a.close(); }, ok ? 140 : 320);
    } catch (e) {}
    if (navigator.vibrate) navigator.vibrate(ok ? 60 : [80, 60, 80]);
  }

  function show(data, ok) {
    resultBox.className = 'mk-result ' + (ok ? 'ok' : 'err');
    if (ok) {
      resultBox.innerHTML = '<div class="small">' + (data.action === 'check_in' ? 'Clocked in' : 'Clocked out') + ' at ' + esc(data.time) + '</div>' +
        '<div class="nm">' + esc(data.name) + '</div>' +
        '<div class="small">' + esc(data.employee_id) + (data.department ? ' \u00b7 ' + esc(data.department) : '') + '</div>' +
        '<p class="mb-0 mt-2">' + esc(data.message) + '</p>';
    } else {
      resultBox.innerHTML = '<div class="nm">Not recorded</div><p class="mb-0 mt-1">' + esc(data.error || 'Something went wrong.') + '</p>';
    }
    resultBox.hidden = false;
    beep(ok);
    if (mode === 'kiosk') { setTimeout(function () { resultBox.hidden = true; }, 6000); }
  }

  function stopCamera() {
    if (stream) { stream.getTracks().forEach(function (t) { t.stop(); }); stream = null; }
  }

  function showQueued(item, duplicate) {
    var when = new Date(item.captured_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    resultBox.className = 'mk-result pending';
    resultBox.innerHTML = '<div class="nm">Saved on this phone</div>' +
      '<p class="mb-0 mt-1">' + (duplicate ? 'Your scan at ' + esc(when) + ' is already saved. ' : 'Your scan at ' + esc(when) + ' is saved. ') +
      'There is no connection right now, so it is <b>not confirmed yet</b>. It will be recorded automatically as soon as your phone is back online. ' +
      'Keep this phone, and open the app again once you have a signal.</p>';
    resultBox.hidden = false;
    beep(true);
  }

  // No connection: keep the scan on the phone instead of losing it.
  function queueIt(body) {
    if (body.code.indexOf(SITE_PREFIX) !== 0) {
      show({ error: 'That is not the office QR code. Scan the QR code posted at your workplace.' }, false);
      return;
    }
    if (!Q.canQueue()) {
      show({ error: 'No connection. To clock in offline, sign in once while you have a connection, then try again.' }, false);
      return;
    }
    var saved = Q.add({ code: body.code, lat: body.lat, lng: body.lng, accuracy: body.accuracy });
    stopCamera();
    showQueued(saved.item, saved.duplicate);
  }

  function send(body) {
    if (Q && navigator.onLine === false) { queueIt(body); return Promise.resolve(); }
    var ctl = window.AbortController ? new AbortController() : null;
    var timer = ctl ? setTimeout(function () { ctl.abort(); }, 10000) : null;   // a signal that never answers counts as offline
    return fetch(endpoint, {
      method: 'POST', credentials: 'same-origin', signal: ctl ? ctl.signal : undefined,
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf || (window.MKQueue ? MKQueue.csrf() : '') },
      body: JSON.stringify(body)
    }).then(function (r) {
      clearTimeout(timer);
      // The server answered. If the answer is not JSON the sign-in page came back: the session has expired.
      return r.json().then(
        function (j) { return { ok: r.ok && j.ok, j: j }; },
        function () { return { ok: false, j: { error: 'Your session has expired. Sign in again, then scan.' } }; });
    }, function () {
      clearTimeout(timer);
      return null;   // no answer at all: network failure
    }).then(function (x) {
      if (x === null) {
        if (Q) queueIt(body); else show({ error: 'Network problem. Check your connection and scan again.' }, false);
        return;
      }
      show(x.j, x.ok);
      if (x.ok && mode === 'self') {
        stopCamera();
        setTimeout(function () { if (afterUrl) window.location.href = afterUrl; else window.location.reload(); }, 2500);
      }
    });
  }

  function submit(code) {
    if (busy) return;
    busy = true;
    var body = { code: code, mode: mode };
    if (pos) { body.lat = pos.lat; body.lng = pos.lng; body.accuracy = pos.accuracy; }
    // Saved offline scans go first, so they are recorded in the order they happened.
    var first = Q && Q.pending().length ? Q.flush() : Promise.resolve();
    first.then(function () { return send(body); })
      .then(null, function () { show({ error: 'Something went wrong. Please scan again.' }, false); })
      .then(function () { setTimeout(function () { busy = false; }, mode === 'kiosk' ? 1800 : 1200); });
  }

  // A saved scan was just sent: refresh the "Today" panel on the normal scan page.
  window.addEventListener('mk:synced', function (e) {
    if (mode === 'self' && !afterUrl && e.detail.some(function (r) { return r.ok; })) {
      setTimeout(function () { window.location.reload(); }, 2500);
    }
  });

  function tick() {
    if (!stream) return;
    if (video.readyState === video.HAVE_ENOUGH_DATA && !busy && video.videoWidth) {
      var scale = Math.min(1, 640 / video.videoWidth);
      canvas.width = Math.round(video.videoWidth * scale); canvas.height = Math.round(video.videoHeight * scale);
      ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      var img = ctx.getImageData(0, 0, canvas.width, canvas.height);
      var code = window.jsQR && window.jsQR(img.data, img.width, img.height, { inversionAttempts: 'dontInvert' });
      if (code && code.data) {
        var now = Date.now();
        if (code.data !== lastCode || now - lastAt > 5000) { lastCode = code.data; lastAt = now; submit(code.data); }
      }
    }
    requestAnimationFrame(tick);
  }

  function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      overlay.hidden = false;
      overlayText.textContent = 'The camera is not available here. Open this page over HTTPS in a current browser' + (manual ? ', or type the code below.' : '.');
      return;
    }
    navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false })
      .then(function (s) {
        stream = s; video.srcObject = s; video.setAttribute('playsinline', 'true');
        return video.play();
      }).then(function () { overlay.hidden = true; requestAnimationFrame(tick); })
      .catch(function () {
        overlay.hidden = false;
        overlayText.textContent = 'Camera permission was denied. Allow camera access in your browser settings, then try again.';
      });
  }

  startBtn.addEventListener('click', startCamera);
  if (manualForm) manualForm.addEventListener('submit', function (e) {
    e.preventDefault();
    var v = manual.value.trim(); if (v) { submit(v); manual.value = ''; }
    manual.focus();
  });
  watchGps();
  if (mode === 'kiosk') { startCamera(); if (manual) manual.focus(); }
  window.addEventListener('pagehide', stopCamera);
})();
