# Config reference

A Reach-Around site is described by one YAML file, usually `site.yaml`. The
loader reads it with strict rules (see "What the loader refuses"), then the
models check every field (see "Fields"). Any failure is reported as one error
that names the file, and, where it is known, the line or the dotted key path.

This is a complete, valid config. The test
`tests/test_docs_examples.py::test_config_doc_example_validates` loads this
first block, so it cannot drift from the code. All names and URLs are made up.

```yaml
version: 1
timezone: America/New_York
creator:
  name: Example Creator
  avatar: https://example.com/avatar.png
  socials:
    - name: Example Video
      url: https://video.example.com/@example
      icon: video
disclosure: This page uses affiliate links. Example Creator may earn a commission.
analytics:
  page_views: true
  route: /e/v/
tabs:
  - id: start-here
    title: Start Here
    blocks:
      - id: home-page
        title: Example Home Page
        subtitle: The main site
        url: https://example.com/
      - id: gear-picks
        title: Gear Picks
        subtitle: Things used on the show
        collapsed: true
        links:
          - id: example-mic
            title: Example Microphone
            url: https://shop.example.com/mic?ref=example
            affiliate: true
          - id: example-stand
            title: Example Boom Stand
            url: https://shop.example.com/stand
  - id: events
    title: Events
    blocks:
      - id: spring-meetup
        title: Spring Meetup Tickets
        url: https://tickets.example.invalid/spring
        show_from: 2027-03-01
        show_until: 2027-04-15
```

Another full file lives at `examples/instance/site.yaml`.

Every model rejects keys it does not know and is read-only once loaded. A typo
such as `titel:` is an error, not a silently ignored line.

## Shared types

| Name | Rule |
| --- | --- |
| Title | text, 1 to 200 characters |
| Subtitle | text, 1 to 500 characters |
| Slug | `^[a-z0-9][a-z0-9-]{0,39}$`: lowercase letters, digits and hyphens, starts with a letter or digit, 1 to 40 characters |
| HTTPS URL | at most 2048 characters; scheme must be `https`; must have a host; no spaces or control characters; no user name or password; valid port if one is given |
| Tab link | `tab:<tab-id>` or `tab:<tab-id>#<fragment>`, lowercase scheme; the tab must exist; fragment 1 to 40 characters of `a-z0-9-`. Allowed instead of an HTTPS URL on a link `url` and a social `url` (not with `affiliate`). See [customizing](customizing.md#linking-to-another-tab) |
| Date | `YYYY-MM-DD`, written either as a plain YAML date or a quoted string. Timestamps such as `2027-02-01 10:00:00` are refused |

Text is stored as written. HTML in a title is not stripped; the page builder
escapes it when it renders.

## Fields

### Top level (`SiteConfig`)

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `ai` | AISettings | disabled | optional owner-side AI drafting caps and providers; see [`ai`](#ai) and [sponsor](sponsor.md#8-optional-ai-helper-caps-and-providers) |
| `deals` | DealsConfig | absent | optional local sponsor pipeline; see [`deals`](#deals), [deals](deals.md), and [sponsor](sponsor.md#6-local-deal-pipeline-reminders-and-notifications) |
| `version` | integer | required | must be exactly `1` |
| `creator` | Creator | required | see below |
| `tabs` | list of Tab | required | at least one tab |
| `page` | Page | classic layout | production smart stack settings; see [`page`](#page) |
| `disclosure` | text or Disclosure | none | the footer line for affiliate links; see [`disclosure`](#disclosure) |
| `timezone` | text | `America/New_York` | must be a known IANA zone name; decides which calendar day "today" is for scheduled links |
| `cutover_date` | date | absent | optional; the UTC calendar day the site went live (`YYYY-MM-DD`); see [`cutover_date`](#cutover_date) |
| `page_layout` | `tabs` or `sections` | `tabs` | `sections` puts every tab after the first on one page as native `<details>` sections; see [`page_layout`](#page_layout) |
| `title_template` | text | `{tab} - {creator}` | how page titles are built; see [Page titles](#page-titles) |
| `theme` | Theme | defaults | colors, fonts, background and shape; see [`theme`](#theme) |
| `features` | Features | click tracking on, kit gate off | switches for features that collect data; see [`features`](#features) |
| `privacy` | Privacy | defaults | wording and retention for the privacy page; see [`privacy`](#privacy) |
| `footer` | Footer | credit on | the "Made with Reach Around" link in the footer; see [`footer`](#footer) |
| `robots` | Robots | absent | optional; when present the build writes `robots.txt`; see [`robots`](#robots) |
| `redirects` | Redirects | absent | optional; writes a Cloudflare Pages `_redirects` file for old paths; see [`redirects`](#redirects) |
| `analytics` | Analytics | page views off | optional page-view counting; see [`analytics`](#analytics) |
| `store` | StoreConfig | SQLite at `data/reach-around.db` | where the snapshot store lives; see [`store`](#store) |
| `profile_card` | ProfileCard | none | name, topic chips and a media-kit button after the content of every page; see [`profile_card`](#profile_card) |
| `site_nav` | SiteNav | none | the creator's own sites as a bar above the page and a family line in the footer; see [`site_nav`](#site_nav) |
| `support` | SupportPage | none | the support page at `/support/`, where the crypto addresses live; see [`support`](#support) |
| `numbers` | NumbersConfig | none | where each platform's follower count comes from, for `reach-around counts refresh`; see [`numbers`](#numbers) |
| `kit` | KitConfig | absent | optional media kit content and its display policy; see [`kit`](#kit) |

Ids must be unique across the whole site: every tab id, every block id (links
and sections) and every link id inside a section share one pool. Reusing an
id anywhere is refused, with the message `duplicate id 'x': ids must be unique`.

```yaml
timezone: Europe/Berlin
disclosure: Some links are affiliate links.
```

### `disclosure`

A small line at the bottom of the page. Write it as plain text, or as a
mapping. Leave the key out and no disclosure is ever shown.

| Key | Type | Default | Constraints |
| --- | --- | --- | --- |
| `text` | text, 1-500 characters | a neutral built-in sentence | Plain text: no control, bidi or zero-width characters, no leading or trailing space, no links, `www.` hosts or `@` addresses. Escaped on the page. |
| `show` | `true` or `false` | `true` | `false` hides it without deleting the text. |
| `always` | `true` or `false` | `false` | `true` shows it on every page; otherwise only on a page with a visible affiliate link. |

The built-in sentence is: "Some links on this page may be affiliate links.
Purchases made through them may earn the creator a small commission at no extra
cost to the buyer, without affecting their recommendations." Your own wording
belongs in your config, for example:

```yaml
disclosure:
  text: Some links here are affiliate links. If you buy through them, I may earn a small commission at no extra cost to you, but it NEVER changes what I recommend.
```

### `store`

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `kind` | `sqlite` or `postgres` | `sqlite` | `postgres` is not built yet |
| `path` | text | `data/reach-around.db` | the SQLite file; created mode 0600 in a 0700 directory |
| `dsn_env` | `REACH_AROUND_DSN` or none | none | the one fixed environment variable name holding a Postgres DSN; required for `postgres`; never a DSN or password |

Run `reach-around store status --config site.yaml` to see applied and pending
migrations and `reach-around store migrate --config site.yaml` to apply them.
A SQLite store is copied to `<file>.pre-<version>` first (three copies kept).
The engine checks the fixed name again when the connection setting is used and
refuses a changed name or type without printing its content.

### `creator`

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `name` | Title | required | |
| `title` | page title text | none | The whole-site title; see [Page titles](#page-titles). |
| `description` | plain text, 1 to 160 characters | `Links and socials from <name>.` | The short text search engines show under the page title (`<meta name="description">`). Every page carries it. One line, no control characters, no leading or trailing space. |
| `avatar` | HTTPS URL or local image path | none | A relative path such as `media/avatar.png` is copied from the instance directory to the same path in the site. |
| `favicon` | local image path | none | The browser tab icon. Same rules as a local `avatar`; an https URL is refused. |
| `share_image` | local image path | none | Enables Open Graph and Twitter card metadata. The image is fingerprinted and gets an absolute same-origin URL when `page.url` is set; without `page.url`, image and page URL tags are omitted and the card falls back to `summary`. |
| `theme_color` | hex color | none | Browser UI color in `#rgb`, `#rgba`, `#rrggbb`, or `#rrggbbaa` form. |
| `apple_touch_icon` | local image path | none | Apple touch icon. Same validation, size cap, and fingerprinting as `favicon`. |
| `header` | `compact`, `centered`, `hero` | `compact` | See [layouts and headers](#blocks-layouts-and-headers). |
| `socials` | list of Social | empty list | |

```yaml
creator:
  name: Example Creator
  avatar: media/avatar.png
  favicon: media/favicon.png
  share_image: media/share.png
  theme_color: "#16181d"
  apple_touch_icon: media/apple-touch-icon.png
```

### `creator.socials[]` (`Social`)

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `name` | Title | required | |
| `url` | HTTPS URL or Tab link | required | |
| `icon` | Slug | required | |
| `rel_me` | boolean | `false` | Adds `me` to the external link's `rel` attribute for identity verification, including Mastodon profile verification. |

```yaml
socials:
  - name: Example Chat
    url: https://chat.example.invalid/example
    icon: chat
    rel_me: true
```

### `tabs[]` (`Tab`)

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `id` | Slug | required | unique across the site |
| `title` | Title | required | the label in the navigation |
| `intent` | `watch`, `videos`, `follow`, `community`, `support`, `work`, `shop`, `blog`, `gear`, `services`, `more`, `hire`, `free`, `paid`, `crypto` or `contact` | none | Required by `page.layout: stack`; the tab becomes an ordered group and its title becomes the group heading. Each intent appears once per screen. |
| `screen` | `support` or `contact` | none (the home screen) | Only with `page.density: compact`: draw the group on its own screen at `/support/` or `/contact/` instead of the home screen; see [Screens](#screens). |
| `note` | plain text, 1 to 160 characters | none | Only with `page.density: compact`: one line under the group heading (an affiliate line, or the sentence of a hire block). Escaped, never markup; no control characters, no leading or trailing space. |
| `page_title` | page title text | none | Replaces the whole browser title of this tab's page; see [Page titles](#page-titles). It is not called `title` because that key is the navigation label. |
| `open` | true or false | unset | Only with [`page_layout: sections`](#page_layout): whether this tab's section starts open. Unset opens the first section only. |
| `blocks` | list of Link or Section | required | may be empty |

A block is a section if it has a `links` key, otherwise a link.

```yaml
tabs:
  - id: socials
    title: Socials
    blocks: []
```

### Link (a block, or inside a section)

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `id` | Slug | required | unique across the site |
| `title` | Title | required | |
| `url` | HTTPS URL or Tab link | required | A Tab link is same-site: no `rel`, `target` or click ping, and it is left out of `manifest.json` |
| `subtitle` | Subtitle | none | |
| `icon` | Slug | none | |
| `image` | local image path | none | A round thumbnail; wins over `icon`. Same path rules as a local `avatar`, file at most 256 KiB. See [Link thumbnails](customizing.md#link-thumbnails). |
| `image_alt` | text | empty | At most 120 characters; empty means decorative. Refused without `image`. |
| `affiliate` | `true` or `false` (a real boolean; `yes` or `"true"` is refused) | `false` | Marks a link you earn from. It gets `rel="sponsored noopener noreferrer"` and turns the page's disclosure line on. |
| `internal` | `true` or `false` (a real boolean) | `false` | Marks a link to another site of yours that the same collector counts. The build writes `?h=<analytics.hop_label>` on it (or `&h=` after an existing query, before any `#fragment`, which stay as written) so the funnel's hop table can say which of your sites the visitor came from. Needs `analytics.hop_label`, a link host listed in `analytics.other_sites`, and a url with no `h` parameter of its own; refused with `affiliate` or a `tab:` url. Outside links never get it. The `h` is part of the address the build writes, so it works with scripts off. |
| `show_from` | Date | none | first day the link shows |
| `show_until` | Date | none | last day the link shows; must not be before `show_from` (the same day is fine) |

```yaml
- id: spring-meetup
  title: Spring Meetup Tickets
  url: https://tickets.example.invalid/spring
  show_from: 2027-03-01
  show_until: 2027-04-15
```

### Section (a block that groups links)

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `id` | Slug | required | unique across the site |
| `title` | Title | required | |
| `subtitle` | Subtitle | none | |
| `collapsed` | boolean | `true` | start folded |
| `links` | list of Link | required | sections do not nest |

```yaml
- id: gear-picks
  title: Gear Picks
  collapsed: false
  links:
    - id: example-stand
      title: Example Boom Stand
      url: https://shop.example.com/stand
```

## `page`

`page.layout: stack` selects the owner-approved smart stack. It is dark-only
and renders the tabs as ordered groups on one page. The `watch` intent supplies
the two primary Watch links. Every other group must contain 2 to 6 links,
directly or inside link sections. Other block types are refused so content is
never silently omitted. A config without `page`, or with `layout: classic`,
keeps the existing tab or sections layout.

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `layout` | `classic` or `stack` | `classic` | `stack` requires the remaining fields and a dark theme. |
| `status.text` | Subtitle | none | Required owner-written live or next-stream line. |
| `status.schedule` | Subtitle | none | Optional second schedule line. |
| `watch` | list of link ids | empty | Exactly two with `stack`, naming one Twitch-icon link and one Kick-icon link. Config order is display order and both links receive identical treatment. |
| `density` | `comfortable` or `compact` | `comfortable` | Needs `layout: stack`. `compact` draws every group as a grid of icon-over-label tiles; see [Compact grid](#compact-grid). |
| `live_badges` | boolean | `false` | Needs `layout: stack` and a real boolean. Adds an empty, hidden LIVE / OFFLINE badge to each of the two Watch links (identical markup for Twitch and Kick) and one polite status region, and publishes the `live.js` script on the home page. The script reads the same-origin `/e/live` document; see [Live badges on the Watch links](live.md#live-badges-on-the-watch-links). Off, nothing is added. |
| `featured.link` | link id | none | One link promoted above the groups. It must exist in a tab, and `page.featured` needs `layout: stack`. |
| `featured.kicker` | text, 1 to 60 characters | none | Required with `featured`. A short plain-text label above the link, such as `New this week`. No control characters, no leading or trailing space. |
| `featured.show_from`, `featured.show_until` | date `YYYY-MM-DD` | none | Optional, inclusive days. Like the same keys on a link, they are compared with the day of the build; `show_until` must not be before `show_from`. Outside the window the slot is not rendered. |
| `url` | HTTPS origin | none | The site origin for canonical links in every layout and absolute social-preview image URLs; no path, query, or fragment. When set, every ordinary page also carries `og:url` with the same value as its canonical link, with or without a `share_image` (#343). |
| `noindex` | boolean | `false` | Set `true` only on a non-production host (staging, test). Every ordinary page gets `<meta name="robots" content="noindex">` and `robots.txt` disallows all crawlers, keeping any `robots.block` names. Off, nothing changes and the site stays indexable. Must be a real boolean. See [Keeping a host out of search](#keeping-a-host-out-of-search). |

With `layout: stack`, every tab needs a distinct `intent`, there must be exactly one `watch` tab, and the two `watch` links cannot be scheduled (`show_from`, `show_until`). The validator enforces these only for that layout. Tabs provide the group order and headings. The standard information order is
`videos`, `follow`, `community`, `support`, `work`, `shop`, `blog`; config order
is authoritative. The generated page is a deck (#677): every region is a tile
on the dark ground, with a small mono kicker for a heading.

| Width | Arrangement |
| --- | --- |
| Under 48 rem (phones) | One column. The Watch tile (status text and the two Watch links) comes first, then the featured card, then a row of jump chips (in-page links, one per group, no script), then the groups in config order. |
| 48 rem and up | Two columns. The Watch tile and the featured card run full width; groups pair up in config order. The jump chips are hidden. |
| 64 rem and up | Twelve columns, up to 90 rem wide. With `featured`, the featured card takes four columns beside the Watch tile (eight); without it the Watch tile takes the row. `follow` spans eight columns and every other group four, in config order, so Follow pairs with Community. |

Only the `support` tile uses the brand plate color; amber stays on the buttons,
the kickers and the focus ring. Print drops the chips and the grid. The group
sections carry a `smart-group-<intent>` class for site CSS. Every link remains
keyboard operable, targets stay at least 44 px tall, and the layout reflows at
320 px and 200% zoom.

```yaml
page:
  layout: stack
  status:
    text: Live Friday at 8 PM Eastern
    schedule: "Next stream: November 13"
  watch: [watch-one, watch-two]
tabs:
  - id: watch
    title: Watch
    intent: watch
    blocks:
      - id: watch-one
        title: Watch one
        url: https://example.com/watch-one
        icon: twitch
      - id: watch-two
        title: Watch two
        url: https://example.com/watch-two
        icon: kick
```

### The featured slot

`page.featured` promotes one link between the Watch links and the groups. There
is at most one: a list is refused. The link also stays in its own group, and
clicks on either copy are counted for the same link id. Outside its dates, or
while the link itself is hidden by its own `show_from` or `show_until`, the slot
is not rendered at all. The validation errors use fixed wording:

- `page.featured link id 'x' is missing`
- `page.featured accepts one link, not a list`
- `page.featured needs page.layout: stack`

```yaml
page:
  featured:
    link: follow-one
    kicker: New this week
    show_from: 2027-03-01
    show_until: 2027-03-31
```

### Compact grid

`page.density: compact` is the phone-first arrangement: every link is one
icon-over-label tile (a mark, the title, no subtitle), every group has a named
heading and stays open, and nothing sits behind a tab, an accordion or a
script. The status line stays under the Watch heading. A tile is at least 44 px
tall and wide, the page is dark only, and it works with JavaScript off. The
example is [`examples/instance/site-link-grid.yaml`](../examples/instance/site-link-grid.yaml).

- The `watch` group draws all of its links (2 to 6), not only the two named in
  `page.watch`; Twitch, Kick and any other link there are the same tile. The
  two named links still take the LIVE badge when `live_badges` is on.
- Every other group takes 2 to 6 links and may set `columns` (1 to 6, a whole
  number): tiles per row. The Watch group sets no `columns`: the validator
  refuses it there and its count is automatic. Unset, a group of up to five links shares one row and
  six links make two rows of three. A short last row stretches (five links in
  three columns draw 3 + 2). `columns` needs `density: compact`.
- Not available with `compact`: `page.featured`, `collapsed`, `spoke` and
  `style` (they hide or restyle links), so the validator refuses them.
- A link's own `show_from` and `show_until` still apply: today's group shows
  every link that is inside its window, and a group with none left is dropped,
  heading and all (the Watch group keeps the two `page.watch` links, which
  cannot be scheduled).
- A label is clipped to two lines with an ellipsis inside its tile, so a long
  or unbroken title never reaches the next tile. Where a row of four to six
  tiles would be narrower than 44 px (a very narrow screen or a large zoom),
  the group falls back to three across and the last short row wraps to the left;
  narrower than three tiles it goes two across, then one, so a tile is never
  under 44 px wide and the page does not scroll sideways. This holds down to a
  240 px wide screen (a group is then at least 48 px wide: one 44 px tile plus
  its 4 px of gap); a tile cannot be both 44 px wide and inside a narrower
  container, so below that width the guarantee does not apply.
- The `gear`, `services`, `more` and `hire` intents exist for the groups the grid
  uses (a hardware section, a software and services section, Website, GitHub,
  Email and RSS, a hire-me group); each may appear once per screen like every
  intent. Keep each recommendation group to what you actually use, and mark every
  link you earn from with `affiliate: true`: it then carries
  `rel="sponsored noopener noreferrer"` and the page shows the
  [`disclosure`](#disclosure) line. A page with no flagged link shows no
  disclosure (unless `disclosure.always` is on). A `hire` group is exactly one link
  and sets no `columns`: it draws as one separate panel (see [Screens](#screens)). Name the gear group anything you like in its
  tab `title`.
- Tile height follows the viewport height, from the tap size up to 4.5 rem, so
  the example (eight rows of tiles) fits 390x844, 390x664 and 360x640 with no
  scroll. Past about eight rows the tiles stay at the tap size and the page
  scrolls rather than shrinking a target. On a short screen (under 43.75 rem
  tall) the avatar is not drawn and the gaps tighten; the schedule line stays.
  One line of schedule still fits the three phone sizes without scrolling; a
  schedule long enough to wrap to a second line may scroll the page by that
  line, because configured content is never removed to save space.
- Desktop (48 rem and up): one centered column up to 72 rem, the Watch group on
  top, then the groups three across (a group of five or six tiles takes two
  columns). Groups keep their config order, which is also the keyboard order, so
  a short row can leave a gap rather than pull a later group forward.

```yaml
page:
  layout: stack
  density: compact
  status:
    text: Live Friday at 8 PM Eastern
  watch: [live-twitch, live-kick]
tabs:
  - id: support
    title: Support
    intent: support
    columns: 3
    blocks:
      - { id: sup-patreon, title: Patreon, url: "https://example.invalid/p", icon: patreon }
      - { id: sup-kofi, title: Ko-fi, url: "https://example.invalid/k", icon: kofi }
      - { id: sup-merch, title: Merch, url: "https://example.invalid/m", icon: merch }
```

### Screens

With `page.density: compact` a group may leave the home screen: set `screen:
support` or `screen: contact` on its tab. Each screen in use becomes its own page
(`/support/`, `/contact/`) with the same tiles and no tab switching, and every
compact page shows one tab bar (Links, then Support and Contact where used) above
the groups. A site that sets no `screen` writes one page and no tab bar, exactly as
before. The example is
[`examples/instance/site-link-screens.yaml`](../examples/instance/site-link-screens.yaml).

- The home screen holds the groups with no `screen`, and always the Watch group
  with the status line (the Watch group takes no `screen` and no `note`). A
  screen page has no Watch group, no status line and no LIVE badge script. It
  loads no script of its own: the click-count script is present only when
  `features.click_tracking` is on, and the page-view and beacon scripts only when
  `analytics.page_views` and the beacon frame are on, exactly as on the home page.
  With all of those off a screen page holds no `<script>` at all.
- Which intent goes where, and in what order (refused otherwise): the Support
  screen takes `free`, `paid` and `crypto`, in that order ("Free ways to help",
  "Paid ways to help" with Patreon, Ko-fi, a stream tip and merch, then "Crypto
  tips"); the Contact screen takes `contact`, then `hire` ("Get in touch", then
  the hire panel). Each of those groups is optional, but none may repeat or come
  out of order, and no other intent (`follow`, `gear`, `support`) sits on a
  screen. `free`, `paid`, `crypto` and `contact` are refused on the home screen;
  `hire` may sit on the home screen or the Contact screen.
- The `crypto` group is a set of tiles that link inside this site (`tab:` links,
  no image, no outbound URL) and never holds an address, a QR code, a form or a
  frame: payment instructions stay on the structurally checked
  [`support:`](#support) page, which a Support screen cannot share a path with,
  so a Support screen's crypto group can only point at a place inside the site.
  The build reads the finished crypto group again and fails if it holds an
  outbound link, a form, a frame, an image or a script.
- A screen whose links are all outside their `show_from`/`show_until` window
  today is not built and has no tab in the bar (the day's build decides, as for a
  group); a `hire` panel whose one link is outside its window is dropped.
- `note` prints one plain line under a heading. Put the sentence that tells a
  reader a link is free but earns you a commission there (the Support example
  names the gear section, "Gear I Use"); mark each such link `affiliate: true` so
  it carries `rel="sponsored"` and the site-wide [`disclosure`](#disclosure) line
  shows on that screen. The disclosure line appears only on a screen that has an
  affiliate link.
- A `hire` group is a separate panel: a warm dark fill, a thick amber left edge,
  its `note` sentence and one solid amber button. It is never drawn as a tile
  among the social links. The engine names no business: the heading, sentence and
  link are yours.
- A `tab:` link to a group on a screen resolves to that screen's page (`support/#group-free`
  from the home screen, `../#group-videos` back).
- Refused with a fixed reason: `screen` or `note` without `density: compact`; a
  Watch group with a `screen` or `note`; a `support` screen together with a
  [`support:`](#support) page (both take `/support/`); a screen whose path is the
  first segment of `analytics.route`; a `hire` group with other than one link or
  with `columns`; a second group with the same intent on one screen; a `note`
  with a control character, an edge space, or over 160 characters.
- Fit: each screen is one phone screen at 390x844, 390x664 and 360x640 and one
  1878x930 window with no scroll, every tile and tab at least 44 px each way, dark
  only. The tab bar takes one 44 px row, so a home screen with a tab bar keeps
  about one row fewer than one without: the example drops its home Support group
  (it lives on the Support screen). More groups than fit still scroll rather than
  shrink a target.

### Collapsed groups

`collapsed: true` on a tab renders that group as a native `<details>` element,
closed on load. It is read only with `page.layout: stack`, is `false` by
default, and the Watch group cannot be collapsed, so required content is never
hidden unless you ask for it.

```yaml
tabs:
  - id: shop
    title: Shop
    intent: shop
    collapsed: true
    blocks:
      - id: example-stand
        title: Example Boom Stand
        url: https://shop.example.com/stand
      - id: example-mug
        title: Example Mug
        url: https://shop.example.com/mug
```

The group heading sits inside the summary. The whole summary row is a target at
least 44 px tall, it takes the site focus ring, and Enter or Space opens it
with no script. Print styles open the group, so the links appear on paper (in
browsers that support the `::details-content` selector). Links in a collapsed
group are still counted by click tracking when click tracking is on. The
group's links still count toward the 2 to 6 links rule.

### Group styles

`style` on a tab chooses how the smart stack draws that group's links:
`buttons` (the default, today's tiles), `rows` or `icons`. It is read only with
`page.layout: stack`; any other word is refused (the error names the three
words and never prints the value you wrote). The Watch group has no style, so
the Twitch and Kick pair is always drawn the same way.

| Style | What it draws |
| --- | --- |
| `buttons` | The tiles of a stack with no `style`. Output is unchanged. |
| `rows` | A compact single-column row per link: icon, title and subtitle on one line (they wrap on a narrow screen), at least 44 px tall. Same links, same click counting and attributes; the group still holds 2 to 6 links. |
| `icons` | An icon-only row for the Follow group, fed from `creator.socials` in that order. Each icon is a link whose accessible name is the `name` you wrote for that social, with a 44 px target. A social with no drawn icon shows its name instead. |

`icons` is for the `follow` intent only, needs at least one entry in
`creator.socials`, and the tab lists no links of its own (`blocks: []`), so no
link is written twice in the config. (The page still shows the socials twice,
in the header and in the Follow group.) It is exempt from the 2 to 6 links rule, and social
links are not click counted (the header's are not either).

```yaml
creator:
  name: Example Creator
  socials:
    - { name: Twitch, url: "https://twitch.example.com/example", icon: twitch }
    - { name: Kick, url: "https://kick.example.com/example", icon: kick }
tabs:
  - id: follow
    title: Follow
    intent: follow
    style: icons
    blocks: []
  - id: shop
    title: Shop
    intent: shop
    style: rows
    blocks:
      - id: example-stand
        title: Example Boom Stand
        subtitle: The one on my desk
        url: https://shop.example.com/stand
      - id: example-mug
        title: Example Mug
        url: https://shop.example.com/mug
```

All three styles use the same dark-theme color pairs (AA contrast 4.5:1 or
better), the site focus ring, document order for the keyboard, a layout that
reflows at 320 px, and print styles that show each link's address. No style
adds a script or a request.

### Spoke pages

`spoke: true` on a stack tab draws that group as its own page at `/<id>/`
(for example `/gear/`) instead of on the home page. The home page keeps one
card in the group's place that links to the page. The spoke page has its own
`<title>` (`page_title`, else the title template), a canonical link, the privacy
link, the footer, the affiliate disclosure when one of its links is an affiliate
link, and a link back to the home page. Its links are click counted like any
other and carry the page's id (the tab id) as their landing label. A `tab:<id>`
link anywhere resolves to the page. It needs `page.url`, the site's own bare
https origin, which also gives the home page its canonical link. A spoke's links cannot be
featured (`page.featured` naming one is refused). A spoke tab
may hold links and link sections (any number of links, at least one), but not
`collapsed` or `style`; the Watch group cannot be a spoke, and its id may not
be `privacy`, `static`, `e`, `e-frame`, `k`, `kit`, `404`, `socials` or `support`. A section
opens or closes with its own `collapsed` setting. A tab with no visible link
shows "Nothing here right now." There is no script and no new request.

```yaml
page:
  layout: stack
  url: https://links.example.com
tabs:
  - id: gear
    title: Gear
    intent: shop
    spoke: true
    blocks:
      - id: desk
        title: Desk
        collapsed: false
        links:
          - { id: stand, title: Example Boom Stand, url: "https://shop.example.com/stand" }
```

Layouts B, C, and D remain prototypes and are not accepted by the production
configuration.

## `page_layout`

`page_layout` is `tabs` (the default: one page per tab with a tab bar) or
`sections` (one page). It is a top-level key; a config without it builds
exactly what it built before.

With `sections` the build writes one `index.html` (plus `privacy/` and
`404.html`) and no page per tab:

- The **first tab** is the page itself, shown under the header.
- **Every other tab** becomes a native `<details>` section after it, with the
  tab title as a heading inside the `<summary>` and the tab id as the section's
  `id`. The first section is open; the rest are closed. Set `open: true` or
  `open: false` on a tab to choose (the key is ignored with `page_layout: tabs`).
  A tab whose blocks are all hidden by `show_from` or `show_until` is left out,
  and the next tab becomes the first section.
- There is no tab bar. A `tab:<id>` link points at `#<id>` (or at
  `#<fragment>` for `tab:<id>#<fragment>`); a browser opens a closed section
  that holds the fragment's target, with no script.
- No new script, style or inline attribute is added: the Content Security Policy
  is unchanged, `ping` click tracking and `rel="sponsored"` on affiliate links
  work as on a tab page, and the crypto, email and platforms assets load once
  for the page when any section uses them.

Zero-click rule for support pages: put the primary support actions (store first, then tip, Ko-fi,
Patreon) as plain link blocks in the open section, so they are visible
buttons, and put only crypto and secondary groups in closed sections (a crypto
tab, or a `section` block with `collapsed: true`). Each summary is a full-width
row at least 44 px tall with the same focus ring as every other control.

```yaml
page_layout: sections
tabs:
  - id: socials          # the page
    title: Socials
    blocks: [...]
  - id: support          # open section: the buttons are visible
    title: Support
    blocks: [...]
  - id: crypto           # closed section
    title: Send crypto
    blocks: [...]
```

`examples/instance-variants/sections/site.yaml` is a complete synthetic example
with the `brand-dark` theme preset.

## Page titles

The text in the browser tab (the HTML `<title>`) is built per page.

Page title text (`creator.title`, `tabs[].page_title`) is plain text, 1 to 80
characters. It must be a real string (a number or `true` is refused), must not
be empty or only spaces, must not start or end with a space, and must not
contain control characters, line breaks or invisible format characters.
`title_template` follows the same rules with a 200 character cap.

`title_template` may use exactly three placeholders and nothing else:

| Placeholder | Value |
| --- | --- |
| `{tab}` | the tab's `title` (`Privacy` on the privacy page, `Not found` on the 404 page) |
| `{creator}` | `creator.name` |
| `{site}` | `creator.title`, or `creator.name` when `creator.title` is not set |

Any other brace, such as `{nope}`, `{tab.x}`, `{0}` or `{{tab}}`, is refused
when the file loads, with an error that names `title_template`. The
substitution is a plain token replace, not Python formatting, and a value that
itself contains `{tab}` is left as written.

Which text wins, first match first:

1. The tab's `page_title`, used as is.
2. `title_template`, when set, for every page.
3. `creator.title` alone, when set, on the first tab (the home page). Other
   tabs, the privacy page and the 404 page use `{tab} - {site}`.
4. Otherwise `{tab} - {creator}`, the same as before this option existed.

The 404 page has no tab, so rule 1 does not apply to it: its title is
`Not found - <creator>` by default and follows `title_template` like the
privacy page.

### The 404 page

Every build writes `404.html` at the site root, with no config key. Hosts such
as Cloudflare Pages serve it, with status 404, for any path that does not
exist; without it they answer such paths with `index.html` and status 200. It
has the same theme, header and tab bar as the other pages, the line "That page
does not exist.", a link home and the privacy link. It carries
`<meta name="robots" content="noindex">`, loads no script and has no
click-counted link.

Because a host serves it at any depth (`/a/b/c`), its stylesheet, avatar, tab
and privacy links are root-relative (`/static/site.<hash>.css`, `/privacy/`), unlike
the other pages, whose paths are relative to their own folder. This assumes
the site lives at the root of its domain; a site under a path prefix is not
supported today. To restyle it see [customizing](customizing.md#the-404-page).

```yaml
creator:
  name: Example Creator
  title: Example Creator Links
title_template: "{tab} | {site}"
tabs:
  - id: start-here
    title: Start Here
    page_title: Welcome to Example Creator Links
    blocks: []
```

Titles are escaped when the page is built, so `<script>` shows as text. They
are never marked safe and are never written into the CSS or JavaScript.

## Blocks, layouts and headers

The block types, layout options and header variants added in Plan 1, Task 6C.
Every example uses synthetic data.

### Block types

A tab's `blocks` list can mix these. The type is picked by the keys the block
has, and every `id` must be unique across the whole site.

| Block | Keys | Notes |
| --- | --- | --- |
| link | `id`, `title`, `url` | as before |
| section | `id`, `title`, `links`, optional `layout` | as before |
| text | `id`, `markdown` | up to 5000 characters |
| image | `id`, `src`, `alt`, optional `link` | `alt` is required |
| crypto | `id`, `coins`, optional `title`, `note` | addresses to copy; see [Crypto](#crypto) |
| email | `id`, `address`, optional `title`, `note`, `reveal`, `spell` | a contact address kept off the page; see [Email](#email) |
| platforms | `id`, `items`, optional `title`, `layout`, `note` | handles with counts; see [Platforms](#platforms) |
| live | `id`, `players`, optional `also_on`, `fediverse_note`, `vods` | Twitch and Kick as co-equal players, link-outs and VOD links; see [Live](#live) |
| divider | `id` only | a horizontal rule |

Text, image, crypto, email, platforms, live and divider blocks have no `show_from` or `show_until`; they always
show.

```yaml
blocks:
  - id: welcome
    markdown: |
      Welcome. **Bold**, *italic* and a [link](https://example.com/).

      - first
      - second
  - id: banner
    src: img/banner.png
    alt: A banner with the show logo
    link: https://example.com/
  - id: rule
```

#### Crypto

A list of public addresses people can copy, for a Support tab. Each entry is a
card with the coin icon, a name, the address in selectable monospace text, a
`Copy` button and, if you give one, a QR image inside a native
`<details>` that stays closed until opened.

```yaml
blocks:
  - id: crypto
    title: Send crypto
    note: Check the first and last characters of the address before you send anything.
    coins:
      - coin: btc
        network: Bitcoin mainnet
        address: bc1qexampleexampleexampleexampleexample
        qr: media/qr-example.png
      - coin: other
        name: Litecoin
        address: ltc1qexampleexampleexampleexampleexample
```

A runnable version with synthetic addresses is in `examples/crypto/`.

| Key | Rule |
| --- | --- |
| `id` | a slug, unique across the site |
| `title` | optional heading, plain text, up to 200 characters |
| `coins` | 1 to 12 entries |
| `note` | optional, plain text, up to 300 characters. It replaces the default "Check the first and last characters of the address before you send anything." The note always shows once, under the list |
| `coins[].coin` | `btc`, `xmr`, `eth`, `sol` or `other` |
| `coins[].name` | required for `other`, refused for the others; up to 40 characters |
| `coins[].label` | optional display name, up to 60 characters; defaults to the coin name |
| `coins[].network` | optional, plain text, up to 40 characters, such as `ERC-20 on Ethereum` |
| `coins[].address` | required string of 20 to 128 characters from `A-Z a-z 0-9 : . _ -` only |
| `coins[].qr` | optional relative image path, checked like the avatar |

Text fields refuse control characters and hidden or bidirectional formatting
characters. An address with whitespace, quotes, angle brackets, backticks,
slashes or anything outside the list above is refused with the key named, for
example `tabs[0].blocks[1].coins[0].address: address must be 20 to 128
characters...`. The address is **not** checked against a coin's checksum or
format: the page cannot know which network a string belongs to, so the note
tells visitors to check it.

`qr` goes through the same pipeline as `creator.avatar` and `theme.background`:
a case-insensitive extension allowlist, a signature and structure check
(a text file renamed `.png` is refused), the 8 MiB cap, no symlinks, and a copy
to the same relative path in the output. The key in an error reads
`tabs[0].blocks[1].coins[0].qr`.

**Security notes.** The block is static. There is no wallet code, no wallet
connection, no price lookup and no call to any outside service. Addresses are
public data. The `Copy` button needs `static/copy.js`, a small same-origin
script with no `eval`, no inline handler and no network call; it reads the
address from the page and writes it to the clipboard, nothing else. The build
adds `copy.js` and `crypto.css` only to pages that contain a crypto block, and
leaves them out of the output otherwise, so other pages are unchanged. The
script is loaded with `<script src defer>`, which the default
`script-src 'self'` allows. Without JavaScript the button stays hidden and the
address can still be selected and copied by hand. Never put a private key or a
seed phrase in the config.

#### Email

A contact button that keeps the plain address out of the built page. Without
JavaScript the page shows the address spelled out (`name at example dot test`)
as selectable text. With JavaScript a **Show email** button reveals the real
address as selectable text, a **Write email** button that opens the visitor's
mail program, and a **Copy** button.

```yaml
blocks:
  - id: email
    title: Email me
    address: name@example.test
    note: Business and press only. I read everything and answer within a week.
    reveal: click
    spell:
      at: at
      dot: dot
```

A runnable version is in `examples/email/`.

| Key | Rule |
| --- | --- |
| `id` | a slug, unique across the site |
| `title` | optional heading, plain text, up to 200 characters |
| `address` | required. One plain ASCII address, `local@domain`: no display name, quotes, comments, spaces, control characters or Unicode, at most 254 characters (64 before the `@`). The domain needs at least one dot and cannot be a bare IP number |
| `note` | optional, plain text, up to 300 characters, shown under the buttons. This is where you say what the address is for. It is refused if it contains `@`, `mailto:` or the address's domain, because it is plain text on the page |
| `reveal` | `click` (default): the visitor presses Show email. `always`: the script shows the address at load. `never_js`: no script is shipped for this block and the page only ever shows the spelled form |
| `spell.at`, `spell.dot` | optional words used for `@` and `.` in the spelled form, 1 to 20 characters with no spaces, `@` or `.`. Defaults `at` and `dot`. Dots in the part before the `@` are spelled out too |

**What the built page contains.** The HTML has the spelled text, and (for
`click` and `always`) the address reversed and base64 encoded in a `data-email`
attribute. It never contains the plain address, an `@`, or a `mailto:` link: the
script creates the link only after the reveal. `email.js` and `email.css` are
added only to pages with the block (`never_js` blocks get the stylesheet and no
script), the script is loaded with `<script src defer>` so the default
`script-src 'self'` still holds, and it makes no network request and stores
nothing.

**The honest limit.** This stops simple scrapers that read page source or run
a regular expression over the HTML. It does not stop a determined one: a
browser-driven or AI scraper that runs the script, or anything that decodes a
base64 attribute, can read the address, and so can a person who copies the
spelled form. If an address must never be found, do not publish it.

**Testing note.** The script opens the mail program through
`window.__raOpen(url)` when that function exists, and sets
`window.location.href` otherwise. Browser tests define `__raOpen` so no test
ever hands off to a real mail client.

#### Platforms

A laid-out list of the platforms you are on. Each item is a card or row with
the platform icon, its name, your handle, an abbreviated count (`3.8k`,
`406.8k`, `1.2M`) and a small `as of` date. The whole card is the link. The
exact number (`3,812 followers`) is in the page as hidden text for screen
readers, so the abbreviation costs no information.

```yaml
blocks:
  - id: socials
    title: Find me everywhere
    layout: list
    items:
      - platform: twitch
        handle: examplecreator
        url: https://example.com/twitch
        count: 3812
        as_of: 2026-01-01
      - platform: youtube
        handle: "@examplecreator"
        url: https://example.com/youtube
        label: subscribers
      - platform: other
        name: Example Net
        handle: examplecreator
        url: https://example.com/other
```

| Key | Rule |
| --- | --- |
| `id` | a slug, unique across the site |
| `title` | optional heading, plain text, up to 200 characters |
| `layout` | `list` (default: full rows, two columns from 896 px, `56rem`) or `chips` (a compact strip of icon and count) |
| `note` | optional, plain text, up to 300 characters, shown under the list |
| `items` | 1 to 40 entries |
| `items[].platform` | `twitch`, `kick`, `youtube`, `tiktok`, `instagram`, `threads`, `bluesky`, `mastodon`, `pixelfed`, `peertube`, `owncast`, `discord`, `matrix`, `github`, `patreon`, `x`, `linkedin`, `rss` or `other` (`pixelfed`, `peertube`, `owncast` and `other` use the generic link icon) |
| `items[].name` | required for `other`, refused for the others; up to 40 characters |
| `items[].handle` | the text shown, 1 to 80 characters, plain: no control, bidirectional or zero-width characters |
| `items[].url` | `https` only, or an internal `tab:<id>` link (same rules as a link) |
| `items[].label` | what the number counts: `followers` (default), `subscribers` or `members` |
| `items[].count` | optional whole number from 0 to 10,000,000,000. A float, a string or a boolean is refused. Needs an `as_of` |
| `items[].as_of` | `YYYY-MM-DD`, a real calendar day from 2000-01-01 to one day after the build day; required with a `count`, refused without one |

A platform with no count (typed or from the numbers file) shows no number.

**Typed (hand-kept) numbers.** Any platform can carry a typed `count` with its
`as_of` day, which is how you show Kick, TikTok, Instagram, X, Threads and
LinkedIn (the engine has no source for them). Both are checked when the config
is loaded; a count with no date, an impossible date such as `2027-02-30`, a
date before 2000 or a date more than a day in the future stops the build and is
reported by `reach-around check` (the future date is checked against the build
day in the config's time zone). The number on the button is the abbreviated
count; the date is the small `as of` line in the list layout and part of the
spoken text (`3,812 followers, as of 2026-01-01`) in the chips layout.

**Old numbers.** A number shown on a platform button whose date is more than 30
days before the build day gets a build warning, and `reach-around check` prints
a `Warning:` finding (exit status stays 0). Both name the block and the
platform, never the value. This covers typed numbers and numbers-file entries.
A stale value that loses to a fresh one is not reported.

**Stale marks.** A shown number older than its stale limit is marked on the
page: the list layout adds `(out of date)` after the `as of` date, and the chips
layout drops the visible count and says `out of date` in the spoken text, so an
old number is never presented as current. See [Hand-kept numbers](#hand-kept-numbers).

**Click ids.** With click tracking on, an item's link carries `ping` and
`data-link-id` set to `<block id>-<platform>`; a repeat of the same platform in
one block gets `-2`, `-3`. These ids are in the manifest, must not collide with
any other id on the site, and are at most 40 characters (the click endpoint's
limit), so a long block id with a long platform name is refused with the
length named. An item whose `url` is a `tab:` link is internal: no ping, no
manifest entry.

**Assets.** `static/platforms.css` is added only to pages that contain a
platforms block. It reads only theme tokens, keeps every target at least 44 px
high and wraps long handles.

##### The numbers file

Counts can come from a JSON file instead of (or on top of) the config, so a
script can refresh them without touching `site.yaml`:

```json
{"version": 1, "platforms": {"twitch": {"count": 3812, "as_of": "2026-10-24T12:00:00Z"}}}
```

`reach-around build --numbers PATH` reads it. Without the flag the build reads
`numbers.json` beside the config when that file exists, and quietly skips it
when it does not. A file named with `--numbers` that is missing or invalid is an
error naming the file, and so is an invalid default file. The file is read at
build time only: it is never copied into the output and never put in the
manifest, and a path inside `--out` is refused.

| Rule | Value |
| --- | --- |
| Top level | exactly `version` (1) and `platforms` |
| Key | a platform slug (applies to every item of that platform) or an item id such as `socials-twitch` (applies to that one item and wins over the slug) |
| Entry | `count` and `as_of`, and at most one more key, `source` |
| `source` | optional, closed: `api` (written by `counts refresh`, the only writer of collected counts) or `hand`; any other value or key is refused. An entry without it is read as typed by hand. The media kit prints the label API only for an entry that carries `api` (see [trust labels](kit.md#trust-labels)) |
| `count` | a whole JSON number, 0 to 10,000,000,000; `3.0`, strings, booleans and negatives are refused |
| `as_of` | a full timestamp with `Z` or an offset, from 2000-01-01 to one day after the build |
| Size and shape | up to 256 KiB, 1000 entries, no duplicate keys, no `NaN` or `Infinity`, deeply nested input is an error |
| Unknown keys | a key that is neither a platform slug nor an item id in the config is ignored; the build prints how many |

Which value wins: with no typed `count`, the file's value is used. The file's
value always beats the typed one while it is fresh (at most 30 days old),
whatever the two dates are: a typed value never replaces a fresh fetched one.
If the file's value is older than 30 days (for example its source has been
failing and refresh kept the last good number) and the typed value is not, the
typed value is shown instead. If both are old, the file's value is shown and the
build warns. A typed value with no file entry is always shown, with a warning
once it is old. With neither, the button shows no number. The date shown is the
date of the value that won.

#### Live

The data a Live tab shows: Twitch and Kick as two co-equal players, a line of
link-outs to the other platforms, a short fediverse note and, for when neither
channel is live, one VOD link per platform. The block renders a static Live
page: the offline layout (three equal VOD cards, the also-on line and the
fediverse note), a "status unavailable" pair of equal watch links, and the live
state as two identical click-to-load cards that are hidden until a script (a
later change) shows them. No player is loaded and no third-party request is
made until a visitor clicks. See [Live tab](live.md).

```yaml
blocks:
  - id: live
    players:
      - platform: kick
        channel: example_kick
      - platform: twitch
        channel: example_twitch
    also_on:
      - platform: youtube
        url: https://www.youtube.com/@example
      - platform: tiktok
        url: https://www.tiktok.com/@example
      - platform: instagram
        url: https://www.instagram.com/example
    fediverse_note: Fediverse coming soon
    vods:
      youtube: https://www.youtube.com/@example/streams
      kick: https://kick.com/example_kick/videos
      twitch: https://www.twitch.tv/example_twitch/videos
```

| Key | Rule |
| --- | --- |
| `id` | a slug, unique across the site |
| `players` | required: exactly one `twitch` and one `kick` entry. Both or the block is refused, so neither platform can be left out. The order you write is the order shown; nothing reorders it at run time |
| `players[].platform` | `twitch` or `kick` |
| `players[].channel` | a bare handle, never a URL. Twitch: 1 to 25 letters, digits or underscores. Kick: 1 to 40 letters, digits, dashes or underscores |
| `also_on` | optional, up to 3 plain link-outs, each platform once |
| `also_on[].platform` | `youtube`, `tiktok` or `instagram` |
| `also_on[].url` | `https` on that platform's own site only (YouTube: `youtube.com`, `www.youtube.com`, `m.youtube.com`, `youtu.be`; TikTok and Instagram: the bare name or `www.`). No port, no user name, no look-alike host |
| `fediverse_note` | optional plain text, 1 to 80 characters, default `Fediverse coming soon`. No link, address, markup, colon, slash or domain name. `null` turns it off |
| `vods` | optional; `youtube`, `kick` and `twitch` together or not at all (equal weight). Each is an `https` URL on that platform's own site (`kick.com`, `twitch.tv` and the `www.` forms) |

Only one live block is allowed on a site, and it needs `page_layout: tabs`: a
live block with `page_layout: sections` is refused when the config loads. Any
other key (an embed address, autoplay, a title) is refused.

#### Markdown

Only these are supported: `**bold**`, `*italic*`, `[text](https://...)` links,
`-` bullet lists, and line breaks. Everything else is shown as plain text. Raw
HTML is escaped, never passed through. A link must be `https`; `http:`,
`javascript:`, `data:` and relative links stay as plain text.

#### Images

`src` is either an `https://` URL or a relative path such as `img/photo.png`
(letters, digits, `.`, `_`, `-` and `/` only; no `..`, no leading slash, no
scheme). `alt` is required so the page works for people who cannot see the
image. `link`, if set, must be `https`.

### Layouts

`layout` is `list` (the default), `grid` or `cards`. Set it on a tab to lay out
that page's top-level blocks, or on a section to lay out its links. The same
links show in every layout; only the container class changes.

```yaml
tabs:
  - id: start
    title: Start
    layout: grid
    blocks:
      - id: gear
        title: Gear
        layout: cards
        links:
          - id: example-stand
            title: Example Boom Stand
            url: https://shop.example.com/stand
```

### Header variants

`creator.header` is `compact` (the default), `centered` or `hero`.

```yaml
creator:
  name: Example Creator
  header: hero
```

An unknown `layout` or `header` is refused when the config loads.

## `theme`

The theme changes how the page looks without letting config text reach the
stylesheet unchecked. Every value is validated when the config loads, and the
build writes the result to `static/theme.css` (an external file, so the page
needs no inline style). `static/site.css` declares a default for every token;
`theme.css` overrides only the ones you change. A config with no `theme`
section builds the same page as before. The tokens, the two ready-made presets in
`examples/themes/` and the icon slugs are listed in [design.md](design.md).

```yaml
version: 1
creator:
  name: Example Creator
theme:
  mode: dark
  colors:
    bg: "#101418"
    text: "#e8edf2"
    accent: hotpink
    surface: rgb(24 30 36)
    border: hsl(210 20% 30%)
  fonts:
    body: Georgia, "Times New Roman", serif
    heading: fonts/heading.woff2
  background: media/background.webp
  mascot: media/mascot.svg
  mascot_opacity: 0.2
  mascot_size: contain
  mascot_position: center top
  background_dim: 0.6
  column_width: 40rem
  radius: 1rem
  button_style: pill
tabs:
  - id: start
    title: Start
    blocks:
      - id: home
        title: Example Home
        url: https://example.com/
```

| Key | Type | Default | Notes |
| --- | --- | --- | --- |
| `colors` | map | empty | Keys: `bg`, `text`, `accent`, `on_accent` (text on the accent fill), `surface`, `border`, `muted` (secondary text; derived from `text` and `bg` when unset). Any other key is refused. |
| `fonts.body` | string | Jost, shipped with the engine | A system font stack or a font file path. |
| `fonts.heading` | string | same as body | Same rules as `fonts.body`. |
| `fonts.license` | string | none | A relative path to a `.txt` license or notice (for example the font's `OFL.txt`) in the instance directory. It is published beside your site's files, so the license travels with the font. Needs a font file in `fonts.body` or `fonts.heading`. Must be non-empty UTF-8 text, at most 256 KiB. |
| `background` | string | none | The full-bleed page background, drawn under the carbon-fiber texture. A relative image path (preferred) or an `https://` URL. |
| `background_dim` | number 0 to 0.9 | `0` | A plain number (`0.6`, not `"0.6"` or `true`). Darkens the page background image with a black overlay, in CSS only. If your background image has a bright subject behind the header, raise this. The mascot is not affected. |
| `mascot` | string | none | The giant faded image behind the column. A relative image path only. |
| `mascot_opacity` | number 0 to 0.4 | `0.12` | A plain number. How visible the mascot is. Capped at 0.4 so text over it stays readable. Unset keeps the stylesheet's `0.12`. |
| `mascot_size` | `cover`, `contain` or a `rem` length | `cover` | A length is `1rem` to `200rem` (`40rem`). Anything else is refused. |
| `mascot_position` | one or two terms | `center` | Each term is `center`, `top`, `bottom`, `left`, `right` or `0%` to `100%`, such as `center top` or `20% 80%`. A horizontal term comes before a vertical one when you mix a percentage with a keyword. |
| `column_width` | length | `35rem` (560 px) | `px`, `rem`, `em`, `ch`, `%` or `vw`. |
| `radius` | length | `0.5rem` | Base corner radius for cards and sections. |
| `button_style` | `pill`, `rounded`, `square` | `rounded` | `rounded` is the 36 px pill radius, `pill` is fully round, `square` has no radius. |
| `frame` | `none`, `minimal`, `faithful`; `l1` (= minimal), `l2`, `l3` (= faithful) | `none` | Optional border frames, border only and dark only: the strongest level the build may use. `none` writes no frame markup and does not load the frame stylesheet. Each element class has a default level (faithful on the featured link and big buttons, minimal on tabs, links and headers, none elsewhere). See [Border frames](customizing.md#border-frames). |
| `frame_classes` | map of class to `none`, `minimal` or `faithful` | none | Per-class override of the default placement. Keys: `featured`, `cta`, `link`, `platform`, `head`, `tab`, `hero`, `tile`, `stat`, `card`, `ctl`, `chip`, `field`, `foot`, `bar`. No effect while `frame` is `none`. See [Border frames](customizing.md#border-frames). |
| `frame_motion` | `none`, `live` | `none` | Deprecated and ignored: the frame art is static. Accepted so an older config validates. |
| `frame_l3_max` | integer 1 to 64 | `1` | Deprecated and ignored: there is no L3 glow frame any more. Accepted so an older config validates. |
| `mode` | `auto`, `light`, `dark` | `auto` | `auto` is the stylesheet's own choice, which is dark. `light` forces the light palette. |

### What is accepted

- **Colors:** a hex color (`#fff`, `#1a2b3c`, with or without alpha), `rgb()`,
  `rgba()`, `hsl()`, `hsla()`, or a standard named color.
- **Lengths:** a number with `px`, `rem`, `em`, `ch`, `%` or `vw`, or `0`.
  `calc()`, `var()` and bare numbers are refused.
- **Fonts:** letters, digits, spaces and hyphens in a comma separated stack
  (`Georgia, "Times New Roman", serif`), or a font file (`.woff2`, `.woff`,
  `.ttf`, `.otf`) as a relative path inside the instance directory. A font
  on `https://` is refused on purpose: loading one tells that host about every
  visitor.
- **Background:** an `https://` image URL, or a relative path to a `.png`,
  `.jpg`, `.jpeg`, `.webp`, `.avif`, `.gif` or `.svg` file. A relative path
  has no `..` segment and does not start with `/`.

### Heading font: Orbitron

The `brand-dark` preset leaves `fonts.heading` commented out, because the engine
does not ship Orbitron. To use it on your site:

1. Download Orbitron from its upstream project
   (https://github.com/theleagueof/orbitron) and put its `OFL.txt` beside the font
   (see the license note below).
2. Put the font file in your instance folder, for example
   `fonts/orbitron.woff2` (`.woff`, `.ttf` and `.otf` also work). Use the file
   as it comes: do not subset, convert or rename the font itself.
3. Uncomment the line in your theme:

   ```yaml
   theme:
     fonts:
       heading: fonts/orbitron.woff2
       license: fonts/OFL.txt
   ```

4. Build. The file is copied to your site and served from your own domain; no
   font host is contacted, which the Content-Security-Policy (`font-src 'self'`)
   enforces. Body text stays Jost.

License: Orbitron is licensed under the SIL Open Font License 1.1 and has the
Reserved Font Name "Orbitron". You may use and redistribute the font, but
a modified version may not keep that name, so ship it unmodified (converting a
file to another format counts as a modification; take a ready-made `.woff2`
from upstream or a repackaging that says it changes no glyphs). The engine does
not bundle Orbitron.

The OFL asks that the license text and copyright line travel with redistributed
copies. Keep the font's `OFL.txt` in your instance folder (for example
`fonts/OFL.txt`) and name it with `theme.fonts.license`, as in step 3.
The build publishes the file under a content-hashed name at the same relative path it has in
your instance folder (see [File names and the assets inventory](#file-names-and-the-assets-inventory)).
Check that the license and copyright line meet the terms for your use.

### What is refused

Any value that contains `;`, `{`, `}`, `url(`, `expression(`, `@import`, a
backslash escape, a comment opener (`/*`) or a newline is refused with the
key path and the reason. The check runs before the allowlist for each kind of
value, so the message names the first problem it found. Only a fixed set of
custom property names (`--ra-*`) and `color-scheme` is ever written to
`theme.css`.

## `profile_card`

An optional card shown after the content of every tab page and the privacy
page, before the disclosure and footer: your name, up to eight topic chips and
a button to your media kit. Leave the key out and the output is byte-for-byte
what it was without the feature. Unknown keys are refused.

| Key | Type | Default | Constraints |
| --- | --- | --- | --- |
| `title` | page title text, 1-80 characters | `creator.name` | The heading of the card. Plain text. |
| `tags` | list of text | empty | At most 8 chips, each 1-30 characters of plain text: no control, newline, bidirectional or zero-width characters, no leading or trailing space. |
| `button.label` | text, 1-40 characters | required with `button` | Same plain-text rules as a tag. |
| `button.url` | HTTPS URL | required with `button` | Same rules as a link URL: `https` only, no user name or password, at most 2048 characters. An internal page is not accepted yet. |

A card needs at least `tags` or a `button`. All text is escaped; there is no
markup in any field.

```yaml
profile_card:
  title: Work with Example Creator
  tags: [Retro games, Security, Amateur radio]
  button:
    label: Download the media kit
    url: https://media.example.com/kit
```

The button is an ordinary external link: `rel="noopener noreferrer"`, no
`target`. It has the id `profile-media-kit`, so a tab, block or link may not
use that id when a button is set. With `features.click_tracking` on, the
button carries the same `ping` and `data-link-id` attributes as a link, and the
build adds `profile-media-kit` to the build manifest (the `links` map the
click Worker is configured from), so the Worker counts it like any link. With click tracking off it carries neither. The card adds no
JavaScript and no inline style; it is styled from the same tokens as the rest of
the page (see [design](design.md)), so a theme's colors and `mode` apply.

## `site_nav`

An optional property bar: a short list of your own sites (the link page, the
media kit, your main site) shown as a row of links above the tab bar and as a
family line in the footer, so the sites cross-link the same way everywhere.
Leave the key out and the output is byte-for-byte what it was without the
feature. Unknown keys are refused.

| Key | Type | Default | Constraints |
| --- | --- | --- | --- |
| `items` | list of items | required | 1 to 6 items, in the order they are shown and tabbed through. |
| `items[].title` | text, 1-24 characters | required | Plain text: no control, newline, bidirectional or zero-width characters, no leading or trailing space. Escaped on the page. |
| `items[].url` | HTTPS URL | required | Same rules as a link URL: `https` only, no user name or password, at most 2048 characters. No `javascript:`, no `tab:` and no relative address. |
| `items[].current` | boolean | `false` | Marks the site this page belongs to. At most one item is current. |
| `header` | boolean | `true` | Show the bar above the tab bar. |
| `footer` | boolean | `true` | Show the family line in the footer, before the privacy link. |

Turn `header` and `footer` off together and the build refuses the config: there
would be nowhere to show the items.

```yaml
site_nav:
  items:
    - title: Links
      url: https://links.example.com/
      current: true
    - title: Media kit
      url: https://links.example.com/kit/
    - title: Main site
      url: https://www.example.com/
```

Each site sets its own copy. The engine only renders the bar, so which sites
show it is configuration: the link page, the kit and the main site use both
the bar and the line; a consulting site that wants only the family line sets
`header: false`.

Every item is a real link with `rel="noopener noreferrer"`, no `target` and no
script. The bar is a `nav` landmark labeled `Sites` and the footer line one
labeled `More from this creator`; the current item has `aria-current="page"`
and is bold and underlined, so it does not depend on color. Targets are at
least the `--ra-tap` size (2.75rem), the links keep source order for the
keyboard and take the same focus ring as every link, and the row wraps at
narrow widths and at 200 percent zoom instead of scrolling or clipping. Print
hides the bar and keeps the footer line.

The items are not counted as clicks: they carry no id, no `ping` and no
`data-link-id`, they are not in the build manifest, and the click Worker never
sees them. They are navigation between your own sites, like the footer credit,
not outbound offers. The link parity check does not compare them.

## `support`

An optional support page, built at `/support/`. It carries payment
instructions and nothing else. It is the one place crypto blocks may live: with
`support` set, the build refuses a crypto block in any tab and refuses a second
crypto block on the support page. The page always renders in a fixed order,
whatever the config order: the heading, the intro, the one crypto block, then
any other blocks. The hub keeps its direct support buttons as ordinary links
(one of them can point to this page). Leave the key out and the output is what
it was without the feature. Unknown keys are refused.

| Key | Type | Default | Constraints |
| --- | --- | --- | --- |
| `title` | text | required | The page heading and its title, like a tab's `page_title` (see [Page titles](#page-titles)). |
| `intro` | text, 1-500 characters | none | One plain paragraph under the heading, with the plain-text rules below. |
| `qr` | true or false | false | On, the build draws a QR code for each coin from its address and puts it in a closed "Show QR code" drawer on the card. See [QR codes](#support-qr-codes). |
| `blocks` | list of blocks | required | At least one. Crypto, text and divider blocks only: no link, image or email block. At most one crypto block (list every coin in it). Block ids are unique across the whole site. |

```yaml
support:
  title: Support the show
  intro: Written by you; the engine adds no wording of its own.
  blocks:
    - id: crypto
      coins:
        - coin: btc
          address: bc1qexampleexampleexampleexampleexample
```

What is not on this page, on purpose:

* No supplied QR image (a file cannot be tied to its address; a coin's own
  `qr:` path is refused here) and no image block (a picture could be mistaken
  for a payment method). Each address is text with a copy button, in an
  isolated left-to-right element. A QR code is drawn by the build itself when
  `support.qr` is on (next section).
* No email block: the page is payment instructions, and an address shaped like
  a handle is one. Contact belongs on the other pages.
* No Markdown. A text block is escaped plain text: blank lines start a new
  paragraph, a line break stays a line break, and nothing else is interpreted
  (asterisks, backticks, brackets and the like show as typed).
* No link, anywhere in the page's content. After the page is built, the HTML
  is read again with a strict structural check, and the build fails if the page
  is not exactly the expected shape: every tag balanced (a stray, mismatched or
  unclosed tag is a failure, not something skipped), one `main` with exactly one
  support section plus only the fixed chrome (tab bar, header, profile card,
  footer, the back link), a short allowlist of tags and attributes inside the
  section (no link, image, frame, embed, form, `meta`, `svg`, `style`, event or
  namespaced attribute, or comment), only engine stylesheets and scripts in the
  head, element ids unique, and each copy button pointing at the one address
  element in its own card, whose text is exactly the configured address. An
  address element holds text only (no child element), the address class is
  allowed on `code` only, and a card holds exactly one. The fixed chrome outside
  the support section is held to an allowlist too: only the tags and attributes
  the stock header, tab bar, site bar, profile card, footer and cookie notice
  use; chrome links must be paths inside the site or a URL from your config
  (site bar, profile button, socials, credit, avatar); one avatar image; one
  skip link holding only text; a form and buttons only as the cookie notice. A
  template override that breaks any of this fails the build.
* No owner template overrides. The support page and everything it includes
  (the base page, header, tab bar, footer and the blocks) are rendered from the
  engine's own packaged templates only; a file in `overrides/templates/` with
  the same name is ignored for this page (it still applies to your other
  pages). The payment page is what the engine's code renders, not what an
  override renders.
* No comment, declaration or stray `<` in the built page, and a standard
  `<!DOCTYPE html>` first. Parsers read these differently, so the build refuses
  them instead of guessing.
* A last check over the built page: every text node and attribute value inside
  the support section goes through the same address detector the config uses,
  and the fixed chrome's text and shown attributes (`alt`, `title`,
  `aria-label`, `value`) through its address-shape part (long tokens and
  address prefixes; the chrome may show a domain or an accented name). Text
  joins across inline tags the way a reader sees it. Only the one address
  element is exempt, and it must equal the configured address.
* No owner custom stylesheet. `overrides/custom.css` is not loaded on this
  page, because a stylesheet can change what an address looks like. The page
  uses the engine's own styles only.

Every displayed field (title, intro, text blocks, crypto title and note, coin
label, name and network) is checked at load. No control, hidden, bidirectional,
line-separator or noncharacter marks (a text block may use blank lines). Text is
folded to its NFKC form, and any letter that is still not ASCII is refused, so
a lookalike letter cannot pass for an ASCII one. Nothing address-like: a run of
26 or more letters and digits, `0x` followed by hex, a `bc1`, `tb1`, `ltc1` or
`lnbc` prefix, a domain-like token (letters or digits, a dot, two or more
letters, which covers name-service names such as `name.eth`), any `@`, and `$`
followed by a word. A text block also takes no `<`, `://`, `www.` or URI scheme.

**These checks catch mistakes. They are not a guarantee.** An address that is
spaced out or split across words can pass them. The design relies on the page
carrying plain text only and on a person reviewing every change to its text.

The page loads `copy.js` and `crypto.css` only here. A tab whose id is
`support` is refused, because the page takes the path `/support/`. The page is
not part of the click counts. Its page weight has its own row, `support-page`,
in `docs/performance.md`. The `_headers` file gives `/support/`, `/support/index.html` and `/support/*`
each their own Content-Security-Policy with images from this site only (`img-src 'self'`); the
site-wide default-src and connect-src are already `'self'`. A creator avatar
loaded from another host therefore does not show on this page; use a local
file. Redirecting an old support address to this page is a host setting, not
part of the build.

### Support QR codes

With `support.qr: true` the build draws one QR code per coin, from the
validated address string and nothing else. It runs no network call and uses no
third-party service or package: a small encoder ships in the engine
(`reach_around/site/qr.py`). The page never creates a QR in the browser.

* The code holds the address exactly as printed, byte for byte: no URL, no
  `bitcoin:` style wrapper, no shortener. (A coin URI form is not used; wallets
  read a bare address.)
* Byte mode, error correction level Q, a quiet zone of 4 modules. An address
  of up to 151 characters fits.
* Each code is one small file next to the page, `/support/qr-1-<digest>.svg`,
  `/support/qr-2-<digest>.svg` and so on, in coin order, where `<digest>` is the
  first 32 hex characters of the SHA-256 of that file's bytes. It is drawn as dark modules on a
  soft gray tile (not white), because a scanner needs the contrast. The card
  shows it inside a closed "Show QR code" drawer. The Content-Security-Policy
  for `/support/` stays `img-src 'self'`.
* Caching: because the name is a digest of the file's own bytes, a cached file can
  never be shown for different bytes (a new address, drawing or color is a new
  name). The build lists each QR file as immutable in
  `_headers` (`Cache-Control: public, max-age=31536000, immutable`), while
  `/support/` and `/support/index.html` stay `must-revalidate`, so the page
  always names the current files. A rebuild empties the output folder, so a
  file for an old address is not left behind.
* Fail closed: the build compares each file with what the encoder makes from
  its address and refuses any difference. The strict page check allows exactly
  one drawer per card (one `summary` with the fixed text and one `img` whose
  `src` is that card's own file) and nothing else; any other image, a changed
  `src`, an extra attribute or an unexpected drawer fails the build. No custom
  CSS is read from the config.
* Page weight: each file is a few kilobytes and adds one request. The
  `support-page` budget row is measured without QR codes; turning them on adds
  the size of one file per coin.

## `cutover_date`

Optional. The day the DNS switch to Reach Around was verified end to end, as a
**UTC calendar day**: `YYYY-MM-DD`, no time and no zone. Everything Reach Around
stores and reports is UTC, so the date is a UTC day and is always printed with
"(UTC)". Quote it or leave it bare; a timestamp, `2026-11-8` and `2026-02-30`
are refused.

```yaml
cutover_date: 2026-11-08
```

- Real calendar day, 2000-01-01 or later, and at most 366 days after today's UTC
  day. A day still in the future is accepted but is not shown anywhere until it
  arrives, and `reach-around check` warns about it.
- Shown on the media kit page, the gated kit page and the private kit PDF as a
  small line, "Live since 2026-11-08 (UTC)", above the audience numbers. Absent,
  no line is printed and the output is unchanged.
- `reach-around check --production` warns (exit status stays 0) when it is not
  set. Without `--production` (a staging site) an unset date is not mentioned.
- The date is public. It is set on the day the switch is verified: add the line
  and redeploy (see the runbook step in [Deploying](deploy.md#setting-the-cutover-date)).
- Code that needs the date calls `reach_around.config.cutover.cutover_date` (the
  day or `None`) or `live_since` (the day once it has arrived).

## `kit`

Media kit content. Optional: leave it out and nothing changes. With a `kit`
section the build writes the public kit page at `/kit/`, and, when the kit has
gated content, a retry page at `/kit/retry/` and the gated page into a separate
directory (`--gated-out`) that is never published. The pages and the build flag
are described in the [media kit guide](kit.md). Unknown keys are refused everywhere in it. All text is plain: 1 character up to
its limit, no `<` or `>`, no control or hidden characters, no space at either
end. Text must be quoted if YAML would read it as a number.

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `title` | text | required | at most 120 characters |
| `about` | text | required | at most 1000 characters |
| `contact` | text | none | one plain-text line for brands, at most 200 characters; see the note below |
| `consulting_url` | https URL | none | where the "Consulting instead?" line on both kit pages points, at most 2048 characters; public; without it no line is printed; see the note below |
| `copy_link` | true or false | true | the "Copy link" control on the public kit page (page address as text plus a copy button); false leaves it off; see `docs/kit.md`, "Copy link" |
| `public_url` | https URL | none | the address the copy-link control prints, at most 2048 characters, no query string and no fragment; without it the control uses `page.url` plus `/kit/` (set only for the stack layout) and prints nothing when neither is set; public |
| `tags` | list of text | none | at most 8 content category tags, each 1 to 30 characters, none repeated (compared ignoring case and width, so `Tech` and `Ｔech` count as the same tag); public |
| `metrics` | list of metric | none | deprecated (planned for removal in `v0.4.0`; see [migration note](kit.md#migrating-from-deprecated-kit-keys)); at most 30; each `platform` and `label` pair once |
| `engagement` | list of engagement row | none | deprecated (planned for removal in `v0.4.0`; see [migration note](kit.md#migrating-from-deprecated-kit-keys)); at most 30; each platform and period once; gated; see below |
| `partners` | list of partner | none | at most 50 |
| `case_studies` | list of case study | none | at most 20 |
| `services` | list of package | none | at most 20; named packages, shown above the rates table |
| `rates` | list of rate | none | at most 30 |
| `testimonials` | list of testimonial | none | at most 10; partner quotes, gated |
| `demographics` | list of demographic | none | at most 30 |
| `inquiry` | inquiry block | none | the business inquiry form on the gated page and the owner details beside it; see the note below. Needs `features.kit_gate` |
| `imported_history` | relative path | none | a file beside the config with link-page views and clicks per month from the previous provider, made by `reach-around counts history-export-imported`; shown as the block "Before Reach Around", gated unless `imported_history_public` is `true`, never added to a total, never the social history file; see the [media kit guide](kit.md#link-page-history-from-before-reach-around) |
| `imported_history_public` | true or false | `false` | `true` shows the imported-history block on the public page and public PDF as well; needs `imported_history` |
| `disclosure` | text | none | a short statement, at most 500 characters; gated; see the note below |
| `turnstile_site_key` | text | none | public key of the Turnstile widget on the gate form; 1 to 64 letters, digits, `-` or `_`. Without it the form has an empty widget slot and the build warns |
| `public_pdf` | https URL | none | where you published the public PDF (`kit pdf --public`); adds a "Download Public PDF" button to the first screen of the public kit page. The page, the gated page and both PDFs never print the URL itself, and the PDFs drop the buttons. Without it there is no button |
| `audience_summary` | block | none | options for the audience summary ([guide](kit.md#the-audience-summary)): `poll` (`respondents` at least 5, `as_of` date, `avg_other_platforms` 0 to 100, all typed by you) and `show_estimate` (`false` by default; `true` needs `poll` and adds one labeled "Estimate from a poll" line beside the range). The range itself needs no setting |
| `sections` | list of section | none | at most 20 platform cards ([guide](kit.md#platform-cards-and-the-measure-registry)): `platform` (required), `account` (public handle text, at most 80 characters), `show` (`default`, or a list of registry keys in print order), `headline` (a registry key the card shows) and `hide_if_empty` (`false` by default). A card holds no numbers: they come from `metrics`, `analytics` and `engagement`. Each platform and account once |
| `fediverse` | list of entry | none | at most 3 entries, one per platform ([guide](kit.md#the-fediverse-block)): `platform` (`mastodon`, `bluesky` or `pixelfed`), `profile_url` (https; the re-check link printed with every count), `as_of` (date), `followers` and `posts` (whole numbers, optional), `interactions` (one row of `boosts`, `favorites` and `replies` per public post in the 30 days ending on `as_of`, at most 200) and `show_mean` (`false` by default). A value left out prints "not provided", never zero |
| `channels` | list of entry | none | at most 5 entries, one per platform ([guide](kit.md#the-channel-block)): `platform` (`peertube`, `lemmy`, `podcast`, `newsletter` or `blog`), `as_of` (date), `url` (https; required for PeerTube and Lemmy, optional for the rest) and the whole-number figures the platform takes (`subscribers`, `active_users_month`, `watch_time_hours`, `avg_watch_seconds`, `unique_viewers`, `downloads`, `delivered`, `clicks`, `views`). A figure left out prints "not provided", never zero |
| `rate_card` | RateCard | none | optional owner-side sponsor rate card (private in `DISPLAY_POLICY`; drives the build-time gated sponsor price table and local quotes/calculators); see [`kit.rate_card`](#kitrate_card) and [sponsor](sponsor.md#1-rate-card-and-formulas) |
| `unlock_link` | true or false | `false` | v1 has no emailed unlock link, so `true` is refused with a clear error until it exists |

A **metric** is one headline number: `platform` (a platform name such as
`twitch`, `youtube` or `other`), `label` (at most 60 characters, such as
`Followers`), `source`, `value`, `as_of`, `in_total` and `estimate`.

- `source: manual` (the default): you type `value` (a whole number, 0 up to
  1,000,000,000,000) and **must** give `as_of`, the day you read it
  (`YYYY-MM-DD`). Leave `value` out to keep a placeholder that is ignored.
- `source: counts`: the number comes from the [numbers file](#the-numbers-file)
  at build time, under the metric's `platform`. Do not write `value` or `as_of`.
  The file's date is used. If the file has no entry, the metric has no value.
- `in_total: false` keeps a metric out of the unified total (use it for a second
  number from the same platform, such as views, so one audience is not counted
  twice). Default `true`.
- `estimate` (optional, off by default, `source: manual` only): one plain line
  that says how you worked the number out, at most 120 characters. The kit then
  prints the label "Estimate" and this line beside the number. Without it a typed
  number prints "Hand-kept"; see [trust labels](kit.md#trust-labels).

A **partner** has `name` (80), optional `note` (200) and optional `url` (https
only). A **case study** is an owner-entered aggregate block. It requires
`thumbnails` (1 to 12 local PNG or JPEG paths), whole-number `views`, `likes`
and `comments` totals (each 0 to 1,000,000,000,000), and `period_start` and
`period_end` UTC dates (`YYYY-MM-DD`) in order. There is no platform field.
The thumbnails and totals are gated and appear in the owner PDF, never in the
public output.
A **package** (`services`) has `title` (80), optional `included` (a list of at
most 12 lines, 120 characters each) and optional `price_text` (80; free text such
as `Ask me!`, never computed). Packages sit above the rates table on the gated
page and in the owner PDF; the rates table keeps working beside them, and a
price is allowed per package but not required. A **rate** has `item` (80) and `price_text` (80); the price is text, so
`Ask me!` or `From $200` are fine. A **testimonial** has `quote` (300), `name` (80) and optional `brand` (80). The
text is yours: you are responsible for having permission to quote it, and
nothing checks that. It is shown only on the gated page and in the owner PDF,
never on the public page. Left out or empty, nothing is printed. A **demographic** has `label` (60), `value`
(80) and a required `as_of`.

**Engagement and average views.** `engagement` holds owner-kept inputs for one
platform and one UTC period; the kit works the two figures out in code and never
takes them typed. An **engagement row** has `platform`, `period_start` and
`period_end` (UTC days, the period at most 366 days), `as_of` (the day you read
the numbers, not before the period ends), `views` (0 up to 1,000,000,000,000),
`posts` (1 up to 1,000,000: the posts, videos or streams in the period),
`interactions` (0 up to 1,000,000,000,000) and an optional `counts` (120
characters) that says what the platform counts as an interaction. Every figure
is optional, but if any is given the period and `as_of` are required.

- **Average views per post** = `views` / `posts`, rounded half up to a whole
  number (2.5 becomes 3).
- **Engagement rate** = `interactions` / `views` x 100, rounded half up to one
  decimal place, printed with a percent sign (0.05 becomes 0.1%). The rate can
  pass 100% when a platform counts more interactions than views.
- The arithmetic is exact integer math (no floating point), so the same inputs
  always print the same text. The formula text is printed under each measure.
- A figure whose inputs are missing (or whose divisor is zero) prints
  `not available`; the row is kept, never hidden and never filled in. A row with
  only a `platform` is a platform with no source (owner decision Q6, 2026-11-08).
  Twitch, Kick and every other platform use the same layout.
- Nothing is added or averaged across platforms, and the page says so.
- An old or future `as_of` warns like any other date. The numbers file is not
  read: it holds follower counts only, so these inputs live in the config.

The rows are gated (owner decision): they print on the gated page and in the
owner PDF only, and the public page and public projection carry none of them. To
make them public later, change `"engagement": "gated"` to `"public"` in
`DISPLAY_POLICY` (`reach_around/config/kit.py`) and render the table on the
public page.

**Disclosure statement.** `kit.disclosure` is optional: a couple of sentences, in
your own words, on how you disclose paid relationships and affiliate links and
what content a brand can expect to sit next to. Reach Around supplies no
wording; the FTC's Disclosures 101 for social media influencers is the
reference for what to cover. It is shown on the gated page and in the owner PDF
only. It is not the site-wide footer [`disclosure`](#disclosure) that goes under
every page: if the two texts are the same, the build stops (the leak search
finds the gated text on a public page), so word them differently. Left out,
nothing is printed.

**Display policy.** The table is fixed, not a setting:

| Field | Shown |
| --- | --- |
| `title`, `about`, `photo`, `contact`, `consulting_url`, `tags`, `metrics`, the unified total | public |
| `partners`, `case_studies`, `services`, `rates`, `engagement`, `demographics`, `disclosure`, `inquiry`, `testimonials` | gated (only after the gate) |
| `turnstile_site_key` | public (it ships in the gate form; the key is public by design) |
| `public_pdf` | public (it is a link on the first screen of the public page) |
| `audience_summary` | public (the poll estimate line is printed on every page and both PDFs) |
| `sections` | public (a card holds no numbers; each number in it keeps the audience of the field it came from, so an engagement figure in a card shows on the gated page only) |
| `fediverse` | public (counts typed from a public profile, each with its re-check link) |
| `channels` | public (figures typed from the instance, host, sending service or site analytics; the page says who reported them) |
| `unlock_link` | private (configuration, never shown) |
| `rate_card` | private (owner-only rate bounds and booking floors, never shown) |

The public half therefore shows the header and the headline numbers and nothing
else. If `partners`, `case_studies`, `services`, `rates`, `engagement`, `demographics`, `disclosure`, `inquiry` or `testimonials` is set,
`features.kit_gate` must be `true`; the config is refused otherwise, so gated
content can never be published with no gate.

**Kit images.** `photo` is an optional local image path for the wide kit
header. A partner may also have an optional local `logo` image path, and every
case study has one or more required local `thumbnails` paths. These fields
accept PNG and JPEG files only, because those are the formats the
sealed PDF renderer can safely embed. The public photo is fingerprinted in the
public site; partner logos and case-study thumbnails are embedded only in the gated page and are not
copied into the public tree. The gated page shows the
first six partners in a responsive logo grid and puts any remaining partners
under a script-free **Show more** disclosure. None accepts a remote
URL.

**Tags.** `tags` is an optional short list of content categories (for example
`Gaming` or `Hardware`) shown as chips under the kit title, so a brand sees the
niche at a glance. They use the same chip style as the
[`profile_card`](#profile_card) tags and print on the public page, the gated
page and the owner PDF, escaped. Up to 8, each 1 to 30 characters of plain text;
a repeat (ignoring case) is refused. Left out or empty, nothing is printed.

**Inquiry block.** `inquiry` has `email` (required: one plain ASCII address, at
most 254 characters) and `pgp_fingerprint` (optional: 40 or 64 hexadecimal
digits, spaces between groups allowed; it is printed in upper-case groups of
four). Both are the owner's own values, printed on the gated page beside the
form and in the private PDF, and nowhere on the public half. The form itself is
described in the [media kit guide](kit.md#the-business-inquiry-form).

```text
kit:
  inquiry:
    email: owner@example.com
    pgp_fingerprint: 0123 4567 89AB CDEF 0123 4567 89AB CDEF 0123 4567
```

**Consulting line.** `consulting_url` is optional. When set, both kit pages print
one fixed line right after the contact block: "Consulting instead? Visit my
consulting site." with "consulting site" as the link to your URL. The words are
not a setting. Without the URL nothing is printed, not even the words. The line
is for the web pages only and is left out of both PDFs (see
[the kit page](kit.md#consulting-line)).

**Contact line.** `contact` is optional and is yours to decide: write whatever
you are willing to publish, such as `Brand deals: partners at example.com`.
An email address written as plain text is fine. It is printed escaped as text on
the public page, the gated page and the private PDF; it is never turned into a
`mailto:` or `tel:` link, and Reach Around does not ask for, check or require a
postal address or phone number (some kits elsewhere publish a postal address;
here that is your choice, not a requirement). Control and hidden characters,
`<` and `>`, and surrounding whitespace are refused. Without it nothing is
printed.

**Old numbers.** A number whose `as_of` is older than its stale limit (30 days
unless [`numbers.stale_days`](#numbers) says otherwise for that platform) gets a
build warning (typed numbers, counts file numbers and demographics alike), and
the kit table marks it `(out of date)` next to its date. A date in the future
also warns. Warnings do not fail the build; the production check does (see
[Hand-kept numbers](#hand-kept-numbers)). Kit subscribers are labeled as
subscribers, never as followers: use the label the platform really reports.

**Unified total.** Add up the value of every metric that has one and is not
marked `in_total: false`; a metric without a value is ignored. With nothing to
add there is no total (not zero). The total is worked out at build time and is
never stored.

```yaml
features:
  kit_gate: true
privacy:
  controller_name: Example Creator LLC
  contact: privacy@example.com
kit:
  title: Example Creator media kit
  about: A fake creator used to show the settings.
  tags: [Gaming, Hardware]
  metrics:
    - {platform: twitch, label: Followers, value: 1200, as_of: 2027-03-01}
    - {platform: bluesky, label: Followers, source: counts}
  analytics:
    - platform: instagram
      synced_with: Example Social API
      as_of: 2027-03-08
      followers: 12460
      followers_30_day_percent: 4.26
      stats:
        - {label: Example views, value: 1260000}
  partners:
    - {name: Acme Fake Co, url: "https://example.com/acme"}
  services:
    - title: Example package
      included: [One example item, Another example item]
      price_text: Ask me!
  rates:
    - {item: Sponsored video, price_text: Ask me!}
  engagement:
    - platform: twitch
      period_start: 2027-02-01
      period_end: 2027-02-28
      as_of: 2027-03-01
      views: 12000
      posts: 8
      interactions: 600
      counts: Chat messages and follows
      owner_supplied: false
    - platform: kick
  testimonials:
    - {quote: An example quote., name: Example Person, brand: Example Brand}
  disclosure: An example statement about how paid work is marked.
```

`owner_supplied` defaults to `false`. YouTube Analytics figures use private
OAuth scopes, so collected values are refused in every kit build. To include a
YouTube engagement row, type the figures by hand and set `owner_supplied: true`.
That row appears only in the deeper, gated kit and the private owner PDF, with
an `Owner-supplied` label. It never appears in the public kit.

`analytics` is an optional public list with at most one row for each of
`instagram`, `tiktok`, `threads` and `twitch`. Each row requires `synced_with`
(plain source text printed exactly as entered), an `as_of` UTC date,
`followers`, and `followers_30_day_percent` (at least -100). Its optional
`stats` list accepts additional unique `{label, value}` count tiles, and is
deprecated (planned for removal in `v0.4.0`). Follower
and stat values are nonnegative integers. The public kit formats counts with
one decimal and `k` or `M`, formats the percentage with one decimal and a sign,
and prints the build date separately as "Last updated." YouTube, Kick and all
other platforms are refused in this list. The existing `engagement` field stays
owner-report-only and never enters public output.

**Deprecated kit keys (planned for removal in v0.4.0).** `kit.metrics`, typed
`kit.analytics` `stats`, and `kit.engagement` still validate and build, but
`reach-around check` now warns when any of them is present and names the
replacement (`kit.sections` with `numbers.sources`, `numbers.history_file`,
`hand-kept.json` via `reach-around kit measure add`, `kit.live`,
`kit.fediverse`, or `kit.channels`). See the full
[migration note](kit.md#migrating-from-deprecated-kit-keys). An explicitly
empty list (`metrics: []`, `engagement: []`, or `stats: []`) still warns; the
one exception is a `show_on_hub: false` platform, which keeps its `kit.metrics`
entry with `source: counts` until the kit-only source validator switches to
`kit.sections`.

### `kit.rate_card`

Optional owner-side rate card (`reach_around.sponsor.ratecard.RateCard`). It is
marked `private` in `DISPLAY_POLICY`: raw rate bounds and `min_booking` are
applied owner-side and never written into public HTML or `sponsor-price-table.json`.
Unknown keys are refused. See [docs/sponsor.md](sponsor.md) and
[Why ranges and labels](education/sponsor-pricing-ranges-and-labels.md).

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `currency` | text | `USD` | 3 uppercase ASCII letters (`^[A-Z]{3}$`); one currency per card |
| `valid_days` | strict integer | `30` | `1` to `3650` |
| `max_table_age_days` | strict integer | `45` | `1` to `3650`; tables older than this fall back to contact-me on the gated sponsor section |
| `min_booking` | decimal | `100` | finite, `>= 0`, at most `1000000000000` |
| `bundle_discount` | Bounds (`low`, `high`) | `0.10` to `0.15` | finite decimals `>= 0`, `low <= high`, `high <= 1` |
| `lines` | list of Line | empty list | unique `id` per line; see below |
| `modifiers` | list of Modifier | empty list | unique `id` per modifier; see below |

**`kit.rate_card.lines[]` (`Line`):**

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `id` | text | required | non-empty, unique across `lines` |
| `platform` | text | required | non-empty; `mastodon`, `bluesky`, `lemmy`, `pixelfed`, `fediverse`, and `blog` require `unit: flat` |
| `format` | text | required | non-empty deliverable format name |
| `unit` | `ccv_hour`, `cpm`, or `flat` | required | determines which optional fields below are required or forbidden |
| `metric` | `{key, window}` | none | both non-empty strings; required for `ccv_hour` and `cpm`, forbidden for `flat` |
| `rate` | Bounds (`low`, `high`) | none | `0 <= low <= high <= 1000000000000`; required for `ccv_hour` and `cpm`, forbidden for `flat` |
| `hours` | `{default, max}` | none | `0 <= default <= max <= 1000000000000`; required for `ccv_hour`, forbidden for `cpm` and `flat` |
| `price` | Bounds (`low`, `high`) | none | `0 <= low <= high <= 1000000000000`; required for `flat`, forbidden for `ccv_hour` and `cpm` |

**`kit.rate_card.modifiers[]` (`Modifier`):**

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `id` | `usage`, `clip_rights`, `whitelisting`, `exclusivity`, `agency`, `rush`, or `story` | required | unique across `modifiers` |
| `multiplier` | Bounds (`low`, `high`) | required | `0 <= low <= high <= 1000000000000` |
| `source` | `Convention` or `Invented` | required | printed on the price table and quote |
| `reference` | text | none | optional non-empty source reference string |

## `numbers`

Where each platform's follower or member count comes from. Optional: leave it
out and nothing changes. `reach-around counts refresh` reads this block, asks
each source for one number and writes a validated numbers file (see
[Daily follower counts](customizing.md#daily-follower-counts) for the command,
the exit codes and a scheduled workflow). Unknown keys are refused.

`numbers.sources` is a list of up to 50 sources (it may be left out when the
block only sets `stale_days`), one per `platform`. Every
source has a `platform` and a `kind` that decides which other keys it takes.
Keys that a kind does not list are refused.

`platform` is the key the count is written under in the numbers file, so it
must be what the [platforms block](#platforms) looks up: either the `platform`
of an item in a platforms block (such as `github`), which feeds every item of
that platform, or the click id of one item (`<block id>-<platform>`, with `-2`,
`-3` for repeats, such as `socials-github`), which feeds only that item and wins
over the platform key. It must be unique across sources. A `platform` that no
platforms item uses is refused when the config loads, with the key path, because
the number would never be shown. (`kind` is separate: `kind: mastodon` with
`platform: pixelfed` is how a Pixelfed server is read.)

`show_on_hub` (optional, a real `true` or `false`, default `true`) is on every
source. Left out or `true`, nothing changes. With `show_on_hub: false` the source
is **kit-only**: `counts refresh` fetches it and writes it to the numbers file
like any other, and the [media kit](kit.md) prints it through a kit metric with
`source: counts` and the same `platform`, with the same dates, old-number
warnings and era marks, but the link hub never prints it. A kit-only source does
not need a platforms item, so the chips can leave the hub while the daily
refresh keeps running. If a platforms item does match its key, the link stays and
its count (typed or fetched) is not shown, and no old-number warning is raised for
it. A kit-only source with no kit metric with `source: counts` for its
`platform` is refused when the config loads (`numbers.sources[N].platform:
show_on_hub: false needs a kit metric with source: counts ...`; `reach-around
check` says "a count source with show_on_hub: false has no kit number to feed"),
because the number would be shown nowhere. A kit-only source must be keyed by
the platform name, not by one item's id: the kit reads a count by platform, so
an id-keyed kit-only source (for example `socials-github`) is refused with
"show_on_hub: false must be keyed by a platform, not an item id" (`check`: "is
keyed by an item id"). An id-keyed source that shows on the hub is unchanged. A
kit-only count under 5 prints as "Under 5" in the kit, like every kit count.
The errors never repeat a value.

| `kind` | Keys | Asks | Needs a key |
| --- | --- | --- | --- |
| `bluesky` | `actor`: a handle such as `name.bsky.social`, or a DID | `public.api.bsky.app` `getProfile`, field `followersCount` | no |
| `mastodon` | `host`: a public host name; `acct`: the local user name, no leading `@` | `https://<host>/api/v1/accounts/lookup`, field `followers_count`. Also for Pixelfed and other servers that speak the Mastodon API | no |
| `peertube` | `host` is the public instance name. Use the local channel name for `channel` (1 to 100 ASCII letters, digits, underscores, dots or hyphens, excluding `.` and `..`) | `https://<host>/api/v1/video-channels/<channel>`, field `followersCount` | no |
| `owncast` | `host` is the public instance name | `https://<host>/api/followers?limit=1`, field `pagination.total` | no |
| `github` | `user`: a GitHub user name | `api.github.com/users/<user>`, field `followers` | no |
| `discord` | `invite`: the invite code (not the URL) | `discord.com/api/v10/invites/<code>?with_counts=true`, field `approximate_member_count` (label: members) | no |
| `matrix` | `room`: a public alias such as `#room:example.org` | resolves the alias on the alias server's client API (following its `.well-known`), then reads the room summary's `num_joined_members` (label: members) | no |
| `youtube` | exactly one of `channel_id` (the `UC...` id) or `handle_env: YOUTUBE_USERNAME` (look the channel up by handle: the handle is read from the environment variable `YOUTUBE_USERNAME` at run time, so it lives in your secret store and can be changed without editing the config; with or without a leading `@`, 3 to 30 ASCII letters, digits, `.`, `_` or `-`, no separator at either end; anything else, a URL or a path included, is refused with the fixed words `invalid_handle` or `missing_handle` and the value is never printed; both set, or neither, is refused at load; `handle_env` accepts only that exact name); `api_key_env` is optional and fixed: leave it out, or write exactly `YOUTUBE_API_KEY`, the one variable read (any other name is refused at load and again at run time); optional `analytics` (default false; `true` on at most one youtube source) turns on the private, owner-only YouTube Analytics collector (removal of records past 30 days is done by the history tombstone tool, issue #586, draft PR #607 and its stacked implementation; until that is merged the owner removes them by hand, and every refresh prints a count notice), see [YouTube Analytics](youtube-analytics.md) | YouTube Data API v3 `channels.list` (`id`, or `forHandle` for a handle; 1 quota unit either way), `statistics.subscriberCount` | yes |
| `twitch` | `login`; optional `auto_refresh` (default false). The variable names are fixed, not configurable: `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET` (app token path) and `TWITCH_USER_ACCESS_TOKEN`, `TWITCH_USER_REFRESH_TOKEN` (broadcaster token). `client_id_env` and `client_secret_env` may be written but only with those exact values; any other value, and any `user_token_env` or `refresh_token_env` key, is refused at load and again at run time | `helix/channels/followers` `total`, with the broadcaster user token when `TWITCH_USER_ACCESS_TOKEN` holds a value, else with an app token (skipped as `needs_user_token`). See [Twitch source](twitch-source.md) | yes, and see the limit below |
| `instagram` | optional `token_expires` (YYYY-MM-DD), `refresh_within_days` (1 to 59, default 10); optional `analytics` (default false; `true` on at most one instagram source, and then `user_id`, the numeric account id, is required) turns on the private, owner-only Instagram insights collector, see [Instagram insights](instagram-insights.md); reads only `INSTAGRAM_ACCESS_TOKEN` | `graph.instagram.com` `/me` field `followers_count`; skipped as `token_not_set` while the variable is empty. See [Instagram and Threads](instagram-threads-sources.md) | yes |
| `threads` | same, reading only `THREADS_ACCESS_TOKEN`, plus required `user_id` (digits) | `graph.threads.com` `threads_insights` metric `followers_count` | yes |
| `tiktok` | reads only `TIKTOK_ACCESS_TOKEN` (refresh uses `TIKTOK_REFRESH_TOKEN`, `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`); `auto_refresh` (default false) | `open.tiktokapis.com` `/v2/user/info/` field `follower_count` (scope `user.info.stats`); skipped as `token_not_set` while the variable is empty. See [TikTok](tiktok-source.md) | yes |

`numbers.history_file` (optional) is a path to an append-only history file in
your private instance repo; relative paths are relative to the config file. Unset
means no history is written. See [Social-stats history](social-history.md).

Credentials are never in the config. A keyed source names an environment
variable (capital letters, digits and underscores, starting with a letter); the
value is read when the command runs, sent in a header or a POST body (never in
a URL), and never printed, logged, written or put in an error. Supply them
with `doppler run -- reach-around counts refresh ...` or the CI secret store.
A key written inline (`api_key: ...`) is refused as an unknown key.

Each `platform` below must have an item in a platforms block (or be an item id), unless the source sets `show_on_hub: false` (then it needs a kit `counts` metric instead):

```yaml
numbers:
  sources:
    - {platform: bluesky, kind: bluesky, actor: example.bsky.social}
    - {platform: mastodon, kind: mastodon, host: example.social, acct: example}
    - {platform: peertube, kind: peertube, host: video.example.test, channel: creator_channel}
    - {platform: owncast, kind: owncast, host: stream.example.test}
    - {platform: github, kind: github, user: example}
    - {platform: discord, kind: discord, invite: abc-DEF123}
    - {platform: matrix, kind: matrix, room: "#example:example.org"}
    - platform: youtube
      kind: youtube
      channel_id: UCabcdefghijklmnopqrstuv
      api_key_env: YOUTUBE_API_KEY
    # or, instead of channel_id, look the channel up by the handle held in
    # the environment variable YOUTUBE_USERNAME:
    # - {platform: youtube, kind: youtube, handle_env: YOUTUBE_USERNAME}
```

Rules the command enforces whatever the config says:

- https only, port 443 only, no redirect to another host, no credentials in a
  URL.
- Fixed providers use fixed hosts. For configurable hosts (Mastodon,
  PeerTube, Owncast and the server in a Matrix alias) the config loader refuses IP
  addresses in any notation, `localhost`, single-label names and
  `.local`/`.internal` style suffixes. At run time the command also resolves the
  name, requires EVERY answer to be a public address (loopback, private,
  link-local, multicast, reserved, carrier-grade NAT and cloud-metadata ranges
  are all refused), and connects to the checked address while keeping the host
  name for the Host header and the certificate check.
- 10 seconds in total for each request (resolve, connect, TLS, send, read), at
  most 256 KiB of response, `application/json` only, no compressed responses.
- A 429 or 5xx is retried at most twice, and only for a GET. `Retry-After` is
  honored up to 60 seconds with a little jitter; a longer wait is not slept
  through, the source simply fails this run.
- A count must be a whole number from 0 to 10,000,000,000. A float, a string, a
  negative number, a boolean or a nested value is a failure. (YouTube sends
  `subscriberCount` as a string of digits; only that source accepts one.)

Limits worth knowing:

- **Twitch.** The follower total needs a user access token with the scope
  `moderator:read:followers`. With `TWITCH_USER_ACCESS_TOKEN` set the command
  reads the total with that broadcaster token. Without it the command uses an
  app token and reports the source as skipped with `needs_user_token` when
  Twitch answers 401 or 403 (a skip is not a failure); keep the last value by
  hand then (below). A rejected user token fails the source as `token_expired`
  and prints a content-free `token-health:` line; the shipped command does not
  refresh by itself, so the owner refreshes by hand. See
  [Twitch source](twitch-source.md).
- **YouTube.** Public counts are rounded by YouTube to three significant
  figures, and a channel can hide its count; then the source is skipped as
  `hidden_subscriber_count`, never written as zero.
- **Matrix.** The room summary is public only for rooms that are publicly
  joinable or world-readable (in practice, rooms published in the directory).
  For any other room the source fails as `room_not_public`.
- **Mastodon.** A server that requires login for the public API (limited
  federation mode) answers 401; the source fails with `http_401`.
- **Owncast.** If the followers endpoint returns HTTP 403 or 404, the collector
  skips that source as `federation_disabled` and keeps the previous count.
- **GitHub.** Unauthenticated calls are limited to 60 an hour per address.
  Shared CI runners can hit that; a failure keeps the old number.
- **Kick** (and X and LinkedIn) have no source kind. Their approval paths do not
  exist yet. Put the number in the numbers file by hand (below), or type `count`
  and `as_of` on the platform item.
- **TikTok** has a source kind that stays inert (skipped as `token_not_set`)
  until `TIKTOK_ACCESS_TOKEN` holds a user token. A Sandbox token needs no app
  review; app review is the fallback for production
  ([TikTok](tiktok-source.md)). Until then the number is hand-kept.

### `numbers.fediverse`

The fediverse collector (#940, design in `docs/design/fediverse-collector.md`) reads
the public post counts of one Bluesky account and one Mastodon-API account: for each
public post of the last 30 days its boosts (reposts), favorites (likes) and replies,
nothing else. It runs once a day inside `counts refresh`, needs no token, and the
account and the instance are config only: they are never written into a snapshot, the
history file or the status file.

```yaml
numbers:
  fediverse:
    - {kind: bluesky, actor: example.bsky.social}
    - {kind: mastodon, host: social.example, acct: example}
    # optional: skip the lookup call with the numeric account id (a quoted string
    # of digits); the follower count then comes from numbers.sources only
    # - {kind: mastodon, host: social.example, acct: example, account_id: "109"}
```

| Key | Meaning |
| --- | --- |
| `kind` | `bluesky` or `mastodon`; at most one source of each kind, so at most 2 entries |
| `actor` | Bluesky: a handle such as `name.bsky.social`, or a `did:plc:` or `did:web:` DID. Checked by the provider; no `@`, no URL |
| `host` | Mastodon: a public lower-case host name (no IP address in any notation, no `localhost`, no port or path); also checked again at run time |
| `acct` | Mastodon: the local user name, without `@` and without the instance part |
| `account_id` | Mastodon, optional: the numeric account id |

Unknown keys are refused, so a token cannot be written here. The generated
[`site.schema.json`](site.schema.json) carries what a schema can say: the `kind`
discriminator, `minItems` 1, `maxItems` 2, `uniqueItems`, and length and character
limits on `actor`, `host`, `acct` and `account_id` (a string of at most 20 digits, or
a whole number from 0 to 99999999999999999999). These checks are runtime-only and
an editor that validates against the schema does not see them: at most one source of
each `kind` (two Bluesky entries with different actors pass the schema), and the full
syntax of a Bluesky handle or DID and of a Mastodon host (no IP address, no
`localhost`, label and DID rules). `reach-around` always applies the runtime checks.
What a run does:

- A source that is read in full writes its snapshot to `numbers.fediverse.json`
  (beside the numbers file; `--out` renames it as `<name>.fediverse.json`) and one
  history row per metric under the platform name (`posts_30d`, `boosts_30d`,
  `favorites_30d`, `replies_30d`, source `api`): sums of whole numbers, no post id,
  text, time or author. The snapshot passes the import guard before it is stored and
  again when the build reads it.
- A source that cannot be read in full (the status file says why in a fixed word such
  as `timeout`, `partial_pages`, `page_cap`, `rate_limited` or `needs_token`, under
  `fediverse-bluesky` or `fediverse-mastodon`) leaves its stored snapshot and the
  history untouched. Nothing is ever written as zero, and the run exits 3 like any
  failed source.
- `--only` names numbers sources; it does not start the collector. `--dry-run` lists
  the hosts. The collector reads at most 13 URLs per source per run.
- The Mastodon host is not in a template's fixed egress list. `reach-around counts
  egress-check --config site.yaml --allowed FILE` (no network) reads the workflow's
  `allowed-endpoints` value from `FILE` and exits 3 naming any `host:443` the
  configured sources need that is missing (exit 0 when all are listed).

Recovery limits and the unit note. A refresh that reads a snapshot leaves a small
transaction record, `.numbers.json.unit`, beside the numbers file until the numbers
write landed. The design and crash table are in `src/reach_around/counts/
fediverse_commit.py`. Three bounds apply:

- Recovery reads files in fixed chunks and never past a limit (the snapshot limit
  of 512 KiB, the numbers limit of 256 KiB). A snapshot, numbers file or staged
  copy over its limit, and more than eight staged copies, leave the unit pending:
  the status says `committed: false`, the run exits 1 and names `UnitFileTooLarge`.
  Looking for staged copies is bounded as well: the folder walk stops at the ninth
  staged copy or after 10,000 directory entries, keeps nothing more, and fails the
  same way. The word is the same for every one of these causes, so read the folder to
  tell them apart (see the next section).
- A unit note that cannot be parsed is moved to `.numbers.json.unit.bad` (an older
  `.bad` file is replaced). That run prints `unit_note_quarantined` and keeps the
  status false; the next run proceeds normally. The `.bad` file is only evidence:
  delete it whenever you like. A note that is a link or a folder is not moved; delete
  it by hand.
- What the note proves. It gives crash consistency against this program's own
  crashes. It is not a defense against someone with write access to the output
  folder, who could already replace the numbers and snapshot files; refresh assumes a
  single writer holding its lock. The named residual: a settled note from an earlier
  transaction that was kept aside and put back after a later transaction produced
  byte-identical snapshot and numbers files and crashed before its numbers write is
  accepted as that transaction's proof.

Recovering from `UnitFileTooLarge`. The word means one fixed thing: recovery found
more than it is allowed to examine, so it stopped and did not guess. The causes are
a snapshot, numbers file or staged copy over its size limit; more than 8 staged
copies; or more than 10,000 entries of any kind (files, folders, links) in the
output folder. When it stops, every file is kept as evidence, nothing is deleted or
rewritten, the status file says `committed: false` and the run exits 1. Nothing is
lost: the stored snapshot, history and numbers file are as the last good run left
them. Examples below use the default names (`numbers.json`,
`numbers.fediverse.json`); with `--out NAME` the names follow it.

1. Stop any other refresh of this output and `cd` to the output folder (the folder
   that holds the numbers file).
2. Count the entries: `ls -A | wc -l`. If it is over 10,000, move the unrelated
   files and folders to another place until at most 10,000 remain (move them, do
   not delete what you cannot name). The output folder should hold only the numbers
   file, the status file and the dot files below.
3. List the leftovers: `ls -A | grep -E '^\.{1,2}numbers\.fediverse\.json\.[0-9a-f]{16}\.(staged|tmp)'`.
   If there are more than 8, or any is over 512 KiB, remove them. These are the only
   files safe to delete by hand: dot files named `.numbers.fediverse.json.` plus 16
   hex digits plus `.staged` or `.tmp` (a `.tmp` copy of a staged file adds a second
   16 hex group before `.tmp`). They are copies of a run that never committed, and
   the next run would remove them itself.
4. Never delete or edit `numbers.json`, `numbers.fediverse.json` or the unit note
   `.numbers.json.unit` to clear this word; the next run settles the note itself. If
   the snapshot (over 512 KiB) or the numbers file (over 256 KiB) is the oversized
   one, this program did not write it: restore it from your backup or version
   control, then continue. The only other file you may remove is
   `.numbers.json.unit.bad`.
5. Run `reach-around counts refresh` again. Confirm recovery: the run exits 0 and
   the status file says `committed: true`. If it still names `UnitFileTooLarge`,
   repeat steps 2 to 4; the cause was not all gone.

The build feeds [`kit.fediverse`](kit.md#the-fediverse-block) from the snapshots.

### The numbers file

`reach-around counts refresh` writes `numbers.json` (default beside the config;
`--out` changes it) as a version 1 document:

```json
{
  "version": 1,
  "platforms": {
    "bluesky": {"count": 1234, "as_of": "2026-10-24T09:00:00Z", "source": "api"}
  }
}
```

Each entry refresh writes carries `"source": "api"`. `counts import` writes
`"source": "hand"`. A file written before this key existed, or an entry you type,
has none and is read as hand-kept: until the next refresh writes `source`, the
kit shows your collected counts as Hand-kept. That is correct, not a fault. The
label is as honest as the file: it is your own file, so editing `source` by hand
can make it say something untrue, and the next daily refresh overwrites it.

`count` is a whole number from 0 to 10,000,000,000 and `as_of` is a UTC time in
that exact form: the same file `reach-around build --numbers` reads (see
[the numbers file](#the-numbers-file) under the platforms block). The file is
written atomically (temp file in the same folder, fsync, rename) with mode 0600. A failed source leaves its previous entry
untouched, and the reason goes to a sibling `numbers.status.json` as an error
class and a time only (never a response body). Entries for platforms that have
no source are not touched, so a hand-written entry for TikTok survives a
refresh. A numbers file that does not validate stops the command (exit 2)
instead of being overwritten. There is one definition of the shape and one
reader, `load_numbers` in `reach_around/config/numbers.py`, which the build uses;
refresh reads with it and checks what it writes by parsing it with the same
parser. A manual or item-id entry in the file that no source touches is kept.

`numbers.stale_days` (optional) maps a platform name to the number of days
(1 to 365) after which a hand-kept number for it counts as stale; platforms not
listed use 30. Example: `stale_days: {kick: 14}`.

`numbers.retain_days` (optional) maps a platform name to a retention window in
days (1 to 3650, whole numbers only) for the `api` rows of that platform in the
history file. `numbers.retain_warn_days` (optional, 1 to 365, default 7) is the
margin. When `counts refresh` has a history file, it prints one warning per
listed platform that has `api` rows within the margin of the window, or past it:
`bluesky: retention warning: 2 api record(s) expire within 7 days of the 30 day
window, 1 are past it; ...`. The line is a count, never a value. It is a warning
only: nothing is stored differently and nothing is deleted. The remedy is to
redact the old rows with the history tombstone tool (see
[Social-stats history](social-history.md)). A refresh only appends a new current
row; it does not replace or remove the old one, so the warning stays until the
old rows are redacted. Hand-kept and imported rows are not counted. Every `retain_days`
value must be more than the margin, and a quoted number or a boolean is refused.
Example: `retain_days: {youtube: 30}`. The windows come from the platform terms
you read (see [platform terms](research/platform-terms-retention.md)); nothing
here sets one for you.

### Hand-kept numbers

A number is **hand-kept** when a person maintains it: a `count` typed on a
platform item or a kit metric with `source: manual`, or a numbers-file entry no
configured source writes (Kick, TikTok, a LinkedIn follower count). Every one
carries an `as_of` day. All dates are UTC days.

- **The gate.** `reach-around check --production` fails (exit 2, finding
  `stale_hand_kept`) when a hand-kept number is older than its limit. Plain
  `check` only warns. `--stale fail` or `--stale warn` overrides either default.
  Fetched numbers that go stale stay a warning, because the fix is the source,
  not a person. Findings name the block, platform and age, never the value.
- **The build.** It never fails on a stale number; it marks it on the page (see
  above) so a stale number is not shown as current.
- **The reminder.** `reach-around counts stale --config site.yaml [--numbers
  numbers.json] [--remind-days 21] [--json]` lists the hand-kept numbers that are
  stale or at least `--remind-days` (default 21, never later than the platform's
  limit) old, with days old and days over the limit, never the value. Exit 0
  means nothing is due, 4 that something is, 2 a usage or config problem. The
  `--json` form is `{date, remind_days, due: [{scope, platform, id, as_of, days,
  limit, status, days_over}], stale_count}` for a scheduler or notifier to read.
  Sending the alert is a separate job (#252).
- **The import.** `reach-around counts import --config site.yaml --csv FILE
  [--out numbers.json] [--dry-run]` updates the numbers file from a CSV with the
  header `platform,metric,value,as_of`: `platform` is a platform name or item id
  in the config, `metric` is `followers`, `subscribers` or `members` and must
  match the label the config gives that platform, `value` is digits only, and
  `as_of` is a UTC day (`YYYY-MM-DD`), not in the future and not older than the
  entry already on file. The file is capped at 64 KiB and 200 rows, must be UTF-8
  without control characters, and is checked whole: one bad row refuses the file
  and nothing is written. Errors give row and column, never the cell. A platform
  that a fetch source writes is refused. It writes through the same locked,
  atomic writer as `counts refresh`. When `numbers.history_file` is set, each
  imported row is also appended to the [history store](social-history.md) as
  `source: hand_kept` (history first; one value per platform, metric and UTC day,
  a repeat the same day keeps the first).

## `features`

Switches for the features that collect data. Unknown keys are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `click_tracking` | boolean | `true` | Count link clicks anonymously (link and country only, no IP address). When off, links carry no `ping` attribute and the page ships no `click.js`. |
| `kit_gate` | boolean | `false` | Ask for an email address to unlock a kit. This sets a cookie, so the site shows a cookie notice. |

## `privacy`

Wording and retention for the generated privacy page. Unknown keys are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `controller_name` | text, 1-200 characters | none | Who the fixed privacy notice names as the controller. Required, with `contact`, when `features.kit_gate` is on or alerts are on (channels and events both set); the config is refused otherwise, and the error names the field, never a value. |
| `contact` | text, 1-200 characters | none | How visitors can reach you about privacy. Shown as plain text, in the privacy notice and next to the kit gate form. Required with `controller_name` when the gate or alerts are on. |
| `dpa_note` | text, up to 500 characters | empty | Optional sentences added after the processor statement in the fixed notice. |
| `turnstile_storage_note` | text, up to 500 characters | empty | Optional sentences added at the end of the bot check section of the fixed notice. The section describes the configured Turnstile and proof-of-work beacon bot checks. |
| `intro` | text, 1-2000 characters | neutral default | Replaces the opening text of the privacy page and the cookie notice. Escaped, never treated as HTML. |
| `retention_days` | integer, exactly `90` | `90` | How long the hourly click records are kept. The Worker deletes them at one fixed 90-day window and no deploy variable changes it, so the only value accepted is 90; any other number is refused because the privacy page would promise what the Worker does not do. |
| `lead_retention_days` | integer, 1-365 | `30` | How long a kit email address is kept. This is the one lead retention setting: the privacy page prints it and the deploy gives the same number to the Worker as `LEAD_RETENTION_DAYS`. The range and default are the Worker's own. Quoted numbers and booleans are refused. A value above 365 (allowed before this change, up to 3650) is now an error, because the Worker deletes leads after at most 365 days. |

```yaml
features:
  click_tracking: true
  kit_gate: true
privacy:
  controller_name: Example Creator LLC
  contact: privacy@example.com
  intro: Here is exactly what this site collects.
  retention_days: 90
  lead_retention_days: 30
```

The privacy page at `/privacy/` and the cookie notice are generated from the
enabled features, so they cannot claim less than the site does. The page also
carries a fixed privacy notice that cannot be turned off: controller, what is
measured, retention, legal basis, recipients, bot checks, rights and a complaint
route. Its retention numbers come from the same constants the Worker tests pin
(`analytics.raw_keep_days`, the click window, the daily and monthly totals); the
alert services are the names of the configured `alerts.channels`, and the sentence
that names them is left out when alerts are off. See
[privacy by construction](education/privacy-by-construction.md).

## `alerts`

Owner alerts from the Worker (issue #252). Default off. The section only
chooses; destinations and secrets are Worker bindings. Setup, contents and
privacy: [alerts](alerts.md). Unknown keys are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `channels` | list of `discord`, `matrix`, `email` | none | Where alerts go. Each needs its bindings; email has no provider yet. |
| `events` | list of `kit_unlocked`, `lead_captured`, `gate_failed_repeatedly`, `analytics_health`, `inquiry_received` | none | What alerts. Set both or neither: one without the other is refused with an error, because nothing would be sent. |
| `visitor_email` | `full`, `masked`, `none` | `masked` | How the visitor's address appears in an alert (`p***@example.com` when masked). |
| `max_per_minute` | integer, 1-30 | `5` | Messages one channel sends per minute, the held-back notice included. |
| `matrix.allowed_hosts` | list of up to 4 host names | none | The Matrix homeserver host names the access token may be sent to, matched exactly. Required when `matrix` is a channel. Lowercase DNS names only: no IP address, embedded IP, private or wildcard-DNS name. |

```yaml
alerts:
  channels: [discord]
  events: [kit_unlocked, lead_captured]
  visitor_email: masked
```

## `footer`

The footer of every generated page (each tab, the privacy page and any other
page the build writes) carries a small link to the Reach Around project. It is
on by default and you can turn it off or reword it. Unknown keys are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `credit` | boolean | `true` | Show the credit link. When `false`, nothing is rendered for it. |
| `credit_text` | text, 1-60 characters | `Made with Reach Around` | The link label. Plain text only: no control, bidi or zero-width characters, no leading or trailing space. Escaped, never treated as HTML. Ignored when `credit` is `false`. |
| `copyright` | text, 1-120 characters | none | An optional copyright line, shown once in the footer after the disclosure. Absent by default, and then nothing is rendered. Plain text only (no HTML, no control, bidi or zero-width characters, no leading or trailing space), escaped on the page, no inline style. The literal token `{year}` is replaced with the build year; nothing else is interpolated. |

```yaml
footer:
  credit: true
  credit_text: Built with Reach Around
  copyright: "© {year} Example Creator"
```

The link goes to `https://github.com/ChiefGyk3D/Reach-Around` and is an
ordinary link with `rel="noopener noreferrer"`. It has no `ping` and no
`data-link-id`, so clicks on it are never counted, it adds no script, and the
page makes no request to that address until a visitor follows the link.
Because of that, the privacy page needs no extra statement for it.

## `analytics`

Optional page-view counting. **Off by default**: with the section absent, or
`page_views: false`, the build is byte-for-byte what it was before this key
existed. Unknown keys are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `page_views` | boolean | `false` | Count one view per page load. Must be a real boolean. When on, the build ships `static/view.js`, links it from every tab page (not the privacy page), puts `data-page-id` and `data-view-route` on `<body>`, and adds the page-view item to the privacy page, which lists the referring site, the campaign label (`utm_source`, at most 30 characters), the source label (`s`, same form) and the window width among the rest. |
| `count_opted_out` | boolean | `false` | Requires `analytics.page_views` or `features.click_tracking`. Enables separate anonymous weekly counts for eligible opted-out traffic. |
| `beacon_token` | boolean | `false` | Required when `bot_check` is not `none`. Ask the Worker for a short-lived signed token for each event (one per view beacon and one per click, never reused, because a token is single use) and send it with click pings and view beacons (`click.js` and `view.js` read `data-token-route="/e/t"` on `<body>`, set only on tab pages). Must be a real boolean. Off, the pages are identical to each other with and without the key, and differ from before this key existed only by the script file names (the scripts changed, so their content hashes did). Use it only with the Worker's `BEACON_MODE` set to `observe` or `enforce` (`docs/deploy.md`, "Beacon token"; enforce also needs `bot_check` of `pow` or `both`); the privacy page does not describe the token yet, so keep it off on a live site until that text is added. A visitor with Global Privacy Control or Do Not Track never asks for one or attaches one (that is all this setting covers; whether a click itself is sent under those signals is the click opt-out change's, #609), the token is held in page memory only (no cookie, no storage), and a failed request never delays a link. |
| `raw_keep_days` | integer 1 to 90 | `7` | What the privacy page says about how long individual view records are kept. It does not change the Worker: keep it equal to the Worker's `RAW_KEEP_DAYS`. |
| `geo_level` | `country`, `region` or `city` | `region` | What the privacy page says about location. It does not change the Worker: keep it equal to the Worker's `GEO_LEVEL` (or the site's own `geo`). A stored view holds the country and at most the region, never the city. At `city` the Worker also counts the city in a daily total (no page, source or device kind with it), small counts are combined into the region, and the page says so. |
| `other_sites` | list of host names | none | Other sites counted by the same collector (the Worker's `SITES`), named on the privacy page. Lower-case host names only, at most 7, no scheme, port, path or wildcard. |
| `hop_label` | label | none | This site's name in the funnel's hop table (#593). One closed label: 1 to 30 characters of `a-z`, `0-9` and `-`, the rule `click.js` and the Worker apply when they read `h`; `other`, `none` and `direct` are reserved. Written as `h=<hop_label>` on every link marked `internal: true` (see [Link](#link-a-block-or-inside-a-section)). Required when any link is `internal`. List the same label in the Worker's `hops` for the site that receives the click. Platform rows and socials do not get it yet. |
| `route` | path | `/e/v/` | The same-origin path the Worker serves the page-view route on. Plain segments (`A-Z a-z 0-9 . _ ~ -`, no segment starting with a dot), starting and ending with `/`, at most 64 characters. No scheme, host, query, fragment, `.` or `..` segment, escape or space. The tab id is appended to it. |
| `bot_check` | string | `none` | Bot check selector: `none`, `turnstile`, `pow`, or `both`. Every mode except `none` requires `analytics.beacon_token: true`. Every mode except `none` also requires `analytics.page_views` or `features.click_tracking`. `turnstile` and `both` require `turnstile_site_key`; `none` and `pow` refuse it. The Turnstile modes add the frame described below. `pow` is accepted by config, but Worker enforcement lands in a later work item; it does nothing yet. |
| `turnstile_beacon` | boolean | `false` | Deprecated alias for `bot_check: turnstile`. When enabled, it requires `analytics.beacon_token: true`. If both are set, `bot_check` must be `turnstile`. Must be a real boolean. When on, the build adds one hidden, unlinked, `noindex` helper page at `/e-frame/` that loads Cloudflare Turnstile, and a small script (`static/beacon.js`) on every tab page that opens the helper in a hidden frame after the page has loaded, never for a visitor who sends Global Privacy Control or Do Not Track. Needs `analytics.page_views` or `features.click_tracking`. With the bot check off, behavior is identical: no frame, no extra request, and no body on the mint request. The shared click and view scripts carry the new code, so their file hashes changed once in this release. **Do not turn it on for a live site until the privacy page says what the check does**; see `docs/deploy.md` ("The invisible bot check") and `docs/turnstile-storage-check.md`. |
| `turnstile_site_key` | string | none | The public Turnstile site key, 16 to 64 letters, digits, `-` or `_`. Required for `bot_check: turnstile` or `both` and refused for `none` or `pow`. Use Cloudflare's published test key `1x00000000000000000000AA` for tests. The secret key never goes in this file. |

The `count_opted_out` setting must be a real boolean and defaults to `false`. When enabled, the browser sends the page and/or link ID, depending on which measurements are enabled, for a separate anonymous weekly count for visitors signaling Global Privacy Control or Do Not Track; the Worker also requires the corresponding HTTP privacy signal. Weeks start on Monday UTC. The Worker admits at most 50 events per site per UTC hour, shared by clicks and views. These unauthenticated totals can be inflated by forged requests because the privacy signal and anonymous marker are client assertions. One client can use up the hourly allowance, so treat the totals as approximate. Weekly rows become eligible for cleanup after 90 days. Set `ANON_COUNTS=on` in the Worker and keep the site build setting synchronized with the deployment; a mismatch can prevent counts. See [deployment](deploy.md) for the quota and cleanup requirements. A native ping can still be sent while `anon.js` loads; if it never loads, the native ping remains for that page. Page scripts that re-add a `ping` attribute after the click listener runs can defeat its removal, but the Worker still never counts or stores such a request. The Worker answers a request with a privacy signal and no anonymous marker with an empty 204 before reading anything, so it is never counted or stored. The Worker keeps no request log by default: `worker/wrangler.toml` enables no observability. If an operator turns on Cloudflare logs for the Worker, request metadata for dropped requests would appear there (Part of #1085).

```yaml
analytics:
  page_views: true
  route: /e/v/
```

What `view.js` does, and nothing more:

- It sends one `navigator.sendBeacon` per page load, a small form-encoded body
  to `<route><tab id>`: `r` (the referrer's host name only, when there is
  one), `u` (a `utm_source` label of 1-30 characters from `a-z0-9-`, when
  there is one), `s` (a source label from the page address's own `s`
  parameter, same form, when there is one) and `w` (one letter for the window width: `s` under 480,
  `m` 480-767, `l` 768-1199, `x` 1200 and up). These are the fields the Worker
  route reads; see `worker/src/view.ts`.
- By default it sends nothing under those signals. With `count_opted_out: true`, it sends only the page ID for a separate anonymous count; the Worker also requires the corresponding HTTP privacy signal. Do Not Track is detected from `navigator.doNotTrack`, `window.doNotTrack` or `navigator.msDoNotTrack` set to `1`, `yes` or `true` (any case, spaces ignored). Signals are checked at start and send time.
- By default the click script sends nothing under those signals. With `count_opted_out: true`, it sends only the link ID for a separate anonymous weekly count; the Worker also requires the corresponding HTTP privacy signal.
- The referrer host is left out when it is not a real name: IPv4 literals in any
  spelling, IPv6 literals, single-label hosts and hosts ending in a number (the
  Worker would refuse the whole body). `u` and `w` are still sent.
- It waits while the page is prerendering or hidden and sends on the first
  visible moment, once.
- Without `navigator.sendBeacon`, the ordinary view script does nothing. There is no fallback request for ordinary views.
- It sets no cookie, uses no browser storage and reads no identifier. The
  Content Security Policy is unchanged (`script-src 'self'`, no inline script).

**The Worker route is not detectable from this config.** The site config does
not say where the Worker runs or which hostname it answers on, so the build
cannot warn that `analytics.page_views` is on without a Worker. The route must
be served on the same hostname as the pages (the Worker also requires the
request `Origin` to match its `SITE_HOST`), the tab ids must be in the Worker's
`PAGE_IDS` (the build manifest lists them), and its limiter, hash secret and
kill switch must be set. The merged Worker records nothing without
`VIEW_HASH_SECRET` (it fails closed) and serves only `/e/v/:pageId` today, so
change `route` only when a proxy or route rule maps your path to that Worker
path. See [deploy](deploy.md). If nothing answers the route,
the beacon fails silently and the pages work normally; you just get no counts.
The privacy page still discloses the counting, which is the safe direction.

## Keeping a host out of search

Every build is indexable by default, which is what a production site needs. For a staging or test host, put `noindex: true` under `page:` in that host's private config, next to its `url`. The build then marks every ordinary page `noindex` and writes a `robots.txt` that disallows all crawlers. Those two signals are advisory: a polite crawler follows them, and a host that must stay private needs access control at the edge. Leave the key out on production. Before a staging route goes public, run `reach-around check --config site.yaml --staging`: it fails (exit 2) unless `page.noindex` is `true`. It cannot be combined with `--production`.

```yaml
page:
  url: https://staging.example.com
  noindex: true
```

## `robots`

Optional. When the `robots` key is **absent**, the build writes no `robots.txt`
and the output is byte-for-byte what it was before this key existed. When it is
present (even as `robots: {}`), the build writes `robots.txt` at the site root.
Unknown keys are refused; there is deliberately no free-form `extra_rules`.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `allow_all` | boolean | `true` | `true` writes `User-agent: *` with `Allow: /`; `false` writes `Disallow: /` for everyone. Must be a real boolean. |
| `block` | list of tokens | empty | User-agent tokens to disallow entirely. Each is 1-60 characters from `A-Z a-z 0-9 . _ * -`, at most 100 tokens, no duplicates (case-insensitive). A bare `*` is refused: use `allow_all: false`. |
| `ai_crawlers` | `allow` or `block` | `allow` | `block` also disallows every token in the packaged list `src/reach_around/site/data/ai_crawlers.txt`. |
| `sitemap` | boolean | `false` | Sitemaps are not generated; only `false` is accepted. |
| `noindex_paths` | list of paths | empty | Path prefixes that get `X-Robots-Tag: noindex` in `_headers`. At most 50. Each starts with `/` and uses plain segments (`A-Z a-z 0-9 . _ ~ -`), at most 200 characters; no wildcards, query, `.` or `..` segments, and not `/` alone. `/private` covers `/private` and everything under it. |

```yaml
robots:
  ai_crawlers: block
  block: [ExampleBot]
  noindex_paths: [/thanks]
```

The output is sorted, ASCII and deterministic, and starts with a comment saying
it is advisory. A path in `noindex_paths` is deliberately not also disallowed in
`robots.txt`: a crawler must be allowed to fetch a page to see its `noindex`.

**Honest limits.** `robots.txt` is advisory. It asks well-behaved crawlers to
stay away; it is not access control and stops nobody who ignores it. The AI
crawler list is data copied from each operator's public documentation on the
date noted in the file, marked "verify before relying", and it will go stale.
It leaves out user-initiated fetchers, which some operators say may bypass
`robots.txt`. Blocking bots at Cloudflare is a separate step in the Cloudflare
dashboard that this tool neither performs nor checks: see Cloudflare's current
documentation for what is available on your plan.

## `redirects`

Optional. When the `redirects` key is **absent** (or all five options,
`redirects.tabs`, `redirects.paths`, `redirects.kit_alias`, `redirects.socials`,
and `redirects.beacons.paths`, are empty), the build writes no `_redirects` file.
Unknown keys are refused.

`redirects.tabs` maps each old single-segment tab slug to a current tab id.
`redirects.paths` does the same for an arbitrary root-relative source, including
multi-segment paths such as `/name/tab`. The build writes a permanent redirect
for both forms of every source, with and without the trailing slash. It resolves
the destination from the current layout: the first tab goes to `/`, later tabs
go to `/<tab-id>/` with the `tabs` layout and `/#<tab-id>` with the `sections`
layout. Every destination id must name a current tab.

```yaml
redirects:
  tabs:
    old-links: links
  paths:
    /name/tab: links
    /previous/events: events
  kit_alias: /mediakit
```

A `tabs` slug uses 1 to 40 lowercase letters, digits and hyphens. A `paths`
source and `kit_alias` start with one `/`, omit the trailing slash, use at most
200 characters, and contain only `A-Z a-z 0-9 . _ ~ - /`. A source cannot have
a scheme, host, query, fragment, whitespace, control character, backslash,
double slash, or `.` / `..` segment. Sources must be unique across all redirect
options. A redirect cannot hide a generated page or an engine-owned route such
as `/kit/`, `/e/`, or `/404`. `kit_alias` redirects its old path to `/kit/`;
its default is none.

Cloudflare Pages permits at most 2,000 static redirect rules. Each tab, path,
kit alias, or socials mapping uses two rules. The build fails with the generated
count before writing output if the combined configuration would exceed 2,000
rules.

`redirects.socials` is for the cutover: the link page replaces an old page at
`/socials` on the same host, and shared links to it must keep working. Turning
it on writes a `_redirects` file with one rule for `/socials` and one for
`/socials/`, both to `target`. Every other path is untouched.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `status` | `301` or `302` | `301` | `301` for production. Use `302` while testing, so a browser or cache does not keep the redirect after you turn it off. It must be the number, not text (`"301"`) or a boolean. |
| `target` | root-relative path | `/` | Where the old path goes. Starts with a single `/`, at most 200 characters, plain characters only (`A-Z a-z 0-9 . _ ~ - /`). No scheme or host, no `//`, no `\`, no query, fragment, whitespace, wildcard or `.` / `..` segment. |

```yaml
redirects:
  socials:
    status: 302   # switch to 301 (or delete this line) for production
    target: /
```

The build refuses a site that also has a page under `/socials/`: the redirect
would hide it. The file is host configuration like `_headers`: it is not listed
in the assets inventory and gets no cache rule. See
[deploy.md](deploy.md#redirecting-the-old-socials-path) for the cutover step and
what has not been verified against the host.

### Beacons deep links

`redirects.beacons.paths` maps old root-relative paths to current tab IDs, using
 the same source validation and built-route resolution as `redirects.paths`.
`redirects.beacons.status` accepts the integer `302` (default) or `301`.
Use `301` only after the owner approves it at cutover; browsers can cache it.
Each path generates both slash forms and counts toward the static-rule limit.
For a site whose tab IDs match the following, configure:

```yaml
redirects:
  beacons:
    status: 302
    paths:
      /chiefgyk3d/support: support
      /chiefgyk3d/socials: socials
      /chiefgyk3d/productrecs: product-recs
      /chiefgyk3d/contact: contact
```

Use the site's actual tab IDs: the first tab can resolve to `/`, and layout
choices can change other routes. Confirm the generated destinations and query
forwarding on staging as described in [deploy.md](deploy.md#beacons-deep-links).

## What the loader refuses

`load_yaml` and `load_site_config` raise `ConfigError` (it carries `path`,
`line` and `message`) for all of these. Nothing is partly loaded.

| Input | Message contains |
| --- | --- |
| symlink as the file path | `refusing to follow a symlink` |
| not a regular file (directory, pipe) | `not a regular file` |
| missing or unreadable file | `cannot read file` |
| file over 1,048,576 bytes (1 MiB) | `file too large` |
| invalid UTF-8 | `not valid UTF-8` |
| empty or comment-only file | `file is empty` |
| more than one YAML document | a YAML error naming the line |
| duplicate key in one mapping | `duplicate key` |
| anchor (`&name`) | `anchors are not allowed` |
| alias (`*name`) | `aliases are not allowed` |
| merge key (`<<`) | `merge keys (<<) are not allowed` |
| any tag such as `!!python/object` or `!custom` | `tag not allowed` |
| nesting deeper than 64 levels | `nesting is deeper than 64 levels` |
| a mapping key that is not hashable | `mapping key is not hashable` |
| bad YAML syntax | the parser's message, with the line |

After the file loads, the models refuse a root that is not a mapping, unknown
keys, wrong types, non-HTTPS or credentialed URLs, bad slugs, duplicate ids,
reversed date windows, timestamps in date fields, unknown time zones, an
empty `tabs` list and bad page titles or title templates. Messages from the models name the dotted path, for example
`tabs[0].blocks[0].url: url must start with https://`.

The reasons behind these rules, and the test that proves each one, are in
[docs/education/config-hardening.md](education/config-hardening.md).

## Instance overrides and security headers

`reach-around build` and `reach-around serve` take `--overrides DIR`. The
directory is optional and holds only these two things:

| Path | What it does |
| --- | --- |
| `DIR/templates/NAME.html` | Replaces the packaged template of the same name. A name you do not override falls back to the packaged one. |
| `DIR/custom.css` | Written to `static/custom.css` and linked after `theme.css`, so it wins ties. |

A missing or non-directory `DIR` stops the build with a clear error. `DIR`
itself, `DIR/templates` and `DIR/custom.css` must not be symlinks; a symlink
there is refused.

Template lookups are confined to `DIR/templates`. A name with `..`, an
absolute path, a backslash, or a file or directory symlink that points outside
that folder is refused with an error, not skipped. Templates run in a Jinja
sandbox: reaching into Python internals (`__class__`, `__globals__`, `open`,
`os`) is refused and the build stops with a one-line error.

`custom.css` is refused (the build stops and names the reason) when:

- it is larger than 256 KiB or is not UTF-8;
- it contains a backslash anywhere (CSS escapes such as `\75rl(` can hide
  keywords from the check, so none are allowed; write the characters
  directly);
- it has a `/*` comment that is never closed. Real `/* ... */` comments are
  removed first, so a forbidden word inside a comment is fine and the same
  word outside one is not;
- it contains `@import`, `expression(`, `behavior:`, `-moz-binding`,
  `image-set(`, `src(` or the text `javascript:`;
- any `url(...)` is not a relative same-site path (no scheme, no `//`, no
  whitespace or control characters). For remote art use an Image block or the
  theme `background`. This is a privacy choice: a remote `url()` in CSS would
  tell a third party every visitor's IP address. The page policy still allows
  `img-src 'self' https:` because an Image block or avatar may use an https
  URL by your explicit choice.

Custom JavaScript is not supported. Any `.js`, `.mjs` or `.cjs` file under
`DIR` is ignored and the build logs a warning naming it. See
[docs/education/csp-and-overrides.md](education/csp-and-overrides.md) for why.

### `_headers`

Every build writes a Cloudflare Pages `_headers` file for `/*`:

| Header | Value |
| --- | --- |
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' https:; font-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; require-trusted-types-for 'script'` |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=(), payment=()` |
| `Cross-Origin-Opener-Policy` | `same-origin` |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` |

The gate pages (`/kit/`, `/kit/retry/`) add the Turnstile origin and leave out
`require-trusted-types-for`: a path that allows a third-party script origin does not get
the directive (see [performance](performance.md)).

When `robots.noindex_paths` is set, each prefix also gets its own block with
`X-Robots-Tag: noindex` (see [`robots`](#robots)).

After those blocks the file lists the cache rules. Files with a content hash in
their name (everything under `static/`, and the images and fonts your config
names) get `Cache-Control: public, max-age=31536000, immutable`; pages,
`404.html`, `robots.txt` and root-level files a browser asks for by name get
`Cache-Control: public, max-age=0, must-revalidate`. The patterns never
overlap, so no URL gets both. See
[deploy.md](deploy.md#caching-and-stale-files).

### File names and the assets inventory

Every file under `static/` and every image or font your config names is
published as `name.<20 hex>.ext`, the hash being the SHA-256 of the file's
final bytes. A config value such as `creator.avatar: media/me.png` still names
the file in your instance folder; only the published name carries the hash, and
the page links to it. `apple-touch-icon.png` (and its `-precomposed` form) at
the root keep their names. Because the hash adds 21 bytes to a file name and
Linux limits one name to 255 bytes, every image or font path in the config may
have a file name of at most 234 bytes (counted in encoded bytes, so a multibyte
character counts for each of its bytes) and a whole path of at most 1024 bytes;
the config check names the field that is too long.
`reach-around build --assets-inventory PATH` (default
`<out>.assets.json` beside `--out`, never inside it) writes every published
path with its SHA-256, size and class (`hashed` or `stable`).
`reach-around deploy-purge-list --previous OLD --current NEW` prints the URL
paths a cache may still hold in an old state.

The policy has no `unsafe-inline` and no `unsafe-eval`. Pages carry no inline
style, no inline script and no inline event handler, and a test checks every
built page. A template override that adds one will not run in the browser.

For code that needs a narrow exception later (the gate page and its Turnstile
script), `reach_around.site.overrides.build_csp(extra)` and `render_headers(
path_extras)` accept extra sources for a fixed set of directives. A source
must be `'self'` or an exact `https://host[:port]` origin. `*`, `data:`,
`https:`, nonces and the `unsafe-*` keywords are refused.

## `deals`

Optional local owner-side sponsor pipeline (`reach_around.config.deals.DealsConfig`).
Unknown keys are refused. See [docs/deals.md](deals.md) and
[docs/sponsor.md](sponsor.md#6-local-deal-pipeline-reminders-and-notifications).

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `enabled` | boolean | `false` | when `true`, `store_path` is required |
| `store_path` | text | none | absolute POSIX path (no `..`, no `\`, no trailing `/`, no control chars); store open and `build` enforce non-overlap with git repositories, the config directory, `--out`, and `--gated-out` (also keep it outside `--assets-dir` as operator hygiene) |
| `pushover_token_env` | text | `PUSHOVER_TOKEN` | environment variable name matching `^[A-Z][A-Z0-9_]{2,63}$` containing `_`; never a secret value |
| `pushover_user_env` | text | `PUSHOVER_USER` | environment variable name matching `^[A-Z][A-Z0-9_]{2,63}$` containing `_`; never a secret value |

### Deal store location

When deals are enabled, set `store_path` to an absolute database path outside
every repository and outside the config, site output, gated output and asset
directories. For example:

```yaml
deals:
  enabled: true
  store_path: /var/lib/reach-around/deals/store.sqlite3
```

The instance directory is a git work tree that can be committed or published;
this location deliberately deviates from the spec text “under the instance
directory”. See [deals](deals.md) for backup guidance.

Deal notification settings contain names only; the validator cannot prove a name is not a secret, so keep secrets out of config and use a secret scanner.

## `ai`

Optional owner-side AI drafting settings (`reach_around.config.ai.AISettings`).
AI calls are off by default, never run on the public site, gated site, or
Worker, and can be disabled globally at any time by setting the
`REACH_AROUND_AI_DISABLED` environment variable. Unknown keys are refused. See
[docs/sponsor.md](sponsor.md#8-optional-ai-helper-caps-and-providers).

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `enabled` | strict boolean | `false` | global switch for all AI calls |
| `allow_gated_to_hosted` | strict boolean | `false` | when `false`, gated kit fields are never sent to hosted providers |
| `max_output_tokens` | integer | `512` | `1` to `4096`; caps output tokens per call and feeds pre-flight cost reservation |
| `local` | LocalAI | disabled | loopback OpenAI-compatible endpoint settings; see below |
| `providers` | list of AIProvider | empty list | hosted provider configs with code-enforced spend caps; see below |

**`ai.local` (`LocalAI`):**

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `enabled` | strict boolean | `false` | tried first when enabled before falling back to hosted providers |
| `endpoint` | text | `http://localhost:11434/v1` | loopback HTTP only (`localhost` or `127.0.0.1`), no userinfo/query/fragment |
| `model` | text | `""` | required non-empty model id when `ai.local.enabled` is `true` |

**`ai.providers[]` (`AIProvider`):**

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `name` | text | required | matches `^[a-zA-Z0-9_-]{1,64}$`; runtime accepts `openai` or `anthropic` |
| `enabled` | strict boolean | `false` | provider is skipped unless `true` |
| `endpoint` | text | `""` | HTTPS on port `443` only, no userinfo/query/fragment |
| `key_env` | text | `""` | environment variable name holding the API key (never the key itself) |
| `model` | text | `""` | required non-empty model id when enabled |
| `monthly_cap_usd` | decimal | `5` | finite, `>= 0`; hard per-provider UTC calendar month cap enforced by the local ledger |
| `per_call_cap_usd` | decimal | `0.10` | finite, `>= 0`; hard per-call estimate cap |
| `price_per_mtok.input` | decimal | `0` | finite, `>= 0`; must be `> 0` (owner-entered from provider pricing) before any hosted call runs |
| `price_per_mtok.output` | decimal | `0` | finite, `>= 0`; must be `> 0` (owner-entered from provider pricing) before any hosted call runs |

### AI draft providers

Keys are read from the named `key_env` environment variable and never stored in
config. The local ledger tracks only Reach Around's own spending; use a
dedicated API key for this tool.
