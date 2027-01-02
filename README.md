<p align="center">
  <img src="docs/assets/logo-512.png" alt="Reach Around: a penguin holding a dashboard of link, chart and profile tiles. We've got your back." width="360">
</p>

# Reach Around

**Reach Around. We've got your back.**

> ## ⚠️ Alpha: expect breaking changes
>
> Reach Around is **alpha**. Every release is `0.x`, there is no stable configuration format, and there is no upgrade path promised between `0.x` releases. Interfaces and file layouts can change, and some platform behavior described in the research notes is unverified. The latest stable release is `v0.2.2`; `0.3.0` is in preview candidates (pre-releases) and is not final. See the [releases](https://github.com/ChiefGyk3D/Reach-Around/releases) and the [changelog](CHANGELOG.md). The source is public under the Apache-2.0 license so you can read it, use it and self-host it.

An open-source (Apache-2.0) single pane for creator analytics: one place for your link page, your media kit and your numbers across every platform you publish on, built to be self-hosted with your own API keys. It is meant to replace Beacons.ai for creators, close to 1:1, and then go further.

## What it is meant to do

- A fast, static link page (tabs, collapsible sections, phone and desktop layouts) with click tracking.
- A media kit that stays current on its own, with an email gate for partners and per-visitor tracking. The maintainer generates a private, complete PDF for offline use.
- Unified follower and performance numbers across the platforms you use, with a daily history, including ones other tools skip (Bluesky, Mastodon, Kick, Discord, Matrix).
- Optional Grafana, in a lab or in the cloud, and metric exports on demand, including an executive summary.
- Static to the visitor, with one small Cloudflare Worker for gate authorization, event collection, retention, and optional provider-backed features.

## Status

| Piece | State |
|---|---|
| Platform API research | Notes for each platform, with unverified items marked: [docs/research](docs/research/README.md) |
| Design spec (2026-10-23) | Historical draft. Later owner decisions supersede parts of it; see the [docs index](docs/README.md) |
| Plan and roadmap | October drafts kept as history: [docs/superpowers/plans](docs/superpowers/plans/). A current roadmap is tracked in epic #795 |
| Code | Alpha. Config loader, static link page and media kit builder, numbers collectors with history, click and analytics Worker, local editor, container image. Latest stable release `v0.2.2`; `0.3.0` preview candidates are pre-releases |

The work is tracked on a GitHub Project board run with [Scrum Around and Find Out](https://github.com/ChiefGyk3D/scrum-around-and-find-out). Every task has an issue and a card before work starts.

## Run it with Docker or Podman

The image is an OCI image built from the `Containerfile`. It runs as a non-root user, works rootless, and needs no socket. Docker and Podman use the same commands. Build it, then build the example site (the output directory must be writable by uid 10001):

```sh
podman build -f Containerfile -t reach-around:local .     # or: docker build ...
mkdir -p out && chmod 0777 out
podman run --rm --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true --tmpfs /tmp \
  -v ./examples/instance:/config:ro -v ./out:/out \
  reach-around:local build --config /config/site.yaml --out /out \
    --manifest /tmp/manifest.json --assets-inventory /tmp/assets.json
```

Replace the example mount with your own instance directory. Release images are published as `ghcr.io/chiefgyk3d/reach-around` (pull by digest; the repository and its image are public, so no sign-in is needed). See [docs/containers.md](docs/containers.md), [docs/releasing.md](docs/releasing.md) and the [changelog](CHANGELOG.md).

## Documentation

Start with the [documentation index](docs/README.md), which groups every page by purpose and marks which are current, stale or internal. Highlights:

- [docs/failure-modes.md](docs/failure-modes.md): analytics failure modes, kill switches, quota, restore and how gaps are shown
- [docs/deploy.md](docs/deploy.md): deploying the site and click Worker to Cloudflare (Pages or Worker, production branch, token type, Doppler, route by hand, troubleshooting)
- [docs/kit.md](docs/kit.md): the media kit pages, the gate form and the separate gated output
- [docs/sponsor.md](docs/sponsor.md): the local sponsor toolkit (rate card, gated price table, calculators, quotes, invoices, deal pipeline, outreach templates, optional AI caps)
- [docs/instance-repos.md](docs/instance-repos.md): keep your own page in a private repository that pins this project's release ([template](examples/instance-repo/))
- [docs/examples/deploy-private.sh](docs/examples/deploy-private.sh): a sanitized private deploy script for a real instance
- [docs/releasing.md](docs/releasing.md): cutting and verifying a release
- [docs/operations.md](docs/operations.md): the owner's weekly and monthly routine for analytics, and how to roll it back
- [docs/backup-restore.md](docs/backup-restore.md): backing up the analytics database, history and config, and the restore drill
- [docs/containers.md](docs/containers.md): running the container image
- [docs/config.md](docs/config.md) and [docs/customizing.md](docs/customizing.md): the site config and how to change the page
- [docs/preview.md](docs/preview.md): the local preview server
- [docs/performance.md](docs/performance.md): Lighthouse scores, how they were measured and what cannot reach 100
- [docs/threat-model](docs/threat-model/RISKS.md): five STRIDE diagrams with 65 threats, 40 Mitigated and 25 Open

## License

Apache-2.0. See [LICENSE](LICENSE).

---

## 💝 Support This Project

If you find Reach Around useful, consider supporting continued development.
Everything is also collected at **[support.chiefgyk3d.com](https://support.chiefgyk3d.com)**.

<div align="center">

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/A0A4E59UP)

</div>

### Recurring Support

<div align="center">
<table>
  <tr>
    <td align="center" width="150">
      <a href="https://patreon.com/chiefgyk3d" title="Patreon">
        <img src="media/icons/patreon.svg" width="36" height="36" alt="Patreon"><br>
        <sub><b>Patreon</b></sub>
      </a>
    </td>
    <td align="center" width="150">
      <a href="https://streamelements.com/chiefgyk3d/tip" title="StreamElements">
        <img src="media/streamelements.png" width="36" height="36" alt="StreamElements"><br>
        <sub><b>StreamElements</b></sub>
      </a>
    </td>
    <td align="center" width="150">
      <a href="https://shop.chiefgyk3d.com/" title="Merch Store">
        <img src="media/icons/merch.svg" width="36" height="36" alt="Merch"><br>
        <sub><b>Merch Store</b></sub>
      </a>
    </td>
  </tr>
</table>
</div>

### Cryptocurrency Tips

<div align="center">
<table>
  <tr>
    <td><img src="media/icons/bitcoin.svg" width="28" height="28" alt="Bitcoin">&nbsp;<b>Bitcoin</b><br><code>bc1qztdzcy2wyavj2tsuandu4p0tcklzttvdnzalla</code></td>
  </tr>
  <tr>
    <td><img src="media/icons/monero.svg" width="28" height="28" alt="Monero">&nbsp;<b>Monero</b><br><code>84Y34QubRwQYK2HNviezeH9r6aRcPvgWmKtDkN3EwiuVbp6sNLhm9ffRgs6BA9X1n9jY7wEN16ZEpiEngZbecXseUrW8SeQ</code></td>
  </tr>
  <tr>
    <td><img src="media/icons/ethereum.svg" width="28" height="28" alt="Ethereum">&nbsp;<b>Ethereum</b><br><code>0x554f18cfB684889c3A60219BDBE7b050C39335ED</code></td>
  </tr>
  <tr>
    <td><img src="media/icons/solana.svg" width="28" height="28" alt="Solana">&nbsp;<b>Solana</b><br><code>5T8h3HbyvHgLxwXgchRYbHSqRjZyAr8J7uwjLN9Fh8Jh</code></td>
  </tr>
</table>
</div>

---

## 👤 Author & Socials

<div align="center">
<table>
  <tr>
    <td align="center" width="90"><a href="https://social.chiefgyk3d.com/@chiefgyk3d" title="Mastodon"><img src="media/icons/mastodon.svg" width="30" height="30" alt="Mastodon"><br><sub>Mastodon</sub></a></td>
    <td align="center" width="90"><a href="https://bsky.app/profile/chiefgyk3d.com" title="Bluesky"><img src="media/icons/bluesky.svg" width="30" height="30" alt="Bluesky"><br><sub>Bluesky</sub></a></td>
    <td align="center" width="90"><a href="https://twitch.tv/chiefgyk3d" title="Twitch"><img src="media/icons/twitch.svg" width="30" height="30" alt="Twitch"><br><sub>Twitch</sub></a></td>
    <td align="center" width="90"><a href="https://www.youtube.com/channel/UCvFY4KyqVBuYd7JAl3NRyiQ" title="YouTube"><img src="media/icons/youtube.svg" width="30" height="30" alt="YouTube"><br><sub>YouTube</sub></a></td>
    <td align="center" width="90"><a href="https://kick.com/chiefgyk3d" title="Kick"><img src="media/icons/kick.svg" width="30" height="30" alt="Kick"><br><sub>Kick</sub></a></td>
    <td align="center" width="90"><a href="https://www.tiktok.com/@chiefgyk3d" title="TikTok"><img src="media/icons/tiktok.svg" width="30" height="30" alt="TikTok"><br><sub>TikTok</sub></a></td>
    <td align="center" width="90"><a href="https://www.instagram.com/chiefgyk3d" title="Instagram"><img src="media/icons/instagram.svg" width="30" height="30" alt="Instagram"><br><sub>Instagram</sub></a></td>
    <td align="center" width="90"><a href="https://www.threads.net/@chiefgyk3d" title="Threads"><img src="media/icons/threads.svg" width="30" height="30" alt="Threads"><br><sub>Threads</sub></a></td>
    <td align="center" width="90"><a href="https://discord.chiefgyk3d.com" title="Discord"><img src="media/icons/discord.svg" width="30" height="30" alt="Discord"><br><sub>Discord</sub></a></td>
    <td align="center" width="90"><a href="https://matrix-invite.chiefgyk3d.com" title="Matrix"><img src="media/icons/matrix.svg" width="30" height="30" alt="Matrix"><br><sub>Matrix</sub></a></td>
  </tr>
</table>
</div>

<div align="center"><sub>Made with ❤️ by <a href="https://github.com/ChiefGyk3D">ChiefGyk3D</a></sub></div>

Sponsor quotes and invoices are generated locally. Reach Around charges 0 percent fees and does not process payments. Keep the invoice ledger and its adjacent `.head` file backed up and retain them for the lifetime of the numbering sequence. The head detects an older ledger when it is preserved separately; restoring or losing both files can bypass this check, so reconcile backups against issued invoices before issuing again.
