import { useSyncExternalStore } from "react";

function subscribe(onChange: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener("online", onChange);
  window.addEventListener("offline", onChange);
  return () => {
    window.removeEventListener("online", onChange);
    window.removeEventListener("offline", onChange);
  };
}

/** False while the browser reports no connection. The installed app still opens then, but nothing loads. */
export function useOnline(): boolean {
  return useSyncExternalStore(subscribe, () => typeof navigator === "undefined" || navigator.onLine, () => true);
}
