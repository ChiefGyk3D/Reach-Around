#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Print the highest accepted remote release tag by semantic version precedence.
set -euo pipefail
export LC_ALL=C

: "${REPO_URL:?REPO_URL is required}"
semver='^v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})(-rc\.([1-9][0-9]{0,5}))?$'
listing="$(git ls-remote --tags --refs "$REPO_URL")" || {
  echo "could not list remote tags" >&2
  exit 1
}
highest=''
major=0 minor=0 patch=0 stable=0 rc=0
while IFS=$'\t' read -r object ref; do
  tag="${ref#refs/tags/}"
  if [[ "$ref" != refs/tags/* ]] || ! [[ "$tag" =~ $semver ]]; then
    continue
  fi
  new_major="${BASH_REMATCH[1]}" new_minor="${BASH_REMATCH[2]}" new_patch="${BASH_REMATCH[3]}"
  new_stable=1 new_rc=0
  if [[ -n "${BASH_REMATCH[4]}" ]]; then
    new_stable=0 new_rc="${BASH_REMATCH[5]}"
  fi
  if [[ -z "$highest" ]] || (( new_major > major ||
    (new_major == major && new_minor > minor) ||
    (new_major == major && new_minor == minor && new_patch > patch) ||
    (new_major == major && new_minor == minor && new_patch == patch && new_stable > stable) ||
    (new_major == major && new_minor == minor && new_patch == patch && new_stable == stable && new_rc > rc) )); then
    highest="$tag"
    major="$new_major" minor="$new_minor" patch="$new_patch" stable="$new_stable" rc="$new_rc"
  fi
done <<< "$listing"
if [[ -z "$highest" ]]; then
  echo "no accepted release tag found" >&2
  exit 1
fi
printf '%s\n' "$highest"
