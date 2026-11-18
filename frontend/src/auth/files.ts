// Files and images the browser used to load by address (a link, an <img>, an <iframe>). Those cannot carry a
// sign-in, so with sign-in on they are fetched with it and shown from memory. With it off they stay plain addresses.
import { useEffect, useState, type MouseEvent } from "react";
import { authHeaders, supabaseConfigured } from "./supabase";

async function fetchFile(url: string): Promise<Response> {
  const response = await fetch(url, { headers: await authHeaders() });
  if (!response.ok) throw new Error((await response.text()) || response.statusText);
  return response;
}

function filenameOf(response: Response, url: string): string {
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  if (encoded) { try { return decodeURIComponent(encoded); } catch { /* fall through */ } }
  return /filename="?([^";]+)"?/i.exec(disposition)?.[1] ?? url.split("?")[0].split("/").pop() ?? "download";
}

/** Open a PDF or an image in a new tab; save anything else. The tab is opened before the fetch, while the click
 *  still counts as the person's. Other types are never shown: an HTML file opened from memory would run as this site. */
export async function openFile(url: string): Promise<void> {
  const tab = window.open("", "_blank");
  try {
    const response = await fetchFile(url);
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 5 * 60_000);
    if (tab && (blob.type === "application/pdf" || blob.type.startsWith("image/"))) {
      tab.location.href = objectUrl;
      return;
    }
    tab?.close();
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filenameOf(response, url);
    document.body.appendChild(link);
    link.click();
    link.remove();
  } catch (error) {
    tab?.close();
    window.alert(`Could not open the file: ${error instanceof Error ? error.message : String(error)}`);
  }
}

/** Props for a link to an API file: `<a {...fileLink(url)}>`. */
export function fileLink(url: string): { href: string; onClick?: (event: MouseEvent) => void } {
  if (!supabaseConfigured) return { href: url };
  return { href: url, onClick: (event) => { event.preventDefault(); void openFile(url); } };
}

/** An address an <img> can load: the API's own with sign-in off, otherwise one for the bytes fetched with the
 *  sign-in (undefined until they arrive, or when there is no image). */
export function useFileUrl(url: string | null | undefined): string | undefined {
  const [objectUrl, setObjectUrl] = useState<string>();
  useEffect(() => {
    if (!supabaseConfigured || !url) return;
    let live = true;
    let made: string | undefined;
    fetchFile(url).then((response) => response.blob()).then((blob) => {
      if (!live) return;
      made = URL.createObjectURL(blob);
      setObjectUrl(made);
    }).catch(() => { if (live) setObjectUrl(undefined); });
    return () => { live = false; setObjectUrl(undefined); if (made) URL.revokeObjectURL(made); };
  }, [url]);
  return supabaseConfigured ? objectUrl : url ?? undefined;
}

/** Props for an <iframe> that shows an API page: its address with sign-in off, otherwise its text as srcDoc (whose
 *  relative addresses, the fonts, still resolve against this site). */
export function useFrameSource(url: string): { src: string } | { srcDoc: string } {
  const [text, setText] = useState("");
  useEffect(() => {
    if (!supabaseConfigured) return;
    let live = true;
    fetchFile(url).then((response) => response.text()).then((body) => { if (live) setText(body); })
      .catch((error) => { if (live) setText(`<p style="font-family: sans-serif">Could not load the preview: ${String(error?.message ?? error).replace(/[<&]/g, "")}</p>`); });
    return () => { live = false; };
  }, [url]);
  return supabaseConfigured ? { srcDoc: text } : { src: url };
}
