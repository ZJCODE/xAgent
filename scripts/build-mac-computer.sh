#!/bin/sh
# Build the Swift implementation into the Go executable. No runtime sidecar.
set -eu
cd "$(dirname "$0")/../node"
arch=${1:-$(go env GOARCH)}
case "$arch" in
  amd64) cpu=x86_64 ;;
  arm64) cpu=arm64 ;;
  *) echo "Unsupported Mac architecture" >&2; exit 1 ;;
esac
out=${2:-"$PWD/../.venv/bin/xagent-node"}
target=$cpu-apple-macosx13.0
swiftlib=$(dirname "$(xcrun --find swiftc)")/../lib/swift/macosx
export CGO_ENABLED=1 GOOS=darwin GOARCH="$arch"
# Include the Swift source in Go's cgo cache key (external archives are not tracked).
digest=$(shasum -a 256 desktop/main.swift | cut -c1-16)
export CGO_CFLAGS="-target $target -DXA_SWIFT_$digest"
export CGO_LDFLAGS="-target $target -L$swiftlib -L/usr/lib/swift"
trap 'rm -f desktop/libXAgentDesktop.a' EXIT
swiftc -target "$target" -parse-as-library -emit-library -static -module-name XAgentDesktop \
    desktop/main.swift -o desktop/libXAgentDesktop.a
if [ "${3:-}" = test ]; then
    go test -tags=desktop -race ./...
    if [ "$out" != unused ]; then go test -tags=desktop -c -o "$out" .; fi
    exit
fi
go build -buildvcs=false -mod=readonly -trimpath -tags=desktop -ldflags="-s -w" -o "$out" .
# An ad-hoc identifier alone cannot preserve TCC grants across binary changes.
if [ -n "${XAGENT_MAC_SIGN_IDENTITY:-}" ]; then
    codesign --force -s "$XAGENT_MAC_SIGN_IDENTITY" --identifier com.xagent.node --options runtime --timestamp "$out"
else
    codesign --force -s - --identifier com.xagent.node "$out"
    echo "Ad-hoc Mac build. macOS may require new privacy grants on upgrade." >&2
fi
codesign --verify --strict "$out"
