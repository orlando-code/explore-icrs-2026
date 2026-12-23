# ICRS API proxy (Cloudflare Worker)

Chrome on iOS can fail cross-origin `fetch()` to `*.fly.dev` even after Turnstile
succeeds (the browser reports a generic network error). This Worker serves:

- `https://orlando-codes.com/explore-icrs-2026/api/contact`
- `https://orlando-codes.com/explore-icrs-2026/api/offsets`

and forwards to the Fly.io API so the browser stays on the first-party origin.

The static site already tries these same-origin URLs first (see `js/config.js`).

## Deploy the script

```bash
npx wrangler deploy --config cloudflare/wrangler.toml
```

## Settings

- **Allowed origins** — only `https://orlando-codes.com`, `https://www.orlando-codes.com`
  and `https://orlando-code.github.io` get CORS headers back (the same list as
  `backend/fly.toml`). Override with a comma-separated `ALLOWED_ORIGINS` Worker variable.
- **Visitor address for rate limiting** — Fly sees every proxied request as coming from
  Cloudflare, so all visitors share one rate-limit bucket unless the Worker passes the
  real address on. Set the same random secret here and on Fly:

  ```bash
  SECRET="$(openssl rand -hex 32)"
  flyctl secrets set PROXY_SHARED_SECRET="$SECRET" -a icrs-offset-api
  echo "$SECRET" | npx wrangler secret put PROXY_SHARED_SECRET --config cloudflare/wrangler.toml
  ```

  The Worker then sends `X-ICRS-Client-IP` (from `CF-Connecting-IP`) with
  `X-ICRS-Proxy-Auth`, and strips any copies a client tried to send. Without the
  secret nothing is added and the API behaves as before.

## Attach the route (required)

`orlando-codes.com` must be a zone on the **same** Cloudflare account you deploy
from. In the dashboard:

1. Workers & Pages → **icrs-api-proxy** → Triggers
2. Add route: `orlando-codes.com/explore-icrs-2026/api/*` (zone: orlando-codes.com)
3. Add route: `www.orlando-codes.com/explore-icrs-2026/api/*` if you use www

Confirm (should be `204`, not a GitHub Pages HTML 404):

```bash
curl -sS -D - -o /dev/null -X OPTIONS \
  'https://orlando-codes.com/explore-icrs-2026/api/contact' \
  -H 'Origin: https://orlando-codes.com' \
  -H 'Access-Control-Request-Method: POST' | head
```
