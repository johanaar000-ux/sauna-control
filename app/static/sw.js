// Shell opens from cache while the free server wakes, then refreshes if the
// files on the server differ. API calls are never cached.
// Cache name changes drop a phone's old shell. CSS and JS are fetched with
// cache: "reload" so the browser HTTP cache cannot pin a stale stylesheet.
const CACHE = "sauna-shell-v2";
const SHELL = [
  "/",
  "/static/app.js",
  "/static/style.css",
  "/manifest.webmanifest",
  "/static/icon-180.png",
  "/static/icon-192.png",
  "/static/icon-512.png",
];
const CHECK = new Set(["/", "/static/app.js", "/static/style.css", "/manifest.webmanifest"]);

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await Promise.all(SHELL.map(async (path) => {
      const res = await fetch(path, { cache: "reload" });
      if (!res.ok) throw new Error(path);
      await cache.put(path, res);
    }));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

let reloadTimer = null;
function askReload() {
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(() => {
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
      for (const client of list) client.postMessage({ type: "shell-updated" });
    });
  }, 300);
}

async function handle(req) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(req);
  const pending = fetch(req, { cache: "reload" }).then(async (res) => {
    if (!res || !res.ok) return res;
    const path = new URL(req.url).pathname;
    if (cached && CHECK.has(path)) {
      const [prev, next] = await Promise.all([cached.clone().text(), res.clone().text()]);
      if (prev !== next) askReload();
    }
    await cache.put(req, res.clone());
    return res;
  }).catch(() => null);
  if (cached) return cached;
  const res = await pending;
  if (res) return res;
  return new Response("Offline", { status: 503, headers: { "Content-Type": "text/plain" } });
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname === "/sw.js") return;
  if (url.pathname !== "/" && url.pathname !== "/manifest.webmanifest" && !url.pathname.startsWith("/static/")) return;
  event.respondWith(handle(req));
});

self.addEventListener("push", (event) => {
  let data = { title: "Sauna", body: "The sauna was turned on" };
  try { if (event.data) data = Object.assign(data, event.data.json()); } catch (e) {}
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: "/static/icon-192.png",
      badge: "/static/icon-192.png",
      tag: data.tag || "sauna",
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
      for (const c of list) { if ("focus" in c) return c.focus(); }
      return self.clients.openWindow("/");
    })
  );
});
