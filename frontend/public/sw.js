// Service worker for the installed app. It keeps the app's own files (the page, its script and styles, icons) so
// the app opens quickly and still opens with no connection. It never touches /api: proposals, quotes and files
// always come from the server, and nothing a signed-in person can see is stored here.
const CACHE = "proposer-shell-v1";
const SHELL = "/index.html";
const MAX_ENTRIES = 40;

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.add(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name !== CACHE).map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

async function keep(request, response) {
  if (!response.ok || response.type !== "basic") return;
  const cache = await caches.open(CACHE);
  await cache.put(request, response);
  // Builds leave differently named files behind; drop the oldest once there are too many.
  const keys = await cache.keys();
  const extra = keys.filter((key) => new URL(key.url).pathname !== SHELL).slice(0, Math.max(0, keys.length - MAX_ENTRIES));
  await Promise.all(extra.map((key) => cache.delete(key)));
}

// The page itself: the server's copy when it answers, the kept copy when it does not.
async function page(request) {
  try {
    const response = await fetch(request);
    await keep(SHELL, response.clone());
    return response;
  } catch (error) {
    const kept = await caches.match(SHELL);
    if (kept) return kept;
    throw error;
  }
}

// Built files carry a hash of their contents in the name, so a kept copy is never out of date.
async function builtFile(request) {
  const kept = await caches.match(request);
  if (kept) return kept;
  const response = await fetch(request);
  await keep(request, response.clone());
  return response;
}

async function staticFile(request) {
  try {
    const response = await fetch(request);
    await keep(request, response.clone());
    return response;
  } catch (error) {
    const kept = await caches.match(request);
    if (kept) return kept;
    throw error;
  }
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;
  if (request.mode === "navigate") event.respondWith(page(request));
  else if (url.pathname.startsWith("/assets/")) event.respondWith(builtFile(request));
  else if (url.pathname.startsWith("/icons/") || url.pathname === "/manifest.webmanifest") event.respondWith(staticFile(request));
});
