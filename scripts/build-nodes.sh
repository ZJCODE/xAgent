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
  for arch in amd64 arm64; do
    if [ "$os" = darwin ]; then
      ../scripts/build-mac-computer.sh "$arch" "$out/xagent-node-mac-$arch"
    else
      CGO_ENABLED=0 GOOS=linux GOARCH="$arch" go build -mod=readonly -trimpath -ldflags="-s -w" -o "$out/xagent-node-$arch" .
    fi
  done
done
