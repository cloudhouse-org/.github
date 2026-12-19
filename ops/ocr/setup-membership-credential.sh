#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo 'Run this setup as root on dyw-003.' >&2
  exit 1
fi

readonly group='cloudhouse-review'
readonly config_dir='/etc/cloudhouse-review'
readonly credential_file="$config_dir/membership-credential"

app_id=''
key_file=''
while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-id) app_id="${2:?--app-id requires a value}"; shift 2 ;;
    --key-file) key_file="${2:?--key-file requires a value}"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if ! getent group "$group" >/dev/null; then
  echo 'Required cloudhouse-review group does not exist.' >&2
  exit 1
fi
if ! id -nG cloudhouse-review | tr ' ' '\n' | grep -Fxq "$group"; then
  echo 'The cloudhouse-review runner account is not a member of the required group.' >&2
  exit 1
fi
if [[ -n "$app_id" && -z "$key_file" ]]; then
  echo 'An application id requires --key-file with the private key.' >&2
  exit 1
fi
if [[ -z "$app_id" && -n "$key_file" ]]; then
  echo 'A private key requires --app-id.' >&2
  exit 1
fi
if [[ -L "$config_dir" || -L "$credential_file" || -e "$credential_file" ]]; then
  echo 'Refusing to replace an existing credential path.' >&2
  exit 1
fi

install -d -o root -g "$group" -m 0750 "$config_dir"

if [[ -n "$app_id" ]]; then
  if [[ ! "$app_id" =~ ^[0-9]{1,20}$ ]]; then
    echo 'The application id must be numeric.' >&2
    exit 1
  fi
  if [[ ! -f "$key_file" || -L "$key_file" ]]; then
    echo 'The private key file is missing or is a symbolic link.' >&2
    exit 1
  fi
  if ! head -n 1 "$key_file" | grep -q '^-----BEGIN'; then
    echo 'The private key file does not start with a PEM header.' >&2
    exit 1
  fi
  umask 077
  tmp_file="$(mktemp "$config_dir/.membership-credential.XXXXXX")"
  cleanup() { rm -f -- "$tmp_file"; }
  trap cleanup EXIT
  {
    printf 'app_id=%s\n' "$app_id"
    cat -- "$key_file"
  } >"$tmp_file"
else
  printf 'Organization membership token (hidden): ' >/dev/tty
  if ! IFS= read -r -s token </dev/tty; then
    printf '\n' >/dev/tty
    echo 'Could not read the token from the terminal.' >&2
    exit 1
  fi
  printf '\n' >/dev/tty
  if [[ -z "$token" || "$token" =~ [[:space:]] || ${#token} -lt 20 ]]; then
    unset token
    echo 'The token must be at least 20 characters and contain no whitespace.' >&2
    exit 1
  fi
  umask 077
  tmp_file="$(mktemp "$config_dir/.membership-credential.XXXXXX")"
  cleanup() {
    rm -f -- "$tmp_file"
    unset token 2>/dev/null || true
  }
  trap cleanup EXIT
  printf 'token=%s\n' "$token" >"$tmp_file"
  unset token
fi

chown "root:$group" "$tmp_file"
chmod 0640 "$tmp_file"
if ! ln -- "$tmp_file" "$credential_file"; then
  echo 'Credential path already exists; no file was replaced.' >&2
  exit 1
fi
rm -f -- "$tmp_file"
trap - EXIT
printf 'Installed the membership credential with root:%s ownership and mode 0640.\n' "$group"
