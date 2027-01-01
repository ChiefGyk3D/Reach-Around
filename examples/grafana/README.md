<!-- SPDX-License-Identifier: Apache-2.0 -->
# Example Grafana dashboards

Dashboards as code for the analytics report (issue #727). Five dashboards, a
read-only SQLite data source, a synthetic sample so they render before any real
data exists, and a rootless Podman recipe for a separate Grafana. Read
[docs/grafana.md](../../docs/grafana.md) first: Grafana reads one small file that
`reach-around grafana-export` makes from the floored aggregates, never a
Cloudflare token or the Worker's database.

| File | What it is |
|---|---|
| `dashboards/overview.json` | Counts over time: likely-human views and link clicks per day, traffic classes, clicks per 100 views, collection gaps, the cutover marker |
| `dashboards/clicks.json` | Link clicks by link (printed rows only), share, and per day |
| `dashboards/watch.json` | Twitch and Kick side by side, the same four panels each |
| `dashboards/traffic.json` | Likely-human views by page, source (totals and daily stacked), and country |
| `dashboards/monthly.json` | Monthly archive over a 25-month default window (`now-25M/M`): archived clicks by link, source, and country plus incomplete-month indicators when `capacity_ok` is false (populates when `--archive` is passed) |
| `provisioning/datasources/reach-around.yaml` | The data source: `frser-sqlite-datasource`, file `/data/grafana.sqlite3`, opened `mode=ro`, no secret |
| `provisioning/dashboards/reach-around.yaml` | Loads the JSON above, not editable from the UI |
| `quadlet/` | The Podman recipe: a `.container`, `.network` and `.volume` for systemd user units |
| `sample/make_sample_export.py` | A synthetic export for an example creator. A fixed seed, no real data |
| `build_dashboards.py` | Writes `dashboards/*.json` (the Twitch and Kick side come from one function). `--check` fails when a file is stale |

## What the dashboards show, and what they cannot yet

They read only the `grafana_*` tables in `docs/grafana.md`. The optional
history input supplies counts by platform and metric, the optional site config
supplies click groups, and the optional `--archive` directory supplies the
25-month archive panels in `dashboards/monthly.json` (those panels stay empty
without `--archive`). Kit gate views and unlocks come from kit events. Inquiry
is not collected by the event schema and is not shown.

Twitch and Kick are the link ids `twitch` and `kick`. If your watch links use
other ids, edit `WATCH` in `build_dashboards.py` and run it again.

Counts follow the report's floor: a row under 5 is never stored alone (small rows
become one `(below the floor)` line, which these dashboards call "Small links,
merged", "Small pages, merged", "Small sources, merged", or "Small countries,
merged"), and count panels show a value of 1 to 4 as **Under 5**. One consequence
of the shared floor rule: on a day when any small row is merged, the largest shown row
joins the merged line too, so a link can be missing from a day's bars. That is the
rule, not a data loss.

Dark is the default theme (`GF_USERS_DEFAULT_THEME=dark`). Grafana lets a user
change their own theme in their profile; there is no setting that removes the
choice.

## See it with sample data (no live data needed)

```sh
cd examples/grafana
mkdir -p ~/reach-around-grafana/data
SCRATCH="$(mktemp -d)"
python3 sample/make_sample_export.py --history-output "$SCRATCH/history.jsonl" > "$SCRATCH/sample-export.json"
reach-around grafana-export --input "$SCRATCH/sample-export.json" \
    --output ~/reach-around-grafana/data/grafana.sqlite3 \
    --history "$SCRATCH/history.jsonl" --config sample/site.yaml \
    --cutover "$(date -u -d '-25 days' +%F)"
cp -r provisioning dashboards ~/reach-around-grafana/
```

The generator ends on today's UTC day by default, so the default 30 day range has
data. Pass `--end YYYY-MM-DD` for a fixed, repeatable file. The sample has one
whole day with no collection and one partial day (marked in red), a rare link
that the floor merges away, and a cutover marker.

For your own data, make the export as described in [report.md](../../docs/report.md) and
point `--output` at the same path. Rebuild it from a fresh export; the
dashboards read the file on every query.

## Run it: rootless Podman, a separate Grafana

The recipe starts its own Grafana on its own port. It joins no existing network,
shares no volume and never touches another Grafana.

| Piece | Value |
|---|---|
| Container, network, volume | `reach-around-grafana` for each |
| Port | `127.0.0.1:3300` (loopback only; 3000 stays free) |
| Docker socket | none; rootless Podman only |
| Image | `grafana/grafana` 12.4.15, pinned by tag and digest |
| Plugin | `frser-sqlite-datasource` 4.0.6, installed into the named volume at first start |
| Hardening | read-only root file system, all capabilities dropped, no new privileges, own tmpfs |
| User mapping | `UserNS=keep-id:uid=472,gid=472`: you (the user who runs Podman) appear inside the container as uid/gid 472, the user Grafana runs as, so Grafana reads the files you own |
| Host files | `~/reach-around-grafana/{data,provisioning,dashboards}`, all mounted read-only |

Open `http://127.0.0.1:3300/` in your browser. Both recipes enforce that
domain and use strict SameSite cookies. The Secure flag is off because this
loopback endpoint uses HTTP.

Both recipes mount the Podman secret and pass its path through
`GF_SECURITY_ADMIN_PASSWORD__FILE`. Quadlet mounts it at
`/run/secrets/reach-around-grafana-admin` with mode `0400` for UID 472.
Compose uses `/run/secrets/admin_credential`.
Grafana 12.4.15's entrypoint reads the file and exports the password as
`GF_SECURITY_ADMIN_PASSWORD` in the Grafana process environment.

On first start, Grafana needs outbound access to grafana.com to install
the pinned SQLite plugin before serving dashboards. Automatic plugin updates
are off. Grafana 12.4.15 adds default apps even with an empty preinstall list,
so both recipes explicitly disable those apps.

For an offline start, stage the digest-pinned image locally. Verify the
plugin archive for your platform against a trusted SHA-256 digest for
version 4.0.6, then extract it into the chosen recipe's data volume under
`plugins/frser-sqlite-datasource/`. Keep the plugin executable accessible
to UID 472. Remove `GF_PLUGINS_PREINSTALL_SYNC` from your local copy of
the recipe before starting it.

Host files: create them as the same user that runs Podman, and keep them owned
by that user. With the user mapping above, Grafana sees them as its own, so any
mode that lets you read them works (directories `0700` or `0750`, files `0600`
or `0640`). Without the mapping, rootless Podman shows your files as owned by
root inside the container and Grafana (uid 472) cannot read a `0600` file or a
`0700` directory; the data source then fails to load and no dashboard appears.

```sh
# 1. the admin password, as a Podman secret (never in a file in this repo).
#    Type one (no echo, nothing in your shell history, no trailing newline):
read -rs -p 'Grafana admin password: ' RA_PW; echo
printf '%s' "$RA_PW" | podman secret create reach-around-grafana-admin - > /dev/null
unset RA_PW
#    Or let the machine make one (base64 -w0 writes no trailing newline):
#    head -c 24 /dev/urandom | base64 -w0 | podman secret create reach-around-grafana-admin - > /dev/null

# 2. install the units for your user and start
mkdir -p ~/.config/containers/systemd
cp quadlet/* ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start reach-around-grafana.service

# 3. open http://127.0.0.1:3300 and sign in as admin
```

Grafana's shell entrypoint strips trailing newlines when it reads the file
named by `GF_SECURITY_ADMIN_PASSWORD__FILE`. Store the password without a
trailing newline so password managers, rotation helpers, and readers that
don't use a shell all see the same password Grafana uses. Plain `base64` ends
its output with a newline, so use `base64 -w0` before piping the output to
`podman secret create`.

If you typed the password, you already have it: put it in your password manager
and sign in with it. If the machine made it, print it once to your terminal (it
does not go into shell history; do not paste it into a ticket or a log), copy it
into your password manager, then clear the screen:

```sh
podman secret inspect --showsecret reach-around-grafana-admin --format '{{.SecretData}}'
clear
```

To stop it: `systemctl --user stop reach-around-grafana.service`.
To remove everything it made:
`podman volume rm reach-around-grafana`, `podman network rm reach-around-grafana`,
`podman secret rm reach-around-grafana-admin`, and delete the unit files.

The `%h` in the unit files is systemd's home directory. If your files live
elsewhere, change the three host paths in `quadlet/reach-around-grafana.container`.

### Optional `grafana-export` Quadlet flags

When pairing Grafana with the scheduled exporter unit in
`deploy/podman/reach-around-grafana-export.container`, the default unit passes
only `--input /input/export.json` and `--output /out/grafana.sqlite3` so missing
optional files never fail default timers (the file and directory flags fail
closed with exit 2). To enable optional panels or markers in your local copy
under `~/.config/containers/systemd/`:

- **`--config /config/site.yaml`:** adds click groups. Mount
  `Volume=%h/reach-around/config:/config:ro,z` in
  `reach-around-grafana-export.container` and also switch your installed copy of
  `deploy/podman/reach-around.container` to `:ro,z` so both containers sharing
  `%h/reach-around/config` use the shared SELinux label.
- **`--history /history/social.jsonl`:** adds the social-stats history series
  from a read-only mount (for example
  `Volume=%h/reach-around/history:/history:ro,Z`, or `:ro,z` if shared;
  substitute your configured `numbers.history_file` basename if customized).
- **`--archive /archive`:** adds the floored 25-month archive series from a
  read-only mount (for example
  `Volume=%h/reach-around/archive:/archive:ro,Z`, or `:ro,z` if shared).
- **`--cutover YYYY-MM-DD`:** adds cutover metadata, a Grafana annotation
  marker, and the window era.

See [docs/containers.md](../../docs/containers.md#optional-grafana-export-flags-and-mounts)
for the complete override snippet, reload test, and rollback steps.

This recipe is for your own machine. Running it on a server is an owner decision
and is not part of this change.

## Checks

```sh
python3 build_dashboards.py --check          # JSON matches the generator
python3 -m pytest tests/test_grafana_dashboards.py
```

The tests parse the JSON, check the expected panels, run every query against a
store built from the sample, scan every file here for secrets, hosts, a callsign
or a grid square, and check the Podman recipe (own network, named volume,
loopback port, pinned image, no socket).

## Compose alternative

After preparing the sample and creating the Podman secret above, use a
Podman-compatible Compose provider that supports external secrets and
`userns_mode`:

```sh
podman compose -f compose.yaml up -d
```

Use this instead of the Quadlet, since both bind port 3300. Stop it with
`podman compose -f compose.yaml down`. It uses its own named volume and network.
