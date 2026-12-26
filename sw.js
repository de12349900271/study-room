// Study Room Service Worker — URL-string Network-First (fixes navigate fetch TypeError rollback)
const SW_CACHE_NAME = 'study-room-shell-v2026-12-23-29';

function buildFreshUrl(relativePath) {
  const u = new URL(relativePath, self.location.href);
  u.searchParams.set('_sw', String(Date.now()));
  return u.href;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SW_CACHE_NAME)
      .then((cache) =>
        fetch(buildFreshUrl('./index.html'), { cache: 'no-store' })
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

  // Always bypass cache for version checks (fetch by URL string, never Request+init)
  if (url.pathname.endsWith('/version.json')) {
    event.respondWith(fetch(url.href, { cache: 'no-store' }));
    return;
  }

  // HTML / App Shell navigation:
  // IMPORTANT: Never pass a navigate Request object with an init dict to fetch(req, { cache }),
  // as Chromium throws TypeError and falls back to stale cache! Always fetch by fresh URL string.
  const isHtmlNav =
    req.mode === 'navigate' ||
    url.pathname.endsWith('/') ||
    url.pathname.endsWith('/index.html');

  if (isHtmlNav) {
    event.respondWith(
      fetch(buildFreshUrl('./index.html'), { cache: 'no-store' })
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

  // Other same-origin static files (manifest, etc.) — fetch by URL string
  event.respondWith(
    fetch(url.href, { cache: 'no-store' })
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
