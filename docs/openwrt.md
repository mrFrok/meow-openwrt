# meow on OpenWrt

meow-openwrt publishes fully static musl binaries in OpenWrt `.ipk` (opkg) and
`.apk` (apk-tools 3, OpenWrt 25.12+) format. Each package installs one file,
`/usr/bin/meow`. There is no init script, UCI configuration or LuCI app in the
packages; ClashWrt, OpenClash, nikki or a hand-written procd service start the
binary. The main [`README.md`](../README.md) covers configuration and front-ends.

## Packages and profiles

Three mutually exclusive packages, plus optional UPX-packed variants:

| Package | Profile | Contents |
|---|---|---|
| `meow-tiny` | `tiny` | Trojan, VLESS (Vision, Reality), Hysteria2, mux, DoH/DoT, mixed/TProxy/TUN inbounds, kernel WireGuard |
| `meow` | `lightweight` | `tiny` plus Shadowsocks, AnyTLS, VMess, ShadowTLS |
| `meow-full` | `full` | superset of `tiny`/`lightweight`: `full-be` plus restls and jls (BoringSSL builds only), DoQ/DoH3, HTTPS controller, AnyTLS/VLESS inbound servers and MASQUE; logbook and traffic ledger; kernel WireGuard |

The routers packages carry **kernel WireGuard** (`wireguard-kernel`), not
upstream's userspace client. The `full` bundle also omits upstream's
`wireguard`, `listener-wireguard`, `trusttunnel*` and `external-ui-download`
features; `tiny` carries neither Shadowsocks nor VMess.

`MEOW_UPX=1` on `openwrt-fork/ci/package.sh` builds `meow-tiny-upx`,
`meow-upx` or `meow-full-upx` from the same binary. UPX cuts the overlay file
about 3x, costs ~0.1 s startup on a BPI-R4, and leaves a packed ELF that some
flashing tools and scanners treat differently.

## Architectures

| OpenWrt architecture labels | Typical devices | TLS / QUIC |
|---|---|---|
| `aarch64_generic`, `aarch64_cortex-a53`, `aarch64_cortex-a72`, `aarch64_cortex-a76` | MT7981/MT7986/MT7988, RK3568/RK3588 | BoringSSL / quiche |
| `arm_cortex-a7_neon-vfpv4`, `arm_cortex-a15_neon-vfpv4` | IPQ40xx, IPQ806x | BoringSSL / quiche |
| `arm_cortex-a9_vfpv3-d16`, `arm_cortex-a9_neon` | Armada 370/XP/38x, i.MX6 | BoringSSL / quiche |
| `arm_cortex-a9` | BCM4708/4709, R7000, RT-AC68U | BoringSSL / quiche |
| `mipsel_24kc` | MT7621 | BoringSSL / quiche |
| `mips_24kc` | ath79 (big-endian) | rustls / quinn (`full-be` features; no ECH, restls or JLS) |

Every binary is linked statically against musl and installs on any OpenWrt
release of its architecture (22.03 and newer). `tun.auto-redirect` and
`dns.nftset` need nftables/fw4 (22.03+); TProxy, redirect and TUN capture work
on older iptables firmware too.

## Install

OpenWrt 25.12 and newer:

```sh
apk add --allow-untrusted ./meow-tiny-0.33.3-r1_aarch64_generic.apk
```

OpenWrt 22.03 to 24.10:

```sh
opkg install ./meow-tiny_0.33.3-1_aarch64_generic.ipk
```

Validate a configuration before switching:

```sh
meow -d /etc/meow -f /etc/meow/config.yaml -t
```

Runtime requirements for optional features:

- `kmod-wireguard` or `kmod-amneziawg` for `type: wireguard` nodes (the
  kernel link is created on the first dial; `reserved`, per-node `dns`,
  `remote-dns-resolve` and `refresh-server-ip-interval` are ignored by kernel
  mode, and `dialer-proxy` is rejected at parse).
- `kmod-nft-tproxy` and `nftables` for transparent proxy listeners, and fw4
  for `tun.auto-redirect`'s `/etc/nftables.d/0-meow-auto-redirect.nft`
  include.

## Build and CI

The SDK package lives in `openwrt/package/meow`. `.github/workflows/openwrt.yml`
builds six architectures by three profiles, packages both formats and packs
UPX variants for the `tiny` profile. `.github/workflows/tests.yml` runs the
workspace lint, unit and integration tests, router-profile feature checks and
the rustls-backend regression tests on every push. Manual cross builds use
`openwrt-fork/ci/build.sh`; `openwrt-fork/ci/package.sh` wraps a built binary
into `.ipk`/`.apk` without the SDK.

Measurements, size history and the PGO notes are in
[`openwrt-fork/BENCHMARKS.md`](../openwrt-fork/BENCHMARKS.md). Hardware reports
for routers not listed in the README are welcome.
