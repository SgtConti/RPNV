/* RPNV – shows browser notifications (Web Push, see rnv/webpush.py). It neither caches nor intercepts pages. */
"use strict";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let message = {};
  try {
    message = event.data.json();
  } catch (error) {
    // Browsers expect a notification for every push message, even one that cannot be read.
  }
  event.waitUntil(
    self.registration.showNotification(message.title || "RPNV", {
      body: message.body || "",
      lang: message.lang || "",
      silent: Boolean(message.silent),
      icon: "/static/icon-192.png",
      data: { url: message.url || "/manage" },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow(event.notification.data.url));
});
