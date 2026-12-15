#!/bin/sh
set -eu
cd "$(dirname "$0")/../node"
out=../xagent/integrations/devices/bin
mkdir -p "$out"
for os in linux darwin; do
  prefix=xagent-node
  if [ "$os" = darwin ]; then prefix=xagent-node-mac; fi
  for arch in amd64 arm64; do
    CGO_ENABLED=0 GOOS="$os" GOARCH="$arch" go build -mod=readonly -trimpath -ldflags="-s -w" -o "$out/$prefix-$arch" .
  done
done
