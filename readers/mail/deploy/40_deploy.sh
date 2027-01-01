#!/usr/bin/env bash
# The Worker, with its Email Routing rule for MAIL_ADDRESS (wrangler's `addresses`). It stops when an organization has
# no Mind token yet: its people's emails would have nowhere to go. `--dry-run` bundles and uploads nothing.
source "$(dirname "$0")/env.sh"

if [[ "${1:-}" == "--dry-run" ]]; then
  exec npx wrangler deploy --dry-run --config "$CONFIG"
fi
SET=$(npx wrangler secret list --config "$CONFIG" --format json)
for NAME in $(node deploy/config.mjs --secrets); do
  grep -q "\"$NAME\"" <<<"$SET" || { echo "no $NAME yet: ./deploy/20_secret.sh" >&2; exit 1; }
done
npx wrangler deploy --config "$CONFIG"
