#!/bin/sh
set -eu
cd "$(dirname "$0")/../node"
out=../xagent/integrations/devices/bin
mkdir -p "$out"
case "${1:-all}" in
  all) targets="linux darwin" ;;
  linux|darwin) targets=$1 ;;
  *) echo "usage: scripts/build-nodes.sh [all|linux|darwin]" >&2; exit 1 ;;
esac
for os in $targets; do
  prefix=xagent-node
  tags=""
  if [ "$os" = darwin ]; then
    prefix=xagent-node-mac
    tags=desktop
    trap 'rm -f desktop/xagent-desktop' EXIT
  fi
  for arch in amd64 arm64; do
    if [ "$os" = darwin ]; then
      cpu=$arch
      if [ "$arch" = amd64 ]; then cpu=x86_64; fi
      swiftc -target "$cpu-apple-macosx13.0" desktop/main.swift -o desktop/xagent-desktop
    fi
    CGO_ENABLED=0 GOOS="$os" GOARCH="$arch" go build -tags="$tags" -mod=readonly -trimpath -ldflags="-s -w" -o "$out/$prefix-$arch" .
  done
done
