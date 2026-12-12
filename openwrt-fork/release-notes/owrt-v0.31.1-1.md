## Из апстрима meow-rs (88 коммитов, по v0.31.1)

- **VLESS-сервер** (`listeners: - type: vless`): XTLS Vision, REALITY-акцептор с зеркалированием хендшейка цели, XUDP/Mux.Cool, multi-user, фолбэк-лимиты. В роутерных профилях выключен (см. ниже).
- **MASQUE (Cloudflare WARP)**: `type: masque` — `cf-connect-ip` поверх HTTP/3 + QUIC DATAGRAM, внутренний smoltcp для TCP/UDP.
- **REALITY**: проверка ML-DSA-65 подписи в ServerHello (`reality-opts.mldsa65-verify`, share-link `pqv`), `reality-config.require-x25519mlkem768` для входящего, X25519MLKEM768 в `client-fingerprint: chrome/firefox/safari/ios/edge` по умолчанию, `kex` в debug-логе.
- **DNS**: `dns.respect-rules` (mihomo `DNSDialer`), `system`/`system://` nameserver'ы, обновление system hosts на ходу, DoH по HTTP/2, проверка IP-литералов в QUIC-DNS, `proxy-server-nameserver` как обязательный bootstrap для rule-routed DNS.
- **Провайдеры**: payload, который не YAML, читается как список share-link'ов (`ss://`, `vmess://`, `vless://`, `trojan://`, `hysteria2://`, `anytls://`); `override`-схема mihomo (`additional-prefix/suffix`, `udp`, `tfo`, `mptcp`, `skip-cert-verify`, `up/down`, `routing-mark`, …); `updatedAt`/mtime двигаются и на неизменном refresh.
- **Строгий допуск правил по умолчанию (breaking):** опущенный `strict` теперь = строгая проверка `rules:`/`sub-rules:`/`RULE-SET` (битые и неизвестные правила, пустые доменные payload'ы — ошибка загрузки). `strict: false` возвращает прежнее поведение. Это меняет поведение конфигов без явного ключа.
- **API**: `metadata.sniffHost` в `/connections`, HTTPS-контроллер (системные CA + Mozilla; `MEOW_HTTP_SYSTEM_CA=false` — только Mozilla), `--pin-routing-mark`, ужесточённый reload (`PUT /configs`), WebSocket-жизненный цикл, экранные метрики групп.
- **Протоколы/транспорты**: Trojan WebSocket, исправления Snell v3–v6, AnyTLS v1/v2 и логирование разрывов, `url-test` tolerance для `dialer-proxy`-фронтов, ECH-валидация в BoringSSL, сниффер TLS+HTTP на пересекающихся портах и ClientHello через несколько записей.
- **Память/CPU**: smoltcp-буферы на demand-paged VM, ограничение агрегатных WG-сокетов, ускорение горячих путей MASQUE/Vision/XUDP, разбиение монолитов `meow-config`/`meow-api`/`meow-app` на модули.

## Поведение форка (сохранено)

- **`tproxy-port` — настоящий mihomo TPROXY** (TCP + IPv4 UDP, правила деплоера), `redir-port` тоже на месте; upstream-режим управляемого REDIRECT не взят (meow-rs#901).
- **WireGuard по умолчанию — kernel-модуль** (`wireguard-kernel`, Linux, `amnezia-wg-option`). Userspace-клиент и WG-инбаунд апстрима в роутерные профили не входят; на big-endian их нет вовсе.
- **`full`**: добавлены новые BoringSSL-части апстрима — `listener-vless` и `masque`. **`full-be`** (big-endian MIPS) остался без BoringSSL: REALITY работает на rustls + встроенном ML-KEM, а `mldsa65-verify` в такой сборке отвергается на загрузке с внятной ошибкой (проверку подписи без BoringSSL не сделать — молча пропускать её нельзя).
- `mimalloc` — по-прежнему опция (`alloc-mimalloc`), не включается на musl/роутерах; `libmimalloc-sys` 0.1.49 собирается с фичей `v2` (vendored mimalloc 2.x, не 3.x).
- DNS-сервер отдаёт все адреса семейства (до 8 записей), GLOBAL в порядке mihomo.
- **Мёртвые узлы:** принята апстримная механика `UnavailableAdapter` с причиной (`build-gap` vs `invalid configuration`) вместо нашего `Compatible`-плейсхолдера: имя остаётся занятым, dial падает с текстом причины, `alive() == false`, `support_udp() == true` (UDP-guard). `strict`/`-t` для статических узлов теперь отвергают дефект сразу, как и апстрим.
- **safe_path остаётся лексическим** (mihomo `IsSafePath`): симлинки администратора (OpenWrt-обвязки с tmpfs) грузятся; апстримная проверка резолва симлинков не взята.
- **Hysteria2**: сохранены GSO/GRO-батчинг, параллельные QUIC-соединения (`connections`/`quic-connections`), переиспользуемый буфер кодирования и smol_str-адреса. Принят апстримный close-barrier UDP-сессий (одна задача на ассоциацию + очереди команд/пакетов): он закрывает зависшие регистрации при полном канале драйвера — цена в две задачи на UDP-ассоциацию, взамен без утечек и повторных «новых source port».
- **XHTTP**: наши `mode: stream-up` и `packet-up` (Xray-совместимые) остались; апстрим умеет только `stream-one`.
- `full-be` не содержит `api-tls`, `listener-anytls`, `listener-vless`, `restls`, `jls`, `dns-quic`, `masque` — MIPS big-endian собирается на rustls+quinn.
- **32-битные цели:** MASQUE/`meow-wgstack` используют `AtomicU32`-фолбэк (`DropCounter`), поэтому mipsel/armv7 `full` собираются; на big-endian REALITY CertificateVerify Ed25519 проверяется через `ring` (уже в графе rustls), без BoringSSL.
- Внутренние HTTPS-загрузки (провайдеры, подписки, geodata, UI) получили системные CA и в rustls-сборке (`rustls-native-certs`), как в BoringSSL-пути.

## Проверено

- `cargo check` для `full`, `lightweight`, `tiny` (host) и `full-be` через `MEOW_TLS_BACKEND=rustls` — чисто.
- `cargo test --workspace --lib` — 18/18 тестовых бинарей зелёные (включая meow-config 857, meow-proxy 1346, meow-api/app/dns/listener/tunnel/rules/transport).
- `cargo test --workspace --tests`: config (все 17 файлов), api (api_test 236), app (offline/persistence/launchd/config smoke) — зелёные.
- `cargo fmt --all --check` — чисто. `cargo clippy --workspace --all-targets` — только давние предупреждения про target-условные зависимости (`quinn`/`ml-kem`/`tokio-rustls`, `mimalloc` в workspace).
- VLESS-interop в Docker (`vless_interop_docker`, 4 reverse-кейса) падает и на чистом апстриме v0.31.1 в этом окружении — сверено отдельным worktree; это не регрессия слияния.
- `smux_singbox_integration` требует sing-box на PATH; с `MEOW_SMUX_E2E_ALLOW_SKIP=1` — громкий skip. Аналогично `kcptun_e2e` (`KCPTUN_SERVER_BIN`), `v2ray_plugin_integration` (`V2RAY_PLUGIN_BIN`) и `jls_e2e` (`JLS_SERVER_BIN`).

## Размеры и бенчи

- Размеры пакетов и замеры на BPI-R4 для 0.31.1 ещё не снимались (нужен OpenWrt SDK/плата). `full` подрос за счёт MASQUE и VLESS-инбаунда; `tiny`/`lightweight` не менялись фичами.

## From upstream meow-rs (88 commits, through v0.31.1)

- **VLESS server inbound** (`listeners: - type: vless`): XTLS Vision, a REALITY acceptor that mirrors the cover target's handshake, XUDP/Mux.Cool, multi-user, fallback limits. Not in the router profiles (see below).
- **MASQUE (Cloudflare WARP)**: `type: masque` — `cf-connect-ip` over HTTP/3 and QUIC DATAGRAM with an embedded smoltcp stack for TCP/UDP.
- **REALITY**: ML-DSA-65 signature verification in the ServerHello (`reality-opts.mldsa65-verify`, share-link `pqv`), inbound `reality-config.require-x25519mlkem768`, X25519MLKEM768 first in `client-fingerprint: chrome/firefox/safari/ios/edge`, negotiated `kex` at debug.
- **DNS**: `dns.respect-rules` (mihomo `DNSDialer`), `system`/`system://` nameservers, live system-hosts refresh, DoH over HTTP/2, IP-literal verification for QUIC DNS, `proxy-server-nameserver` as the mandatory bootstrap for rule-routed DNS.
- **Providers**: a non-YAML payload is retried as a share-link list (`ss://`, `vmess://`, `vless://`, `trojan://`, `hysteria2://`, `anytls://`); mihomo's `override` schema (`additional-prefix/suffix`, `udp`, `tfo`, `mptcp`, `skip-cert-verify`, `up/down`, `routing-mark`, …); `updatedAt`/cache mtime advance on an unchanged refresh.
- **Strict rule admission by default (breaking):** an omitted `strict` now means strict admission for `rules:`/`sub-rules:`/`RULE-SET` (malformed or unknown rules, empty domain payloads fail the load). `strict: false` restores the old lenient behaviour.
- **API**: `metadata.sniffHost` in `/connections`, HTTPS controller (system CAs plus Mozilla; `MEOW_HTTP_SYSTEM_CA=false` keeps Mozilla-only), `--pin-routing-mark`, hardened reload (`PUT /configs`), WebSocket lifecycle, group delay endpoints.
- **Protocols/transports**: Trojan WebSocket, Snell v3–v6 fixes, AnyTLS v1/v2 and quieter disconnect logs, `url-test` tolerance for `dialer-proxy` front hops, BoringSSL ECH validation, TLS-over-HTTP sniffing on overlapping ports and ClientHellos spanning TLS records.
- **Memory/CPU**: demand-paged smoltcp buffers, aggregate WireGuard socket caps, faster MASQUE/Vision/XUDP hot paths, `meow-config`/`meow-api`/`meow-app` monoliths split into modules.

## Fork behaviour (kept)

- **`tproxy-port` is mihomo's real TPROXY** (TCP + IPv4 UDP, deployer-owned rules) and `redir-port` stays; upstream's managed-REDIRECT mode is still not taken (meow-rs#901).
- **WireGuard defaults to the kernel module** (`wireguard-kernel`, Linux, `amnezia-wg-option`). Upstream's userspace client and WG inbound stay out of the router profiles, and big-endian has neither.
- **`full`** now carries upstream's new BoringSSL pieces — `listener-vless` and `masque`. **`full-be`** (big-endian MIPS) stays BoringSSL-free: REALITY runs on rustls plus the in-tree ML-KEM, and `mldsa65-verify` is rejected at load with a clear error (skipping the signature check silently would be wrong).
- `mimalloc` stays opt-in (`alloc-mimalloc`), never on musl/router builds; `libmimalloc-sys` 0.1.49 builds with the `v2` feature (vendored mimalloc 2.x, not 3.x).
- The DNS server still returns every address of the family (up to 8 records) and keeps mihomo's GLOBAL order.
- **Dead nodes:** upstream's `UnavailableAdapter` with a cause (`build-gap` vs `invalid configuration`) replaces the fork's `Compatible` placeholder: the name stays bound, a dial fails naming the reason, `alive() == false`, `support_udp() == true` (UDP guard). `strict`/`-t` now reject a defective static node eagerly, as upstream does.
- **safe_path stays lexical** (mihomo `IsSafePath`): administrator symlinks (OpenWrt front-ends on tmpfs) load; upstream's symlink-resolution check is not taken.
- **Hysteria2**: GSO/GRO batching, parallel QUIC connections (`connections`/`quic-connections`), the reused encode buffer and smol_str addresses stay. Upstream's UDP close barrier is adopted (one task per association plus command/packet queues): it closes registrations stuck behind a full driver mailbox — two tasks per UDP association, in exchange for no leaks and no "new source port mid-flow".
- **XHTTP**: the fork's `mode: stream-up` and `packet-up` (Xray-compatible) stay; upstream implements only `stream-one`.
- `full-be` carries no `api-tls`, `listener-anytls`, `listener-vless`, `restls`, `jls`, `dns-quic` or `masque` — big-endian MIPS builds on rustls + quinn.
- **32-bit targets:** MASQUE/`meow-wgstack` fall back to `AtomicU32` (`DropCounter`), so mipsel/armv7 `full` builds; on big-endian, the REALITY CertificateVerify Ed25519 check runs through `ring` (already in the rustls graph) without BoringSSL.
- Internal HTTPS downloads (providers, subscriptions, geodata, UI) trust system CAs in the rustls build too (`rustls-native-certs`), matching the BoringSSL path.

## Tested

- `cargo check` for `full`, `lightweight`, `tiny` (host) and `full-be` via `MEOW_TLS_BACKEND=rustls` — clean.
- `cargo test --workspace --lib` — 18/18 test binaries green (meow-config 857, meow-proxy 1346, plus meow-api/app/dns/listener/tunnel/rules/transport).
- `cargo test --workspace --tests`: config (all 17 files), api (api_test 236), app (offline/persistence/launchd/config smoke) — green.
- `cargo fmt --all --check` — clean. `cargo clippy --workspace --all-targets` — only the long-standing target-conditional dependency warnings (`quinn`/`ml-kem`/`tokio-rustls`, the workspace `mimalloc` entry).
- The Docker VLESS interop (`vless_interop_docker`, 4 reverse cases) fails identically on pristine upstream v0.31.1 in this environment — verified in a separate worktree; not a merge regression.
- `smux_singbox_integration` needs sing-box on PATH; `MEOW_SMUX_E2E_ALLOW_SKIP=1` turns it into a loud skip. Same for `kcptun_e2e` (`KCPTUN_SERVER_BIN`), `v2ray_plugin_integration` (`V2RAY_PLUGIN_BIN`) and `jls_e2e` (`JLS_SERVER_BIN`).

## Sizes and benchmarks

- Package sizes and BPI-R4 numbers for 0.31.1 are not measured yet (OpenWrt SDK/board needed). `full` grew with MASQUE and the VLESS inbound; `tiny`/`lightweight` feature sets are unchanged.
