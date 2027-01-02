#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Sanitized example of a private deploy script for a real Reach Around
# instance. Copy it OUTSIDE the repository, fill in the settings file, and
# keep both private. See docs/deploy.md ("A private deploy script").
#
# What it does:
#   1. builds the site into a directory outside the repository,
#   2. derives the link ids and the lead retention from the build manifest,
#   3. writes a wrangler config into a private directory,
#   4. checks the shape of every value,
#   5. shows the plan and asks for confirmation (or stops at --dry-run),
#   6. snapshots and uploads any gated kit, restoring it on deploy failure.
#
# Usage: deploy-private.sh [--dry-run] [--yes] SETTINGS_FILE
#
# SETTINGS_FILE is a shell file of KEY=value lines. Every value below is a
# placeholder; real values never go in the repository.
#   REPO_DIR=/path/to/Reach-Around              # a checkout of main
#   INSTANCE_CONFIG=/path/to/instance/site.yaml # your private site config
#   PRIVATE_DIR=/path/to/private/deploy         # build output + wrangler config
#   CLOUDFLARE_ACCOUNT_ID=00000000000000000000000000000000
#   PAGES_PROJECT=reach-around
#   D1_DATABASE_ID=00000000-0000-0000-0000-000000000000
#   RATELIMIT_NAMESPACE_ID=1001
#   KIT_KV_ID=00000000000000000000000000000000 # gated kit target
#   DEV_KIT_KV_ID=00000000000000000000000000000000 # trusted dev namespace
#   STAGING_KIT_KV_ID=00000000000000000000000000000000 # trusted stg namespace
#   PRODUCTION_KIT_KV_ID=00000000000000000000000000000000 # trusted prd namespace
#   For a gated kit specify DOPPLER_CONFIG and the corresponding trusted id.
#   PUB_KV_ID=00000000000000000000000000000000 # trusted public namespace
#   Always supply distinct staging, production and public IDs for a kit.
#   SITE_HOST=links.example.invalid
#   ZONE_NAME=example.invalid                   # optional: creates the /e/* route
#   LEAD_RETENTION_DAYS=30                      # optional: only COMPARED with the
#                                               # config's privacy.lead_retention_days
#   DOPPLER_CONFIG=dev                          # defaults to dev without a kit

set -euo pipefail

dry_run=0
assume_yes=0
settings=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    --yes) assume_yes=1 ;;
    -*) echo "unknown option: $arg" >&2; exit 2 ;;
    *) settings="$arg" ;;
  esac
done
if [ -z "$settings" ] || [ ! -f "$settings" ]; then
  echo "usage: $0 [--dry-run] [--yes] SETTINGS_FILE" >&2
  exit 2
fi

# The token must not be inherited from the caller's shell. It is injected by
# Doppler on the wrangler commands below and nowhere else.
unset CLOUDFLARE_API_TOKEN DOPPLER_CONFIG KIT_KV_ID
unset PUB_KV_ID DEV_KIT_KV_ID STAGING_KIT_KV_ID PRODUCTION_KIT_KV_ID
unset LIVE_KV_ID DEV_LIVE_KV_ID STAGING_LIVE_KV_ID PRODUCTION_LIVE_KV_ID

# The settings file is trusted shell, so keep it private (mode 0600).
# shellcheck source=/dev/null  # the path is supplied at run time
. "$settings"

kit_config="${DOPPLER_CONFIG:-}"
DOPPLER_CONFIG="${DOPPLER_CONFIG:-dev}"
ZONE_NAME="${ZONE_NAME:-}"
KIT_KV_ID="${KIT_KV_ID:-}"

fail() { echo "error: $*" >&2; exit 1; }

for name in REPO_DIR INSTANCE_CONFIG PRIVATE_DIR CLOUDFLARE_ACCOUNT_ID \
            PAGES_PROJECT D1_DATABASE_ID RATELIMIT_NAMESPACE_ID SITE_HOST; do
  [ -n "${!name:-}" ] || fail "$name is not set in $settings"
done

# Shape checks. These match the CI workflow's, plus the account id.
check() { # check NAME REGEX
  printf '%s' "${!1}" | grep -Eq "$2" || fail "$1 has the wrong shape"
}
check CLOUDFLARE_ACCOUNT_ID '^[0-9a-f]{32}$'
check D1_DATABASE_ID '^[0-9a-f-]{36}$'
check RATELIMIT_NAMESPACE_ID '^[0-9]{1,12}$'
check SITE_HOST '^[a-z0-9.-]{3,253}$'
check PAGES_PROJECT '^[a-z0-9-]{1,58}$'
check DOPPLER_CONFIG '^[a-z0-9_-]{1,32}$'
check_kit_id() {
  [[ "${!1:-}" =~ ^[0-9a-f]{32}$ && ! "${!1}" =~ ^0{32}$ ]] \
    || fail "$1 must be a nonzero 32-character lowercase hex namespace id"
}
if [ -n "$KIT_KV_ID" ]; then
  check_kit_id KIT_KV_ID
  case "$kit_config" in
    dev) expected=DEV_KIT_KV_ID ;;
    stg) expected=STAGING_KIT_KV_ID ;;
    prd) expected=PRODUCTION_KIT_KV_ID ;;
    *) fail "a gated kit requires DOPPLER_CONFIG=dev, stg or prd in settings" ;;
  esac
  check_kit_id PUB_KV_ID
  seen=" $PUB_KV_ID "
  for tier in DEV_KIT_KV_ID STAGING_KIT_KV_ID PRODUCTION_KIT_KV_ID; do
    if [[ "$tier" == DEV_KIT_KV_ID && ! -v DEV_KIT_KV_ID ]]; then continue; fi
    check_kit_id "$tier"
    [[ "$seen" != *" ${!tier} "* ]] || fail "KIT and PUB namespaces must be distinct"
    for live in LIVE_KV_ID DEV_LIVE_KV_ID STAGING_LIVE_KV_ID PRODUCTION_LIVE_KV_ID; do
      [[ ! -v "$live" || "${!tier}" != "${!live,,}" ]] || fail "KIT and LIVE_KV must differ"
    done
    seen+="${!tier} "
  done
  [ "$KIT_KV_ID" = "${!expected:-}" ] || fail "KIT_KV_ID must match $expected"
fi
if [ -n "$ZONE_NAME" ]; then
  check ZONE_NAME '^[a-z0-9.-]{3,253}$'
fi
# Paths go into a sed expression and a TOML string below.
check REPO_DIR '^/[A-Za-z0-9._/-]+$'

[ -d "$REPO_DIR/worker" ] || fail "REPO_DIR has no worker/ directory"
[ -f "$INSTANCE_CONFIG" ] || fail "INSTANCE_CONFIG is not a file"
case "$PRIVATE_DIR" in
  "$REPO_DIR"|"$REPO_DIR"/*) fail "PRIVATE_DIR must be outside the repository" ;;
esac
command -v jq >/dev/null || fail "jq is required"
command -v reach-around >/dev/null || fail "reach-around is not installed"

umask 077
[[ "$PRIVATE_DIR" = /* ]] || fail "PRIVATE_DIR must be absolute"
mkdir -p "$PRIVATE_DIR"
exec 9< "$PRIVATE_DIR"
flock -n 9 || fail "cannot lock the private deployment directory"
site_out="$PRIVATE_DIR/site-out"
gated_out="$PRIVATE_DIR/gated-out"
wrangler_toml="$PRIVATE_DIR/wrangler.deploy.toml"

# 1. Build outside the repository. No token exists in this process.
rm -rf "$site_out"
[ ! -L "$gated_out" ] || fail "gated output must not be a symlink"
mkdir -p "$gated_out"
rm -f "$gated_out/kit.html"
#    The manifest is written beside the output, never inside it (it would be
#    published).
manifest="$PRIVATE_DIR/manifest.json"
rm -f "$manifest"
reach-around build --config "$INSTANCE_CONFIG" --out "$site_out" \
  --gated-out "$gated_out" \
  --manifest "$manifest"
if [ -e "$gated_out/kit.html" ] || [ -L "$gated_out/kit.html" ]; then
  [ -n "$KIT_KV_ID" ] \
    || fail "KIT_KV_ID is required when the build produces a gated media kit"
  [ -f "$gated_out/kit.html" ] && [ ! -L "$gated_out/kit.html" ] && [ -s "$gated_out/kit.html" ] \
    || fail "the gated kit must be a nonempty regular file"
  gated_kit="$gated_out/kit.html"
else
  gated_kit=""
fi

# 2. Link ids come from the build manifest, so the Worker accepts exactly the
#    links the page publishes.
link_ids="$(jq -c '.links | keys' "$manifest")"
destination_kinds="$(jq -cS '.destination_kinds' "$manifest")"
printf '%s' "$link_ids" \
  | grep -Eq '^\[("[a-z0-9-]{1,40}"(, ?)?)+\]$' \
  || fail "the manifest produced no valid link ids"

# 2b. Lead retention has ONE source: privacy.lead_retention_days in the site
#     config, recorded in the manifest. The privacy page prints it and this
#     script gives the same number to the Worker as LEAD_RETENTION_DAYS. It must
#     be a real whole number from 1 to 365 (the Worker's maximum): a string, a
#     boolean, a fraction or a missing key is refused. A LEAD_RETENTION_DAYS in
#     the settings file is optional and only compared, never used.
lead_retention="$(jq -e -c \
  '.lead_retention_days | select(type == "number" and . == floor and . >= 1 and . <= 365)' \
  "$manifest" 2>/dev/null)" \
  || fail "the manifest has no valid lead_retention_days (a whole number from 1 to 365)"
printf '%s' "$lead_retention" | grep -Eq '^[1-9][0-9]{0,2}$' \
  || fail "the manifest has no valid lead_retention_days (a whole number from 1 to 365)"
if [ -n "${LEAD_RETENTION_DAYS:-}" ]; then
  if ! printf '%s' "$LEAD_RETENTION_DAYS" | grep -Eq '^[1-9][0-9]{0,2}$' \
    || [ "$LEAD_RETENTION_DAYS" -gt 365 ]; then
    fail "LEAD_RETENTION_DAYS is not a whole number from 1 to 365"
  fi
  [ "$LEAD_RETENTION_DAYS" = "$lead_retention" ] \
    || fail "LEAD_RETENTION_DAYS ($LEAD_RETENTION_DAYS) differs from privacy.lead_retention_days in the site config ($lead_retention); set both to the same number or remove LEAD_RETENTION_DAYS"
fi
quote_retention=""
if jq -e 'has("quote_retention_days")' "$manifest" >/dev/null 2>&1; then
  quote_retention="$(jq -e -c \
    '.quote_retention_days | select(type == "number" and . == floor and . >= 1 and . <= 90)' \
    "$manifest" 2>/dev/null)" \
    || fail "the manifest has no valid quote_retention_days (a whole number from 1 to 90)"
  printf '%s' "$quote_retention" | grep -Eq '^[1-9][0-9]?$' \
    || fail "the manifest has no valid quote_retention_days (a whole number from 1 to 90)"
fi
if [ -n "${QUOTE_RETENTION_DAYS:-}" ]; then
  if ! printf '%s' "$QUOTE_RETENTION_DAYS" | grep -Eq '^[1-9][0-9]?$' \
    || [ "$QUOTE_RETENTION_DAYS" -gt 90 ]; then
    fail "QUOTE_RETENTION_DAYS is not a whole number from 1 to 90"
  fi
  if [ -n "$quote_retention" ] && [ "$QUOTE_RETENTION_DAYS" != "$quote_retention" ]; then
    fail "QUOTE_RETENTION_DAYS ($QUOTE_RETENTION_DAYS) differs from privacy.quote_retention_days in the site config ($quote_retention); set both to the same number or remove QUOTE_RETENTION_DAYS"
  fi
fi

# 3. Generate the wrangler config. Paths that wrangler resolves relative to
#    the config file become absolute, because the file lives elsewhere.
[ ! -L "$wrangler_toml" ] || fail "wrangler config must not be a symlink"
rm -f "$wrangler_toml"
sed \
  -e "s|^main = .*|main = \"$REPO_DIR/worker/src/index.ts\"|" \
  -e "s|^migrations_dir = .*|migrations_dir = \"$REPO_DIR/worker/migrations\"|" \
  -e "s|^database_id = \"[^\"]*\"|database_id = \"${D1_DATABASE_ID}\"|" \
  -e "s|^namespace_id = \"[^\"]*\"|namespace_id = \"${RATELIMIT_NAMESPACE_ID}\"|" \
  -e "s|^SITE_HOST = \"[^\"]*\"|SITE_HOST = \"${SITE_HOST}\"|" \
  -e "s|^LINK_IDS = '[^']*'|LINK_IDS = '${link_ids}'|" \
  -e "s|^DESTINATION_KINDS = '[^']*'|DESTINATION_KINDS = '${destination_kinds}'|" \
  "$REPO_DIR/worker/wrangler.toml" > "$wrangler_toml"
chmod 0600 "$wrangler_toml"
sed -i "/^\[vars\]\$/a LEAD_RETENTION_DAYS = \"${lead_retention}\"" "$wrangler_toml"
grep -qxF "LEAD_RETENTION_DAYS = \"${lead_retention}\"" "$wrangler_toml" \
  || fail "lead retention not written"
if [ -n "$quote_retention" ]; then
  sed -i "/^\[vars\]\$/a QUOTE_RETENTION_DAYS = \"${quote_retention}\"" "$wrangler_toml"
  grep -qxF "QUOTE_RETENTION_DAYS = \"${quote_retention}\"" "$wrangler_toml" \
    || fail "quote retention not written"
fi
# Owner alerts: the manifest carries the alerts choice only when it is on. It
# holds no secret (webhook, token and dedup key are Worker secrets).
alerts_config="$(jq -r '.alerts_config // empty' "$manifest")"
if [ -n "$alerts_config" ]; then
  printf '%s' "$alerts_config" | grep -Eq '^[{][]A-Za-z0-9_",:.[{}-]{1,990}[}]$' \
    || fail "the manifest has an invalid alerts_config"
  sed -i "/^\[vars\]\$/a ALERTS_CONFIG = '${alerts_config}'" "$wrangler_toml"
  grep -qxF "ALERTS_CONFIG = '${alerts_config}'" "$wrangler_toml" \
    || fail "alerts config not written"
fi
if [ -n "$gated_kit" ]; then
  printf '\n[[kv_namespaces]]\nbinding = "KIT"\nid = "%s"\n' "$KIT_KV_ID" \
    >> "$wrangler_toml"
  if [ -n "${QUOTE_LIMITER_NAMESPACE_ID:-}" ]; then
    check QUOTE_LIMITER_NAMESPACE_ID '^[1-9][0-9]{0,11}$'
    [ "$QUOTE_LIMITER_NAMESPACE_ID" != "1008" ] \
      || fail "QUOTE_LIMITER_NAMESPACE_ID is a placeholder from wrangler.toml"
    [ "$QUOTE_LIMITER_NAMESPACE_ID" != "$RATELIMIT_NAMESPACE_ID" ] \
      || fail "QUOTE_LIMITER_NAMESPACE_ID must differ from RATELIMIT_NAMESPACE_ID"
    printf '\n[[ratelimits]]\nname = "QUOTE_LIMITER"\nnamespace_id = "%s"\n  [ratelimits.simple]\n  limit = 3\n  period = 60\n' \
      "$QUOTE_LIMITER_NAMESPACE_ID" >> "$wrangler_toml"
    if [ -f "$gated_out/sponsor-price-table.json" ] && [ ! -L "$gated_out/sponsor-price-table.json" ]; then
      python3 -I - "$gated_out/sponsor-price-table.json" "$wrangler_toml" <<'PY'
import json, os, sys, tempfile
from pathlib import Path

table_path, toml_path = Path(sys.argv[1]), Path(sys.argv[2])
if table_path.is_symlink() or not table_path.is_file() or table_path.stat().st_nlink != 1 or table_path.stat().st_size == 0 or table_path.stat().st_size > 131072:
    sys.exit("error: sponsor-price-table.json must be a regular file up to 128 KiB")
if toml_path.is_symlink() or not toml_path.is_file() or toml_path.stat().st_nlink != 1:
    sys.exit("error: wrangler config must be a regular file")
doc = json.loads(table_path.read_text(encoding="utf-8"))
if not isinstance(doc, dict) or doc.get("schema_version") != 1 or doc.get("kind") != "reach-around-sponsor-price-table":
    sys.exit("error: sponsor-price-table.json has an invalid header")
compact = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
line = f"SPONSOR_PRICE_TABLE = {json.dumps(compact)}\n"
text = toml_path.read_text(encoding="utf-8")
marker = "[vars]\n"
idx = text.find(marker)
if idx == -1:
    sys.exit("error: [vars] section not found")
updated = text[: idx + len(marker)] + line + text[idx + len(marker) :]
fd, tmp_name = tempfile.mkstemp(dir=toml_path.parent, prefix=".wrangler.deploy.toml.")
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(updated)
    os.replace(tmp_name, toml_path)
except BaseException:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    raise
PY
    fi
  fi
fi
route_note="none (clicks are not counted)"
if [ -n "$ZONE_NAME" ]; then
  printf '\n[[routes]]\npattern = "%s/e/*"\nzone_name = "%s"\n' \
    "$SITE_HOST" "$ZONE_NAME" >> "$wrangler_toml"
  route_note="$SITE_HOST/e/* in zone $ZONE_NAME"
fi
grep -qF "$D1_DATABASE_ID" "$wrangler_toml" || fail "database id not written"
grep -qF "$link_ids" "$wrangler_toml" || fail "link ids not written"

if [ -n "$gated_kit" ]; then
  PUB_KV_ID="$PUB_KV_ID" KIT_KV_ID="$KIT_KV_ID" python3 -I - "$wrangler_toml" "$gated_kit" <<'PY'
import os, sys, tomllib
from pathlib import Path

config, page = map(Path, sys.argv[1:])
for path in (config, page):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        sys.exit("error: invalid kit deployment file")
data = tomllib.loads(config.read_text(encoding="utf-8"))
expected = [{"binding": "KIT", "id": os.environ["KIT_KV_ID"]}]
bindings = data.get("kv_namespaces")
public = {"binding": "PUB", "id": os.environ["PUB_KV_ID"]}
if isinstance(bindings, list) and public in bindings:
    bindings.remove(public)
if bindings != expected or "env" in data or "account_id" in data:
    sys.exit("error: unexpected KIT binding or account override")
PY
  config_digest="$(sha256sum "$wrangler_toml")"
fi

# 4. Show the plan. Nothing printed here is a secret.
cat <<PLAN
Plan
  site host        $SITE_HOST
  pages project    $PAGES_PROJECT
  worker config    $wrangler_toml
  link ids         $link_ids
  lead retention   $lead_retention days
  gated kit        ${gated_kit:-none}
  route            $route_note
  token source     Doppler project reach-around, config $DOPPLER_CONFIG
PLAN

if [ "$dry_run" -eq 1 ]; then
  echo "dry run: stopping before any wrangler command."
  exit 0
fi

if [ "$assume_yes" -ne 1 ]; then
  printf 'Deploy to %s? Type "deploy" to continue: ' "$SITE_HOST"
  read -r answer
  [ "$answer" = "deploy" ] || fail "not confirmed"
fi

# 5. These are the only commands that see the token. Doppler injects it into the
#    child process; this script never holds or prints it.
export CLOUDFLARE_ACCOUNT_ID
export WRANGLER_SEND_METRICS=false
with_token() {
  doppler run --project reach-around --config "$DOPPLER_CONFIG" \
    --only-secrets CLOUDFLARE_API_TOKEN -- "$@"
}

cd "$REPO_DIR/worker"
with_token npx --no-install wrangler d1 migrations apply DB --remote \
  --config "$wrangler_toml"
kit_key() {
  local digest
  digest="$(sha256sum "$wrangler_toml")" || return 1
  [[ ! -L "$wrangler_toml" && "$digest" = "$config_digest" ]] || return 1
  with_token npx --no-install wrangler kv key "$@" --binding KIT --remote --config "$wrangler_toml"
}

restore_kit() {
  local digest
  digest="$(sha256sum "$snapshot")" || return 1
  [[ ! -L "$snapshot" && "$digest" = "$snapshot_digest" ]] || return 1
  if [ "$prior" = present ]; then
    kit_key put kit/v1 --path "$snapshot"
  else
    kit_key delete kit/v1
  fi
}

finish_kit() {
  local status=$?
  trap - EXIT
  if [ "$armed" = yes ]; then
    echo "error: deploy failed, restoring kit/v1" >&2
    if ! restore_kit; then
      fail "kit/v1 restore failed; check the namespace and private snapshot $snapshot"
    fi
  fi
  rm -f "$snapshot"
  exit "$status"
}

if [ -n "$gated_kit" ]; then
  armed=no
  snapshot="$(mktemp "$PRIVATE_DIR/.kit-previous.XXXXXXXX")"
  trap finish_kit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  prior="$(kit_key list --prefix kit/v1 | jq -ser '
    if length == 1 and (.[0] | type == "array" and all(.[]; .name | startswith("kit/v1")))
    then if any(.[0][]; .name == "kit/v1") then "present" else "absent" end
    else error("invalid KV key list") end')" || fail "cannot determine whether kit/v1 exists"
  if [ "$prior" = present ]; then
    kit_key get kit/v1 > "$snapshot" || fail "cannot read kit/v1"
    [ -s "$snapshot" ] || fail "kit/v1 snapshot is empty"
  fi
  snapshot_digest="$(sha256sum "$snapshot")"
  # A failed put may already have written the key.
  armed=yes
  kit_key put kit/v1 --path "$gated_kit"
fi
with_token npx --no-install wrangler deploy --config "$wrangler_toml"
with_token npx --no-install wrangler pages deploy "$site_out" \
  --project-name "$PAGES_PROJECT" --branch main --commit-dirty=true
armed=no
echo "done."
