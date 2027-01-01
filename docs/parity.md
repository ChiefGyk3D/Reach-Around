<!-- SPDX-License-Identifier: Apache-2.0 -->
# Link parity check

`reach-around parity` compares a built site against a link list you exported from the old page and verifies the cutover gate checks (issue #340, epic #246; see `docs/research/beacons-parity.md`).

```
reach-around build --config site.yaml --out out --manifest out.manifest.json
reach-around parity --site out --expected old-links.json --config site.yaml --manifest out.manifest.json
```

It makes no network call and needs no token. It reads local files only and prints counts and generated synthetic references, never an input-derived id, page name, URL, label, tab title, or disclosure sentence, so the output is safe to paste into a pull request.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Parity: nothing differs and all cutover gate checks pass. |
| 1 | Differences or gate failures found. The output says how many of each kind. |
| 2 | Cannot tell: the export, redirect map, config, manifest, `_redirects`, or site could not be read (including symlinks, non-regular files, malformed JSON/YAML/CSV, duplicate keys, duplicate HTML attributes, or invalid `_redirects` rules), or the built pages hold no anchors at all (the parser would be stale). A message on stderr says which input and synthetic location failed, never an input-derived value. |

## The export (`--expected`)

The old provider's export is yours and stays out of the repository. Save the list as a `.csv` or `.json` file with one row per link:

CSV: a header row of `url,label` (or `url,label,affiliate` with `true`/`false`), then one row per link.

```
url,label,affiliate
tab:contact,Email,false
https://example.com/shop,Shop,true
https://example.org/,Home page,false
```

JSON: either a list of objects, or an object with a `links` list and an optional `tabs` list.

```json
{
  "tabs": ["Start", "More", "Contact"],
  "links": [
    {"url": "tab:contact", "label": "Email"},
    {"url": "https://example.com/shop", "label": "Shop", "affiliate": true}
  ]
}
```

Rules, all enforced:

- `url` must be an `http` or `https` URL with a host (no userinfo), or a valid internal `tab:<id>` / `tab:<id>#<fragment>` reference. `label` must be non-empty text. Optional `affiliate` must be a boolean (`true` or `false`). Anything else is exit 2, naming the row.
- Optional JSON `tabs` is a non-empty list of tab title strings or `{"title": "...", "id": "..."}` objects (at most 50 entries).
- At most 10,000 rows and 5 MiB. UTF-8 only. Duplicate JSON keys and unknown object fields are refused. Symlinks and non-regular files are refused.
- Row order is the order on the old page; list it that way if you want order checked.

## What is compared and verified

The link-comparison scope is a fixed list in `src/reach_around/linkparity.py`:

- the header icon row (`a.social`, label from its screen-reader text),
- link cards and the links inside sections (`a.link`, label from the title, not the subtitle),
- the profile card button (`a.profile-button`).

The header icon row and the profile card repeat on every tab, so they are read from the root page once. If a later tab's icon row or button differs from the root page's, that is reported as "icon row differs on N pages". Link cards are read from every tab page, in page order (root first, then by path).

Only tab pages are read (a page with a link list, smart-stack container, or the empty-tab note, excluding the standalone support page). The privacy page, media kit pages, and other pages are skipped, so they cannot cause a false icon-row difference. Internal icon targets are compared by where they resolve, not by their page-relative text. If no tab page is found, the result is exit 2.

Ignored on purpose in the link list: the skip link, the footer privacy link, the optional project credit link, and any other Reach Around-only anchor.

Before comparing, external URLs are normalized: scheme and host lower-cased, the default port and fragment dropped, an empty path read as `/`, the build's single `h=<label>` hop parameter stripped on the built side, and tracking parameters (`utm_*`, `fbclid`, `gclid`, `dclid`, `msclkid`, `igshid`, `mc_cid`, `mc_eid`) removed. Labels are compared ignoring case and extra whitespace.

### Internal `tab:` target resolution

Every in-scope internal anchor (and every internal `a.platform-link`) is resolved relative to its page against the built site:

- Unrendered `tab:` hrefs, disallowed schemes (`mailto:`, `javascript:`, etc.), path escapes (`..`), missing target pages, and missing `#fragment` element ids are reported as `broken internal` and fail with exit 1.
- Valid internal anchors are normalized to `tab:<id>` (or `tab:<id>#<fragment>`) and matched against `--expected`, so internal `tab:` targets are never silently skipped.
- When `--config` is passed, every non-dated `tab:` link in `creator.socials` and `tabs` is also checked to ensure it was rendered into the built site (`skipped config internal`).

### Affiliate `rel="sponsored"` and disclosure checks

- Every built tab page that contains any anchor with `rel` token `sponsored` must also render a non-empty footer `<p class="disclosure">` (excluding `<p class="disclosure copyright">`). Otherwise it is reported as `missing disclosure` and fails with exit 1.
- When `--expected` specifies `affiliate: true` or `false` on a link, or `--config` is passed, every matched link's `rel="sponsored"` token must match the configured/expected affiliate flag (`affiliate rel mismatch`).

### Tab bar verification (`--config` and JSON `tabs`)

- With `--config PATH` (loaded with strict YAML parsing: symlinks, non-regular files, duplicate keys, anchors, aliases, merge keys, and invalid configs are refused with exit 2):
  - Classic `tabs` layout: verifies every configured tab page exists in `--site`, and verifies every tab page's `<nav class="tabs">` links, labels (ignoring `<span class="live-badge">` text), order, and `aria-current="page"` match `tabs` in the config.
  - `sections` layout: verifies the root page exists without a tab bar and every non-empty subsequent tab section exists.
  - `stack` layout: verifies the root page, configured spoke pages, and compact screen pages (`/support/`, `/contact/`) exist, verifies every root and screen page's `<nav class="smart-screens">` targets, labels, order, and `aria-current="page"` match the config, and verifies pages without screens carry no unexpected tab/screen nav.
  - Verifies `site/_redirects` contains only valid root-relative rules with status `301` or `302` and matches `redirects` in the config.
- With `"tabs"` in `--expected` JSON, verifies the rendered tab bar titles (and optional ids), order, target page resolution, `aria-current="page"`, and cross-page consistency.

### Build manifest cross-check (`--manifest`)

With `--manifest PATH` (the JSON written by `reach-around build --manifest PATH`):

- Fails closed (exit 2) if the manifest is missing, unreadable, a symlink, a non-regular file, oversized, malformed JSON, repeats a key, or carries an unknown field.
- Cross-checks every external `a.link`, `a.platform-link`, and `a.profile-button` against `links` and `destination_kinds` in the manifest (keyed by `data-link-id` when click tracking is enabled, or by URL/kind multiset when click tracking is off).
- When the manifest includes optional `pages` or `redirects` fields, verifies published HTML pages and `site/_redirects` match (symlinks on `site/_redirects` fail closed with exit 2).

## Differences it names

Each kind is a count plus generated, bounded synthetic references (such as `page#N`, `page#N:link#M`, `config:tab#N:link#M`, `manifest:link#N`, `export#N`, or `rule#N`), never input-derived ids, page names, URLs, or labels.

| Line | Meaning |
|---|---|
| missing | In the export, nowhere on the site. |
| extra | On the site, nowhere in the export. |
| changed label | Same target, different label. |
| changed target | Same label, different target. |
| redirect only | The targets differ, but your redirect map links them (see below). Counts as a difference unless `--accept-redirects`. |
| duplicate in site / in export | The same link appears more times on one side than the other. Equal numbers of copies on both sides are parity. |
| reordered | Links that match but are out of order (`--ignore-order` turns this off). |
| broken internal | Internal anchor points to a missing page, missing `#fragment`, disallowed scheme, or unrendered `tab:` target. |
| skipped config internal | Internal `tab:` link in `--config` is missing from the built HTML. |
| tab bar issues | Missing tab page, missing nav bar, wrong tab labels/targets/order, or wrong `aria-current="page"`. |
| affiliate rel mismatch | Link is missing `rel="sponsored"` or carries it unexpectedly. |
| missing disclosure | Page has an affiliate (`rel="sponsored"`) link without a non-empty footer `<p class="disclosure">`. |
| manifest missing / extra / target mismatch | Built site links or `destination_kinds` disagree with `--manifest`. |
| manifest page mismatch | Published HTML pages disagree with `--manifest` `pages`. |
| manifest redirect mismatch | Built `_redirects` file disagrees with `--manifest` `redirects` or `--config` `redirects`. |

Matching goes in this order: same target and label, then same target, then a known redirect with the same label, then same label. What is left is missing, extra or a duplicate.

## Redirects (`--redirects`)

The script never follows a redirect. If you know the old page used a URL that now redirects to the new one (or the reverse), list it in a `.csv` (`from,to`) or `.json` (a list of `{"from": ..., "to": ...}`). Either direction matches. Then a link whose only difference is that redirect is reported as "redirect only", and `--accept-redirects` accepts it.

## Not covered

- Whether an external link answers over HTTP. Requesting each external URL once is a separate check; this tool never touches the network.
- Analytics numbers. `scripts/check-analytics.py` compares daily views and clicks with the old provider's export; see `docs/analytics-acceptance.md`.
