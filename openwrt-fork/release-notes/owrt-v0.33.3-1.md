## Из апстрима meow-rs (v0.33.0–v0.33.3)

- **WireGuard:** DNS внутри туннеля для `type: wireguard` outbound (UDP/TCP/DoT/DoH/DoQ и bootstrap); восстановление endpoint после сна/смены интерфейса/DDNS; понижены уровни логов истечения сессий.
- **Безопасность:** `allow-inbound-loopback`, `disallow-inbound-private` и per-listener `disallow-private`, ACL клиентов (`client-allowed-ips` / `client-disallowed-ips`), `subscriptions[].prepend-rules`, карантин SIP003-плагинов у HTTP-провайдеров, запрет неавторизованному не-loopback `external-controller`, более безопасный дефолтный OpenWrt-конфиг; `maxminddb` 0.31 (RUSTSEC-2026-0712).
- **API/UI:** `POST /upgrade/ui` с атомарной заменой и откатом; новый встроенный `/ui/`; `POST /rules/append` с `position` (`before-match` / `top` / `bottom`).
- **Поведение и исправления:** `health-check.lazy` у провайдеров, системный DNS вместо `8.8.8.8` при выключенном `dns`, `chain-health` и `dialer-proxy`, ограничение reverse-DNS snooping прозрачными инбаундами, REALITY `require-x25519mlkem768`, TUN fresh SYN в `TIME_WAIT`, AnyTLS session-pool опции и дефолты, headless `logbook`/`traffic-ledger` выключены по умолчанию, меньше WARN-шума в логах, OpenWrt `apk-tools` через подписанный APKINDEX.

## Исправления форка

- **VLESS gRPC / XHTTP:** нода показывалась доступной, но реальный трафик не шёл (`grpc: write buffer changed after Pending`). `VlessConn` откладывал VLESS-заголовок до первой записи; при `Pending` в h2/gRPC параллельный `poll_read` пытался дослать один заголовок вместо сохранённой пары «заголовок + payload». Теперь чтение/flush ждут retry той же записи, shutdown отдаёт сохранённую запись транспорту.
- **Hysteria2:** периодические зависания/таймауты из-за `UDP_GRO`. Основной `select` читал через `recv_from`, который отдаёт склеенный GRO-пакет без размера сегмента; quiche получал его как один огромный datagram и терял все сегменты после первого. Основной приём переведён на `recvmsg` с `UDP_GRO` и разбиением по размеру сегмента, как в drain-проходе.

## Поведение форка (сохранено)

- **`tproxy-port` — настоящий mihomo TPROXY**, `redir-port` на месте; kernel WireGuard по умолчанию; `full-be` без BoringSSL; `safe_path` лексический; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO и параллельные QUIC-соединения; `mimalloc` opt-in; релизные профили без `external-ui-download`.
- 32-битные цели (MIPS32) на `meow_common::atomic` и `ActiveStamp` сохранены.

## Проверено

- `cargo check` для `tiny`, `lightweight`, `full`, `full-be` (`MEOW_TLS_BACKEND=rustls`) — чисто.
- `cargo test --workspace --lib` — 18/18 тестовых бинарей зелёные; интеграционные config/api/app и wireguard-тесты зелёные; `cargo clippy --all-targets` и `cargo fmt --all --check` — чисто.
- Live через SSH-туннель на узел провайдера: gRPC/XHTTP/TCP Reality отдают `204`; TCP Reality — 30 MB за 1.34 с (~22.5 MB/s), медленный поток 5 MB @ 250 KB/s за 20 с, 4 параллельных 5 MB — все `200`; Hysteria2 HTTPS relay 15/15, unified-delay health-check 15/15.
- Размеры всех 12 сборок в этой сессии не перемерялись; их соберёт и приложит к релизу GitHub Actions.

## From upstream meow-rs (v0.33.0–v0.33.3)

- **WireGuard:** per-node in-tunnel DNS for WireGuard outbounds (UDP/TCP/DoT/DoH/DoQ and bootstrap); automatic endpoint recovery after sleep/interface change/DDNS; lower log levels for session expiry.
- **Security:** `allow-inbound-loopback`, `disallow-inbound-private` and per-listener `disallow-private`, per-listener client ACLs (`client-allowed-ips` / `client-disallowed-ips`), `subscriptions[].prepend-rules`, SIP003 plugin quarantine for HTTP providers, unauthenticated non-loopback controller rejection, safer default OpenWrt config; `maxminddb` 0.31 (RUSTSEC-2026-0712).
- **API/UI:** `POST /upgrade/ui` with atomic replace and rollback; modernized built-in `/ui/`; `POST /rules/append` `position` (`before-match` / `top` / `bottom`).
- **Behavior and fixes:** lazy proxy-provider health checks, system DNS fallback when `dns` is disabled, `chain-health` and `dialer-proxy` fixes, DNS reverse-lookup snooping scoped to transparent inbounds, REALITY `require-x25519mlkem768` hardening, TUN fresh SYN in `TIME_WAIT`, AnyTLS session-pool options and defaults, headless `logbook`/`traffic-ledger` off by default, less WARN log noise, verified OpenWrt `apk-tools` bootstrap via signed APKINDEX.

## Fork fixes

- **VLESS gRPC / XHTTP:** nodes showed as alive but relayed no traffic (`grpc: write buffer changed after Pending`). `VlessConn` deferred the request header to the first payload write; when that write parked in h2/gRPC, a concurrent `poll_read` sent the bare header instead of the stashed header+payload. Reads/flushes now wait for the retry and shutdown lets the transport flush its stash.
- **Hysteria2:** random stalls/timeouts from `UDP_GRO`. The main `select` used `recv_from`, which returns a whole coalesced GRO run without segment size; quiche saw it as one oversized datagram and dropped every segment after the first. The awaited receive now uses `recvmsg` with the `UDP_GRO` cmsg and splits the run by segment size, matching the drain pass.

## Fork behavior (kept)

- **`tproxy-port` is mihomo's real TPROXY**, `redir-port` stays; kernel WireGuard default; `full-be` without BoringSSL; lexical `safe_path`; XHTTP `stream-up`/`packet-up`; hy2 GSO/GRO and parallel QUIC connections; `mimalloc` opt-in; release profiles without `external-ui-download`.
- 32-bit targets (MIPS32) stay on `meow_common::atomic` and `ActiveStamp`.

## Tested

- `cargo check` for `tiny`, `lightweight`, `full`, `full-be` (`MEOW_TLS_BACKEND=rustls`) — clean.
- `cargo test --workspace --lib` — 18/18 test binaries green; config/api/app integration and wireguard suites green; `cargo clippy --all-targets` and `cargo fmt --all --check` — clean.
- Live through an SSH tunnel to the provider node: gRPC/XHTTP/TCP Reality return `204`; TCP Reality — 30 MB in 1.34 s (~22.5 MB/s), a 20 s throttled 5 MB stream, four parallel 5 MB downloads all `200`; Hysteria2 HTTPS relay 15/15, unified-delay health check 15/15.
- All 12 build sizes were not remeasured in this session; GitHub Actions builds and attaches them to the release.
