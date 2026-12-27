/* ApexPump service worker: HTML is network-first so Phantom picks up new deploys. */
const CACHE = "apexpump-v11";
const SHELL = ["/manifest.json", "/static/manifest.json", "/static/icon-192.png", "/static/icon-512.png", "/static/solana-web3.iife.min.js"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname === "/ws") return;
  const isHtml = req.mode === "navigate" || url.pathname === "/" || url.pathname.endsWith(".html") || url.pathname === "/sw.js";
  if (isHtml) {
    event.respondWith(
      fetch(req, { cache: "no-store" })
        .catch(() => caches.match(req).then((hit) => hit || caches.match("/")))
    );
    return;
  }
  event.respondWith(
    fetch(req)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
        return res;
      })
      .catch(() => caches.match(req).then((hit) => hit || caches.match("/")))
  );
});
