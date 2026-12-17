#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
out="$PWD/.venv/bin"
test -d "$out" || { echo "Create the project .venv first" >&2; exit 1; }
trap 'rm -f node/desktop/xagent-desktop' EXIT
swiftc node/desktop/main.swift -o node/desktop/xagent-desktop
cp node/desktop/xagent-desktop "$out/xagent-desktop"
go -C node build -tags=desktop -mod=readonly -o "$out/xagent-node" .
