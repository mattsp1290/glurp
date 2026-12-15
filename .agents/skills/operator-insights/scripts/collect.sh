#!/bin/sh
# Run in a private XDG workspace. Leave authentication and trust with OpenSSH.
set -eu
umask 077
: "${XDG_CONFIG_HOME:?select a private configuration directory}"
: "${XDG_DATA_HOME:?select a private data directory}"
binary=${GLURP_BIN:-glurp}
dest=${1:-localhost}
case "$dest" in ''|-*|*[!A-Za-z0-9_.@:-]*) exit 2;; esac
if ! ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -o UpdateHostKeys=no "$dest" true </dev/null >/dev/null 2>&1; then
    echo 'SSH probe failed. Use an existing archive or native transcripts.' >&2
    exit 1
fi
# The caller supplies a fresh config directory on each run.
"$binary" host add source "$dest" >/dev/null
exec "$binary" glurp source --harness codex --harness claude --harness pi
