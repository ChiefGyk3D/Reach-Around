<!-- SPDX-License-Identifier: Apache-2.0 -->
# Running Reach Around in a container

The image is built from the `Containerfile` and runs the same under Docker and
Podman. Its entry point is `reach-around`, so the arguments after the image name
are the CLI arguments.

What the image guarantees:

- It runs as the fixed non-root user `10001:10001`. It never needs root, and it
  works rootless.
- It needs no Docker socket. Nothing in this repository mounts one.
- The root filesystem can be read-only. The only writable paths are `/out`
  (where the site is written) and `/tmp` (give it a tmpfs).
- The base image is pinned by digest, and every Python dependency is installed
  with `pip install --require-hashes` from `requirements.txt` (compiled from
  `requirements.in` with `pip-compile --generate-hashes`).

Mounts:

| Path      | Mode       | Purpose                                      |
|-----------|------------|----------------------------------------------|
| `/config` | read-only  | your instance directory, with `site.yaml`    |
| `/out`    | read-write | the generated static site; emptied each build |

## The link manifest

`build` writes a link manifest (`{"links": {id: url}}`) that is never placed in
`/out`, because `/out` is what you publish. Without `--manifest` it goes next
to the output directory, which would be `/out.manifest.json` here and is not
writable on a read-only root. The commands on this page therefore pass
`--manifest /tmp/manifest.json`, which is discarded with the container. To keep
it, mount a second writable directory, for example `-v ./manifest:/manifest`,
and pass `--manifest /manifest/manifest.json`.

The same goes for the assets inventory (`<out>.assets.json`, a list of every
published file with its hash, used to work out which cache entries to purge
after a deploy; see [deploy.md](deploy.md#caching-and-stale-files)). Pass
`--assets-inventory /manifest/assets.json` to keep it. If you pass nothing and
the default location beside `/out` is not writable, the build prints a warning
and still succeeds; it only fails when a path you gave cannot be written.

## Output directory permissions

The container user is uid 10001, not you. Make the output directory writable by it
before the first run:

```sh
mkdir -p out
podman unshare chown 10001:10001 out   # rootless Podman
# Docker:  sudo chown 10001:10001 out
# or, for a throwaway directory on either engine:  chmod 0777 out
```

## Docker Compose

```sh
docker compose build
docker compose run --rm reach-around
ls out/index.html
```

## Podman Compose

```sh
podman compose build
podman compose run --rm reach-around
```

`compose.yaml` sets `read_only: true`, `cap_drop: [ALL]`,
`no-new-privileges`, a tmpfs for `/tmp`, and one bind mount for `/out`. To build
your own site, change the `./examples/instance` mount to your instance directory.

## Plain `docker run` or `podman run`

```sh
podman build -f Containerfile -t reach-around:local .
podman run --rm --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true --tmpfs /tmp \
  -v ./examples/instance:/config:ro -v ./out:/out \
  reach-around:local build --config /config/site.yaml --out /out \
  --manifest /tmp/manifest.json --assets-inventory /tmp/assets.json
```

## Podman Quadlet (systemd, rootless)

The user timers run the site build on the hour and the SQLite export at
20 minutes past (after the minute 08 pull and its 10-minute timeout), each
with up to five minutes of jitter. Both offline jobs bound runtime with
`TimeoutStartSec=10min`. The exporter unit sets
`Requires=reach-around-pull.service` and `After=reach-around-pull.service` so
missed-run catch-up runs a fresh pull first and fails closed without exporting
stale aggregates if the pull fails. A persistent timer catches up once after a
missed run. Grafana starts with the user manager and restarts ten seconds after
failure. Linger starts that manager at boot, even before login. It applies to
all of your user services.

**Runtime unverified.** Check startup, dashboard queries and reboot survival
on the target host. Use a non-root account with rootless Podman, Quadlet,
cgroups v2 and a systemd user session. The home directory must be available
before login. Start in the repository root in Bash. Use fresh directories
and back up any existing units first. The [example Grafana](../examples/grafana/README.md)
uses the same `ContainerName` (`reach-around-grafana`), unit name, and Podman
secret name (`reach-around-grafana-admin`), but publishes on port 3300 with a
named volume instead of `~/reach-around/grafana`, so choose only one
installation.

### Prepare the files

The two offline jobs map your user to 10001:10001 and Grafana maps it to
472:472. Skip the Compose ownership change above. Keep raw inputs private
and outside the site output, which the build empties. Only the SQLite
directory uses a shared SELinux label (`:z`). Grafana reads that directory
read-only so atomic file replacements stay visible. Its own database and
plugins persist separately in `grafana/`. First startup needs outbound access
for the pinned SQLite plugin. Only loopback port 3000 is published.

This first-run bootstrap needs a fresh `grafana/` directory. Grafana applies
the admin password file only when it creates its database, so old state would
keep the old password. The snippet below stops if it finds one; use the
[password rotation](#password-rotation-on-existing-state) procedure instead.

```sh
set -euo pipefail
umask 077
base="$HOME/reach-around"
if [ -e "$base/grafana/grafana.db" ]; then
  echo "error: existing grafana.db found; use the password rotation procedure instead of first-run bootstrap" >&2
  exit 1
fi
mkdir -p "$base"/{config,out,sqlite,grafana} "$HOME/reach-around-grafana/input"
mkdir -p ~/.config/containers/systemd ~/.config/systemd/user
cp -R examples/instance/. "$base/config/"
cp -R examples/grafana/provisioning examples/grafana/dashboards "$base/"
python3 examples/grafana/sample/make_sample_export.py > "$HOME/reach-around-grafana/input/export.json"
podman build -f Containerfile -t localhost/reach-around:local .
loginctl show-user "$USER" -p Linger
```

Replace the sample configuration and synthetic JSON with your own files when
ready. Refresh `~/reach-around-grafana/input/export.json` using the
[hourly pull](#scheduled-grafana-input-example-runtime-unverified) or the
[report procedure](report.md).
The timer only converts the local file. Stale input produces stale charts.

Create the admin secret once before starting Grafana. The unit supplies a
file path to Grafana. Keep the value out of unit files and command arguments.
The manual `podman secret create` bootstrap below works with standard
persistent Podman storage. If you use the `#1231` Doppler boot sync instead
([Grafana boot secret from Doppler](#grafana-boot-secret-from-doppler-1231)),
`scripts/sync-podman-secrets.py` enforces `check_storage()` and refuses to run
unless both Podman graph and run roots are on `tmpfs`.

The snippet stops if the secret already exists, so an old secret is never used
by mistake. Inspect it with `podman secret ls`. To replace it on purpose, see
[password rotation](#password-rotation-on-existing-state).

```sh
set -euo pipefail
read -rs -p 'Grafana admin password: ' password
echo
if [ -z "$password" ]; then
  echo "error: Grafana admin password must not be empty" >&2
  exit 1
fi
if ! printf '%s' "$password" | podman secret create reach-around-grafana-admin -; then
  unset password
  echo "error: podman secret create failed (does the secret already exist? check podman secret ls)" >&2
  exit 1
fi
unset password
```

### Install and start

Stop on any error. Record the previous linger setting for rollback. Quadlet
applies Grafana's `WantedBy=default.target` during generation. Start the
generated service directly and enable only the two ordinary timer files.
Run this only after the secret step succeeded and
`deploy/systemd/reach-around-pull.service` is installed in
`~/.config/systemd/user/` (the exporter requires it via
`Requires=reach-around-pull.service`; for manual offline `export.json` testing
without D1/Doppler, remove `Requires=reach-around-pull.service` in your local
copy of the unit).

```sh
set -euo pipefail
cp deploy/podman/*.container ~/.config/containers/systemd/
cp deploy/podman/*.timer ~/.config/systemd/user/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user start reach-around.service reach-around-grafana-export.service
systemctl --user start reach-around-grafana.service
systemctl --user enable --now reach-around.timer reach-around-grafana-export.timer
```

### Plugin download trust boundary

On first start Grafana downloads `frser-sqlite-datasource@4.0.6` from the
Grafana plugin catalog (`GF_PLUGINS_PREINSTALL_SYNC`). The pin is by version,
not by archive digest, and the first start needs outbound access. This is an
accepted residual risk. The unit matches the example Grafana so both stay
in step. Grafana 12.4.15 would otherwise also schedule default unpinned apps
and preinstall auto-updates. This unit clears `GF_PLUGINS_PREINSTALL=`, sets
`GF_PLUGINS_PREINSTALL_AUTO_UPDATE=false`, and explicitly disables the six
default apps with `GF_PLUGINS_DISABLE_PLUGINS` (`grafana-lokiexplore-app`,
`grafana-pyroscope-app`, `grafana-exploretraces-app`,
`grafana-metricsdrilldown-app`, `grafana-advisor-app`,
`grafana-pathfinder-app`). That override is runtime unverified until you check
it on the target host.

If you need strict offline or digest-verified installs, download the plugin
archive ahead of time, verify its digest, and extract it into `grafana/plugins`.
Then, in your copy of the unit, add `Environment=GF_PLUGINS_PREINSTALL_DISABLED=true`
and remove `GF_PLUGINS_PREINSTALL_SYNC`. This disables the whole Grafana
preinstaller, so no plugin is downloaded at startup. Removing
`GF_PLUGINS_PREINSTALL_SYNC` alone is not enough. A custom Grafana image with
the plugin baked in is the other option.

The unit also enforces loopback Host headers (`GF_SERVER_DOMAIN=127.0.0.1`,
`GF_SERVER_ROOT_URL=http://127.0.0.1:3000/`, `GF_SERVER_ENFORCE_DOMAIN=true`)
and strict cookies (`GF_SECURITY_COOKIE_SAMESITE=strict`,
`GF_SECURITY_COOKIE_SECURE=false` for loopback HTTP), turns off external
snapshots, Gravatar lookups and the news feed, and bounds all three Quadlet
units with `Tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m`, `PidsLimit=256`,
`MemoryMax=512M`, and bounded start timeouts (`TimeoutStartSec=10min` on the
two offline jobs and `TimeoutStartSec=300` on Grafana).

### Password rotation on existing state

`GF_SECURITY_ADMIN_PASSWORD__FILE` sets the admin password only when Grafana
creates its database. If `grafana/grafana.db` exists, changing the secret does
not change the login. Rotate it in two steps, with the service running.

```sh
set -euo pipefail
podman secret ls
read -rs -p 'New Grafana admin password: ' password
echo
if [ -z "$password" ]; then
  echo "error: Grafana admin password must not be empty" >&2
  exit 1
fi
printf '%s' "$password" | podman secret create --replace reach-around-grafana-admin -
printf '%s' "$password" | podman exec -i reach-around-grafana grafana cli admin reset-admin-password --password-from-stdin
unset password
systemctl --user restart reach-around-grafana.service
```

If Doppler delivers the value (issue #1231), rotate it there first and feed the
same value to both commands. Then verify by signing in at
`http://127.0.0.1:3000` with the new password and confirming the old one is
refused.

### Verify now and after reboot

Repeat after the next reboot. Expect `Linger=yes`, both timers with next
runs, active Grafana and a healthy database. Check the current boot journal
for startup before login and successful jobs after their scheduled times.
Open `http://127.0.0.1:3000` and confirm a dashboard reads the latest export.

```sh
loginctl show-user "$USER" -p Linger
systemctl --user list-timers --all 'reach-around*'
systemctl --user is-active reach-around-grafana.service
journalctl --user -b -u 'reach-around*' --no-pager
test -s ~/reach-around/out/index.html
test -s ~/reach-around/sqlite/grafana.sqlite3
curl --fail http://127.0.0.1:3000/api/health
```

### Rollback

Disable the timers first. Stop the services and move only these unit sources
aside to remove Grafana's boot link on reload. Keep the data and secret.

```sh
systemctl --user disable --now reach-around.timer reach-around-grafana-export.timer
systemctl --user stop reach-around-grafana.service reach-around-grafana-export.service reach-around.service
backup=$(mktemp -d "$HOME/reach-around/disabled.XXXXXXXX")
mv ~/.config/systemd/user/reach-around{,-grafana-export}.timer "$backup/"
mv ~/.config/containers/systemd/reach-around{,-grafana,-grafana-export}.container "$backup/"
systemctl --user daemon-reload
systemctl --user list-timers --all 'reach-around*'
```

Only if linger was off before installation and no other service needs it, run
`loginctl disable-linger "$USER"`. Check with `loginctl show-user "$USER" -p Linger`.

## Tests

`tests/test_container_smoke.sh` builds the image and checks that it runs read-only
as a non-root user, produces `index.html`, writes the link manifest outside `/out`, and
cannot write outside `/out` and `/tmp`. CI runs it with both engines.

```sh
CONTAINER_ENGINE=podman bash tests/test_container_smoke.sh
CONTAINER_ENGINE=docker bash tests/test_container_smoke.sh
```

The script retries the image build up to `BUILD_ATTEMPTS` times (integer 1 to 5,
default 3) with a pause of `BUILD_RETRY_PAUSE` seconds times the attempt number
(integer 0 to 60, default 10), then fails. Podman and Docker exit with the same code
for a network timeout and for a Containerfile error, so the retry cannot tell them
apart; a real build error simply fails on every attempt.

### Accepted egress residual (#933)

CI runs under harden-runner in `block` mode. Docker Hub redirects some layer blobs to
`docker-images-prod.s3.dualstack.us-east-1.amazonaws.com:443`, which the `python-ci`
default allow-list lacks. `python-ci` (git-your-ship-together v1.34.0) offers only the
workflow-wide `extra-allowed-endpoints` input, not a per-job one, so this one host is
allowed for every job that workflow runs, not only the container build. This is
accepted: it is a single exact hostname on port 443, and the base image is pinned by
digest, so a blob served from it cannot change what the build accepts. It goes away
once git-your-ship-together#284 adds the host to the default list.

## Updating pins

### Monthly local image refresh

Run from the repository root as the rootless service user. Runtime unverified.
Review the Python base and Grafana monthly, even if the tag has not changed.

1. Record the current pins privately with `python3 -I scripts/check-image-pins.py`.
   This offline inventory checks the Containerfile, the Grafana Quadlet
   under `examples/grafana/quadlet/` and any Quadlet under `deploy/podman/`.
   It skips the local build `localhost/reach-around:local`. It checks no release
   dates by default.
2. For **each** candidate, verify the exact digest and its UTC publication time
   with the publisher. A rebuilt tag starts a new **7-day cooldown**. Set
   `RELEASED_AT` to that timestamp (format `YYYY-MM-DDTHH:MM:SSZ`) and run

   ```sh
   python3 -I scripts/check-image-pins.py --released-at "$RELEASED_AT"
   ```

   Require exit 0 before editing pins. Exit 1 means less than 168 hours have
   elapsed or the inventory failed. Exit 2 means missing, invalid or future
   input. Defer if evidence is missing. The checker trusts the supplied date
   and system clock.
3. Take a verified pre-update backup. Pause scheduled builds, save the installed
   units, configuration, output and local build image by immutable ID. Stop
   Grafana before snapshotting its named volume and bind mounts. Keep backups
   encrypted outside the repository and retain the old images through validation.
4. Update the multi-architecture index digest in `PYTHON_IMAGE` in
   `Containerfile`. For Grafana, update the tag and digest together in
   `examples/grafana/quadlet/reach-around-grafana.container`. Also update
   `deploy/podman/reach-around-grafana.container` when that file is present,
   and keep both copies identical. Rerun the inventory. Pull each changed image
   by digest, rebuild the local image using the Quadlet build command above,
   and install the reviewed units. Use the complete
   [Grafana recipe](../examples/grafana/README.md) for its network and volume.
5. Run `python3 -I scripts/check-image-pins.py --check-local`. This compares
   each external local tag's [Podman digest](https://docs.podman.io/en/latest/markdown/podman-image-inspect.1.html)
   with its pin, without pulling. Exit 1 reports drift or invalid pins.
   Exit 3 means UNKNOWN, including missing tags, unavailable Podman or unreadable
   output. A digest-only pull may leave a tag absent or stale. A platform
   manifest can also differ from its index. Stop and verify the tag and index
   membership with the publisher before proceeding. Never replace an index
   pin just to clear a mismatch. This check cannot attest a running container.
6. Reload with `systemctl --user daemon-reload`, restart the affected user
   services and run the [post-update health checks](operations.md#post-update-health-checks).
   Resume schedules only after verification.

**Exact digest rollback.** On failure, stop affected services. Restore the
saved Containerfile and every Grafana Quadlet pin, including each original tag and
exact digest. Restore the saved local image ID as `localhost/reach-around:local`
and restore the matching volume snapshot before starting older Grafana.
Restore configuration, output and installed units. Reload, restart and repeat
the inventory, local check and health checks. Keep the update blocked if
verification fails.

### Python dependencies

- Dependencies: edit `requirements.in`, then run
  `pip-compile --generate-hashes --allow-unsafe --output-file=requirements.txt requirements.in`.
  The build backend pin lives in `requirements-build.in` and `requirements-build.txt`.

## Grafana boot secret from Doppler (#1231)

**Runtime unverified.** This example requires a mount-based Grafana Quadlet
(`examples/grafana/quadlet/reach-around-grafana.container`, or
`deploy/podman/reach-around-grafana.container` from #1227 when present).
Confirm the installed unit has both lines below and does not expose the
password through `type=env` or `GF_SECURITY_ADMIN_PASSWORD`.

```ini
Secret=reach-around-grafana-admin,type=mount,uid=472,gid=472,mode=0400
Environment=GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/reach-around-grafana-admin
```

### Preconditions

- Use a dedicated rootless Linux account. [Podman secret create](https://docs.podman.io/en/latest/markdown/podman-secret-create.1.html)
  defaults to storing the payload in a file. The helper uses anonymous pipes
  and refuses to fetch unless both Podman graph and run roots are on tmpfs.
  Verify the local file driver, secret directory, container static directory
  and mount staging paths all stay on memory-backed storage. Exclude disk swap,
  hibernation and core dumps. The root checks alone cannot establish this.
  Keep the Grafana database on its separate persistent bind mount. Budget RAM
  and arrange image availability after reboot since tmpfs loses its contents.
  Do not repoint an existing persistent Podman store.
- Use the same account, default Podman configuration and trusted system PATH
  for sync and Grafana. Verify rootless Podman can run with NoNewPrivileges
  (some user namespace setups require privileged mapping helpers). Do not
  relax the unit if this fails. Ensure network access and token provisioning
  precede sync. A failure blocks a fresh Grafana start.
- Start in `dev` with a read-only [Doppler service token](https://docs.doppler.com/docs/service-tokens)
  scoped to that project and config. Match the token scope to the flags.
  Use `GRAFANA_ADMIN_PASSWORD_A` for slot a. Keep the last known good slot
  while preparing `GRAFANA_ADMIN_PASSWORD_B` for rotation. Use single-line
  passwords without trailing line breaks. Only after production approval
  switch the credential and both ExecStart and ExecReload flags together to `--config prd --confirm-production`.

### User service

Have a trusted credential provider populate `$XDG_RUNTIME_DIR/reach-around/doppler.env`
on tmpfs before each boot start, with a private 0700 parent and owner-only
0600 file containing just a `DOPPLER_TOKEN` assignment. Order that provider
before the sync service. Never put the token in unit text, shell commands,
persistent files or logs. Only Doppler receives it among the child processes.
Same-user processes may be able to read the environment.

Replace `example-project` in the installed copy with the nonsecret project slug.
The first command only prints the plan. Run the remaining steps after checking
the prerequisites and installing the mount-based Grafana Quadlet. Enabling the
example adds a Grafana requirement via `RequiredBy=`. The explicit `Before=`
orders it. Use a user manager with linger for unattended boot.

```sh
python3 -I scripts/sync-podman-secrets.py --project example-project --config dev
install -Dm700 scripts/sync-podman-secrets.py ~/.local/libexec/sync-podman-secrets.py
unit=reach-around-secrets-sync.service
install -Dm600 "deploy/systemd/$unit" "$HOME/.config/systemd/user/$unit"
"${EDITOR:-vi}" "$HOME/.config/systemd/user/$unit"
systemctl --user daemon-reload
systemctl --user enable "$unit"
systemctl --user start "$unit"
systemctl --user is-active "$unit"
podman secret inspect --format '{{.ID}}' reach-around-grafana-admin
```

Stop at any error. After successful sync, start Grafana and verify the mount
as the container user without printing the contents.

```sh
systemctl --user start reach-around-grafana.service
systemctl --user is-active reach-around-grafana.service
podman exec reach-around-grafana sh -ec 'test -r /run/secrets/reach-around-grafana-admin && test -s /run/secrets/reach-around-grafana-admin'
```

### Rotation and rollback

Serialize changes through this unit. Record the old ID with the inspect command
above. Change only `SYNC_SLOT=a` to `SYNC_SLOT=b` in the installed unit. Use the
synchronous reload below. A [restart of a required unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#Requires=)
can restart Grafana too early. Check the reload exit status even when the
unit remains active.

```sh
systemctl --user daemon-reload
systemctl --user reload reach-around-secrets-sync.service
podman secret inspect --format '{{.ID}}' reach-around-grafana-admin
```

The helper checks an existing ID before replacement and compares the create
result to a fresh inspect. It never removes the secret.

Failures fall in two classes:

- **Pre-commit** (Doppler fetch failure, invalid or empty password, storage
  check failure, any error before `podman secret create --replace` starts):
  the previous secret is untouched. The helper reports that it failed before
  any change.
- **Uncertain post-commit** (timeout or error during `podman secret create
  --replace`, or a failed or mismatched post-replace `inspect`): Podman may
  already have committed the replacement. The old payload is not held in
  memory, so no automatic rollback exists. The helper prints a distinct
  "Uncertain state" message and exits 1, never including a secret value.

Recovery from an uncertain state: do not restart Grafana yet. Re-run
`--apply --slot <slot>` for the slot you intend to use (the previous slot to
restore it from Doppler, or the other slot to rotate), then confirm with the
inspect command above. Running containers keep their already mounted secret
until restarted. Replacement and verification are separate operations, with no
transactional undo.

Once the changed ID is verified, use `systemctl --user restart reach-around-grafana.service`
to recreate the container, repeat the mount check and verify login before
retiring the previous slot. [Grafana admin_password](https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/#admin_password)
only initializes the admin account. Coordinate a separate password change
for an existing database. To roll back, restore the previous slot in the unit,
repeat the daemon reload, sync reload and ID check, then recreate Grafana if needed.
Reapplying the previous value can produce a new ID. Reverse any database
password change separately. Never delete the secret as a recovery step.

## Scheduled Grafana input (example, runtime unverified)

Run the [hourly pull](grafana.md#hourly-aggregate-pull-example-runtime-unverified)
as a host user service. Follow its setup and verification steps before
enabling the timer. Only the pull needs the dedicated account D1 Read token
and account ID from Doppler. Keep both out of containers and image layers.

`deploy/podman/reach-around-grafana-export.container` and
`deploy/podman/reach-around-grafana-export.timer` provide the rootless
exporter Quadlet scheduled at minute 20 (with
`Requires=reach-around-pull.service`, `After=reach-around-pull.service`,
`TimeoutStartSec=10min`, and `UserNS=keep-id:uid=10001,gid=10001`), reading
the pull output directory and writing the SQLite store for
`deploy/podman/reach-around-grafana.container`:

```ini
Volume=%h/reach-around-grafana/input:/input:ro,Z
Volume=%h/reach-around/sqlite:/out:z
Exec=grafana-export --input /input/export.json --output /out/grafana.sqlite3
```

Because `reach-around-pull.service` is `Type=oneshot` without
`RemainAfterExit=yes`, `Requires=reach-around-pull.service` triggers a fresh
pull before every exporter run and blocks export if the pull fails. When using
`reach-around-grafana-export.timer`, you can leave `reach-around-pull.timer`
disabled to keep one pull per hour (14 D1 queries/hour); enabling both timers
is safe without overlap (minute 08 plus `TimeoutStartSec=10min` finishes before
minute 20), but doubles hourly D1 reads.

If you pair the exporter with `examples/grafana/quadlet/` instead, change the
output mount to `%h/reach-around-grafana/data:/out:z` so it matches that
example's data directory.

Mount the directory so atomic replacements become visible. Give Grafana
read-only access to the shared data directory alone. The scheduled backup unit
`deploy/systemd/reach-around-local-backup.service` uses the same
`%h/reach-around-grafana/input` path for `--export-dir` (matching
`deploy/systemd/reach-around-pull.service`,
`deploy/podman/reach-around-grafana-export.container`, and
`deploy/systemd/reach-around-local-health.service`; see
[backup-restore.md](backup-restore.md#scheduled-daily-local-backups-systemd-user-timer)).
After the minute 08 pull, check the service result and input timestamp, then
confirm a known day in Grafana after minute 20. To roll back, disable the pull
timer, stop the service and restore the previous input mount and manual export
process. The [runbook](grafana.md#hourly-aggregate-pull-example-runtime-unverified)
includes the commands.

### Optional grafana-export flags and mounts

The default `deploy/podman/reach-around-grafana-export.container` unit passes
only `--input /input/export.json` and `--output /out/grafana.sqlite3`. It
intentionally omits the opt-in flags (`--config`, `--history`, `--archive`, and
`--cutover`): the file and directory flags fail closed (exit 2) when their
target is missing or unreadable, and `--cutover` is deployment-specific. Keeping
opt-in flags out of the default unit prevents missing optional files from
breaking default timers.

To enable any of these options in your installed copy under
`~/.config/containers/systemd/`:

- **Click groups (`--config /config/site.yaml`):** mount
  `Volume=%h/reach-around/config:/config:ro,z` in
  `reach-around-grafana-export.container` and also change
  `deploy/podman/reach-around.container` (in your installed copy) from `:ro,Z`
  to `Volume=%h/reach-around/config:/config:ro,z`. Both containers sharing
  `%h/reach-around/config` must use the shared SELinux label (`:ro,z`); keeping
  a private `:Z` label on either unit relabels the host directory for one
  container and causes SELinux read denials in the other.
- **Social-stats history (`--history`):** mount your private history directory
  read-only (for example `Volume=%h/reach-around/history:/history:ro,Z`, or
  `:ro,z` if another container shares that host directory) and add
  `--history /history/social.jsonl` to `Exec=` (matching the default
  `numbers.history_file: history/social.jsonl`; substitute your configured
  `numbers.history_file` basename if customized).
- **Monthly archive series (`--archive`):** mount your `analytics-archive`
  directory read-only (for example `Volume=%h/reach-around/archive:/archive:ro,Z`,
  or `:ro,z` if shared) and add `--archive /archive` to `Exec=` (adds the
  floored 25-month series while daily tables remain at 90 days).
- **Cutover marker (`--cutover`):** add `--cutover YYYY-MM-DD` to `Exec=` to
  record cutover metadata, a Grafana annotation marker, and the window era
  (nothing is added when unset or still ahead).

Example opt-in override lines for a local copy of
`reach-around-grafana-export.container` (pair with `:ro,z` on
`reach-around.container` whenever `%h/reach-around/config` is shared):

```ini
Volume=%h/reach-around/config:/config:ro,z
Volume=%h/reach-around/history:/history:ro,Z
Volume=%h/reach-around/archive:/archive:ro,Z
Exec=grafana-export --input /input/export.json --output /out/grafana.sqlite3 --config /config/site.yaml --history /history/social.jsonl --archive /archive --cutover 2026-11-01
```

Reload and test manually with `systemctl --user daemon-reload` and
`systemctl --user start reach-around-grafana-export.service` before relying on
the scheduled timer. To roll back, remove the extra flags and mounts from your
local copy, restore `:ro,Z` on `reach-around.container` if `%h/reach-around/config`
is no longer shared, and reload.
