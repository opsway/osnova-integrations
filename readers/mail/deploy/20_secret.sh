#!/usr/bin/env bash
# One organization's Mind token into the Worker, from a file: ./deploy/20_secret.sh <organization> <file>
# The value goes to wrangler's stdin, never to a screen or an argument.
source "$(dirname "$0")/env.sh"

[[ $# -eq 2 && -s "$2" ]] || { echo "usage: $0 <organization> <file with its Mind token>" >&2; exit 1; }
NAME="MIND_TOKEN_$(tr 'a-z-' 'A-Z_' <<<"$1")"
node deploy/config.mjs --secrets | grep -qx "$NAME" || { echo "$1 is no organization of $APP with email domains (osnova-router)" >&2; exit 1; }
tr -d '\n' <"$2" | npx wrangler secret put "$NAME" --config "$CONFIG"
