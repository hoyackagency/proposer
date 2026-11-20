/**
 * Starts the service worker (public/sw.js) that lets the installed app open quickly and without a connection.
 * Only in a built site: under the Vite dev server it would hold on to files the dev server wants to replace.
 */
export function registerServiceWorker(enabled: boolean = import.meta.env.PROD): void {
  if (!enabled || typeof navigator === "undefined" || !("serviceWorker" in navigator)) return;
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {
      // Not being able to register (private window, plain http) costs nothing but the offline copy.
    });
  });
}
