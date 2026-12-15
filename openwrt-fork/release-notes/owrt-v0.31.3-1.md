## Из апстрима meow-rs (v0.31.3)

- **Сохранение конфига не теряет правки на диске.** `POST /api/config/save` и автосохранение подписок сверяют SHA-256 baseline и делают field-level three-way merge: ручные правки `config.yaml` (например, `listeners:` из OpenWrt) остаются. Неустановленные `Option`-ключи опускаются, а не пишутся как `: null`; в `luci-app-meow` нормализуются старые `listeners: null`.
- **lwIP TUN.** Перезапуск листенера освобождает старые TCP-соединения, чтобы новые могли занять те же адреса и порты. Очередь UDP-ответов больше не теряется, когда TCP-вывод временно не оставляет слотов на целый ответ, а egress-канал закрывается до сигнала `core_done` при остановке.

## Поведение форка (сохранено)

- **`tproxy-port` — настоящий mihomo TPROXY**, `redir-port` на месте; kernel WireGuard по умолчанию; `full-be` без BoringSSL; `safe_path` лексический; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO и параллельные QUIC-соединения — без изменений.
- В `RawTun` остаётся типизированный `auto_redirect: Option<bool>` и поля auto-redirect форка (в апстриме на их месте JSON-заглушка). На все fork-only `Option` добавлен `skip_serializing_if`, чтобы новое сохранение конфига не писало `null` для незаданных ключей.
- 32-битные цели (MIPS32): счётчики/метки релея на `meow_common::atomic` из 0.31.2 сохранены.

## Проверено

- `cargo check` для `full`, `lightweight`, `tiny` (host) и `full-be` через `MEOW_TLS_BACKEND=rustls` — чисто.
- `cargo test --workspace --lib` — 18/18 тестовых бинарей зелёные.
- Интеграционные наборы config (включая `config_persistence_test`), api, app, transport, tunnel — зелёные.
- `cargo clippy --all-targets` в трёх конфигурациях (`default`, `--no-default-features`, `--all-features`) с `-D warnings` — чисто; `cargo doc` с `RUSTDOCFLAGS=-D warnings` — чисто.
- `cargo fmt --all --check` — чисто.
- `tiny` для mipsel и mips (big-endian) собран тем же `openwrt-fork/ci/build.sh`.
- Live-конфиг на BPI-R4 проверен новым бинарником через `meow -t` — `Configuration test passed`.

## Размеры

Собрано локально тем же `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 профиля), stripped static binaries.

| бинарник | 0.31.2 | 0.31.3 | Δ |
|---|---:|---:|---:|
| бинарник | 0.31.2 | 0.31.3 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.70 | 7.77 | +0.9% |
| tiny armv7 | 8.97 | 9.00 | +0.4% |
| tiny mipsel | 10.84 | 10.84 | +0.0% |
| tiny mips | 10.31 | 10.37 | +0.6% |
| lightweight aarch64 | 8.82 | 8.82 | +0.0% |
| lightweight armv7 | 9.67 | 9.71 | +0.4% |
| lightweight mipsel | 11.63 | 11.69 | +0.6% |
| lightweight mips | 11.10 | 11.16 | +0.6% |
| full aarch64 | 12.58 | 12.58 | +0.0% |
| full armv7 | 14.53 | 14.57 | +0.2% |
| full mipsel | 18.13 | 18.20 | +0.4% |
| full mips | 16.16 | 16.22 | +0.4% |

Host-бенч и замеры памяти не перезапускались: 0.31.3 — исправления сохранения конфига и lwIP TUN, профили памяти и горячие пути не менялись.

### UPX-пакеты

`meow-tiny-upx` (UPX 5.0.2) для overlay-установки, как и раньше; обычные пакеты остаются рядом.

## From upstream meow-rs (v0.31.3)

- **Config saves keep out-of-band disk edits.** `POST /api/config/save` and subscription auto-saves check a SHA-256 baseline and run a field-level three-way merge, so manual `config.yaml` edits (such as OpenWrt `listeners:` entries) survive. Unset `Option` keys are omitted instead of written as `: null`; `luci-app-meow` normalizes legacy `listeners: null`.
- **lwIP TUN.** Restarting the listener retires old TCP connections so new ones can reuse the same addresses and ports. Queued UDP replies are kept when TCP output temporarily leaves too few slots for a complete reply, and the egress channel closes before `core_done` on teardown.

## Fork behaviour (kept)

- **`tproxy-port` is mihomo's real TPROXY**, `redir-port` stays; kernel WireGuard default; `full-be` without BoringSSL; lexical `safe_path`; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO and parallel QUIC connections — unchanged.
- `RawTun` keeps the fork's typed `auto_redirect: Option<bool>` and auto-redirect fields (upstream's JSON placeholder is dropped). Every fork-only `Option` gets `skip_serializing_if` so the new config save omits unset keys instead of writing `null`.
- 32-bit targets (MIPS32) keep the 0.31.2 relay counters/stamps on `meow_common::atomic`.

## Tested

- `cargo check` for `full`, `lightweight`, `tiny` (host) and `full-be` via `MEOW_TLS_BACKEND=rustls` — clean.
- `cargo test --workspace --lib` — 18/18 test binaries green.
- Integration suites config (including `config_persistence_test`), api, app, transport, tunnel — green.
- `cargo clippy --all-targets` in three configurations (`default`, `--no-default-features`, `--all-features`) with `-D warnings` — clean; `cargo doc` with `RUSTDOCFLAGS=-D warnings` — clean.
- `cargo fmt --all --check` — clean.
- `tiny` for mipsel and big-endian mips built with the same `openwrt-fork/ci/build.sh`.
- The BPI-R4 live config was checked with the new binary via `meow -t` — `Configuration test passed`.

## Sizes

Built locally with the same `openwrt-fork/ci/build.sh` (aarch64 / armv7 / mipsel / mips × 3 profiles), stripped static binaries.

| binary | 0.31.2 | 0.31.3 | Δ |
|---|---:|---:|---:|
| binary | 0.31.2 | 0.31.3 | Δ |
|---|---:|---:|---:|
| tiny aarch64 | 7.70 | 7.77 | +0.9% |
| tiny armv7 | 8.97 | 9.00 | +0.4% |
| tiny mipsel | 10.84 | 10.84 | +0.0% |
| tiny mips | 10.31 | 10.37 | +0.6% |
| lightweight aarch64 | 8.82 | 8.82 | +0.0% |
| lightweight armv7 | 9.67 | 9.71 | +0.4% |
| lightweight mipsel | 11.63 | 11.69 | +0.6% |
| lightweight mips | 11.10 | 11.16 | +0.6% |
| full aarch64 | 12.58 | 12.58 | +0.0% |
| full armv7 | 14.53 | 14.57 | +0.2% |
| full mipsel | 18.13 | 18.20 | +0.4% |
| full mips | 16.16 | 16.22 | +0.4% |

Host bench and memory measurements were not rerun: 0.31.3 fixes config saving and the lwIP TUN stack; memory profiles and hot paths are unchanged.

### UPX packages

`meow-tiny-upx` (UPX 5.0.2) for overlay installs, as before; plain packages stay alongside.
