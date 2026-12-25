// Gate service worker. Push still works. The app shell is not cached here, so a
// phone that saved the new page cannot keep serving it to Dad. Old shell caches
// (sauna-shell-v1 and later) are deleted as soon as this worker takes over.
// shell v3: measured peak on the family board.
self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k.startsWith("sauna-shell")).map((k) => caches.delete(k)));
    await self.clients.claim();
    const list = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of list) client.postMessage({ type: "shell-reset" });
  })());
});

self.addEventListener("fetch", () => {
  // Leave every request to the network. Caching the shell would pin Aaron's page
  // on a phone that later signs in as someone else.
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
