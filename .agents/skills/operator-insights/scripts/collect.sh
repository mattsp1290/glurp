#!/bin/sh
# Run in a private XDG workspace. Leave authentication and trust with OpenSSH.
set -eu
umask 077
case ${XDG_CONFIG_HOME-} in /*) ;; *) echo 'Set an absolute XDG_CONFIG_HOME.' >&2; exit 2;; esac
case ${XDG_DATA_HOME-} in /*) ;; *) echo 'Set an absolute XDG_DATA_HOME.' >&2; exit 2;; esac
opencode=false
if [ "${1-}" = --opencode ]; then
    opencode=true
    shift
fi
if [ "$#" -gt 1 ]; then
    echo 'Expected at most one SSH destination.' >&2
    exit 2
fi
binary=${GLURP_BIN:-glurp}
dest=${1-localhost}
case "$dest" in
    ''|-*|*[!A-Za-z0-9_.@:-]*) echo 'Invalid SSH destination.' >&2; exit 2;;
esac
# Glurp resolves ssh on PATH for each harness. Apply the policy there too.
if ! INSIGHTS_SSH=$(command -v ssh); then
    echo 'SSH client unavailable.' >&2
    exit 1
fi
policy=$(CDPATH= cd -P "$(dirname "$0")/ssh-policy" && pwd -P)
PATH="$policy:$PATH"
export INSIGHTS_SSH PATH
if ! ssh -o BatchMode=yes -o ConnectTimeout=8 "$dest" true </dev/null >/dev/null 2>&1; then
    echo 'SSH probe failed. Use an existing archive or native transcripts.' >&2
    exit 1
fi
# The caller supplies a fresh config directory on each run.
"$binary" host add source "$dest" >/dev/null
set -- glurp source --harness codex --harness claude --harness pi
if [ "$opencode" = true ]; then
    set -- "$@" --harness opencode
fi
exec "$binary" "$@"
