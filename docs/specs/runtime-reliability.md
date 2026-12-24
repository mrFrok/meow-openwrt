# Runtime reliability: VLESS deferred writes, Fake-IP shutdown and reload expectations

Status: Implemented (2026-12-24)
Owner: engineering
Scope: `meow-proxy` VLESS, `meow-dns` FileStore/DnsServer, `meow-app` shutdown, `meow-api` reload path.

## VLESS deferred request write

`VlessConn::new_deferred` / `new_mux_deferred` defer the request header until
the first write so plain TCP coalesces header + first payload and Vision can
pad the header inside the first record. The connection must preserve these
invariants across `Poll::Pending`, cancellation and half-close:

- A parked **bare header** (`header_only_pending`) is replayed verbatim before
  a later payload write; coalescing then would replace a stashing transport's
  exact stashed buffer (gRPC `GunStream`, H2 `H2Stream` reject changed
  buffers).
- A parked **header + payload** write (`header_write_pending`,
  `pending_coalesced`, `pending_payload`) is replayed with the exact coalesced
  bytes. Partial `Ready(Ok(n))` writes slice the remaining tail instead of
  dropping it; an error/`WriteZero` preserves the tail for a retry. A
  same-buffer retry receives credit for all payload bytes already accepted
  (including bytes a concurrent read/flush delivered); a different buffer after
  cancellation replays the parked frame to completion before writing the new
  payload, instead of tripping the stashing transport's `InvalidInput`.
- Concurrent read/flush/shutdown tasks drive a parked header+payload write
  through the shared proxy waker (`HeaderWaiters`) instead of spinning or
  waiting for a cancelled writer. A payload delivered by a non-writer is
  recorded in `consumed_payload`, so a late same-buffer writer retry returns
  the correct count without sending duplicate bytes. Every `inner.poll_flush` /
  `inner.poll_write` / final `poll_shutdown` in the deferred path uses the
  shared proxy waker, preventing one task's waker from overwriting another's.
- `poll_shutdown` replays all parked bytes to completion even on non-stashing
  inner streams (plain TCP/WS), including partial writes and transient write
  errors, before flush and socket shutdown. A second shutdown is a no-op once
  the pending data is drained.
- `poll_write_vectored` routes through the deferred state machine whenever a
  header or parked write is pending (including after partial shutdown drain),
  preserving tail ordering before new vectored data.
- `poll_read` with a zero-capacity `ReadBuf` returns `Ready(Ok(()))` without
  touching the deferred header or response bytes.
- Response-header consumption stays cancel-safe (position/addon progress
  survives `Pending`), and a fast-path response version mismatch latches
  `response_pos = 2` so subsequent polls report the same error.

Deterministic tests live in `crates/meow-proxy/src/vless/conn.rs`
(`deferred_pending_write_*`, `cancelled_pending_write_*`,
`partial_parked_write_then_different_buffer_*`,
`shutdown_error_preserves_parked_tail_*`,
`vectored_write_after_partial_shutdown_*`, `deferred_header_only_*`,
`deferred_pending_shutdown_*`, `deferred_pending_write_after_cancel_*`,
`zero_capacity_read_*`, `fast_path_version_mismatch_*`).

## Fake-IP FileStore graceful shutdown

Shutdown order is intentional and serialized with runtime configuration
mutations (`meow_api::routes::CONFIG_MUTATION`):

1. Stop accepting new DNS queries: `BoundDnsServer` stop channel stops the UDP
   receive loop and TCP accept loop; idle TCP clients are closed.
2. Drain already-accepted DNS work: UDP query tasks, local hook blocking tasks
   and TCP clients are tracked in `JoinSet`s and drained up to a bounded
   deadline; remaining async work is aborted before shutdown returns. UDP and
   TCP sockets are released when the server task completes.
3. Freeze persistence: `Resolver::shutdown_fake_ip` takes each `Pool` mutex
   and each `FileStore` lifecycle write lock (`closed = true`). The pool freeze
   is atomic with allocation (`del_by_ip`/`put`/`put_state` can no longer be
   split by shutdown); existing mappings remain readable, while a lookup for an
   unmapped host returns `None`/NODATA instead of creating an unpersisted
   mapping. In-flight mutations finish before the lock is acquired.
4. Persist the final snapshot: the background debounce task is aborted and any
   in-flight persist is awaited through `persist_lock`; dirty state is
   serialized and written to a unique sibling temp file, `fsync`ed, atomically
   renamed over the target, then the parent directory is `fsync`ed.
5. Release resources: `Drop` is idempotent, retries a previously failed final
   persist, and always drops the debounce task handle.

Single-writer ownership: every `fakeip-{v4,v6}.json` path has one active
`FileStore` generation. Candidate configs open stores unclaimed; the path is
claimed when the resolver generation is installed (`run()` startup or
`install_resolver_everywhere`) or on first mutation. On a reload that changes
the fake-IP range/store path, the incoming generation claims its path before
the old generation is retired (`retire_replaced_fake_ip`); the old store's
debounce task/`Drop` cannot overwrite the new snapshot. A rejected candidate
never claims ownership from the live generation.

Error handling:

- Write, file fsync, rename, or directory fsync failure returns an error;
  shutdown logs `errors` and `FileStore` keeps `dirty = true` so a later
  shutdown/Drop retries.
- A failed write/rename never deletes the old target snapshot; the temp file
  is removed. `fsync` on a directory returning `EINVAL`/`ENOTSUP` (e.g. some
  pseudo filesystems) is treated as unsupported; real I/O errors propagate.
- Debounce write failures retry after a bounded backoff instead of clearing
  the dirty flag.
- Corrupt snapshots warn and start from an empty state; a read-only open does
  not overwrite the corrupt file. A later mutation atomically replaces it.

Tests: `crates/meow-dns/src/fakeip.rs` shutdown/freeze/failure/corrupt/race/
ownership tests, `crates/meow-config/src/dns_parser.rs`
`fakeip_reload_range_change_old_generation_cannot_overwrite_new_snapshot`, and
`crates/meow-dns/src/server_admission_tests.rs`
`graceful_stop_releases_sockets_and_drains_idle_tcp_clients`.

## Hysteria2 UDP_GRO review (commit `4230c9a6`)

`recvmsg_gro` treats `MSG_TRUNC`/`MSG_CTRUNC`, `n > buf.len()`, and a
`UDP_GRO` control message with a non-positive/invalid segment size as an
untrustworthy aggregate: it returns an empty successful receive (`n = 0`) and
does not pass the cut payload to quiche, letting QUIC retransmit. Valid GRO
runs are split with `gro_chunk_len`, clamped to at least 1, so a zero segment
cannot panic `chunks_mut`; plain datagrams without a GRO cmsg stay one packet.
Loopback runtime tests cover kernel GSO->GRO splitting, plain datagrams,
truncation drop and socket usability after a drop.

Interaction with the merged upstream PRs `#1240`, `#1241`, `#1242` is clean:
the merge did not change `crates/meow-proxy/src/hysteria2/driver.rs` or
`udp_io.rs`, and the VLESS/WireGuard/chained-proxy changes do not touch the
GRO receive path. Further upstream PRs are not auto-merged; re-review any
hysteria2 change against the fork's GRO/truncation guards before merging.

## XHTTP and cold config reload expectations

`PUT /configs` is a cold reload: the route table is published atomically and
tracked TCP flows are cancelled immediately (see
[api-config-reload.md](api-config-reload.md)). This includes active VLESS
connections carrying XHTTP `stream-one`, `stream-up` and `packet-up` tunnels.
An in-flight transfer can therefore see an EOF/reset at the reload boundary;
that is expected cancellation, not a transport corruption bug. New connections
after publication use the new rules/proxies and succeed.

Validation reports separate:

- errors inside an intentional server-restart window (including the restarted
  service's recovery: Hysteria2 cached QUIC sessions detect a dead server only
  after the 30 s idle timeout, and in-flight nettool requests can report up to
  their 25 s timeout; xray recovery is immediate),
- errors inside a cold-reload cancellation window (including in-flight request
  timeouts up to 25 s after the boundary),
- all remaining **unexplained** errors, which fail the soak verdict.

The final static aarch64 soak's raw strict-3 s report classified 138 Hysteria2
restart-recovery failures as unexplained; reanalysis with the service-aware
recovery bounds accounts for all 195 failures as 192 restart-window + 3
reload-window and 0 unexplained (both raw and reclassified reports are kept in
the validation archive).

Concurrent reloads and shutdown serialize on `CONFIG_MUTATION`; shutdown takes
the standalone DNS server handle out of the shared slot and drains it before
freezing fake-IP persistence, and keeps the mutation guard through Tokio
runtime teardown so a queued reload/save cannot resume after the final persist.
Invalid configs return 400 without cancelling the active routing; reloading
the unchanged config is idempotent.

## RSS investigation: XHTTP packet-up half-close linger vs allocator

The native soak binary that showed RSS 68→345 MiB was an x86_64 dynamically
linked glibc PIE with the default `full` feature set: `alloc-mimalloc` and
`dhat-heap` are opt-in and were not compiled in, so Rust `System`, BoringSSL
and quiche all used glibc malloc. OpenWrt `tiny`/`lightweight`/`full`/`full-be`
static musl packages likewise do not enable `alloc-mimalloc`; their Rust and C
allocations use musl mallocng.

Isolated 25–36 s native runs of the same binary, one workload at a time,
showed:

| workload | RSS (last sample) | open sockets (last sample) |
|---|---:|---:|
| DIRECT TCP churn | 24.4 MiB | 7 |
| gRPC TCP churn | 38.1 MiB | 56 |
| XHTTP stream-up | 40.2 MiB | 56 |
| Hysteria2 TCP | 28.1 MiB | 11 |
| DIRECT UDP | 22.4 MiB | 7 |
| Hysteria2 UDP | 24.7 MiB | 11 |
| DNS fake-IP only | 20.1 MiB | 7 |
| **XHTTP packet-up** | **174.0 MiB** | **1251** |

The packet-up transport had one leaked socket per completed test. Packet-up
has separate upload POST requests and one long-lived download GET; after the
inbound client closes, the upload pipe closes (half-close) while the download
GET has no end-of-stream marker in the protocol. The relay's documented
`RELAY_HALF_CLOSE_LINGER` (30 s) therefore keeps the relay future alive for
30 s; directions that relayed at least 32 KiB have upgraded to owned 64 KiB
scratch buffers (a direction's shorter traffic stays on its 4 KiB borrowed
buffer), so a lingering connection pins up to two 64 KiB buffers plus its
future/connection overhead. At the soak churn rate (~35 packet-up
connections/s in isolation, ~1/5 of mixed churn) this pins approximately
`rate × 30 s` connections; the 1251 open sockets at 174 MiB RSS are consistent
with per-connection buffers plus the ~20 MiB base process RSS (an average
upper bound near 120–140 KiB per socket rather than a uniform 139 KiB; some
short transfers never upgrade). This is explicit per-connection memory, not a
Rust heap leak and not primarily glibc fragmentation. The 30 s linger is
intentional for TCP half-close; shortening it or changing packet-up close
semantics needs an external-peer reference check first, so the policy is left
unchanged.

The same packet-up-only run against the static `meow-full-aarch64` release
binary under `qemu-aarch64` (25 s) reached 168.1 MiB host `/proc/<pid>/status`
RSS with 1150 open sockets; host qemu RSS includes emulator overhead, but the
per-connection growth matches the native result, confirming the cause is the
static release's explicit connection buffers rather than glibc-specific
behaviour. The packet-up close semantics/linger risk remains unchanged on
64–128 MB routers because the static RAM matrix does not exercise packet-up.

Allocator effect is secondary: a 120 s mixed run rose to 133 MiB with the
default glibc arenas and to 100 MiB with `MALLOC_ARENA_MAX=2`, while the
packet-up workload's explicit buffers dominate whenever packet-up is active.
The static OpenWrt RAM matrix (direct TCP/UDP/DNS, no packet-up) measured
6.8–15.1 MiB RSS across 12 runs with zero OOM and successful FileStore
shutdown persistence. Therefore `mimalloc` remains opt-in: the fork's earlier
measurements are platform-specific (`openwrt-fork/PLAN.md` reports musl
mallocng idle ~5.2–5.5 MiB with startup peak ~7 MiB vs mimalloc 34–50 MiB,
or 9.7 MiB with tuning; `openwrt-fork/BENCHMARKS.md` reports a qemu-aarch64
`RssAnon` check of 46 052 KiB vs musl 27 364 KiB, +18.3 MiB, and 39 556 KiB
with `low_memory`, +11.9 MiB). Both support keeping `mimalloc` opt-in, and
changing allocator policy is not justified by the measured RSS cause; it
should only be attempted as a separate commit with equivalent-build
measurements. Note the default non-mimalloc build has no memory reclaimer
(`malloc_trim` is gated on `alloc-mimalloc`), which is why the secondary
glibc-arena retention above has no mitigation there. On Linux,
`PR_SET_THP_DISABLE` is applied by default for every non-dhat build (even
without `alloc-mimalloc`) unless `MIMALLOC_ALLOW_THP=1` is set; OpenWrt
profiles do not enable `alloc-mimalloc`, so tiny/lightweight/full/full-be all
use musl mallocng with THP disabled by default.
