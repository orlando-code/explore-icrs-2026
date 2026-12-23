/**
 * Same-origin reverse proxy for the ICRS offset/contact API.
 *
 * Browsers (especially Chrome on iOS) often fail cross-origin fetch() to
 * *.fly.dev after Turnstile. Routing /explore-icrs-2026/api/* through this
 * Worker keeps the request first-party on orlando-codes.com.
 *
 * Deploy: npx wrangler deploy --config cloudflare/wrangler.toml
 * Secret (same value as the API's PROXY_SHARED_SECRET):
 *   npx wrangler secret put PROXY_SHARED_SECRET --config cloudflare/wrangler.toml
 */

const DEFAULT_UPSTREAM = "https://icrs-offset-api.fly.dev";
const PATH_RE = /^\/explore-icrs-2026\/api\/(contact|offsets)\/?$/;
// Same list as ALLOWED_ORIGINS in backend/fly.toml; override with the ALLOWED_ORIGINS var.
const DEFAULT_ALLOWED_ORIGINS =
  "https://orlando-codes.com,https://www.orlando-codes.com,https://orlando-code.github.io";
// Visitor address for the API's rate limits, trusted there only with the shared secret.
const CLIENT_IP_HEADER = "X-ICRS-Client-IP";
const PROXY_AUTH_HEADER = "X-ICRS-Proxy-Auth";

function allowedOrigins(env) {
  return new Set(
    String((env && env.ALLOWED_ORIGINS) || DEFAULT_ALLOWED_ORIGINS)
      .split(",")
      .map((value) => value.trim().replace(/\/$/, ""))
      .filter(Boolean),
  );
}

function corsHeaders(request, env) {
  const origin = (request.headers.get("Origin") || "").replace(/\/$/, "");
  const headers = {
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Max-Age": "86400",
    "X-Content-Type-Options": "nosniff",
  };
  if (origin && allowedOrigins(env).has(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
    headers.Vary = "Origin";
  }
  return headers;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const match = url.pathname.match(PATH_RE);
    if (!match) {
      return new Response("Not found", { status: 404, headers: corsHeaders(request, env) });
    }

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(request, env) });
    }

    if (request.method !== "GET" && request.method !== "POST") {
      return new Response(JSON.stringify({ error: "Method not allowed." }), {
        status: 405,
        headers: { "Content-Type": "application/json; charset=utf-8", ...corsHeaders(request, env) },
      });
    }

    const upstreamBase = String(env.UPSTREAM_ORIGIN || DEFAULT_UPSTREAM).replace(/\/$/, "");
    const upstreamUrl = `${upstreamBase}/api/${match[1]}${url.search}`;

    const clientIp = request.headers.get("cf-connecting-ip") || "";
    const headers = new Headers(request.headers);
    // Never pass on a visitor-supplied copy of the trusted headers.
    headers.delete(CLIENT_IP_HEADER);
    headers.delete(PROXY_AUTH_HEADER);
    if (env.PROXY_SHARED_SECRET && clientIp) {
      headers.set(CLIENT_IP_HEADER, clientIp);
      headers.set(PROXY_AUTH_HEADER, env.PROXY_SHARED_SECRET);
    }
    headers.delete("host");
    headers.delete("cf-connecting-ip");
    headers.delete("cf-ipcountry");
    headers.delete("cf-ray");
    headers.delete("cf-visitor");
    headers.delete("content-length");

    const init = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method === "POST") {
      init.body = request.body;
    }

    let upstream;
    try {
      upstream = await fetch(upstreamUrl, init);
    } catch {
      return new Response(JSON.stringify({ error: "Upstream email service unreachable." }), {
        status: 502,
        headers: { "Content-Type": "application/json; charset=utf-8", ...corsHeaders(request, env) },
      });
    }

    const responseHeaders = new Headers(upstream.headers);
    // The API's own CORS headers are replaced by ours (same allowlist).
    responseHeaders.delete("Access-Control-Allow-Origin");
    const localCors = corsHeaders(request, env);
    for (const [key, value] of Object.entries(localCors)) {
      responseHeaders.set(key, value);
    }

    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  },
};
