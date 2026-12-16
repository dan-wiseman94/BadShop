// Only intercept navigations. Never cache tokens, projects, photos or RPC responses.
self.addEventListener('fetch', event => {
  if (event.request.mode !== 'navigate') return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<title>BadShop offline</title><h1>BadShop needs a connection</h1>' +
    '<p>Reconnect to your private server or use the Android app for on-device edits.</p>' +
    '<a href="/">Try again</a>',
    { headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' } },
  )));
});
