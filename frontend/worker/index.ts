// Cloudflare Worker in front of the static SPA. wrangler.jsonc routes only
// /tv/* and /movie/* here. Crawlers and link unfurlers, which don't run the
// SPA, get those pages with the title's own title, description and poster.
// Everyone else, and any failure, gets the normal asset response.

import { injectPreviewTags, isPreviewBot } from "./preview";

interface Env {
  ASSETS: Fetcher;
  API_URL: string;
}

const TIMEOUT_MS = 1500;
const DROP_HEADERS = ["content-length", "content-encoding", "transfer-encoding", "etag"];

export default {
  async fetch(request, env): Promise<Response> {
    const preview = await previewPage(request, env).catch(() => null);
    return preview ?? env.ASSETS.fetch(request);
  },
} satisfies ExportedHandler<Env>;

async function previewPage(request: Request, env: Env): Promise<Response | null> {
  if (request.method !== "GET" || !isPreviewBot(request.headers.get("user-agent"))) return null;
  const url = new URL(request.url);
  const match = /^\/(tv|movie)\/(\d+)\/?$/.exec(url.pathname);
  if (!match) return null;
  const kind = match[1] as "tv" | "movie";
  const id = match[2];

  const apiBase = (env.API_URL || "https://api.releaseradar.co").replace(/\/+$/, "");
  const signal = AbortSignal.timeout(TIMEOUT_MS);
  const [apiRes, pageRes] = await Promise.all([
    fetch(`${apiBase}/${kind === "tv" ? "tv" : "movies"}/${id}`, {
      signal,
      headers: { Accept: "application/json" },
    }),
    // "/" rather than "/index.html": Workers assets redirect /index.html to /.
    env.ASSETS.fetch(new URL("/", url)),
  ]);
  if (!apiRes.ok || !pageRes.ok) return null;

  const data = (await apiRes.json()) as {
    name?: string;
    title?: string;
    overview?: string | null;
    poster_path?: string | null;
  };
  const title = (kind === "tv" ? data.name : data.title)?.trim();
  if (!title) return null;

  const html = injectPreviewTags(await pageRes.text(), {
    kind,
    id,
    title,
    overview: data.overview,
    posterPath: data.poster_path,
  });

  const headers = new Headers(pageRes.headers);
  for (const h of DROP_HEADERS) headers.delete(h);
  headers.set("content-type", "text/html; charset=utf-8");
  headers.set("cache-control", "public, max-age=0, s-maxage=3600, stale-while-revalidate=86400");
  return new Response(html, { status: 200, headers });
}
