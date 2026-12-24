# Validation harnesses

These scripts are the repeatable test/measurement harnesses used to qualify a
meow-openwrt release candidate. They live in-tree, take every machine-specific
path from the environment, write artefacts outside the repository, and emit
JSON reports with explicit statuses.

Nothing large is committed here: no OpenWrt images, firmware, packages, QEMU
binaries, third-party proxy servers, credentials or logs belong in git. Put
them under `$MEOW_VALIDATION_ROOT` (default `~/.cache/meow-validation`).

## Result schema

`validation_common.py` writes reports with:

- `verdict`: `PASS`, `FAIL`, `BLOCKED`, or `SKIP`
- `metadata`: git commit, branch, dirty state, version, tool versions, target,
  profile, binary path, binary SHA-256/size (and harness-specific fields)
- `counts` and `results[]` where every check has one of `PASS`, `FAIL`,
  `BLOCKED`, `SKIP`, `NOT APPLICABLE`

Exit codes: `0` pass/skip, `1` test failure, `2` blocked on missing
prerequisites. Expected transient errors during an intentional server restart
or cold config reload are labelled separately in the soak report and never
deleted from the error list.

## Environment variables

| Variable | Purpose | Default |
|---|---|---|
| `MEOW_VALIDATION_ROOT` | Base for work, share, images, tools, VM files | `~/.cache/meow-validation` |
| `MEOW_WORK_ROOT` | Logs and JSON reports | `$MEOW_VALIDATION_ROOT/work` |
| `MEOW_SHARE_DIR` | Host directory served to QEMU guests over slirp HTTP | `$MEOW_VALIDATION_ROOT/share` |
| `MEOW_VM_ROOT` | Writable QEMU overlays / decompressed base images | `$MEOW_VALIDATION_ROOT/vm` |
| `MEOW_OPENWRT_IMAGES` | Directory with OpenWrt `<arch>-<release>` images | `$MEOW_VALIDATION_ROOT/images` |
| `MEOW_QEMU_DIR` | Directory containing `qemu-system-*` | dirname of `qemu-system-aarch64` on `PATH` |
| `MEOW_TOOLS_DIR` | Third-party validation binaries (`nettool-linux-*`, `xray`, `sing-box`, `ssserver`, `hysteria`, `wireguard-go`) | `$MEOW_VALIDATION_ROOT/tools` |
| `MEOW_HARNESS_SERVERS` | Configs/binaries for xray/sing-box/ss/hysteria | `$MEOW_VALIDATION_ROOT/servers` |
| `MEOW_RELEASE_DIST` | Static release binaries (`meow-<profile>-<arch>`) | `<repo>/dist` |
| `MEOW_PKG_DIR` | Packages and kmod bundles for OpenWrt tests | `$MEOW_RELEASE_DIST` |
| `MEOW_PKG_VERSION` | Package version string (default from `Cargo.toml`) | parsed version |
| `MEOW_BINARY` | Binary under test for local soak | `<repo>/target/release/meow` |
| `MEOW_BINARY_SHA256` | Optional pinned SHA-256 for the binary under test | unset |
| `MEOW_IMAGE_SHA256` | Optional pinned SHA-256 for the QEMU base image | unset |
| `MEOW_CLASHWRT_BUNDLE` | Offline ClashWrt guest bundle tarball | `$WORK_ROOT/clashwrt/clashwrt-guest-bundle.tar.gz` |
| `MEOW_CLASHWRT_BUNDLE_SHA256` | Optional pinned SHA-256 for the bundle | unset |
| `MEOW_REPORT` | Explicit JSON report output path | harness-specific under work root |
| `MEOW_DURATION` | Local soak duration in seconds | `3600` |
| `MEOW_TCG_TIMEOUT_SCALE` | Scale QEMU-user test timeouts when running under TCG | `1.0` |
| `MEOW_QEMU_TEST` | Set by `openwrt-fork/ci/build.sh MEOW_TEST=...`; relaxes emulated timing thresholds (hosted native tests keep strict bounds) | unset |

For per-harness options see the docstring at the top of each script.

## Harnesses

- **`ci_smoke.py`** — fast CI gate; compiles all harness scripts, checks path
  parameterisation and report statuses (including rejecting unknown statuses),
  and verifies every listed P0/P1 regression test is present and not ignored.
- **`soak_test.py`** — native/static local soak: TCP/UDP churn,
  DNS Fake-IP, VLESS gRPC, XHTTP stream-up + packet-up, Hysteria2, periodic
  cold config reloads and intentional server restarts, RSS/PSS/FD/socket
  sampling, graceful SIGTERM. Reports immediate restart-window, service-aware
  restart recovery (Hysteria2 QUIC idle timeout + request timeout), reload
  window (in-flight timeout) and unexplained error counts separately.
  `MEOW_BINARY_PREFIX` runs a foreign-arch static release binary through
  `qemu-*` while SHA-256 metadata binds the real binary.
- **`qemu_user_matrix.py`** — QEMU user-mode functional matrix over static
  release binaries (`arch` × `profile`), with local mock DNS and target servers.
  No external internet.
- **`qemu_arm_nofpu.py`** — transparent wrapper that clears `HWCAP_NEON` before
  running an armv7-sf binary under `qemu-arm -cpu cortex-a9,vfp=off` (QEMU 11.x
  otherwise leaves the NEON capability bit set with `vfp=off`).
- **`qvm.py`** — QEMU system-mode OpenWrt guest helper. Missing images,
  kernels or QEMU binaries raise `PrerequisiteError` so harnesses emit a
  BLOCKED report instead of a traceback. Guest serial echo is disabled with
  `stty -echo` before commands run (long wrapped command lines cannot leak into
  output and create false marker matches); markers still return the shell
  status. Concurrent base-image decompression uses unique temp files and checks
  `gzip`'s exit status. SIGTERM/SIGINT, atexit and boot-failure paths stop QEMU
  and remove owned instance images. Scripts publish guest downloads through
  atomic `publish_share()` symlink replacement; the RAM matrix gives each job
  its own share directory and removes it after exit.
- **`openwrt_dp_test.py`, `openwrt_arch_smoke.py`, `pkg_lifecycle_test.py`,
  `openwrt_wg_test.py`, `openwrt_autoredirect_test.py`** — OpenWrt system-mode
  data-plane, package lifecycle, kernel WireGuard, auto-redirect and arch
  package smoke tests.
- **`openwrt_ram_test.py` + `run_ram_matrix.py`** — RAM-limited matrix
  (64 MiB mipsel; 128/256/512 MiB aarch64 × tiny/lightweight/full). Reports
  idle/peak RSS, VmHWM, MemAvailable, OOM (sum of dmesg + logread counts), DNS
  init/stage success counts (failures fail the stage/run), FileStore SIGTERM
  flush, threads/FDs, per-stage load statistics, VM instance-image removal and
  share-dir cleanup. PSS is recorded only when the guest exposes
  `smaps_rollup`; missing PSS is NOT APPLICABLE, never substituted with RSS.
  Loadgen concurrency and timeouts adapt to TCG/slirp; failures/timeouts are
  appended to errors and fail the run.
- **`run_clashwrt_vm.py`** — boots a throwaway OpenWrt guest with an offline
  ClashWrt bundle. The host HTTP server serves only the bundle file and
  `/generate_204` (no directory listing or sibling files). It patches the guest
  `apictl delay Auto` check to pass the controlled local `/generate_204` URL
  (the upstream helper otherwise defaults to `www.google.com`), verifies the
  exact patched line before running the suite, stops the suite on patch failure
  and returns exit 2 when blocked. `openwrt_wg_test.py` needs host
  `CAP_NET_ADMIN` for `wireguard-go`; run it in a throwaway user+net+mount
  namespace with a writable `/run` overlay if not running as root, e.g.
  `unshare -Urnm sh -c 'mount --bind /tmp/wgrun /run; ip link set lo up; exec python3 tools/validation/openwrt_wg_test.py'`.

## Typical runs

Quick checks (also run in CI via `.github/workflows/tests.yml`):

```bash
python3 tools/validation/ci_smoke.py
cargo test -p meow-proxy --lib vless::conn::tests
cargo test -p meow-dns --lib fakeip::tests
cargo test -p meow-dns --lib server::admission_tests::graceful_stop_releases_sockets_and_drains_idle_tcp_clients
```

Local soak (long run; not required on every PR):

```bash
MEOW_BINARY=dist/meow-full-x86_64 MEOW_BINARY_SHA256=<sha256> \
  MEOW_HARNESS_SERVERS=~/.cache/meow-validation/servers \
  MEOW_DURATION=3600 python3 tools/validation/soak_test.py
```

QEMU user matrix / no-NEON smoke:

```bash
python3 tools/validation/qemu_user_matrix.py aarch64,armv7,mipsel tiny,lightweight,full
QEMU_ARM_BIN=qemu-arm python3 tools/validation/qemu_arm_nofpu.py dist/meow-tiny-armv7-sf -v
```

OpenWrt system matrix / RAM matrix:

```bash
python3 tools/validation/run_ram_matrix.py
python3 tools/validation/openwrt_dp_test.py 24.10.5
```

ClashWrt guest suite (requires a separately supplied offline bundle):

```bash
MEOW_CLASHWRT_BUNDLE=/path/to/clashwrt-guest-bundle.tar.gz \
MEOW_CLASHWRT_BUNDLE_SHA256=<sha256> \
  python3 tools/validation/run_clashwrt_vm.py
```
