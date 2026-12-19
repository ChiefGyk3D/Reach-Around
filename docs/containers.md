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

`deploy/podman/reach-around.container` runs the build as a one-shot user service
with the same hardening. It uses `UserNS=keep-id:uid=10001,gid=10001`, so the output
stays owned by you and needs no `chown`.

```sh
podman build -f Containerfile -t localhost/reach-around:local .
mkdir -p ~/.config/containers/systemd ~/reach-around/config ~/reach-around/out
cp examples/instance/* ~/reach-around/config/        # or your own instance
cp deploy/podman/reach-around.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start reach-around.service
journalctl --user -u reach-around.service
```

To rebuild on a schedule, add a `reach-around.timer` that starts the service.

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
