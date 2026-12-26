## Исправления и изменения с owrt-v0.33.3-2

- **VLESS deferred-write:** перенесена финальная upstream-реализация `#1253` (review-фиксы и maintainer follow-up): guarded inner writes, bounded read-driven parked writes, `wake_all_except`, ленивые waiter'ы, отсутствие двойного flush; покрыты scalar/vectored prefix-ретраи, 8+ `IoSlice`, пробуждение читателя после завершения header-only и shutdown без повторного flush. Это заменяет раннюю локальную реализацию в форке.
- **DNS / FileStore:** перенесена финальная upstream-реализация `#1254`: `PathState` с shared `persist_lock` и стабильной нормализацией пути до создания каталогов, загрузка snapshot под lock, superseded pool остаётся читаемым в памяти без записи на диск, отдельный учёт UDP query/hook задач с ожиданием и отдельный TCP listener helper, shutdown fence для resolver/DNS publish, `PUT /configs` и subscription refresh, bounded 5-s ожидание `CONFIG_MUTATION` и `spawn_blocking` финального persist. Сохранены форковые RAM-scaled cap/FIFO fake-IP и лимит local-hook задач.
- **Портативность тестов:** добавлен `crates/meow-dns/build.rs` и точный поиск `CARGO_TARGET_<TRIPLE>_RUNNER` с пробросом argv в EMFILE-тесте (`#1255`); остальные 32-bit/big-endian проверки уже были в форке.
- **Аллокатор:** на glibc `malloc_trim` остаётся активным и без `alloc-mimalloc` (`#1257`, частично). OpenWrt-профили по-прежнему используют системный musl allocator; mimalloc остаётся opt-in.
- **Upstream meow-rs:** все пять PR смержены в upstream: `#1253`, `#1254`, `#1255`, `#1256`, `#1257`. В форк перенесены реализации `#1253`/`#1254`/`#1255` и glibc-фикс из `#1257`; `tproxy-port` в форке сохраняет собственную mihomo-семантику (включая UDP), upstream `#1256` TCP-only не берём.

## Ограничения

- **XHTTP packet-up:** закрытие upload half-close удерживает relay до 30-секундного `RELAY_HALF_CLOSE_LINGER` (у download GET нет EOS в протоколе). При высокой частоте packet-up на роутерах с 64–128 MB RSS растёт пропорционально числу живых соединений; это задокументированное поведение, не утечка.
- **Hysteria2:** после потери сервера cached QUIC session восстанавливается до ~30 s idle timeout + timeout запроса; это известное ограничение, не регрессия.
- **mimalloc:** остаётся opt-in и не включён в OpenWrt-профилях; используются musl mallocng с отключённым по умолчанию THP.
- **Физическое железо:** SoC/NSS/hardware-offload и guest PSS не проверялись; квалификация функциональная на QEMU/static release binaries.

## Проверено

- Host checks: `cargo test --workspace --lib` — **4989 passed, 0 failed, 6 ignored**; targeted `meow-dns` 432 passed, `meow-config` dns 193 passed, `meow-proxy` vless 174 passed, `meow-api` 58 passed, `subscription_refresh_test` 10 passed.
- `cargo clippy -p meow-dns -p meow-api -p meow-config -p meow-proxy -p meow-app --all-targets -- -D warnings` — без предупреждений по коду; `cargo fmt --all --check` — чисто.
- Release workflow `openwrt` собирает и публикует 6 архитектур × 3 профиля (`tiny`/`lightweight`/`full`) с пакетами `.ipk`/`.apk` и UPX-вариантом для `tiny`.

## From upstream meow-rs

- `#1253` (VLESS deferred-write state machine, review fixes and maintainer follow-up), `#1254` (DNS graceful shutdown and durable fake-IP persistence, review fixes and maintainer follow-up), `#1255` (big-endian/32-bit test portability), `#1256` (Linux tproxy-port real TPROXY), `#1257` (OpenWrt system allocator).

## Fork fixes

- **VLESS deferred-write:** upstream final state machine replaces the earlier fork patch.
- **DNS / FileStore:** upstream final shutdown/ownership/persistence code replaces the earlier fork patch; fork-specific fake-IP mapping caps, FIFO eviction and bounded local-hook concurrency are preserved.
- **Test portability:** exact target-runner lookup with argv forwarding; `meow-dns` build script emits the target triple.
- **Allocator:** glibc `malloc_trim` retained without `alloc-mimalloc`; fork allocator policy unchanged.

## Limitations

- **XHTTP packet-up:** half-close keeps the relay alive for the documented 30 s `RELAY_HALF_CLOSE_LINGER`; high packet-up churn on 64–128 MB routers grows RSS proportionally to live connections (documented behavior, not a leak).
- **Hysteria2:** cached QUIC sessions recover up to ~30 s idle timeout plus request timeout after server loss (known behavior, not a regression).
- **mimalloc:** opt-in only, not enabled in OpenWrt profiles (musl mallocng with THP disabled by default).
- **Hardware:** physical SoC/NSS/hardware-offload and guest PSS were not validated; qualification is functional on QEMU/static release binaries.

## Tested

- Host checks: workspace lib **4989 passed, 0 failed, 6 ignored**; targeted DNS **432 passed**, config DNS **193 passed**, VLESS **174 passed**, API **58 passed**, subscription refresh **10 passed**.
- Clippy on affected crates (`-D warnings`) clean of code warnings; `cargo fmt --all --check` clean.
- Release workflow builds and publishes 6 architectures × 3 profiles (`tiny`/`lightweight`/`full`) with `.ipk`/`.apk` packages and the `tiny` UPX variant.
