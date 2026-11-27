import { useEffect } from "react";
import { useLocation, useRouteError } from "react-router-dom";
import { ErrorState } from "../components/common/states";

const preloadErrors = new WeakSet<Error>();
const reloadTimeKey = "sakura:webui-reload-at";
const reloadCooldownMs = 30_000;
const base = import.meta.env.BASE_URL;

window.addEventListener("vite:preloadError", (event) => {
  const { payload } = event as Event & { payload?: unknown };
  if (payload instanceof Error) preloadErrors.add(payload);
});

function entryModule(html: Document) {
  return html
    .querySelector(`script[type="module"][src^="${base}assets/"]`)
    ?.getAttribute("src");
}

async function reloadUpdatedBundle(signal: AbortSignal) {
  const currentEntry = entryModule(document);
  if (!currentEntry) return;
  const failedUrl = window.location.href;

  try {
    const response = await fetch(`${base}login`, {
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
      signal,
    });
    if (
      !response.ok ||
      !response.headers.get("content-type")?.startsWith("text/html")
    )
      return;
    const html = new DOMParser().parseFromString(
      await response.text(),
      "text/html",
    );
    const nextEntry = entryModule(html);
    if (
      !nextEntry ||
      nextEntry === currentEntry ||
      signal.aborted ||
      failedUrl !== window.location.href
    )
      return;

    // A tab can hit different revisions during a rollout. Limit automatic reloads.
    const now = Date.now();
    if (now - Number(sessionStorage.getItem(reloadTimeKey)) < reloadCooldownMs)
      return;
    sessionStorage.setItem(reloadTimeKey, String(now));
    window.location.reload();
  } catch {
    // The route error keeps navigation and manual retry available.
  }
}

export function RouteError() {
  const error = useRouteError();
  const { key } = useLocation();
  useEffect(() => {
    if (!(error instanceof Error) || !preloadErrors.has(error)) return;
    const controller = new AbortController();
    void reloadUpdatedBundle(controller.signal);
    return () => controller.abort();
  }, [error, key]);

  return <ErrorState retry={() => window.location.reload()} />;
}
