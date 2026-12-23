// Study Room Service Worker — Strict Network-First strategy to prevent stale PWA rollbacks
const SW_CACHE_NAME = 'study-room-shell-v2026-12-23-5';

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SW_CACHE_NAME)
      .then((cache) =>
        fetch('./index.html', { cache: 'no-store' })
          .then((res) => {
            if (res && res.ok) return cache.put('./index.html', res.clone());
          })
          .catch(() => {})
      )
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key !== SW_CACHE_NAME)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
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

  // Strict Network-First with no-store for HTML / app shell navigation
  // Prevents closing & reopening the PWA (start_url: ./index.html) from loading a stale HTTP cache entry
  const isHtmlNav =
    req.mode === 'navigate' ||
    url.pathname.endsWith('/') ||
    url.pathname.endsWith('/index.html');

  if (isHtmlNav) {
    event.respondWith(
      fetch(req, { cache: 'no-store' })
        .then((res) => {
          if (res && res.ok) {
            const clone = res.clone();
            event.waitUntil(
              caches.open(SW_CACHE_NAME)
                .then((cache) => cache.put('./index.html', clone))
                .catch(() => {})
            );
          }
          return res;
        })
        .catch(() =>
          caches.match('./index.html', { ignoreSearch: true })
            .then((cached) => cached || caches.match(req, { ignoreSearch: true }))
        )
    );
    return;
  }

  // Network-First for other same-origin static files (manifest, etc.)
  event.respondWith(
    fetch(req, { cache: 'no-store' })
      .then((res) => {
        if (res && res.ok) {
          const clone = res.clone();
          event.waitUntil(
            caches.open(SW_CACHE_NAME)
              .then((cache) => cache.put(req, clone))
              .catch(() => {})
          );
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
