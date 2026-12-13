#!/usr/bin/env bash
# Delete quay.io tags of the SiteRM images that are not in the keep list (same rules as cleaner.sh).
# Usage: cleaner-quay.sh [-n]    -n: dry run, only print what would be deleted
# Needs QUAY_TOKEN in ~/.secrets: a quay.io OAuth token of the sdnsense organization
# with "Read/Write to any accessible repositories" permission.
set -euo pipefail

source "$(dirname "$0")/cleaner-keep.sh"

DRYRUN=false
[ "${1:-}" = "-n" ] && DRYRUN=true

API="https://quay.io/api/v1/repository"
[ -f ~/.secrets ] && source ~/.secrets
AUTH=()
if [ -n "${QUAY_TOKEN:-}" ]; then
  AUTH=(-H "Authorization: Bearer $QUAY_TOKEN")
elif ! $DRYRUN; then
  echo "QUAY_TOKEN is not set in ~/.secrets" >&2
  exit 1
fi

# Print "tag digest" for every active tag; quay.io returns at most 100 tags per page.
listTags() {
  local page=1 json
  while :; do
    json=$(curl -sf ${AUTH[@]+"${AUTH[@]}"} "$API/$1/tag/?onlyActiveTags=true&limit=100&page=$page") || return 1
    jq -r '.tags[] | "\(.name) \(.manifest_digest)"' <<< "$json"
    [ "$(jq -r .has_additional <<< "$json")" = "true" ] || break
    page=$((page + 1))
  done
}

failed=0
echo "====================================="
echo "Working on quay.io repo$($DRYRUN && echo " (dry run)")"
for repo in "${repos[@]}"; do
  echo "=== Checking repo: $repo ==="
  # quay.io reports can_write for the caller; robot tokens and CLI passwords are not accepted by the API.
  if ! $DRYRUN && [ "$(curl -s "${AUTH[@]}" "$API/$repo?includeTags=false&includeStats=false" | jq -r '.can_write // false')" != "true" ]; then
    echo "ERROR: QUAY_TOKEN cannot write to $repo, skipping it. Use an OAuth application token of the sdnsense" >&2
    echo "       organization with 'Read/Write to any accessible repositories'; robot tokens do not work for the API." >&2
    failed=1
    continue
  fi
  # List all pages before deleting; deleting while paging shifts the pages and skips tags.
  pairs=$(listTags "$repo") || { echo "ERROR: could not list tags of $repo, nothing deleted there" >&2; failed=1; continue; }
  kept=0
  deleted=0
  while read -r t digest; do
    [ -n "$t" ] || continue
    if [[ " ${keep[*]} " =~ " $t " ]]; then
      echo "KEEP:   $t ($digest)"
      kept=$((kept + 1))
    elif $DRYRUN; then
      echo "DELETE: $t ($digest) [dry run]"
      deleted=$((deleted + 1))
    else
      echo "DELETE: $t ($digest)"
      out=$(curl -s -w '\n%{http_code}' -X DELETE "${AUTH[@]}" "$API/$repo/tag/$t")
      code=${out##*$'\n'}
      if [[ $code == 2* ]]; then
        deleted=$((deleted + 1))
      else
        msg=$(jq -r '.detail // .error_message // .message // empty' <<< "${out%$'\n'*}" 2>/dev/null || true)
        echo "ERROR: failed to delete $repo:$t (HTTP $code${msg:+: $msg})" >&2
        failed=1
        # Auth errors repeat for every tag; stop this repository.
        if [ "$code" = "401" ] || [ "$code" = "403" ]; then break; fi
      fi
    fi
  done <<< "$pairs"
  echo "--- $repo: kept $kept, deleted $deleted"
done
exit $failed
