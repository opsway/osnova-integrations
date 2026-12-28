#!/usr/bin/env bash
# Shared configuration. Source, don't run.
set -euo pipefail

# The deployment's values (settings.example/mail-reader.env, infra/settings.sh).
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/infra/settings.sh"
load_settings mail-reader ACCOUNT_ID MAIL_ADDRESS ROUTER_DIR APP

cd "$(dirname "${BASH_SOURCE[0]}")/.."
CONFIG=.deploy/wrangler.json
node deploy/config.mjs
