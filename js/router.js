/**
 * Path-based tab routing: https://…/explore-icrs-2026/<slug>.
 *
 * The inline script in index.html computes the app's base path (stripping any
 * trailing tab slug) and stores it on <html data-app-base>. 404.html redirects
 * deep links on static hosts (GitHub Pages) back to the base with ?route=<slug>.
 * Keep the slug list in sync with the regexes in index.html and 404.html.
 */

/** Internal tab id -> URL slug. */
const TAB_SLUGS = {
  map: "map",
  network: "network",
  emissions: "emissions",
  methods: "methods",
  share: "more",
};

/** URL slug (and legacy aliases) -> internal tab id. */
const SLUG_TABS = {
  map: "map",
  network: "network",
  emissions: "emissions",
  methods: "methods",
  more: "share",
  share: "share",
};

export function appBasePath() {
  const fromHtml = document.documentElement.dataset.appBase;
  if (fromHtml) return fromHtml;
  const path = location.pathname || "/";
  return path.endsWith("/") ? path : path.replace(/[^/]*$/, "");
}

export function tabForSlug(slug) {
  const key = String(slug || "").trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(SLUG_TABS, key) ? SLUG_TABS[key] : null;
}

/** Tab named by the current URL path, or null when the path is the app root. */
export function tabFromPath(pathname = location.pathname) {
  const base = appBasePath();
  if (!pathname.startsWith(base)) return null;
  return tabForSlug(pathname.slice(base.length).replace(/\/+$/, ""));
}

export function pathForTab(tab) {
  return `${appBasePath()}${TAB_SLUGS[tab] || TAB_SLUGS.map}`;
}
