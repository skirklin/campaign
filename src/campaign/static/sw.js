// The service worker does two things.
//
// It receives what other apps share to Campaign (Android's share sheet, e.g. a
// transcript from Pixel Recorder). Android POSTs the share to /share; this holds
// it on the device and opens the app on #/share, where the DM picks the campaign
// and session. Holding it here, not posting it on, means nothing is lost to a
// sign-in on the way.
//
// And it keeps the app current. A browser checks for a new service worker each
// time the app opens, past its own cache, so this is the one file sure to arrive
// after a deploy: the app's scripts and styles are fetched past the browser's cache
// (a 304 when unchanged), and when a new worker takes over, the open app reloads
// once onto the new code. Everything else goes to the network as if this weren't
// here.

const SHARE_CACHE = "campaign-share";
const PENDING = "/share/pending";

let replacing = false; // a worker was running before this one: the open app has old code

self.addEventListener("install", () => {
  replacing = Boolean(self.registration.active);
  self.skipWaiting();
});

self.addEventListener("activate", (e) => e.waitUntil((async () => {
  await self.clients.claim();
  if (!replacing) return;
  for (const client of await self.clients.matchAll({ type: "window" })) {
    client.navigate(client.url).catch(() => {});
  }
})()));

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;
  if (e.request.method === "POST" && url.pathname === "/share") {
    e.respondWith(receive(e.request));
  } else if (e.request.method === "GET" && url.pathname.startsWith("/static/")) {
    e.respondWith(fetch(e.request, { cache: "no-cache" }));
  }
});

async function receive(request) {
  const form = await request.formData();
  // Shared with the audio too? The transcript is the text file.
  const files = form.getAll("file").filter((f) => typeof f !== "string" && f.size > 0);
  const file = files.find((f) => f.type.startsWith("text/") || /\.(txt|md)$/i.test(f.name)) || files[0];
  const isFile = Boolean(file);
  const shared = {
    name: isFile ? file.name : "",
    title: form.get("title") || "",
    text: isFile ? await file.text() : (form.get("text") || ""),
    at: new Date().toISOString(),
  };
  const cache = await caches.open(SHARE_CACHE);
  await cache.put(PENDING, new Response(JSON.stringify(shared), { headers: { "Content-Type": "application/json" } }));
  return Response.redirect("/#/share", 303);
}
