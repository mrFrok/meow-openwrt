## Из апстрима meow-rs (v0.32.0)

- **`dns.fake-ip-filter` понимает `rule-set:name` и `geosite:name`.** В `blacklist` и `whitelist` можно перечислять импортируемые наборы через запятую (`rule-set:ads,private,cn`); членство следует за обновлениями провайдеров, отсутствующий или `ipcidr`-провайдер — жёсткая ошибка.
- **`proxy-providers: type: inline`.** Встроенный `payload:` со списком нод, `vehicleType: "Inline"` в `/providers/proxies`, синхронная проверка в `-t`/`strict: true`, `PUT /providers/proxies/{name}` — no-op, ненулевой `interval:` отклоняется (ADR-0002). Реализация апстрима #1147 заменила более раннюю простую inline-поддержку форка.
- **`external-ui-download` в `full`/релизах апстрима.** При `external-ui-url` панель скачивается и распаковывается в `external-ui`/`external-ui-name`, если каталог пуст или отсутствует; исправлены редирект `/ui` → `/ui/`, относительные пути от `-d`/каталога конфига, `external-ui-name` и раздача встроенной панели. В релизных профилях форка фича по-прежнему не включена.
- **Ускорения data-plane:** lock-free разделение `ProxyConn` на read/write-половины и Phase-2 relay в две задачи (#1184); VLESS — склейка заголовков и owned-TCP `splice(2)` (#1172); TLS/REALITY — адаптивное чтение вперёд, батчинг записи и bulk-чтение нескольких record'ов (#1173, #1177); Shadowsocks AEAD — выравнивание bulk-записей, `WriteBytes`-цепочки и переиспользование слэбов релея (#1182, #1183); AnyTLS — единый session I/O, zero-copy кадры, буферизация TLS на сервере, non-blocking `SynAck`, переиспользование closing-сессий, меньше таймеров/waker'ов (#1174, #1176, #1181, #1190).
- **Память Linux:** upstream включил `mimalloc` v2 с `no_thp` во всех Linux-сборках и добавил idle-reclaim воркеров (`memory_reclaim`, #1179); `armv7` zigbuild больше не линкует отсутствующий `libatomic.so` (#1180).

## Поведение форка (сохранено)

- **`mimalloc` остаётся opt-in** (`--features alloc-mimalloc`, он же `mimalloc`), с `no_thp` при включении. Замер на собранном `aarch64/tiny` под qemu: при включённом mimalloc idle `RssAnon` 46 052 КБ против 27 364 КБ у musl (+18,3 МиБ с учётом оверхеда qemu), с `low_memory`-окружением 39 556 КБ (+11,9 МиБ); размер бинарника +1,0%. Поэтому в профили `tiny`/`lightweight`/`full` mimalloc не добавлен.
- **`full`/`lightweight`/`tiny` собираются без `external-ui-download`** (как и раньше) — экономия размера; сама фича доступна опцией.
- **`tproxy-port` — настоящий TPROXY**, `redir-port` на месте; WireGuard по умолчанию kernel-модуль (`wireguard-kernel`), `full-be` без BoringSSL; `safe_path` лексический; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO и параллельные QUIC-соединения — без изменений.
- **32-битные цели:** новый Phase-2 relay апстрима переведён на `meow_common::atomic` и `ActiveStamp` (на MIPS32 — `AtomicU32`). Новый `memory_reclaim.rs` апстрима использовал недоступный на MIPS32 `AtomicU64` — переведён на `meow_common::atomic::{AtomicU, Uint}` (на 64-битных раскладка и поведение прежние, на 32-битных эпоха/счётчик упакованы в 32 бита).
- В `docs/openwrt.md` отмечено, что `low_memory`/`MIMALLOC_*` в форке действуют только в сборке с `alloc-mimalloc`, а `TOKIO_WORKER_THREADS` работает всегда.

## Проверено

- `cargo check` для `full`, `lightweight`, `tiny` (host) и `full-be` через `MEOW_TLS_BACKEND=rustls` — чисто; `cargo check -p meow-app` с `alloc-mimalloc` (tiny/full) — чисто.
- `cargo test --workspace --lib` — 18/18 тестовых бинарей зелёные.
- Интеграционные наборы config (включая `config_persistence_test`), api (`api_test`, `api_endpoint_test`, `api_logs_ws_test`), app (`subscription_refresh_test`, bin-тесты), transport, tunnel, `rules_test` — зелёные.
- `cargo clippy --all-targets` в трёх конфигурациях (`default`, `--no-default-features`, `--all-features`) с `-D warnings` — чисто; `cargo doc` с `RUSTDOCFLAGS=-D warnings` — чисто.
- `cargo fmt --all --check` — чисто.
- `tiny` для `mipsel` и `mips` (big-endian) собран тем же `openwrt-fork/ci/build.sh`, проверен под `qemu-mipsel`/`qemu-mips`: `meow -v` → `0.32.0`, `meow -t` на штатном OpenWrt-конфиге → `Configuration test passed`.
- Собранные `aarch64` tiny/lightweight/full (без mimalloc и с ним) и `armv7/tiny` прошли `-v`, `-t` и live smoke с `GET /version` под qemu. BPI-R4-конфиг в этой сессии не проверялся (доступа к роутеру нет).

## Размеры

Собрано локально тем же `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 профиля), stripped static binaries.

| бинарник | 0.31.3 | 0.32.0 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.77 | 7.83 | +0.8% |
| tiny armv7 | 9.00 | 9.17 | +1.9% |
| tiny mipsel | 10.84 | 11.04 | +1.8% |
| tiny mips | 10.37 | 10.51 | +1.3% |
| lightweight aarch64 | 8.82 | 8.95 | +1.5% |
| lightweight armv7 | 9.71 | 9.88 | +1.7% |
| lightweight mipsel | 11.69 | 11.89 | +1.7% |
| lightweight mips | 11.16 | 11.29 | +1.2% |
| full aarch64 | 12.58 | 12.71 | +1.0% |
| full armv7 | 14.57 | 14.71 | +1.0% |
| full mipsel | 18.20 | 18.39 | +1.1% |
| full mips | 16.22 | 16.48 | +1.6% |

Host-бенч и замеры памяти на BPI-R4 не перезапускались; из локальных сравнений — только qemu-проверка mimalloc выше.

### UPX-пакеты

`meow-tiny-upx` (UPX 5.0.2) для overlay-установки: aarch64 7.83 → 3.75 MB, armv7 9.17 → 3.78, mipsel 11.04 → 3.90, mips 10.51 → 3.65. Обычные пакеты остаются рядом: packed ELF без символов не годится для `perf`/gdb и может срабатывать в сканерах.

## From upstream meow-rs (v0.32.0)

- **`dns.fake-ip-filter` accepts `rule-set:name` and `geosite:name`.** Comma-separated imports work in `blacklist` and `whitelist` modes (`rule-set:ads,private,cn`), follow provider refreshes, and reject missing or `ipcidr` providers.
- **`proxy-providers: type: inline`.** Embedded `payload:` node lists, `vehicleType: "Inline"` in `/providers/proxies`, synchronous validation under `-t`/`strict: true`, no-op `PUT /providers/proxies/{name}`, and rejection of non-zero `interval:` (ADR-0002). Upstream #1147 replaced the fork's earlier simple inline support.
- **`external-ui-download` in upstream `full`/releases.** `external-ui-url` now downloads and extracts a dashboard into `external-ui`/`external-ui-name` when the target is absent or empty; fixed `/ui` → `/ui/` redirects, relative `external-ui` paths against `-d`/the config directory, `external-ui-name`, and built-in panel serving. The fork's release profiles still leave this feature out.
- **Data-plane speedups:** lock-free `ProxyConn` read/write split and Phase-2 dual-task relay (#1184); VLESS header coalescing and owned-TCP `splice(2)` (#1172); adaptive TLS/REALITY read-ahead, write batching and bulk multi-record reads (#1173, #1177); Shadowsocks AEAD bulk alignment, `WriteBytes` chaining and relay slab recycling (#1182, #1183); AnyTLS unified session I/O, zero-copy wire frames, server TLS buffering, non-blocking `SynAck`, closing-session reuse, and fewer timer/waker churns (#1174, #1176, #1181, #1190).
- **Linux memory:** upstream enabled `mimalloc` v2 with `no_thp` across all Linux builds and added idle worker reclaim (`memory_reclaim`, #1179); `armv7` zigbuild no longer links a missing `libatomic.so` (#1180).

## Fork behaviour (kept)

- **`mimalloc` stays opt-in** (`--features alloc-mimalloc`, alias `mimalloc`), with `no_thp` when enabled. Measured on the built `aarch64/tiny` under qemu: idle `RssAnon` 46 052 KB with mimalloc vs 27 364 KB with musl (+18.3 MiB including qemu overhead), 39 556 KB (+11.9 MiB) with the `low_memory` env preset; binary size +1.0%. `tiny`/`lightweight`/`full` therefore do not enable mimalloc.
- **`full`/`lightweight`/`tiny` are built without `external-ui-download`** (as before) to save size; the feature remains available as an option.
- **`tproxy-port` is mihomo's real TPROXY**, `redir-port` stays; kernel WireGuard default (`wireguard-kernel`), `full-be` without BoringSSL; lexical `safe_path`; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO and parallel QUIC connections — unchanged.
- **32-bit targets:** upstream's new Phase-2 relay is ported to `meow_common::atomic` and `ActiveStamp` (`AtomicU32` on MIPS32). Upstream's new `memory_reclaim.rs` used `AtomicU64`, absent on MIPS32; it now uses `meow_common::atomic::{AtomicU, Uint}` (same layout/behaviour on 64-bit; 16-bit epoch + 16-bit worker count packed in 32 bits on 32-bit targets).
- `docs/openwrt.md` now notes that in the fork `low_memory`/`MIMALLOC_*` only affect builds with `alloc-mimalloc`, while `TOKIO_WORKER_THREADS` works in every build.

## Tested

- `cargo check` for `full`, `lightweight`, `tiny` (host) and `full-be` via `MEOW_TLS_BACKEND=rustls` — clean; `cargo check -p meow-app` with `alloc-mimalloc` (tiny/full) — clean.
- `cargo test --workspace --lib` — 18/18 test binaries green.
- Integration suites config (including `config_persistence_test`), api (`api_test`, `api_endpoint_test`, `api_logs_ws_test`), app (`subscription_refresh_test`, bin tests), transport, tunnel, `rules_test` — green.
- `cargo clippy --all-targets` in three configurations (`default`, `--no-default-features`, `--all-features`) with `-D warnings` — clean; `cargo doc` with `RUSTDOCFLAGS=-D warnings` — clean.
- `cargo fmt --all --check` — clean.
- `tiny` for `mipsel` and big-endian `mips` built with the same `openwrt-fork/ci/build.sh` and checked under `qemu-mipsel`/`qemu-mips`: `meow -v` → `0.32.0`, `meow -t` on the shipped OpenWrt config → `Configuration test passed`.
- Built `aarch64` tiny/lightweight/full (without and with mimalloc) and `armv7/tiny` passed `-v`, `-t` and a live `GET /version` smoke under qemu. The BPI-R4 config was not checked in this session (no router access).

## Sizes

Built locally with the same `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 profiles), stripped static binaries.

| binary | 0.31.3 | 0.32.0 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.77 | 7.83 | +0.8% |
| tiny armv7 | 9.00 | 9.17 | +1.9% |
| tiny mipsel | 10.84 | 11.04 | +1.8% |
| tiny mips | 10.37 | 10.51 | +1.3% |
| lightweight aarch64 | 8.82 | 8.95 | +1.5% |
| lightweight armv7 | 9.71 | 9.88 | +1.7% |
| lightweight mipsel | 11.69 | 11.89 | +1.7% |
| lightweight mips | 11.16 | 11.29 | +1.2% |
| full aarch64 | 12.58 | 12.71 | +1.0% |
| full armv7 | 14.57 | 14.71 | +1.0% |
| full mipsel | 18.20 | 18.39 | +1.1% |
| full mips | 16.22 | 16.48 | +1.6% |

Host bench and BPI-R4 memory were not rerun; the only local memory comparison is the qemu mimalloc check above.

### UPX packages

`meow-tiny-upx` (UPX 5.0.2) for overlay installs: aarch64 7.83 → 3.75 MB, armv7 9.17 → 3.78, mipsel 11.04 → 3.90, mips 10.51 → 3.65. Plain packages stay alongside: a packed ELF has no symbols, is unusable with `perf`/gdb, and some scanners flag it.
