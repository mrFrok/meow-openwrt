#!/usr/bin/env bash
# Install a pinned, static UPX into <dir>/upx. Linux x86_64 (GitHub runners).
#
# UPX packs the router binaries into the optional *-upx packages: the
# executable decompresses itself at startup, trading ~0.1 s of boot for a
# 2.5-3x smaller file on the overlay filesystem. The release stays on a
# pinned version so packed output is reproducible and auditable.
#
# Usage: install-upx.sh <dir>
#   If <dir>/upx already reports the pinned version, nothing is downloaded
#   (so the directory can be cached between CI runs).

set -euo pipefail

UPX_VERSION="5.0.2"
SHA256_X86_64="ddc2654063fe4dc80d95b420788494e4db078ebb01a650692d623b5a9906e61e"

dest="${1:?usage: install-upx.sh <dir>}"

case "$(uname -m)" in
    x86_64) arch=amd64; want="$SHA256_X86_64" ;;
    *) echo "install-upx.sh: unsupported host arch $(uname -m)" >&2; exit 1 ;;
esac

if [ -x "$dest/upx" ] && "$dest/upx" --version 2>/dev/null | head -1 | grep -q "upx ${UPX_VERSION}"; then
    echo "upx ${UPX_VERSION} already present in ${dest}"
    exit 0
fi

mkdir -p "$dest"
tarball="$dest/upx-${UPX_VERSION}-${arch}_linux.tar.xz"
if [ ! -f "$tarball" ]; then
    curl -fsSL --retry 3 -o "$tarball" \
        "https://github.com/upx/upx/releases/download/v${UPX_VERSION}/upx-${UPX_VERSION}-${arch}_linux.tar.xz"
fi

got="$(sha256sum "$tarball" | cut -d' ' -f1)"
if [ "$got" != "$want" ]; then
    echo "install-upx.sh: sha256 mismatch for ${tarball}" >&2
    echo "  expected ${want}" >&2
    echo "  got      ${got}" >&2
    rm -f "$tarball"
    exit 1
fi

tar -xJf "$tarball" -C "$dest" --strip-components=1 "upx-${UPX_VERSION}-${arch}_linux/upx"
mv "$dest/upx" "$dest/upx.tmp"
install -m 0755 "$dest/upx.tmp" "$dest/upx"
rm -f "$dest/upx.tmp" "$tarball"
"$dest/upx" --version | head -1
