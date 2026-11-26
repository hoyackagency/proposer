import { useSyncExternalStore } from "react";

// Below Chakra's `md` breakpoint (768px) the app shows its phone layout. styles.css uses the same width.
export const PHONE_QUERY = "(max-width: 767px)";

function subscribe(onChange: () => void): () => void {
  if (typeof window === "undefined" || !window.matchMedia) return () => {};
  const media = window.matchMedia(PHONE_QUERY);
  media.addEventListener("change", onChange);
  return () => media.removeEventListener("change", onChange);
}

function isPhone(): boolean {
  return typeof window !== "undefined" && !!window.matchMedia && window.matchMedia(PHONE_QUERY).matches;
}

/** True while the window is phone-sized; follows rotation and resizing. */
export function usePhoneLayout(): boolean {
  return useSyncExternalStore(subscribe, isPhone, () => false);
}
