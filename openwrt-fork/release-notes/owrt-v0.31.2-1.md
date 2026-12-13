## Из апстрима meow-rs (v0.31.2)

- **UDP-потоки в `/connections`**: живые ассоциации видны с правилом, цепочкой прокси и счётчиками в обе стороны; контроллер умеет закрыть один поток или все соединения.
- **TUN `route-exclude-address`**: исключения из глобальной policy routing на Linux. Списки проверяются: пересечение с подсетями устройства, fake-IP-пулами и неверные CIDR'ы — ошибка загрузки.
- **DNS: приоритет policy.** Совпадения `nameserver-policy` теперь выигрывают у fallback-фильтрации; `nameserver-policy-exclusive: false` возвращает прежнее поведение.
- **OpenWrt low-memory preset** (в апстримном пакете): `option low_memory '1'` в `/etc/config/meow` выставляет mimalloc `ALLOW_THP=0`, `PURGE_DELAY=0`, `GENERIC_COLLECT=100`, плюс строгий allowlist `list env 'KEY=VALUE'` (`TOKIO_WORKER_THREADS`, числовые `MIMALLOC_*`) и переключатель в LuCI.
- **SOCKS5/HTTP two-hop**: TCP-релей на two-phase `poll_fn` без аллокаций с переходом на `64 KiB` split-copy или `splice(2)`, сырые `TcpStream` без бокса, общий дедлайн хендшейка; SOCKS5 UDP — vectored `sendmsg`, заголовки reply на месте, увеличенный `SO_RCVBUF`, poll-based диспетчеризация.
- **Зависимости**: `socket2` 0.6, `meow-lwip` на `thiserror` 2, унификация workspace-манифестов; из `Cargo.lock` ушло 28 пакетов.
- **Исправления**: dual-stack TPROXY выставляет `IP_TRANSPARENT` и `IPV6_TRANSPARENT`, UDP TPROXY открывает connected-сокеты на каждый `(client, orig_dst)`, wildcard DNS-листенер отвечает с локального адреса запроса, AnyTLS подчищает протухшие idle-сессии, ошибки HTTP health-check называют полученный статус.

## Поведение форка (сохранено)

- **`tproxy-port` — настоящий mihomo TPROXY** (TCP + IPv4 UDP, правила деплоера), `redir-port` на месте; upstream-режим управляемого REDIRECT не взят.
- **WireGuard по умолчанию — kernel-модуль** (`wireguard-kernel`, Linux, `amnezia-wg-option`); userspace-клиент и WG-инбаунд в роутерные профили не входят.
- **`full`** несёт BoringSSL-части апстрима, **`full-be`** (big-endian MIPS) остаётся без BoringSSL: REALITY на rustls + встроенном ML-KEM.
- **Hysteria2**: GSO/GRO-батчинг, параллельные QUIC-соединения, переиспользуемый буфер; апстримный close-barrier UDP-сессий сохранён.
- **XHTTP**: `mode: stream-up` и `packet-up` (Xray-совместимые) на месте; апстрим умеет только `stream-one`.
- **safe_path остаётся лексическим** (mihomo `IsSafePath`), симлинки администратора грузятся.
- **32-битные цели**: счётчики и метки времени релея переведены на `meow_common::atomic` (`AtomicU32` на MIPS32). Метка активности там хранит целые секунды — 2³² секунд хватает любой сессии, а арифметика дедлайнов не ломается через 49 дней аптайма.
- `meow-dns` по-прежнему без `tokio-boring` (свой TLS-алиас), `meow-proxy` сохраняет `socket2` для interface-bound сокетов и hy2 GSO/GRO.

## Проверено

- `cargo check` для `full`, `lightweight`, `tiny` (host) и `full-be` через `MEOW_TLS_BACKEND=rustls` — чисто.
- `cargo test --workspace --lib` — 18/18 тестовых бинарей зелёные.
- `cargo test` по интеграционным наборам config/api/app/transport/tunnel — зелёные.
- `cargo clippy --all-targets` в трёх конфигурациях (default, `--no-default-features`, `--all-features`) с `-D warnings` — чисто; `cargo doc` с `RUSTDOCFLAGS=-D warnings` — чисто.
- `cargo fmt --all --check` — чисто.
- `tiny` для mipsel и mips (big-endian) собран тем же `openwrt-fork/ci/build.sh` — 32-битные/ BE-пути компилируются.

## Размеры и бенчи

Собрано локально тем же `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 профиля), stripped static binaries.

| бинарник | 0.31.1 | 0.31.2 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.70 | 7.70 | +0.0% |
| tiny armv7 | 8.89 | 8.97 | +0.9% |
| tiny mipsel | 10.71 | 10.84 | +1.2% |
| tiny mips | 10.24 | 10.31 | +0.7% |
| lightweight aarch64 | 8.75 | 8.82 | +0.8% |
| lightweight armv7 | 9.60 | 9.67 | +0.7% |
| lightweight mipsel | 11.56 | 11.63 | +0.6% |
| lightweight mips | 11.03 | 11.10 | +0.6% |
| full aarch64 | 12.45 | 12.58 | +1.0% |
| full armv7 | 14.32 | 14.53 | +1.5% |
| full mipsel | 17.94 | 18.13 | +1.1% |
| full mips | 15.96 | 16.16 | +1.3% |

Host-бенч не перезапускался: изменения 0.31.2 — учёт UDP-потоков, SOCKS5-релей и правки TPROXY/DNS; сквозные цифры 0.31.1 остаются ориентиром.

BPI-R4 (aarch64, live-конфиг): idle RssAnon и HWM не перемерялись, профили памяти не менялись.

### UPX-пакеты

`meow-tiny-upx` (UPX 5.0.2) для overlay-установки: aarch64 7.70 → 3.69 MB, armv7 8.97 → 3.72, mipsel 10.84 → 3.84, mips 10.31 → 3.58. Обычные пакеты остаются рядом: packed ELF без символов не годится для `perf`/gdb и может срабатывать в сканерах.

## From upstream meow-rs (v0.31.2)

- **UDP flows in `/connections`**: live associations show their rule, proxy chain and bidirectional counters; the controller can close one flow or every connection.
- **TUN `route-exclude-address`**: destination exclusions for Linux global policy routing, validated against device subnets, fake-IP pools and malformed CIDRs.
- **DNS policy precedence.** `nameserver-policy` matches now win over fallback filtering by default; `nameserver-policy-exclusive: false` restores the old behaviour.
- **OpenWrt low-memory preset** (upstream package): `option low_memory '1'` in `/etc/config/meow` sets mimalloc `ALLOW_THP=0`, `PURGE_DELAY=0`, `GENERIC_COLLECT=100`, plus a strict `list env 'KEY=VALUE'` allowlist (`TOKIO_WORKER_THREADS`, numeric `MIMALLOC_*`) and a LuCI switch.
- **SOCKS5/HTTP two-hop**: a two-phase allocation-free `poll_fn` TCP relay promoting to `64 KiB` split copies or `splice(2)`, raw `TcpStream`s handed over without boxing, one handshake deadline; SOCKS5 UDP uses vectored `sendmsg`, in-place reply headers, a larger `SO_RCVBUF` and poll-based dispatch.
- **Dependencies**: `socket2` 0.6, `meow-lwip` on `thiserror` 2, unified workspace manifests; 28 packages dropped from `Cargo.lock`.
- **Fixes**: dual-stack TPROXY sets both `IP_TRANSPARENT` and `IPV6_TRANSPARENT`, UDP TPROXY opens connected `(client, orig_dst)` sockets per flow, a wildcard DNS listener replies from the local address that received the query, AnyTLS reaps expired idle sessions, HTTP health-check errors name the received status.

## Fork behaviour (kept)

- **`tproxy-port` is mihomo's real TPROXY** (TCP + IPv4 UDP, deployer-owned rules) and `redir-port` stays; upstream's managed-REDIRECT mode is not taken.
- **WireGuard defaults to the kernel module** (`wireguard-kernel`, Linux, `amnezia-wg-option`); the userspace client and WG inbound stay out of the router profiles.
- **`full`** carries upstream's BoringSSL pieces; **`full-be`** (big-endian MIPS) stays BoringSSL-free with REALITY on rustls plus the in-tree ML-KEM.
- **Hysteria2**: GSO/GRO batching, parallel QUIC connections and the reused encode buffer stay; upstream's UDP close barrier is kept.
- **XHTTP**: `mode: stream-up` and `packet-up` (Xray-compatible) stay; upstream implements only `stream-one`.
- **safe_path stays lexical** (mihomo `IsSafePath`); administrator symlinks load.
- **32-bit targets**: relay counters and activity stamps now use `meow_common::atomic` (`AtomicU32` on MIPS32). The activity stamp there keeps whole seconds: 2³² seconds outlives any session, and the deadline arithmetic no longer breaks after 49 days of uptime.
- `meow-dns` stays free of `tokio-boring` (the fork TLS alias), and `meow-proxy` keeps `socket2` for interface-bound sockets and hy2 GSO/GRO.

## Tested

- `cargo check` for `full`, `lightweight`, `tiny` (host) and `full-be` via `MEOW_TLS_BACKEND=rustls` — clean.
- `cargo test --workspace --lib` — 18/18 test binaries green.
- The config/api/app/transport/tunnel integration suites — green.
- `cargo clippy --all-targets` in three configurations (default, `--no-default-features`, `--all-features`) with `-D warnings` — clean; `cargo doc` with `RUSTDOCFLAGS=-D warnings` — clean.
- `cargo fmt --all --check` — clean.
- `tiny` for mipsel and big-endian mips built with the same `openwrt-fork/ci/build.sh` — the 32-bit and BE paths compile.

## Sizes and benchmarks

Built locally with the same `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 profiles), stripped static binaries.

| binary | 0.31.1 | 0.31.2 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.70 | 7.70 | +0.0% |
| tiny armv7 | 8.89 | 8.97 | +0.9% |
| tiny mipsel | 10.71 | 10.84 | +1.2% |
| tiny mips | 10.24 | 10.31 | +0.7% |
| lightweight aarch64 | 8.75 | 8.82 | +0.8% |
| lightweight armv7 | 9.60 | 9.67 | +0.7% |
| lightweight mipsel | 11.56 | 11.63 | +0.6% |
| lightweight mips | 11.03 | 11.10 | +0.6% |
| full aarch64 | 12.45 | 12.58 | +1.0% |
| full armv7 | 14.32 | 14.53 | +1.5% |
| full mipsel | 17.94 | 18.13 | +1.1% |
| full mips | 15.96 | 16.16 | +1.3% |

The host bench was not rerun: 0.31.2 changes UDP accounting, the SOCKS5 relay and TPROXY/DNS paths; the 0.31.1 end-to-end numbers remain the reference.

BPI-R4 (aarch64, live config): idle RssAnon and HWM were not re-measured; the memory profiles did not change.

### UPX packages

`meow-tiny-upx` (UPX 5.0.2) for overlay installs: aarch64 7.70 → 3.69 MB, armv7 8.97 → 3.72, mipsel 10.84 → 3.84, mips 10.31 → 3.58. Plain packages stay alongside: a packed ELF has no symbols, is unusable with `perf`/gdb, and some scanners flag it.
