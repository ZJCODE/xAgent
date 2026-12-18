#!/bin/sh
# Public bootstrap for Linux and macOS. Only the Agent supplies binaries.
install_node() {
    set -eu
    code=${CODE:?Missing pairing code}
    unset CODE
    endpoint=${1:?Missing Agent endpoint}
    [ "$#" -eq 2 ] && [ "$2" = full ] || { echo "Use the full access command from Devices" >&2; exit 1; }
    echo "Pairing grants all Agent users shell access and file transfer on this node." >&2
    case "$code" in *[!A-Za-z0-9_-]*) exit 1 ;; pair_*) ;; *) exit 1 ;; esac
    case "$endpoint" in *[!a-zA-Z0-9:/._%\[\]~-]*) exit 1 ;; esac
    case "$endpoint" in
        https://*) ;;
        http://*)
            authority=${endpoint#http://}
            authority=${authority%%/*}
            case "$authority" in
                127.0.0.1|localhost|\[::1\]) ;;
                127.0.0.1:*|localhost:*|\[::1\]:*)
                    case "${authority##*:}" in ''|*[!0-9]*) exit 1 ;; esac ;;
                *) echo "Plain HTTP requires loopback" >&2; exit 1 ;;
            esac ;;
        *) echo "Use HTTPS or a loopback address" >&2; exit 1 ;;
    esac
    case "$(uname -s):$endpoint" in
        Darwin:*/api/mac-node) platform=mac; installed="$HOME/.local/bin/xagent-node"; digest() { shasum -a 256 "$@"; } ;;
        Linux:*/api/linux-node) platform=linux; installed=/usr/local/bin/xagent-node; digest() { sha256sum "$@"; } ;;
        *) echo "Select the matching operating system in Devices" >&2; exit 1 ;;
    esac
    case "$(uname -m)" in
        x86_64) arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) echo "Unsupported CPU" >&2; exit 1 ;;
    esac
    d=$(mktemp -d)
    trap 'rm -f "$d/node"; rmdir "$d"' EXIT
    sum=$(curl -fsS --max-time 15 "$endpoint/$arch.sha256")
    case "$sum" in *[!0-9a-f]*) exit 1 ;; esac
    [ "${#sum}" = 64 ] || exit 1
    # Stage a private copy so the checked bytes are the ones we execute.
    if [ -f "$installed" ] && [ ! -L "$installed" ] && [ -r "$installed" ] &&
       [ "$(digest < "$installed" | cut -c1-64)" = "$sum" ]; then
        cat "$installed" > "$d/node"
    else
        curl -fsS --max-time 120 -o "$d/node" "$endpoint/$arch"
    fi
    printf '%s  %s\n' "$sum" "$d/node" | digest -c -
    chmod 700 "$d/node"
    id=$(printf %s "$code" | digest | cut -c1-32)
    base=${endpoint%/api/"$platform"-node}
    set -- "$d/node" install
    if [ "$platform" = linux ] && [ "$(id -u)" != 0 ]; then set -- sudo "$@"; fi
    printf '{"url":"ws%s","token":"%s","id":"%s-%s","mode":"full"}\n' \
        "${base#http}" "$code" "$platform" "$id" | "$@"
}
install_node "$@"
