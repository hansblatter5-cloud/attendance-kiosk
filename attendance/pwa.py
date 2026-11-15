"""Progressive Web App endpoints: manifest, service worker, offline page."""
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import never_cache

# Bump this whenever a file under static/ changes: static files are cached first, so phones only
# pick up new copies when the version changes.
SW_VERSION = "mk-v2"


def manifest(request):
    data = {
        "name": "Malkia Konnect Smart Attendance",
        "short_name": "MK Attendance",
        "description": "QR-code attendance and workforce management for Malkia Konnect.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#3A1856",
        "theme_color": "#3A1856",
        "icons": [
            {"src": static("icons/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static("icons/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static("icons/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [{"name": "Clock in / out", "url": "/attendance/scan/"}],
    }
    return JsonResponse(data, content_type="application/manifest+json")


@never_cache
def service_worker(request):
    js = """
const VERSION = '%(v)s';
const SHELL = '%(shell)s';
const SCAN_PAGE = '%(scan)s';
const PRECACHE = ['/offline/', SHELL, '%(css)s', '%(appjs)s', '%(queuejs)s', '%(scannerjs)s', '%(jsqr)s'];
// Third-party files the scanner page needs. Cached when possible; a failure here never blocks install.
const CDN = [
  'https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap',
  'https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css',
  'https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css'
];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(VERSION).then(async c => {
    await c.addAll(PRECACHE);
    await Promise.all(CDN.map(u => fetch(u, { mode: 'no-cors' }).then(r => c.put(u, r)).catch(() => {})));
  }).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== VERSION).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
// A phone with a bad signal can hang for minutes. After this long the cached scanner takes over.
function networkOrTimeout(req, ms) {
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error('timeout')), ms);
    fetch(req).then(r => { clearTimeout(t); resolve(r); }, err => { clearTimeout(t); reject(err); });
  });
}
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  // Never cache private pages or API calls: attendance data must always come from the server.
  if (url.origin === location.origin && !url.pathname.startsWith('/static/')) {
    if (req.mode === 'navigate') {
      if (url.pathname === SCAN_PAGE) {
        // The clock-in page falls back to the sign-in-free scanner, which saves scans on the phone.
        e.respondWith(networkOrTimeout(req, 6000).catch(() => caches.match(SHELL)));
      } else {
        e.respondWith(fetch(req).catch(() => caches.match('/offline/')));
      }
    }
    return;
  }
  // Static assets and CDN libraries: cache-first with background fill.
  e.respondWith(caches.match(req).then(hit => hit || fetch(req).then(res => {
    if (res && (res.status === 200 || res.type === 'opaque')) {
      const copy = res.clone();
      caches.open(VERSION).then(c => c.put(req, copy));
    }
    return res;
  })));
});
""" % {
        "v": SW_VERSION, "shell": reverse("scan_shell"), "scan": reverse("scan"),
        "css": static("css/app.css"), "appjs": static("js/app.js"),
        "queuejs": static("js/offline-queue.js"), "scannerjs": static("js/scanner.js"),
        "jsqr": static("vendor/jsQR.js"),
    }
    resp = HttpResponse(js, content_type="application/javascript")
    resp["Service-Worker-Allowed"] = "/"
    return resp


def offline(request):
    return render(request, "offline.html")
