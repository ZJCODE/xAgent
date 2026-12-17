#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
out="$PWD/.venv/bin"
test -d "$out" || { echo "Create the project .venv first" >&2; exit 1; }
swiftc node/desktop/main.swift -o "$out/xagent-desktop"
go -C node build -mod=readonly -o "$out/xagent-node" .
