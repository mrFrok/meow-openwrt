# meow-openwrt

A mihomo-compatible proxy core for OpenWrt routers, written in Rust and sized for
stock 16 MB flash. It reads the same `config.yaml` and serves the same REST API
as mihomo, so clashwrt, OpenClash, nikki and the usual web dashboards run it
without changes.

meow-openwrt is an unofficial fork of [meow-rs](https://github.com/meow-rs/meow-rs).
It is early work: the router builds run daily on one aarch64 router and are
checked under qemu on MIPS. Reports from other hardware are welcome.

[Русская версия](README.ru.md)

## Profiles

One package per profile. They conflict with each other, so install one.

| Package | What it carries | aarch64 | armv7 | mipsel | mips |
|---|---|---|---|---|---|
| `meow-tiny` | Trojan, VLESS (Vision, Reality), Hysteria2, mux, DoH/DoT, mixed, TProxy and TUN inbounds | 7.8 MB | 9.2 MB | 11.0 MB | 10.5 MB |
| `meow` | tiny plus Shadowsocks, AnyTLS, VMess, ShadowTLS | 9.0 MB | 9.9 MB | 11.9 MB | 11.3 MB |
| `meow-full` | full feature bundle minus upstream userspace WireGuard, listener-wireguard, TrustTunnel and external-ui-download; logbook, traffic ledger, kernel WireGuard | 12.7 MB | 14.7 MB | 18.4 MB | 16.5 MB |
| `meow-tiny-upx` | `meow-tiny`, UPX-packed (optional, see below) | 3.8 MB | 3.8 MB | 3.9 MB | 3.6 MB |

The Cortex-A9 builds (`arm_cortex-a9*`) are within 0.1 MB of armv7.
Sizes are 0.32.0, stripped static binaries (decimal MB). Packages are
installed to the overlay, so the filesystem matters: `meow-tiny` on mips
takes 10.5 MB raw, 5.0 MB on JFFS2 (zlib) and 7.4 MB on UBIFS (zlib);
`meow-tiny-upx` takes 3.6 MB raw, 3.6 MB on JFFS2 and 5.3 MB on UBIFS.

**UPX variant.** `meow-tiny-upx` is the same binary packed with UPX 5.0.2:
it decompresses itself at startup (about 0.1 s on a BPI-R4) and costs no
meaningful extra RSS in our measurements (idle anon +0.5 MB for tiny,
unchanged for full). Plain packages stay alongside it for debugging: a
packed ELF has no symbols, cannot be profiled with `perf`/gdb, and some
security scanners flag it. For lightweight/full, `MEOW_UPX=1` on
`openwrt-fork/ci/package.sh` builds `meow-upx` / `meow-full-upx` locally.

Shadowsocks nodes are left out of `meow-tiny` to save space. When a
subscription mixes protocols, those nodes load as unavailable and the rest
work.

## Architectures

| OpenWrt arch | Example devices | TLS and QUIC |
|---|---|---|
| `aarch64_cortex-a53`, `aarch64_generic`, `-a72`, `-a76` | MT7981/MT7986/MT7988 (Filogic), RK3328/RK3568/RK3588 | BoringSSL, quiche |
| `arm_cortex-a7_neon-vfpv4`, `arm_cortex-a15_neon-vfpv4` | IPQ40xx, IPQ806x | BoringSSL, quiche |
| `arm_cortex-a9_vfpv3-d16`, `arm_cortex-a9_neon` | Armada 370/XP/38x (mvebu), i.MX6 | BoringSSL, quiche |
| `arm_cortex-a9` (no FPU) | BCM4708/4709 (bcm53xx: R7000, RT-AC68U) | BoringSSL, quiche |
| `mipsel_24kc` | MT7621 | BoringSSL, quiche |
| `mips_24kc` | ath79 (big-endian) | rustls, quinn |

BoringSSL only builds for little-endian targets, so big-endian MIPS uses rustls
and quinn instead. On that target ECH, restls and JLS are unavailable and the
TLS fingerprint setting is ignored with a warning.

## Install

Download the package for your profile and architecture from
[Releases](../../releases), copy it to the router and install it.

```sh
# OpenWrt 25.x (apk)
apk add --allow-untrusted /tmp/meow-tiny_*.apk

# OpenWrt 22.03 to 24.10 (opkg)
opkg install /tmp/meow-tiny_*.ipk
```

The binary is fully static, so one package installs on any OpenWrt release
of its architecture, 22.03 and newer. `tun.auto-redirect` and `dns.nftset`
need nftables (fw4, 22.03+); on iptables firmware the TProxy, redirect and
TUN modes still work.

The package installs one file, `/usr/bin/meow`. Check that it reads your
current config before switching anything:

```sh
meow -d /etc/mihomo -f /etc/mihomo/config.yaml -t
```

### With ClashWrt

[ClashWrt](https://github.com/mrFrok/clashwrt) is a LuCI front-end for
transparent proxying on OpenWrt, by the author of this fork. It has a setup
wizard and four interception modes, one of which works on every kernel, and
it shows when traffic is captured but goes nowhere. It is the front-end meow
is tested under every day.

```sh
wget -qO- https://raw.githubusercontent.com/mrFrok/clashwrt/main/install.sh | sh
```

### Running it under a front-end

Front-ends start the core by path. Point their core setting at `/usr/bin/meow`,
or try it in place of mihomo for one boot with a bind mount. A reboot or
`umount` puts mihomo back.

```sh
/etc/init.d/mihomo stop
mount --bind /usr/bin/meow /usr/bin/mihomo
/etc/init.d/mihomo start
```

`meow -v` reports `Meow Meta`, and meow answers the flags front-ends pass
(`-d`, `-f`, `-t`, `-v`).

## What the fork adds

- **`tun.auto-redirect`**. One config key installs the capture rules: its own
  `inet meow` nftables table, policy routing, a DNS redirect and an fw4
  include. Narrow it with `route-address-set` and `route-exclude-address-set`.
  The sets follow rule-set refreshes, the table comes back if something
  removes it, and meow cleans everything up on exit. See [docs/tun.md](docs/tun.md).
- **WireGuard and AmneziaWG nodes** (`type: wireguard`, with
  `amnezia-wg-option` for AmneziaWG) run on the kernel module: install
  `kmod-wireguard` or `kmod-amneziawg`, and meow creates and configures the
  link itself the first time a node is used. The kernel does the crypto, so
  it is fast on MIPS and adds almost nothing to the binary. `reserved` (some
  WARP setups) is not supported by the module. If the handshake never
  completes over a Qualcomm Wi-Fi client uplink (`ath11k`), turn off TX
  checksum offload there (`ethtool -K <sta-iface> tx off`): the driver sends
  the router's own tunnel UDP with bad checksums.
- **`dns.nftset`**. meow puts the addresses of domains that go to a proxy into
  an nftables set, so the firewall captures only that traffic. 80 000 domains
  take about 1.2 MB in meow, against about 28 MB as dnsmasq lists. See
  [docs/nftset.md](docs/nftset.md).
- **mihomo behaviour where meow-rs differed**: `tproxy-port` is a real TPROXY
  listener with UDP (upstream keeps it managed-REDIRECT for good,
  [meow-rs#901](https://github.com/meow-rs/meow-rs/issues/901); its
  equivalent there is a `listeners:` `type: tproxy` entry with
  `transparent: true`, which works here too), `RULE-SET` works inside `AND`/`OR`/`NOT`, proxy providers
  run their health checks, and REST API answers were compared against mihomo
  with [`api-compare.py`](openwrt-fork/bench/api-compare.py).
- **Small-memory defaults**: `max-connections` scales with RAM (256 on 64 MB),
  rule sets stream from disk into compact tries, and idle memory is about
  5 MB.
- **Big-endian MIPS**, with the alternative TLS and QUIC stack described above.

## Measurements

Banana Pi BPI-R4 (MT7988A, aarch64), static musl builds without PGO, measured
on 2026-11-06. Throughput is a single download through meow to a mihomo server
on the router itself, so it shows meow's cost and not the link speed.

| Profile | DIRECT TCP | Hysteria2 | VLESS + Reality | Idle memory, live config | Peak RSS |
|---|---|---|---|---|---|
| tiny | 5690 Mbit/s | 306 Mbit/s | 2020 Mbit/s | 5.1 MB | 14.1 MB |
| lightweight | 5450 Mbit/s | 312 Mbit/s | 2030 Mbit/s | 5.1 MB | 14.0 MB |
| full | 5660 Mbit/s | 323 Mbit/s | 2000 Mbit/s | 6.0 MB | 16.2 MB |

Hysteria2 since 0.29.0-3 (UDP GSO/GRO, quiche at `-O3`), measured
2026-11-07 against a server on two cores: tiny 496–513 Mbit/s down and
385–467 up, at about 1.2 cores and under 8 MB. The official mihomo
v1.19.33 client on the same bench: 665–686 down, 638–639 up, at about
1.75 cores and 28–32 MB. CPU per Mbit is the same; meow's QUIC driver
runs on one thread.

Method and the full size history are in
[openwrt-fork/BENCHMARKS.md](openwrt-fork/BENCHMARKS.md).

## Known gaps

- XHTTP runs `stream-one`, `stream-up` and `packet-up` (data in the body,
  headers or cookies), checked against Xray with
  [`xhttp-test.sh`](openwrt-fork/bench/xhttp-test.sh) and on live Xray
  REALITY nodes. Nodes with
  `download-settings` or `x-padding-obfs-mode` load as unavailable.
- Config keys meow does not implement, such as `tun.auto-detect-interface`,
  are logged as warnings and ignored.
- On big-endian MIPS (`full-be`) Hysteria2 runs on quinn/rustls; ECH, restls
  and JLS are unavailable there, and a Hysteria2 node with `dialer-proxy`
  fails at dial time (the quinn driver has no injected-association path).
- Kernel WireGuard ignores `reserved`, per-node `dns`, `remote-dns-resolve`
  and `refresh-server-ip-interval` (accepted with warnings where applicable);
  destination names resolve through meow's normal DNS pipeline.
- No GUI of its own. Use a front-end or a dashboard on `external-controller`.

## Build

The OpenWrt SDK package is in [openwrt/package/meow](openwrt/package/meow).
Link it into an SDK's `package/` directory and build one variant:

```sh
ln -s "$PWD/openwrt/package/meow" ~/openwrt-sdk/package/meow
make -C ~/openwrt-sdk package/meow/compile V=s
```

The release workflow builds without the SDK's Rust and uses the scripts in
[openwrt-fork/bench](openwrt-fork/bench) (`pgo-gen.sh`, `mips-be-build.sh`)
with a pinned rustup toolchain. The roadmap and its status are in
[openwrt-fork/PLAN.md](openwrt-fork/PLAN.md).

## Help with hardware

If you have a router other than an aarch64 one, run the read-only probe and
attach its output to an issue. It changes nothing and prints no addresses,
MACs or keys.

```sh
wget -O /tmp/hwprobe.sh https://raw.githubusercontent.com/mrFrok/meow-openwrt/main/openwrt-fork/bench/hwprobe.sh
sh /tmp/hwprobe.sh > /tmp/probe.txt
```

## License

Changes in this fork are GPL-3.0. Code inherited from meow-rs stays available
under MIT. See [NOTICE-FORK.md](NOTICE-FORK.md). The upstream README with the
full protocol and config reference is kept as
[docs/meow-rs-README.md](docs/meow-rs-README.md).

This fork is not affiliated with or endorsed by the meow-rs authors.
