## Исправления и изменения с owrt-v0.33.3-1

- **VLESS deferred-write:** усилен state machine `VlessConn` (`new_deferred` / `new_mux_deferred`): точная идентичность parked-буфера (gRPC `GunStream` / H2 `H2Stream`), сохранение хвоста при `Pending`, частичной записи и transient-ошибке, отмена writer-задачи не блокирует reader/flush (общий proxy-waker), `consumed_payload` исключает повторную отправку payload, `poll_shutdown` досылает parked-хвост и на non-stashing TCP/WS, vectored write проходит через deferred state machine, zero-capacity read — no-op, version mismatch «залипает». Это устраняет `grpc: write buffer changed after Pending`, зависания и потерю данных XHTTP/gRPC/VLESS.
- **Hysteria2 / QUIC:** отбрасываются усечённые и некорректные `UDP_GRO`-чтения, размер сегмента ограничен ≥1; исправлены half-open streams и двойной poll reader в quinn; закрытые UDP-сессии и orphaned stream readers переиспользуются/отменяются; память defragmenter и receive-window ограничены RAM-бюджетом; GSO/GRO работает без потерь сегментов.
- **DNS и FileStore:** graceful shutdown останавливает приём запросов, дренирует UDP/TCP/hook-задачи и освобождает сокеты; `Pool` и `FileStore` замораживаются атомарно, финальный snapshot пишется через уникальный temp + `fsync` + atomic rename + `fsync` каталога, ошибки сохраняют старый файл и `dirty=true` для повтора; debounce-ошибки повторяются с backoff, corrupt snapshot не перезаписывается read-only открытием; single-writer владение путём `fakeip-{v4,v6}.json` с захватом новой генерацией до retire старой при reload; shutdown удерживает `CONFIG_MUTATION` до teardown Tokio runtime. Размер persistent fake-IP store ограничен RAM-бюджетом, FIFO и загрузка/усечение hardening, IPv6 link-local scope-id и разбор IPv6 fragment SNI исправлены.
- **TUN / firewall:** безопасное владение и миграция fw4 include между instances/чужими файлами (неперезаписываемый unreadable include), корректные auto-redirect mark, DNS-фильтры и special IPv4 ranges, `dns.nftset`, отмена UDP flow tasks при вытеснении, TUN startup config сравнивается через DNS-нормализованный парсер; `PATCH` сохраняет effective routing mark и умеет снимать auto-redirect.
- **Kernel WireGuard:** исправлены routing mark rule, netlink panics/timeouts и table ids, выравнены дефолты/валидация парсера, отклоняются инвертированные диапазоны AmneziaWG.
- **TLS / transport:** rustls fail-closed при обязательном ECH без resolved config и при ошибке handshake до проверки сертификата; `skip-cert-verify` сохраняет certificate pin и signature checks; глобальные кэши connector/client-config ограничены; p256 decoy share переведён на ring, lock-файл очищен от yanked-записей; XHTTP stream-up прекращает drain upload-response при закрытии туннеля.
- **API / config / relay:** `PUT /configs` принимает raw YAML и поддерживает reload с пустым path; share-link subscription bodies принимаются как proxy-provider payloads; 404 совпадает с mihomo (`Resource not found`); 32-битные счётчики/activity-stamp исправлены (`u32→u64`, округление вверх), `read_packet_owned` отменяется при закрытии controller; ограничен internal HTTP response cap.
- **Upstream meow-rs:** влиты hardening-серии `#1240` (chained proxy/health), `#1241` (VLESS Vision/encryption/XUDP/listener/config) и `#1242` (WireGuard protocol/wgstack/proxy/listener).
- **OpenWrt-пакеты:** профили `full`/`full-be` сделаны надмножествами `tiny`/`lightweight`, симметричные conflicts пакетов, один UPX-вариант и один архив, корректное соответствие MIPS `full` → `full-be`, TPROXY UDP queue снижен до 256 KiB на flow, проверяются APK metadata и имена kernel WireGuard link.

## Ограничения

- **XHTTP packet-up:** закрытие upload half-close удерживает relay до 30-секундного `RELAY_HALF_CLOSE_LINGER` (у download GET нет EOS в протоколе). При высокой частоте packet-up на роутерах с 64–128 MB RSS растёт пропорционально числу живых соединений; это задокументированное поведение, не утечка.
- **Hysteria2:** после потери сервера cached QUIC session восстанавливается до ~30 s idle timeout + timeout запроса; это известное ограничение, не регрессия.
- **mimalloc:** остаётся opt-in и не включён в OpenWrt-профилях; используются musl mallocng с отключённым по умолчанию THP.
- **Физическое железо:** SoC/NSS/hardware-offload и guest PSS не проверялись; квалификация функциональная на QEMU/static release binaries.

## Проверено

- QEMU user matrix: 6 архитектур × 3 профиля — **684 PASS, 0 FAIL**; OpenWrt package lifecycle 24.10.5 / 25.12.6 — **30/30 ×2**, data-plane **25/25 ×2**, auto-redirect **11/11 ×2**, kernel WireGuard **13/13**, arch smoke **15/15 ×4**, ClashWrt **42 API + 52 fw**.
- Статическая RAM-матрица (12 запусков, 64–512 MiB): **12/12 PASS**, RSS 6.8–13.8 MB, OOM 0, FileStore flush на SIGTERM True.
- Финальный статический soak 70 минут на `meow-full-aarch64`: exit 0, TCP 184 322/122, UDP 94 142/73, DNS 204 079/0, reload 13/13; все ошибки в документированных restart/reload-окнах, `unexplained=0` в service-aware разборе (сырой строгий отчёт сохранён).
- Host checks: `cargo test --workspace --lib` — **4981 passed, 0 failed**, integration subset — **3214 passed, 0 failed**, clippy ×3, rustdoc, feature checks `tiny`/`lightweight`/`full`/`full-be`, `cargo audit` — **0 vulnerabilities**; big-endian MIPS `meow-dns --lib` — **430 passed, 0 failed, 1 ignored**.
- ABBA baseline/RC/HEAD: reload и steady RSS улучшились, размер бинарника −1.58% к baseline; allocator-сравнение system vs mimalloc подтвердило, что mimalloc хуже по RSS.

## From upstream meow-rs

- Merged `#1240` (chained-proxy security and health accounting), `#1241` (VLESS Vision/encryption/XUDP/listener/config hardening), and `#1242` (WireGuard protocol/wgstack/proxy/listener hardening).

## Fork fixes

- **VLESS deferred-write:** exact parked-buffer identity, partial-write tail preservation, writer-cancellation-safe shared wakers, shutdown replay, vectored writes, zero-capacity read no-op, sticky version mismatch; fixes gRPC/XHTTP `write buffer changed after Pending`, hangs and data loss.
- **Hysteria2 / QUIC:** drop truncated/invalid GRO reads and clamp split size; fix quinn half-open streams and reader double-poll; reap closed UDP sessions and cancel orphaned stream readers; bound defragmenter and receive-window memory; GSO/GRO splitting without segment loss.
- **DNS / FileStore:** bounded graceful shutdown/drain, atomic freeze of pools/stores, durable temp+fsync+rename+dir-fsync final snapshot with retry, corrupt-snapshot preservation, debounce backoff, single-writer path ownership with reload generation retirement, mutation lock held through runtime teardown; RAM-scaled fake-IP cap, bounded FIFO, scope-id and IPv6 fragment SNI fixes.
- **TUN, kernel WireGuard, TLS, API/config, OpenWrt packaging:** fw4 include ownership/migration, auto-redirect/DNS/nftset fixes, kernel-WG netlink/mark/validation fixes, rustls ECH/handshake fail-closed, pin/signature checks preserved under `skip-cert-verify`, bounded TLS caches, raw YAML `PUT /configs`, share-link subscriptions, upstream-compatible 404, 32-bit counter/stamp fixes, profile/package/UPX/APK metadata cleanup.

## Limitations

- **XHTTP packet-up:** half-close keeps the relay alive for the documented 30 s `RELAY_HALF_CLOSE_LINGER`; high packet-up churn on 64–128 MB routers grows RSS proportionally to live connections (documented behavior, not a leak).
- **Hysteria2:** cached QUIC sessions recover up to ~30 s idle timeout plus request timeout after server loss (known behavior, not a regression).
- **mimalloc:** opt-in only, not enabled in OpenWrt profiles (musl mallocng with THP disabled by default).
- **Hardware:** physical SoC/NSS/hardware-offload and guest PSS were not validated; qualification is functional on QEMU/static release binaries.

## Tested

- QEMU user matrix 6 architectures × 3 profiles: **684 PASS, 0 FAIL**; OpenWrt package lifecycle 24.10.5 / 25.12.6 **30/30 ×2**, data-plane **25/25 ×2**, auto-redirect **11/11 ×2**, kernel WireGuard **13/13**, arch smoke **15/15 ×4**, ClashWrt **42 API + 52 fw** checks.
- Static RAM matrix (12 runs, 64–512 MiB): **12/12 PASS**, RSS 6.8–13.8 MB, OOM 0, FileStore SIGTERM flush True.
- Final 70-minute static soak on `meow-full-aarch64`: exit 0, TCP 184 322/122, UDP 94 142/73, DNS 204 079/0, reload 13/13; all failures fell inside documented restart/reload windows, `unexplained=0` under service-aware classification (raw strict report retained).
- Host checks: workspace lib **4981 passed, 0 failed**, integration subset **3214 passed, 0 failed**, clippy ×3, rustdoc, feature checks, `cargo audit` **0 vulnerabilities**; big-endian MIPS DNS lib **430 passed, 0 failed, 1 ignored**.
- ABBA baseline/RC/HEAD: reload and steady RSS improved, binary size −1.58% vs baseline; system vs mimalloc comparison confirmed mimalloc has worse RSS.
