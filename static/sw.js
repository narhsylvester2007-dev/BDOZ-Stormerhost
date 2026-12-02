const CACHE_NAME = 'bdoz-v3';
const STATIC_CACHE = 'bdoz-static-v3';
const API_CACHE = 'bdoz-api-v3';
const IMAGE_CACHE = 'bdoz-images-v3';

const STATIC_ASSETS = [
  '/manifest.json',
  '/static/logo.png',
  '/static/css/style.css',
];

const API_ROUTES = [
  '/api/v1/',
  '/balance',
  '/bundles',
  '/transactions',
  '/order-status',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(STATIC_CACHE).then((cache) => {
      return cache.addAll(STATIC_ASSETS).catch(() => {
        console.log('[SW] Some static assets failed to cache');
      });
    })
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => {
      return Promise.all(
        keys.map((key) => {
          if (![CACHE_NAME, STATIC_CACHE, API_CACHE, IMAGE_CACHE].includes(key)) {
            return caches.delete(key);
          }
        })
      );
    })
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  const accept = request.headers.get('Accept') || '';
  const xrw = request.headers.get('X-Requested-With') || '';

  if (request.method !== 'GET' || request.mode === 'navigate') return;

  // Bypass SW for JSON/API/payment polling — never serve a cached 503 body
  if (
    xrw === 'XMLHttpRequest' ||
    accept.includes('application/json') ||
    url.pathname.includes('/api/') ||
    url.pathname.includes('check-status') ||
    url.pathname.includes('/webhook/') ||
    url.pathname.includes('/charge-momo') ||
    url.pathname.includes('/lookup-phone')
  ) {
    return;
  }

  if (API_ROUTES.some((route) => url.pathname.startsWith(route))) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          const clone = response.clone();
          caches.open(API_CACHE).then((cache) => {
            cache.put(request, clone);
          });
          return response;
        })
        .catch(() => {
          return caches.match(request).then((cached) => {
            if (cached) return cached;
            return new Response(
              JSON.stringify({ status: 'offline', message: 'You are offline' }),
              { headers: { 'Content-Type': 'application/json' } }
            );
          });
        })
    );
    return;
  }

  if (request.destination === 'image') {
    event.respondWith(
      caches.match(request).then(async (cached) => {
        if (cached && cached.ok) return cached;
        if (cached) {
          await Promise.all((await caches.keys()).map(async (key) => {
            const cache = await caches.open(key);
            const entry = await cache.match(request);
            if (entry && !entry.ok) await cache.delete(request);
          }));
        }
        const response = await fetch(request);
        if (response.ok) {
          const cache = await caches.open(IMAGE_CACHE);
          await cache.put(request, response.clone());
        }
        return response;
      })
    );
    return;
  }

  event.respondWith(
    caches.match(request).then((cached) => {
      const fetchPromise = fetch(request).then((response) => {
        if (response && response.status === 200) {
          const clone = response.clone();
          caches.open(STATIC_CACHE).then((cache) => {
            cache.put(request, clone);
          });
        }
        return response;
      }).catch(() => cached);
      return cached || fetchPromise;
    })
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});
