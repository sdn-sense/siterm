#!/usr/bin/env bash
set -euo pipefail

source ~/.secrets
# repos, ldates and keep are shared with cleaner-quay.sh
source "$(dirname "$0")/cleaner-keep.sh"

TOKEN=$(curl -s -H "Content-Type: application/json" \
  -X POST \
  -d '{"username": "'"$DOCKER_USER"'", "password": "'"$DOCKER_PASS"'"}' \
  https://hub.docker.com/v2/users/login/ | jq -r .token)

echo "====================================="
echo "Working on DockerHub repo"
for repo in "${repos[@]}"; do
  echo "=== Checking repo: $repo ==="

  url="https://hub.docker.com/v2/repositories/$repo/tags/?page_size=200"

  tags_json=$(curl -s -H "Authorization: JWT $TOKEN" "$url")
  pairs=$(echo "$tags_json" | jq -r '.results[] | "\(.name) \(.digest)"')
  while read -r t digest; do
    if [[ " ${keep[*]} " =~ " $t " ]]; then
      echo "KEEP:   $t ($digest)"
    else
      echo "DELETE: $t ($digest)"
      curl -s -X DELETE -H "Authorization: JWT $TOKEN" \
      "https://hub.docker.com/v2/repositories/$repo/tags/$t/"
    fi
  done <<< "$pairs"
done
