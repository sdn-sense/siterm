# shellcheck shell=bash disable=SC2034  # the variables are used by the scripts that source this file
# Repositories and tags to keep, shared by cleaner.sh (Docker Hub) and cleaner-quay.sh (quay.io).

# Date image to keep for latest (prod release)
ldates=("1.6.7" "1.6.7-20261221")

repos=(
  "sdnsense/siterm-fe"
  "sdnsense/sitermfebase"
  "sdnsense/siterm-debugger"
  "sdnsense/siterm-agent"
  "sdnsense/sitermagentbase"
  "sdnsense/sitermdebugbase"
)

keep=("latest" "dev" \
      "latest-el10" "dev-el10" \
      "latest-el9" "dev-el9" \
      "latest-u22" "dev-u22" \
      "latest-u24" "dev-u24" \
      "latest-u26" "dev-u26")

latest_dates=()
for d in "${ldates[@]}"; do
  latest_dates+=(
    "$d"
    "latest-$d"
    "latest-$d-el10"
    "latest-$d-el9"
    "latest-$d-u22"
    "latest-$d-u24"
    "latest-$d-u26"
    "$d-el10"
    "$d-el9"
    "$d-u22"
    "$d-u24"
    "$d-u26"
  )
done

keep+=("${latest_dates[@]}")
