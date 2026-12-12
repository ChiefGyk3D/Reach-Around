#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Deploy this instance from your own machine (the same steps as the
# production workflow). Adapted from docs/examples/deploy-private.sh in the
# engine repository. Use it when you want to deploy without GitHub Actions,
# or to rehearse with --dry-run.
#
# What it does:
#   1. builds the site with the pinned engine image (scripts/validate.sh),
#   2. derives the link ids from the build manifest (written beside the site
#      output, never inside it),
#   3. writes a wrangler config into a private directory,
#   4. checks the shape of every value,
#   5. shows the plan and asks for confirmation (or stops at --dry-run),
#   6. runs the three wrangler commands, the only place the token exists.
#
# Usage: scripts/deploy-local.sh [--dry-run] [--yes] [--evidence ID] SETTINGS_FILE
#
# SETTINGS_FILE is a data file of KEY=value lines, kept OUTSIDE this
# repository (mode 0600). Every value below is a placeholder.
#   ENGINE_DIR=/path/to/Reach-Around            # checkout of ENGINE_REF
#   PRIVATE_DIR=/path/to/private/deploy         # build output + wrangler config
#   CLOUDFLARE_ACCOUNT_ID=00000000000000000000000000000000
#   PAGES_PROJECT=my-links
#   D1_DATABASE_ID=00000000-0000-0000-0000-000000000000
#   RATELIMIT_NAMESPACE_ID=1001
#   SITE_HOST=links.example.invalid
#   ZONE_NAME=example.invalid                   # optional: creates the /e/* route
#   DOPPLER_PROJECT=my-project                  # your Doppler project
#   BACKUP_EVIDENCE=backup-id                  # required outside dev
#   QUIET_CONFIRMED=true                       # required outside dev after verifying quiet
#   DOPPLER_CONFIG=dev                          # optional, default dev

operator_path="${PATH-}"
PATH=/usr/bin:/bin
export PATH
set -euo pipefail

fail() {
  echo "error: $*" >&2
  exit 1
}

# Resolve bootstrap tools only from the system search path.
for tool in git realpath stat sed grep readlink python3; do
  resolved="$(command -v "$tool")" || { echo "error: $tool is required" >&2; exit 1; }
  case "$resolved" in /*) ;; *) echo "error: invalid system tool $tool" >&2; exit 1 ;; esac
  case "$tool" in
    git) GIT="$resolved" ;; realpath) REALPATH="$resolved" ;;
    stat) STAT="$resolved" ;; sed) SED="$resolved" ;; grep) GREP="$resolved" ;;
    readlink) READLINK="$resolved" ;; python3) python_bin="$resolved" ;;
  esac
done

# One permission policy for search directories, resolved tools and private paths.
check_trust() {
  "$python_bin" - "$@" <<'PYCODE'
import grp
import os
import pwd
import stat
import sys


def private_group(gid, uid, get_group=grp.getgrgid, get_user=pwd.getpwuid, get_users=pwd.getpwall):
    try:
        user = get_user(uid)
        group = get_group(gid)
        users = get_users()
        return (gid == user.pw_gid and any(entry.pw_name == user.pw_name and entry.pw_uid == uid for entry in users)
                and all(member == user.pw_name for member in group.gr_mem)
                and all(entry.pw_name == user.pw_name or entry.pw_gid != gid for entry in users))
    except Exception:
        return False


def trusted(info, allow_sticky_ancestor=False):
    if info.st_uid not in (0, os.getuid()):
        raise ValueError('owner must be root or the running user')
    if info.st_mode & stat.S_IWOTH:
        if not (allow_sticky_ancestor and info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise ValueError('world-writable')
        return
    if info.st_mode & stat.S_IWGRP:
        if not private_group(info.st_gid, os.getuid()):
            raise ValueError('group-writable by a group that is not the operator private group')


def chain(path, label, allow_sticky=False, reject_symlinks=False):
    if not os.path.isabs(path) or '..' in path.split('/'):
        raise ValueError(f'{label} must be an absolute path without ..')
    parts = [part for part in path.split('/') if part and part != '.']
    current = '/'
    components = [('/', os.lstat('/'))]
    for part in parts:
        current = os.path.join(current, part)
        info = os.lstat(current)
        if reject_symlinks and stat.S_ISLNK(info.st_mode):
            raise ValueError(f'{label} component {current}: symlink')
        components.append((current, os.stat(current) if stat.S_ISLNK(info.st_mode) else info))
    for index, (component, info) in enumerate(components):
        try:
            trusted(info, allow_sticky and index < len(components) - 1)
        except ValueError as exc:
            raise ValueError(f'{label} component {component}: {exc}') from exc


mode, *args = sys.argv[1:]
try:
    if mode == 'path':
        entries = []
        if any(not entry or not os.path.isabs(entry) for entry in args[0].split(':')):
            raise ValueError('PATH must contain only non-empty absolute entries')
        for entry in args[0].split(':'):
            if not entry or not os.path.isabs(entry):
                raise ValueError('PATH must contain only non-empty absolute entries')
            try:
                info = os.stat(entry)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            chain(entry, 'PATH')
            chain(os.path.realpath(entry, strict=True), 'PATH')
            entries.append(entry)
        print(':'.join(entries))
    elif mode == 'tool':
        path = args[0]
        chain(path, 'tool')
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ValueError(f'not a regular file: {path}')
    elif mode == 'engine':
        engine = args[0]
        chain(engine, 'ENGINE_DIR', reject_symlinks=True)
        engine = os.path.realpath(engine, strict=True)
        if not os.path.isdir(engine):
            raise ValueError('ENGINE_DIR must be a directory')
        for relative in ('worker', 'worker/src', 'worker/src/index.ts'):
            path = os.path.join(engine, relative)
            if os.path.islink(path):
                raise ValueError(f'ENGINE_DIR component {path}: symlink or outside engine')
            try:
                resolved = os.path.realpath(path, strict=True)
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise ValueError(f'ENGINE_DIR worker entry component missing or invalid: {path}') from exc
            if os.path.commonpath((engine, resolved)) != engine:
                raise ValueError(f'ENGINE_DIR component {path}: symlink or outside engine')
        if not os.path.isdir(os.path.join(engine, 'worker')) or not os.path.isfile(os.path.join(engine, 'worker/src/index.ts')):
            raise ValueError('ENGINE_DIR worker or entry file is invalid')
        print(engine)
    elif mode == 'private':
        private, instance, engine = args
        chain(private, 'PRIVATE_DIR', allow_sticky=True, reject_symlinks=True)
        private = os.path.realpath(private, strict=True)
        if not os.path.isdir(private):
            raise ValueError('PRIVATE_DIR must be a directory')
        for other in (instance, engine):
            other = os.path.realpath(other, strict=True)
            if os.path.commonpath((private, other)) in (private, other):
                raise ValueError('PRIVATE_DIR must not overlap instance or engine')
        print(private)
    else:
        raise ValueError('unknown trust check')
except (OSError, ValueError) as exc:
    print(f'error: {exc}', file=sys.stderr)
    sys.exit(1)
PYCODE
}

operator_path="$(check_trust path "$operator_path")" || exit 1
resolve_tool() {
  local name="$1" rest="$operator_path" entry candidate resolved
  [ -n "$rest" ] || fail "$name is required"
  while :; do
    entry="${rest%%:*}"
    candidate="$entry/$name"
    if [ -f "$candidate" ] && [ -x "$candidate" ]; then
      resolved="$("$READLINK" -f -- "$candidate")" || fail "cannot resolve $candidate"
      check_trust tool "$resolved" || return 1
      printf '%s\n' "$resolved"
      return
    fi
    case "$rest" in *:*) rest="${rest#*:}" ;; *) break ;; esac
  done
  fail "$name is required"
}
jq_bin="$(resolve_tool jq)"
npx_bin="$(resolve_tool npx)"
npm_bin="$(resolve_tool npm)"
doppler_bin="$(resolve_tool doppler)"
node_bin="$(resolve_tool node)"
# Pin every executable and its parent after resolving all tool paths.
tool_paths=()
tool_identities=()
for tool_path in "$GIT" "$REALPATH" "$STAT" "$SED" "$GREP" "$READLINK" "$python_bin" "$jq_bin" "$npx_bin" "$npm_bin" "$doppler_bin" "$node_bin"; do
  tool_path="$("$READLINK" -f -- "$tool_path")" || fail "cannot resolve tool"
  check_trust tool "$tool_path" || exit 1
  tool_paths+=("$tool_path" "${tool_path%/*}")
  tool_identities+=("$("$STAT" -Lc '%d:%i' -- "$tool_path")" "$("$STAT" -Lc '%d:%i' -- "${tool_path%/*}")")
done
tools_still_valid() {
  local i identity
  for ((i=0; i<${#tool_paths[@]}; i++)); do
    identity="$("$STAT" -Lc '%d:%i' -- "${tool_paths[i]}")" || fail "tool changed: ${tool_paths[i]}"
    [ "$identity" = "${tool_identities[i]}" ] || fail "tool changed: ${tool_paths[i]}"
  done
}
node_dir="${node_bin%/*}"
npx_dir="${npx_bin%/*}"
child_path="$node_dir"
[ "$npx_dir" = "$node_dir" ] || child_path="$child_path:$npx_dir"
child_path="$child_path:/usr/bin:/bin"
unset NODE_OPTIONS NODE_PATH BASH_ENV ENV CDPATH GLOBIGNORE

dry_run=0
assume_yes=0
settings=""
evidence_override=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --yes) assume_yes=1 ;;
    --evidence) [ "$#" -ge 2 ] || { echo "--evidence requires an id" >&2; exit 2; }; evidence_override="$2"; shift ;;
    -*)
      echo "unknown option: $1" >&2
      exit 2
      ;;
    *) [ -z "$settings" ] || { echo "only one settings file is allowed" >&2; exit 2; }; settings="$1" ;;
  esac
  shift
done
if [ -z "$settings" ] || [ ! -f "$settings" ]; then
  echo "usage: $0 [--dry-run] [--yes] [--evidence ID] SETTINGS_FILE" >&2
  exit 2
fi

instance_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The token must not be inherited from the caller's shell. Doppler injects it
# on the three wrangler commands below and nowhere else.
unset CLOUDFLARE_API_TOKEN

# Parse data without executing it, and discard inherited settings.
for name in ENGINE_DIR PRIVATE_DIR CLOUDFLARE_ACCOUNT_ID PAGES_PROJECT \
  D1_DATABASE_ID RATELIMIT_NAMESPACE_ID SITE_HOST ZONE_NAME DOPPLER_PROJECT DOPPLER_CONFIG BACKUP_EVIDENCE QUIET_CONFIRMED; do
  unset "$name"
done
settings_data="$("$python_bin" "$instance_dir/scripts/deploy-settings.py" "$settings")" || exit 1
while IFS='=' read -r name value; do
  [ -n "$name" ] || continue
  printf -v "$name" '%s' "$value"
done <<< "$settings_data"
unset settings_data name value

DOPPLER_CONFIG="${DOPPLER_CONFIG:-dev}"
ZONE_NAME="${ZONE_NAME:-}"
BACKUP_EVIDENCE="${evidence_override:-${BACKUP_EVIDENCE:-}}"
unset evidence_override

for name in ENGINE_DIR PRIVATE_DIR CLOUDFLARE_ACCOUNT_ID PAGES_PROJECT \
  D1_DATABASE_ID RATELIMIT_NAMESPACE_ID SITE_HOST DOPPLER_PROJECT; do
  [ -n "${!name:-}" ] || fail "$name is not set in $settings"
done

check() { # check NAME REGEX
  printf '%s' "${!1}" | "$GREP" -Eq "$2" || fail "$1 has the wrong shape"
}
check CLOUDFLARE_ACCOUNT_ID '^[0-9a-f]{32}$'
check D1_DATABASE_ID '^[0-9a-f-]{36}$'
check RATELIMIT_NAMESPACE_ID '^[0-9]{1,12}$'
check SITE_HOST '^[a-z0-9.-]{3,253}$'
check PAGES_PROJECT '^[a-z0-9-]{1,58}$'
check DOPPLER_PROJECT '^[A-Za-z0-9_-]{1,64}$'
check DOPPLER_CONFIG '^[a-z0-9_-]{1,32}$'
if [ -n "$ZONE_NAME" ]; then
  check ZONE_NAME '^[a-z0-9.-]{3,253}$'
fi
# Paths go into a sed expression and a TOML string below.
check ENGINE_DIR '^/[A-Za-z0-9._/-]+$'

engine_input="$ENGINE_DIR"
ENGINE_DIR="$(check_trust engine "$engine_input")" || exit 1
engine_identity="$("$STAT" -Lc '%d:%i' -- "$ENGINE_DIR")" || fail "cannot stat ENGINE_DIR"
engine_dir_still_valid() {
  local resolved identity
  resolved="$(check_trust engine "$engine_input")" || fail "ENGINE_DIR changed"
  identity="$("$STAT" -Lc '%d:%i' -- "$resolved")" || fail "ENGINE_DIR changed"
  [ "$resolved" = "$ENGINE_DIR" ] && [ "$identity" = "$engine_identity" ] || fail "ENGINE_DIR changed"
}
if [ "$DOPPLER_CONFIG" != dev ]; then
  [[ "$BACKUP_EVIDENCE" =~ ^[A-Za-z0-9._-]{8,128}$ ]] ||
    fail "non-dev deploy requires a valid backup and Time Travel evidence id (8 to 128 safe characters)"
  [ "${QUIET_CONFIRMED:-}" = true ] ||
    fail "non-dev deploy requires QUIET_CONFIRMED=true after all request-handling kill switches are set and verified quiet"
fi
# Reject symlinks in every component before resolving and comparing paths.
private_input="$PRIVATE_DIR"
PRIVATE_DIR="$(check_trust private "$PRIVATE_DIR" "$instance_dir" "$ENGINE_DIR")" || exit 1
private_identity="$("$STAT" -Lc '%d:%i' -- "$PRIVATE_DIR")" || fail "cannot stat PRIVATE_DIR"
private_dir_still_valid() {
  local resolved identity
  resolved="$("$REALPATH" -e -- "$private_input")" || fail "PRIVATE_DIR changed"
  [ "$resolved" = "$PRIVATE_DIR" ] || fail "PRIVATE_DIR changed"
  identity="$("$STAT" -Lc '%d:%i' -- "$resolved")" || fail "PRIVATE_DIR changed"
  [ "$identity" = "$private_identity" ] || fail "PRIVATE_DIR changed"
}

# The Worker code must be the release this repository pins.
want_ref="$("$instance_dir/scripts/read-lock.sh" ENGINE_REF)"
have_ref="$("$GIT" -C "$ENGINE_DIR" rev-parse HEAD)"
[ "$have_ref" = "$want_ref" ] ||
  fail "ENGINE_DIR is at $have_ref but engine.lock pins $want_ref"

# The three pins must describe one release (image, repository, commit, tag), and
# the checkout must be that release's repository, at that tag, with the schema
# the manifest names and no local edits (issue #768, F-11 and F-60).
"$instance_dir/scripts/read-lock.sh" --release >/dev/null ||
  fail "engine.lock and engine.release.json do not describe one release"
want_repo="$("$instance_dir/scripts/read-lock.sh" ENGINE_REPO)"
want_repo_lc="$(printf '%s' "$want_repo" | tr '[:upper:]' '[:lower:]')"
remote_ok=0
while read -r remote_name; do
  [ -n "$remote_name" ] || continue
  remote_url="$("$GIT" -C "$ENGINE_DIR" remote get-url "$remote_name" 2>/dev/null || true)"
  # Only GitHub: https://github.com/O/N(.git), ssh://git@github.com/O/N(.git),
  # git@github.com:O/N(.git). A URL with credentials or another host never matches.
  case "$remote_url" in
    https://github.com/* | ssh://git@github.com/* | git@github.com:*) ;;
    *) continue ;;
  esac
  remote_path="$(printf '%s' "$remote_url" |
    "$SED" -E 's#^(https://github\.com/|ssh://git@github\.com/|git@github\.com:)##; s#\.git$##' |
    tr '[:upper:]' '[:lower:]')"
  if [ "$remote_path" = "$want_repo_lc" ]; then remote_ok=1; fi
done < <("$GIT" -C "$ENGINE_DIR" remote)
[ "$remote_ok" -eq 1 ] ||
  fail "no remote of ENGINE_DIR is github.com/$want_repo (the repository engine.lock names)"
# Every operator-path tool (the shims) must match its pinned sha256 before any of
# them runs; a missing pin file, a missing pin or a mismatch stops the deploy.
tools_still_valid
"$python_bin" "$instance_dir/scripts/tool-pins.py" verify "$instance_dir/scripts/tool-pins.sha256" \
  "jq=$jq_bin" "npx=$npx_bin" "npm=$npm_bin" "doppler=$doppler_bin" "node=$node_bin" ||
  fail "tool digests do not match scripts/tool-pins.sha256. The template ships without this file; on a first deploy, or after a tool upgrade, record your own pins and commit them: python3 $instance_dir/scripts/tool-pins.py record $instance_dir/scripts/tool-pins.sha256 jq=$jq_bin npx=$npx_bin npm=$npm_bin doppler=$doppler_bin node=$node_bin"
want_tag="$("$jq_bin" -er '.tag | strings' "$instance_dir/engine.release.json")"
tag_commit="$("$GIT" -C "$ENGINE_DIR" rev-parse --verify --quiet "refs/tags/${want_tag}^{commit}" || true)"
[ -n "$tag_commit" ] ||
  fail "ENGINE_DIR has no tag $want_tag (run: git -C ENGINE_DIR fetch --tags)"
[ "$tag_commit" = "$want_ref" ] ||
  fail "tag $want_tag in ENGINE_DIR is $tag_commit, not the pinned $want_ref"
want_schema="$("$jq_bin" -er '.d1_schema | strings' "$instance_dir/engine.release.json")"
have_schema=""
for migration in "$ENGINE_DIR"/worker/migrations/[0-9][0-9][0-9][0-9]_*.sql; do
  [ -e "$migration" ] || continue
  have_schema="$(basename "$migration" | cut -c1-4)"
done
[ "$have_schema" = "$want_schema" ] ||
  fail "ENGINE_DIR migrations end at ${have_schema:-none} but engine.release.json says $want_schema"
[ -z "$("$GIT" -C "$ENGINE_DIR" status --porcelain --untracked-files=no)" ] ||
  fail "ENGINE_DIR has uncommitted changes to tracked files"

engine_dir_still_valid
tools_still_valid

umask 077
site_out="$PRIVATE_DIR/site-out"
# The manifest sits beside the site, never inside the directory Pages gets.
manifest_dir="$PRIVATE_DIR/site-manifest"
manifest="$manifest_dir/manifest.json"
wrangler_toml="$PRIVATE_DIR/wrangler.deploy.toml"

# 1. Build and validate. No token exists in this process.
engine_dir_still_valid
tools_still_valid
private_dir_still_valid
"$python_bin" "$instance_dir/scripts/private-clean.py" "$PRIVATE_DIR" "$private_identity" site-out site-manifest
private_dir_still_valid
"$instance_dir/scripts/validate.sh" --out "$site_out" --manifest "$manifest"

# 2. Link ids come from the build manifest, so the Worker accepts exactly the
#    links the page publishes.
private_dir_still_valid
link_ids="$("$jq_bin" -c '.links | keys' "$manifest")"
printf '%s' "$link_ids" |
  "$GREP" -Eq '^\[("[a-z0-9-]{1,40}"(, ?)?)+\]$' ||
  fail "the manifest produced no valid link ids"

engine_dir_still_valid
tools_still_valid
# 3. Generate the wrangler config. Paths that wrangler resolves relative to
#    the config file become absolute, because the file lives elsewhere.
private_dir_still_valid
{ "$SED" \
  -e "s|^main = .*|main = \"$ENGINE_DIR/worker/src/index.ts\"|" \
  -e "s|^migrations_dir = .*|migrations_dir = \"$ENGINE_DIR/worker/migrations\"|" \
  -e "s|^database_id = \"[^\"]*\"|database_id = \"${D1_DATABASE_ID}\"|" \
  -e "s|^namespace_id = \"[^\"]*\"|namespace_id = \"${RATELIMIT_NAMESPACE_ID}\"|" \
  -e "s|^SITE_HOST = \"[^\"]*\"|SITE_HOST = \"${SITE_HOST}\"|" \
  -e "s|^LINK_IDS = '[^']*'|LINK_IDS = '${link_ids}'|" \
  "$ENGINE_DIR/worker/wrangler.toml"
if [ -n "$ZONE_NAME" ]; then
  printf '\n[[routes]]\npattern = "%s/e/*"\nzone_name = "%s"\n' "$SITE_HOST" "$ZONE_NAME"
fi
} | "$python_bin" "$instance_dir/scripts/private-clean.py" "$PRIVATE_DIR" "$private_identity" --write-config
route_note="none (clicks are not counted)"
if [ -n "$ZONE_NAME" ]; then
  route_note="$SITE_HOST/e/* in zone $ZONE_NAME"
fi
"$GREP" -qF "$D1_DATABASE_ID" "$wrangler_toml" || fail "database id not written"
"$GREP" -qF "$link_ids" "$wrangler_toml" || fail "link ids not written"

# 4. Show the plan. Nothing printed here is a secret.
cat <<PLAN
Plan
  engine           $("$instance_dir/scripts/read-lock.sh" ENGINE_IMAGE)
  site host        $SITE_HOST
  pages project    $PAGES_PROJECT
  worker config    $wrangler_toml
  link ids         $link_ids
  route            $route_note
  token source     Doppler project $DOPPLER_PROJECT, config $DOPPLER_CONFIG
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

# 5. The only three commands that see the token. Doppler injects it into the
#    child process; this script never holds or prints it.
export CLOUDFLARE_ACCOUNT_ID
export WRANGLER_SEND_METRICS=false
with_token() {
  engine_dir_still_valid || return 1
  tools_still_valid || return 1
  PATH="$child_path" "$doppler_bin" run --project "$DOPPLER_PROJECT" --config "$DOPPLER_CONFIG" \
    --only-secrets CLOUDFLARE_API_TOKEN -- "$@"
}

engine_dir_still_valid
tools_still_valid
cd "$ENGINE_DIR/worker"
# Install the Worker's dependencies without running their install scripts.
# No token exists for this command.
PATH="$child_path" "$npm_bin" ci --ignore-scripts

# The migrations, the Worker and Pages are three separate changes, and a
# failure after the first leaves the old Worker on the new schema (issue #768,
# F-10). So: record the Worker version that is live now (the JSON shape is
# INFERRED, see docs/deploy.md; an empty answer means "unknown"), and on any
# failure from here on print the exact rollback command. Migrations must be
# additive (expand, migrate, contract), so the old Worker keeps working on the
# new schema; a rollback restores the code, never the schema.
private_dir_still_valid
engine_dir_still_valid
tools_still_valid
prev_version="$(private_dir_still_valid
with_token "$npx_bin" --no-install wrangler deployments status \
  --config "$wrangler_toml" --json 2>/dev/null |
  "$jq_bin" -r '[.. | objects | .version_id? | strings] | .[0] // empty' 2>/dev/null || true)"
case "$prev_version" in
  *[!0-9a-f-]*) prev_version="" ;;
esac
on_failure() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "error: a deploy step failed (exit $status)." >&2
    if [ -n "$prev_version" ]; then
      echo "To restore the previous Worker code: npx wrangler rollback $prev_version --config $wrangler_toml --message rollback" >&2
    else
      echo "The previous Worker version could not be read; use 'wrangler deployments list' to pick one." >&2
    fi
  fi
}
trap on_failure EXIT
private_dir_still_valid
with_token "$npx_bin" --no-install wrangler d1 migrations apply DB --remote \
  --config "$wrangler_toml"
private_dir_still_valid
with_token "$npx_bin" --no-install wrangler deploy --config "$wrangler_toml"
private_dir_still_valid
with_token "$npx_bin" --no-install wrangler pages deploy "$site_out" \
  --project-name "$PAGES_PROJECT" --branch main --commit-dirty=true
trap - EXIT
echo "done."
