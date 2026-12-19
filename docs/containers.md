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
15 minutes past, each with up to five minutes of jitter. A persistent timer
catches up once after a missed run. Grafana starts with the user manager and
restarts ten seconds after failure. Linger starts that manager at boot, even
before login. It applies to all of your user services.

**Runtime unverified.** Check startup, dashboard queries and reboot survival
on the target host. Use a non-root account with rootless Podman, Quadlet,
cgroups v2 and a systemd user session. The home directory must be available
before login. Start in the repository root in Bash. Use fresh directories
and back up any existing units first. The [example Grafana](../examples/grafana/README.md)
uses the same unit and secret names, so choose only one installation.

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
mkdir -p "$base"/{config,out,input,sqlite,grafana}
mkdir -p ~/.config/containers/systemd ~/.config/systemd/user
cp -R examples/instance/. "$base/config/"
cp -R examples/grafana/provisioning examples/grafana/dashboards "$base/"
python3 examples/grafana/sample/make_sample_export.py > "$base/input/export.json"
podman build -f Containerfile -t localhost/reach-around:local .
loginctl show-user "$USER" -p Linger
```

Replace the sample configuration and synthetic JSON with your own files when
ready. Refresh `input/export.json` using the [report procedure](report.md).
The timer only converts the local file. Stale input produces stale charts.

Create the admin secret once before starting Grafana. The unit supplies a
file path to Grafana. Keep the value out of unit files and command arguments.
Issue #1231 tracks Doppler delivery into this Podman secret.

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
Run this only after the secret step succeeded.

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
in step. Grafana 12.4.15 would otherwise also schedule four default unpinned
apps (`grafana-lokiexplore-app`, `grafana-pyroscope-app`,
`grafana-exploretraces-app`, `grafana-metricsdrilldown-app`) and preinstall
auto-updates. This unit disables both with `GF_PLUGINS_PREINSTALL=` and
`GF_PLUGINS_PREINSTALL_AUTO_UPDATE=false`. That override is runtime unverified
until you check it on the target host.

If you need strict offline or digest-verified installs, download the plugin
archive ahead of time, verify its digest, and extract it into `grafana/plugins`.
Then, in your copy of the unit, add `Environment=GF_PLUGINS_PREINSTALL_DISABLED=true`
and remove `GF_PLUGINS_PREINSTALL_SYNC`. This disables the whole Grafana
preinstaller, so no plugin is downloaded at startup. Removing
`GF_PLUGINS_PREINSTALL_SYNC` alone is not enough. A custom Grafana image with
the plugin baked in is the other option.

The unit also turns off external snapshots, Gravatar lookups and the news
feed, so the dashboards do not send data to outside services.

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

- Base image: pull the new tag, copy the multi-architecture index digest into the
  `PYTHON_IMAGE` argument in `Containerfile`.
- Dependencies: edit `requirements.in`, then run
  `pip-compile --generate-hashes --allow-unsafe --output-file=requirements.txt requirements.in`.
  The build backend pin lives in `requirements-build.in` and `requirements-build.txt`.
