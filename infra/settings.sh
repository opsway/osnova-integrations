#!/usr/bin/env bash
# The deployment's own values — GCP projects, region, hosts, domains, client lists — are not in
# this repository. Each package's deploy/env.sh reads them from a settings folder:
#
#   ${OSNOVA_INTEGRATIONS_SETTINGS:-<repo root>/../osnova-integrations-deployment/settings}
#     common.env        optional, read first: values every package shares
#     <package>.env     this package's, read second, so it wins
#
# Plain `KEY=value` lines, sourced by bash. Secrets are never in them: a settings file names a
# Secret Manager secret, and the secret's value stays in Secret Manager. settings.example/ has
# every key with example values.
#
# Source, don't run.

# load_settings <package> KEY... KEY?...: source the files, export what they set, and fail naming
# every listed key they leave out. A plain KEY must also have a value; a KEY? may be set empty
# (`KEY=`), but the file must still say so.
#
# The environment does not stand in for a settings file: a key is read from the files alone, so a
# value left over in the shell cannot fill a gap in them.
load_settings() {
  local package="$1"; shift
  local root dir file key name
  local -a missing=() empty=()
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  dir="${OSNOVA_INTEGRATIONS_SETTINGS:-${root}/../osnova-integrations-deployment/settings}"
  file="${dir}/${package}.env"
  if [[ ! -f "$file" ]]; then
    printf '\033[31m fail\033[0m   no settings file: %s\n' "$file" >&2
    printf '         Copy settings.example/%s.env there and fill it in, or point\n' "$package" >&2
    printf '         OSNOVA_INTEGRATIONS_SETTINGS at the folder that holds it.\n' >&2
    exit 1
  fi
  for key in "$@"; do
    unset "${key%\?}"
  done
  set -a
  # shellcheck disable=SC1091
  [[ -f "${dir}/common.env" ]] && source "${dir}/common.env"
  # shellcheck disable=SC1090
  source "$file"
  set +a
  for key in "$@"; do
    name="${key%\?}"
    if [[ -z "${!name+x}" ]]; then
      missing+=("$name")
    elif [[ "$key" == "$name" && -z "${!name}" ]]; then
      empty+=("$name")
    fi
  done
  if (( ${#missing[@]} )); then
    printf '\033[31m fail\033[0m   %s (or common.env) does not set: %s\n' "$file" "${missing[*]}" >&2
  fi
  if (( ${#empty[@]} )); then
    printf '\033[31m fail\033[0m   %s (or common.env) leaves empty: %s\n' "$file" "${empty[*]}" >&2
  fi
  (( ${#missing[@]} + ${#empty[@]} == 0 )) || exit 1
}
