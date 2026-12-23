// Study Room Service Worker — Network-First strategy so PWA always receives the latest index.html
const SW_CACHE_NAME = 'study-room-shell-v2026-12-23-1';

self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== SW_CACHE_NAME)
          .map((key) => caches.delete(key))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // Never intercept cross-origin requests (Firebase, YouTube, Google Fonts, Dictionary API)
  if (url.origin !== self.location.origin) return;

  // Always bypass cache for version checks
  if (url.pathname.endsWith('/version.json')) {
    event.respondWith(fetch(req, { cache: 'no-store' }));
    return;
  }

  // Network-First for HTML / app shell navigation so updates apply immediately when online
  const isHtmlNav =
    req.mode === 'navigate' ||
    url.pathname.endsWith('/') ||
    url.pathname.endsWith('/index.html');

  if (isHtmlNav) {
    const cacheMode = (url.searchParams.has('_v') || url.searchParams.has('_t')) ? 'no-store' : 'no-cache';
    event.respondWith(
      fetch(req, { cache: cacheMode })
        .then((res) => {
          if (res && res.ok) {
            const clone = res.clone();
            caches.open(SW_CACHE_NAME).then((cache) => cache.put('./index.html', clone)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match('./index.html').then((cached) => cached || caches.match(req)))
    );
    return;
  }

  // Network-First for other same-origin static files (manifest, etc.)
  event.respondWith(
    fetch(req, { cache: 'no-cache' })
      .then((res) => {
        if (res && res.ok) {
          const clone = res.clone();
          caches.open(SW_CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
