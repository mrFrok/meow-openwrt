# meow-openwrt benchmarks

## 2026-12-24 RSS investigation (allocator policy unchanged)

A native `x86_64` glibc soak showed RSS growing 68 → 345 MiB, but isolated
workloads traced the dominant cause to **XHTTP packet-up half-close linger**,
not glibc arenas: per-connection relay buffers stay alive for the 30 s
`RELAY_HALF_CLOSE_LINGER` while the packet-up download GET has no end marker.
A 25–36 s packet-up-only run reached 174 MiB RSS / 1251 sockets natively and
168 MiB / 1150 sockets against the static `aarch64` release binary under
`qemu-aarch64`; all other isolated workloads stayed near 20–40 MiB. Glibc
arenas added a secondary effect (mixed 120 s: 133 MiB default vs 100 MiB with
`MALLOC_ARENA_MAX=2`). The static OpenWrt direct TCP/UDP/DNS RAM matrix stayed
at 6.8–15.1 MiB RSS. `mimalloc` therefore stays opt-in for all OpenWrt
profiles; see [`docs/specs/runtime-reliability.md`](../docs/specs/runtime-reliability.md)
for the measurements and shutdown/reload contracts.

## Binary size, mipsel_24kc (SDK snapshot mt7621, rust 1.96, 2026-11-01)

Built with `bench/size-sdk.sh` (package `openwrt/package/meow`), stripped, opt-level z, LTO, cgu=1.
xz = `xz -9e` of the binary (≈ cost inside a squashfs firmware image).

| variant | bin | xz | apk |
|---|---|---|---|
| minimal, PIE, dyn libstdc++ (base) | 10.18 MB | 2.83 | 4.30 |
| minimal + static libstdc++ | 10.24 | 2.86 | 4.34 |
| minimal + static libstdc++ + `-Cforce-unwind-tables=no` | 9.85 | 2.77 | 4.20 |
| minimal + static libstdc++ + non-PIE (`-Crelocation-model=static`) | 8.80 | 2.53 | 3.82 |
| minimal + static libstdc++ + opt-level s | 11.29 | 3.01 | 4.71 |
| minimal, all of: static libstdc++, non-PIE, no unwind tables | 8.47 | 2.45 | 3.69 |
| tiny, same flags | 10.77 | 3.04 | 4.62 |
| tiny + build-std `-Cpanic=immediate-abort` | 9.79 | 2.79 | 4.24 |
| E1: + `-Zlocation-detail=none`, std `optimize_for_size` | 9.46 | 2.71 | 4.09 |
| E2: + `log-max-info` (debug!/trace! compiled out) | 9.27 | 2.68 | 4.04 |
| E3: + regex without `perf` | **9.00** | 2.63 | 3.94 |
| E4: + `-Zfmt-debug=shallow` (not adopted) | 8.94 | 2.60 | 3.91 |

Per-feature cost on top of E3 (`tiny` 9.00 MB):

| removed | bin | Δ |
|---|---|---|
| listener-tun | 8.15 | −854 KB |
| hysteria2 | 8.48 | −525 KB |
| vless (+vision, reality) | 8.54 | −462 KB |
| listener-tproxy | 8.94 | −66 KB |
| everything (no protocols/listeners/dns-server: core only) | 6.44 | −2.56 MB |

Host `cargo bloat --crates` (x86_64, tiny, .text): meow_config 887K, std 661K, boring_sys 437K,
meow_proxy 435K, netlink_packet_route 390K (two versions: 0.25 via tun-rs/netconfig-rs, 0.33 via
meow-listener/route_manager), regex_automata 306K, meow_dns 302K, meow_api 279K, meow_transport 267K,
serde_saphyr 241K, axum 234K, h2 126K, clap 112K.

### Package profiles (`openwrt/package/meow` variants, all knobs on; jffs2 = `mkfs.jffs2 -x zlib` i.e. lzma, as OpenWrt kernels)

| step (tiny) | bin | xz | jffs2 |
|---|---|---|---|
| E3 + mux + dns-encrypted (new `tiny`) | 9.27 MB | — | 4.59 |
| + tun-rs without `address-management` on Linux (no netconfig-rs / 2nd netlink-packet-route), clap w/o color | 9.13 | 2.65 | 4.54 |
| + `policy_route.rs` frames netlink by hand, decodes only `RuleMessage`; Linux routes without route_manager | **8.68** | 2.56 | **4.38** |

`lightweight` (tiny + anytls, vmess, shadow-tls) at the 9.27 MB step: 9.60 MB, jffs2 4.78.

Current profiles (all three pass `meow -t` under qemu-mipsel):

| package | bin | xz | jffs2 |
|---|---|---|---|
| meow-tiny | 8.68 MB | 2.56 | 4.38 |
| meow (lightweight) | 9.07 | 2.66 | 4.56 |
| meow-full (no build-std, keeps panic messages) | 14.00 | 4.07 | 6.85 |
Live-checked in `unshare -rn` (x86 tiny): auto-route true (v4+v6 rules 9200–9205, table, addresses) and fake-ip
(main-table 198.18.0.0/16) install and fully clean up on SIGTERM.

## Release profiles on the BPI-R4 (2026-11-06)
aarch64 musl static, no PGO (`pgo-gen.sh PROFILE=… PGO_USE=none`). `autoredirect-test.sh` (5 phases) ALL PASS
for all three. tunbench SECS=8, mihomo server (`SRVBIN=/tmp/mihomo-srv`); memory: meowmem on the live config, idle 20 s.

| profile | size | DIRECT TCP ↓ | hy2 TCP ↓ | VLESS+Reality ↓ | bench anon peak | live idle anon (end) | live HWM |
|---|---|---|---|---|---|---|---|
| tiny | 8.48 MB | 5690 Mbit/s, 0.02 %/Mbit | 306, 0.39 | 2020, 0.08 | 1.3 MB | 5.1 MB | 14.1 MB |
| lightweight | 9.08 MB | 5450, 0.02 | 312, 0.44 | 2030, 0.08 | 1.3 MB | 5.1 MB | 14.0 MB |
| full | 12.18 MB | 5660, 0.02 | 323, 0.44 | 2000, 0.08 | 4.6 MB | 6.0 MB | 16.2 MB |

Speeds are the same across profiles; `full` costs +3.7 MB on flash and ~3 MB anon (logbook/traffic-ledger SQLite).

## 0.32.0 (2026-12-19): merge sizes

Incremental rebuild with the release `build.sh` on the same SDK pins and PGO
layout (aarch64 only). Static stripped binaries, decimal MB:

| profile | aarch64 | armv7 | mipsel | mips | 0.31.3 → 0.32.0 (aarch64 / mips) |
|---|---:|---:|---:|---:|---:|
| tiny | 7.83 | 9.17 | 11.04 | 10.51 | +0.8% / +1.3% |
| lightweight | 8.95 | 9.88 | 11.89 | 11.29 | +1.5% / +1.2% |
| full | 12.71 | 14.71 | 18.39 | 16.48 | +1.0% / +1.6% |

`meow-tiny-upx` (UPX 5.0.2): aarch64 7.83 → 3.75 MB, armv7 9.17 → 3.78,
mipsel 11.04 → 3.90, mips 10.51 → 3.65. The upstream 0.32 data-plane work
(lock-free relay split, bulk TLS/SS/AnyTLS paths) and the inline
proxy-provider / API changes cost 0.8–1.6% across profiles.

`mimalloc` stays opt-in in the fork: `aarch64/tiny` with
`EXTRA_FEATURES=alloc-mimalloc` is 7 911 376 vs 7 831 992 bytes (+1.0%); in a
qemu-aarch64 idle check its `RssAnon` was 46 052 KB vs 27 364 KB for musl
(+18.3 MiB; qemu overhead included in both), and with the `low_memory` env
preset 39 556 KB (+11.9 MiB). Host bench and BPI-R4 memory were not rerun.

## 0.31.3 (2026-12-15): merge sizes

Incremental rebuild with the release `build.sh` on the same SDK pins and PGO
layout (aarch64 only). Static stripped binaries, decimal MB:

| profile | aarch64 | armv7 | mipsel | mips | 0.31.2 → 0.31.3 (aarch64 / mips) |
|---|---:|---:|---:|---:|---:|
| tiny | 7.77 | 9.00 | 10.84 | 10.37 | +0.9% / +0.6% |
| lightweight | 8.82 | 9.71 | 11.69 | 11.16 | +0.0% / +0.6% |
| full | 12.58 | 14.57 | 18.20 | 16.22 | +0.0% / +0.4% |

`meow-tiny-upx` (UPX 5.0.2): aarch64 7.77 → 3.71 MB, armv7 9.00 → 3.73,
mipsel 10.84 → 3.85, mips 10.37 → 3.60. The config-save three-way merge and
lwIP TUN fixes cost under 1% on tiny and nothing measurable on aarch64
lightweight/full. Host bench and memory were not rerun (hot paths unchanged).

## 0.31.2 (2026-12-13): merge sizes

Built with the release `build.sh` on the same SDK pins (PGO: `aarch64.profdata`
only, so lightweight/full are PGO on aarch64 and plain elsewhere). Static
stripped binaries, decimal MB:

| profile | aarch64 | armv7 | mipsel | mips | 0.31.1 → 0.31.2 (aarch64 / mips) |
|---|---:|---:|---:|---:|---:|
| tiny | 7.70 | 8.97 | 10.84 | 10.31 | +0.0% / +0.7% |
| lightweight | 8.82 | 9.67 | 11.63 | 11.10 | +0.8% / +0.6% |
| full | 12.58 | 14.53 | 18.13 | 16.16 | +1.0% / +1.3% |

`meow-tiny-upx` (UPX 5.0.2): aarch64 7.70 → 3.69 MB, armv7 8.97 → 3.72,
mipsel 10.84 → 3.84, mips 10.31 → 3.58. The +0.6–1.5% growth over 0.31.1
matches the new UDP-flow accounting and SOCKS5/TProxy data-plane code; the
28-package dependency prune offset most of it.

Host bench and BPI-R4 memory were not re-run for 0.31.2 (the relay, DNS and
TPROXY changes are covered by the test suite and CI); the 0.31.1 figures
below remain the last end-to-end measurements.

## 0.31.1 (2026-12-12): merge sizes, host bench and BPI-R4 memory

Built with the release `build.sh` on the same SDK pins (PGO: only the
`aarch64.profdata` profile exists, so lightweight/full are PGO on aarch64 and
plain elsewhere). Static stripped binaries, decimal MB:

| profile | aarch64 | armv7 | mipsel | mips | 0.30.0 → 0.31.1 (aarch64 / mips) |
|---|---:|---:|---:|---:|---:|
| tiny | 7.70 | 8.89 | 10.71 | 10.24 | +7.3% / +7.6% |
| lightweight | 8.75 | 9.60 | 11.56 | 11.03 | +7.2% / +8.4% |
| full | 12.45 | 14.32 | 17.94 | 15.96 | +7.4% / +4.3% |

`meow-tiny-upx` (UPX 5.0.2, for overlay installs): mips 10.24 → 3.55 MB,
mipsel 10.71 → 3.79, aarch64 7.70 → 3.67, armv7 8.89 → 3.68. On mips tiny:
JFFS2 (zlib) 5.02 → 3.55 MB, UBIFS (zlib) 7.36 → 5.33 MB, ipk 4.22 → 3.46 MB.
Startup on the BPI-R4 0.11–0.15 s instead of <0.01 s; idle RssAnon +0.55 MB
for tiny, no increase for full; VmHWM unchanged.

Host bench (x86_64, release, 3 interleaved runs, medians, 0.30.0 vs 0.31.1):

| metric | 0.30.0 | 0.31.1 |
|---|---:|---:|
| throughput 64 MB | 9.89 Gbit/s | 17.36 |
| throughput 1 MB ×10 | 0.50 | 15.33 |
| throughput 4 KB ×10k | 1.42 | 1.41 |
| latency p50 / p99 | 197 / 320 µs | 193 / 361 µs |
| connection rate | 15 403/s | 15 393/s |
| DNS QPS | 33 531 | 33 127 |
| RSS idle / under load | 16.36 / 70.0 MiB | 16.61 / 64.6 MiB |
| x86_64 binary | 17.02 MiB | 18.30 MiB |

BPI-R4 idle memory (`meowmem`, live config, 15 s): RssAnon 6.99 MB (tiny),
7.19 MB (full); VmHWM 14.7 / 17.7 MB. Board throughput (DIRECT/hy2/REALITY)
was not measured: the image carries no `kmod-veth`, so the `tunbench` netns
topology cannot be created. Host throughput above covers the engine paths.
