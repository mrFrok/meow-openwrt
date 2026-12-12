//! The quiche connection driver: a single task owning the UDP socket and the
//! `quiche::Connection`. It runs the QUIC event loop and bridges quiche's
//! synchronous state machine to the async `DuplexStream` (proxied TCP) and
//! `UdpSession` (proxied UDP) handles.
//!
//! The app never touches quiche. It sends [`Cmd`]s (open a TCP stream, write,
//! shut down, register/send UDP) and receives stream data / datagrams over
//! per-handle channels. Read-side backpressure is real: the driver pulls from a
//! quiche stream only while the handle's inbound channel has room, so a stalled
//! consumer throttles the peer through QUIC flow control. `read_notify` wakes
//! the driver when a handle drains its channel.

use super::auth::Auth;
use super::obfs::{HopState, Obfs};
use super::proto::{self, UdpMessage};
use super::tcp::{DuplexStream, WRITE_BUFFER_BYTES};
use super::udp::{UdpCloseState, UdpRegistration};
use super::udp_io;
use super::{Config, Error, Result};
use meow_transport::datagram::{try_poll_recv_once, SocketIo};
use std::collections::{HashMap, VecDeque};
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::ReadBuf;
use tokio::net::UdpSocket;
use tokio::sync::mpsc::error::TrySendError;
use tokio::sync::{mpsc, oneshot, Notify, OwnedSemaphorePermit, Semaphore};

/// App → driver commands.
pub(crate) enum Cmd {
    OpenTcp {
        first_frame: Vec<u8>,
        fast_open: bool,
        reply: oneshot::Sender<Result<DuplexStream>>,
    },
    Write {
        id: u64,
        data: Vec<u8>,
        permit: OwnedSemaphorePermit,
    },
    RegisterUdp {
        reply: oneshot::Sender<Result<UdpRegistration>>,
        close: UdpCloseState,
    },
    UnregisterUdp {
        session_id: u32,
    },
    SendUdp {
        session_id: u32,
        addr: smol_str::SmolStr,
        data: Vec<u8>,
        close: UdpCloseState,
    },
}

/// Driver → `DuplexStream` read items.
pub(crate) enum ReadItem {
    Data(Vec<u8>),
    Eof,
    Err(std::io::ErrorKind),
}

/// Handle the app keeps to talk to a live connection.
pub(crate) struct ConnHandle {
    pub(crate) cmd_tx: mpsc::Sender<Cmd>,
    pub(crate) udp_enabled: bool,
    closed: Arc<AtomicBool>,
    _task: DriverTask,
}

/// Connection-local registry of UDP close states. The driver task owns one
/// copy while it runs; the task owner keeps another outside the future so an
/// abort — which drops the future without executing its graceful tail — still
/// closes admission and publishes driver-side termination for every registered
/// association.
#[derive(Clone, Default)]
struct DriverUdpLifecycle {
    inner: Arc<std::sync::Mutex<DriverUdpLifecycleInner>>,
}

#[derive(Default)]
struct DriverUdpLifecycleInner {
    terminated: bool,
    sessions: HashMap<u32, UdpCloseState>,
}

impl DriverUdpLifecycle {
    fn terminate_close(close: &UdpCloseState) {
        close.close();
        close.mark_driver_done();
    }

    fn register(&self, session_id: u32, close: &UdpCloseState) -> bool {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if inner.terminated {
            drop(inner);
            Self::terminate_close(close);
            return false;
        }
        inner.sessions.insert(session_id, close.clone());
        true
    }

    fn unregister(&self, session_id: u32) {
        self.inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .sessions
            .remove(&session_id);
    }

    fn terminate(&self) {
        let sessions: Vec<UdpCloseState> = {
            let mut inner = self
                .inner
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if inner.terminated {
                return;
            }
            inner.terminated = true;
            inner.sessions.drain().map(|(_, close)| close).collect()
        };
        for close in sessions {
            Self::terminate_close(&close);
        }
    }
}

/// Own the task before the first await, including during authentication.
struct DriverTask {
    join: tokio::task::JoinHandle<()>,
    lifecycle: DriverUdpLifecycle,
}

impl DriverTask {
    #[cfg(test)]
    fn detached(join: tokio::task::JoinHandle<()>) -> Self {
        Self {
            join,
            lifecycle: DriverUdpLifecycle::default(),
        }
    }
}

impl Drop for DriverTask {
    fn drop(&mut self) {
        self.join.abort();
        self.lifecycle.terminate();
    }
}

impl ConnHandle {
    pub(crate) fn is_active(&self) -> bool {
        !self.closed.load(Ordering::Relaxed) && !self.cmd_tx.is_closed()
    }
}

const CMD_CHANNEL_CAP: usize = 256;
const STREAM_READ_CHANNEL_CAP: usize = 16;
/// Received datagrams buffered per UDP session; a full queue drops (and
/// is counted). 512 was tried for the YouTube-over-QUIC stall, which turned
/// out to be the server's (no reply to UDP/443): back to 64, ~90 KB per
/// session, for small routers.
const UDP_SESSION_QUEUE: usize = 64;
const KEEP_ALIVE_INTERVAL: Duration = Duration::from_secs(10);
/// Datagrams fed to quiche per socket wakeup before the driver flushes. One
/// flush then acknowledges the whole batch, where a flush per datagram sent
/// an ACK (and a syscall) for every packet of a download. 128 keeps a
/// saturated download draining the socket inside one wakeup — at ~1400 B a
/// pass is ~180 KB, the same order as the queues feeding it.
const RECV_BATCH: usize = 128;
/// Commands handled per wakeup, for the same reason on the upload side.
const CMD_BATCH: usize = 64;
/// ACK coalescing (upstream #866): an ACK-only flush is held back until
/// this many datagrams were accepted by quiche across payload-delivering
/// wakeups since the last flush — a pure ACK-only wakeup owes no ACK, so it
/// neither starts a hold nor keeps one alive...
const ACK_COALESCE_PKTS: u32 = 8;
/// ...or the first of them is this old, whichever comes first. With the OS
/// timer tick (~1 ms on Linux) it stays far below quiche's 25 ms default
/// `max_ack_delay`, so loss recovery is unaffected (a deliberate RFC 9000
/// §13.2.2 deviation: fewer ACKs than one per two during bursts).
const ACK_COALESCE_DELAY: Duration = Duration::from_micros(200);
/// An ACK may ride on upstream data, so nothing is held back while an
/// application command arrived within this window (request/response,
/// uploads).
const ACK_COALESCE_APP_QUIET: Duration = Duration::from_millis(1);
/// A `Sleep` cannot be disarmed: a hold that ends early parks the ACK timer
/// this far out instead of leaving a deadline that only wakes the loop.
const ACK_TIMER_PARKED: Duration = Duration::from_secs(86400);

/// The ACK-coalescing thresholds a [`State`] runs with — a parameter rather
/// than the raw constants so a test can pin them: `driver_tests`'s download
/// test holds `delay` open for a whole transfer, leaving [`ACK_COALESCE_PKTS`]
/// the only hold-ender and the measured ACK ratio independent of how fast
/// the runner's timer is. Production always takes `Self::default()`.
pub(crate) struct AckCoalesce {
    pkts: u32,
    delay: Duration,
}

impl Default for AckCoalesce {
    fn default() -> Self {
        Self {
            pkts: ACK_COALESCE_PKTS,
            delay: ACK_COALESCE_DELAY,
        }
    }
}
/// Largest payload chunk handed to a stream's reader in one channel item;
/// with [`STREAM_READ_CHANNEL_CAP`] it bounds what a slow reader holds.
const READ_CHUNK_BYTES: usize = 16 * 1024;
/// Id 0 is the HTTP/3 auth request; proxy bidi streams start at 4, step 4.
const FIRST_PROXY_STREAM_ID: u64 = 4;

struct StreamState {
    read_tx: mpsc::Sender<ReadItem>,
    out_buf: VecDeque<WriteChunk>,
    capacity: Arc<Semaphore>,
    connected: Option<oneshot::Sender<Result<()>>>,
    fast_open: bool,
    failure: Option<std::io::ErrorKind>,
    shutdown: Arc<AtomicBool>,
    out_fin_sent: bool,
    /// Every stream strips the TCP response before forwarding payload; a
    /// non-fast-open dial additionally waits for it before returning.
    expect_response: bool,
    resp_buf: Vec<u8>,
    /// Decoded payload chunks waiting for `read_tx` capacity.
    inbound_pending: VecDeque<Vec<u8>>,
    eof_pending: bool,
    eof_sent: bool,
    read_closed: bool,
    /// Set while the driver holds data for a full `read_tx`: only then does
    /// the reader's drain wake the driver (`read_notify`). Waking it on every
    /// chunk the reader took ran a whole driver pass per 16 KiB, each a
    /// cross-core hand-off on a busy download.
    read_wanted: Arc<AtomicBool>,
}

struct WriteChunk {
    data: Vec<u8>,
    offset: usize,
    // Returning this permit makes the corresponding bytes writable again.
    _permit: Option<OwnedSemaphorePermit>,
}

impl StreamState {
    fn new(
        read_tx: mpsc::Sender<ReadItem>,
        first_frame: Vec<u8>,
        fast_open: bool,
        capacity: Arc<Semaphore>,
        connected: oneshot::Sender<Result<()>>,
        shutdown: Arc<AtomicBool>,
    ) -> Self {
        Self {
            read_tx,
            out_buf: VecDeque::from([WriteChunk {
                data: first_frame,
                offset: 0,
                _permit: None,
            }]),
            capacity,
            connected: Some(connected),
            fast_open,
            failure: None,
            shutdown,
            out_fin_sent: false,
            expect_response: true,
            resp_buf: Vec::new(),
            inbound_pending: VecDeque::new(),
            eof_pending: false,
            eof_sent: false,
            read_closed: false,
            read_wanted: Arc::new(AtomicBool::new(false)),
        }
    }

    fn finished(&self) -> bool {
        self.out_fin_sent && (self.eof_sent || self.read_closed)
    }

    fn connected(&mut self, result: Result<()>) {
        if let Some(reply) = self.connected.take() {
            let _ = reply.send(result);
        }
    }

    fn fail(&mut self, kind: std::io::ErrorKind, error: Error) {
        if self.failure.is_some() {
            return;
        }
        self.failure = Some(kind);
        self.capacity.close();
        self.out_buf.clear();
        self.out_fin_sent = true;
        self.eof_pending = true;
        self.connected(Err(error));
    }
}

impl Drop for StreamState {
    fn drop(&mut self) {
        self.capacity.close();
    }
}

/// The driver's datagram transport.
///
/// `Raw` is the direct path: an *unconnected* bound socket so port hopping
/// can retarget each send and received datagrams report their real source.
/// `Io` is an injected connected endpoint — a `dialer-proxy` front UDP
/// association bridged by `PacketConnSocket` — whose peer is implicit:
/// `send` ignores `dest`, `recv` reports the association's bound peer, and
/// there is nothing for `HopState` to hop (the parser clears `ports` /
/// `hop_interval` for an injected dialer; [`spawn`] also skips `HopState`
/// construction on this arm).
pub(crate) enum DriverSocket {
    Raw(UdpSocket),
    Io {
        io: Box<dyn SocketIo>,
        /// The address quiche sees as this path's peer — the association's
        /// `UdpTarget` (or a locally-resolved cosmetic stand-in for a
        /// `Name` target). Received datagrams report it as `from`.
        peer: SocketAddr,
    },
}

impl DriverSocket {
    /// Await one datagram. `Raw` reports the real source; `Io` reports the
    /// association's bound peer — its reads are connected-mode and carry
    /// no source address.
    async fn recv_from(&mut self, buf: &mut [u8]) -> std::io::Result<(usize, SocketAddr)> {
        match self {
            Self::Raw(socket) => socket.recv_from(buf).await,
            Self::Io { io, peer } => {
                let mut rb = ReadBuf::new(buf);
                std::future::poll_fn(|cx| io.poll_recv(cx, &mut rb)).await?;
                Ok((rb.filled().len(), *peer))
            }
        }
    }

    /// Non-blocking companion to [`Self::recv_from`], for the drain pass
    /// after the select arm's awaited read. `Ok(None)` ends the batch.
    fn try_recv_from(&mut self, buf: &mut [u8]) -> std::io::Result<Option<(usize, SocketAddr)>> {
        match self {
            Self::Raw(socket) => match socket.try_recv_from(buf) {
                Ok(v) => Ok(Some(v)),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => Ok(None),
                Err(e) => Err(e),
            },
            Self::Io { io, peer } => {
                // The noop-waker contract this relies on — the enclosing
                // select re-polls `poll_recv` on its next wakeup — lives
                // on `try_poll_recv_once`.
                try_poll_recv_once(&mut **io, buf).map(|o| o.map(|n| (n, *peer)))
            }
        }
    }

    /// One datagram out. `Io` ignores `dest` — the endpoint is bound to the
    /// association's peer, so `debug_assert` it matches what quiche asked
    /// for rather than silently routing elsewhere.
    async fn send_to(&mut self, buf: &[u8], dest: SocketAddr) -> std::io::Result<usize> {
        match self {
            Self::Raw(socket) => socket.send_to(buf, dest).await,
            Self::Io { io, peer } => {
                debug_assert_eq!(
                    *peer, dest,
                    "injected endpoint must only send to its bound peer"
                );
                std::future::poll_fn(|cx| io.poll_send(cx, buf)).await
            }
        }
    }

    /// Grow-aware receive: a raw socket returns one GRO run (`seg` set when
    /// the kernel coalesced); an injected endpoint has no GRO and behaves
    /// like a plain non-blocking read. `None` means "nothing queued".
    fn try_recv_gro(
        &mut self,
        buf: &mut [u8],
    ) -> std::io::Result<Option<(usize, SocketAddr, Option<usize>)>> {
        match self {
            Self::Raw(socket) => match udp_io::try_recv_gro(socket, buf) {
                Ok(v) => Ok(Some(v)),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => Ok(None),
                Err(e) => Err(e),
            },
            Self::Io { .. } => Ok(self.try_recv_from(buf)?.map(|(n, from)| (n, from, None))),
        }
    }

    /// Send a GSO run: one `sendmsg` on a raw socket, per-datagram on an
    /// injected endpoint (its `SocketIo` has no segment API).
    async fn send_batch(
        &mut self,
        buf: &[u8],
        seg: usize,
        dest: SocketAddr,
    ) -> std::io::Result<()> {
        match self {
            Self::Raw(socket) => udp_io::send_segments(socket, buf, seg, dest).await,
            Self::Io { .. } => {
                for datagram in buf.chunks(seg.max(1)) {
                    self.send_to(datagram, dest).await?;
                }
                Ok(())
            }
        }
    }
}

struct UdpSessionEntry {
    tx: mpsc::Sender<UdpMessage>,
    close: UdpCloseState,
}

/// Driver state that is NOT the `quiche::Connection`, so helpers can borrow it
/// alongside `&mut conn`.
struct State {
    socket: DriverSocket,
    local: SocketAddr,
    obfs: Option<Obfs>,
    hop: Option<HopState>,
    cmd_tx: mpsc::WeakSender<Cmd>,
    cmd_rx: mpsc::Receiver<Cmd>,
    read_notify: Arc<Notify>,
    streams: HashMap<u64, StreamState>,
    next_stream_id: u64,
    udp_sessions: HashMap<u32, UdpSessionEntry>,
    udp_lifecycle: DriverUdpLifecycle,
    /// Monotonic for the connection lifetime: an id may still name queued
    /// or in-flight datagrams after its association unregisters.
    next_udp_session_id: Option<u32>,
    next_packet_id: u16,
    /// Reused encode buffer for outgoing UDP messages.
    udp_out: Vec<u8>,
    closed: Arc<AtomicBool>,
    /// Received datagrams dropped on a full session queue.
    udp_dropped: u64,
    /// ACK-coalescing thresholds — see [`AckCoalesce`].
    coalesce: AckCoalesce,
    /// Batched UDP I/O ([`udp_io`]): GSO sends until a send proves the
    /// path cannot take them, GRO receives when the kernel has it.
    gso: bool,
    /// Pending GSO run: equal-sized datagrams for `batch_dest`.
    batch: Vec<u8>,
    batch_seg: usize,
    batch_count: usize,
    batch_dest: Option<SocketAddr>,
}

struct AuthCtx {
    auth: String,
    rx_bps: u64,
}

/// Spawn a driver for a freshly created (pre-handshake) `quiche::Connection`.
/// Resolves once authentication succeeds, returning a live handle.
pub(crate) async fn spawn(
    cfg: &Config,
    socket: DriverSocket,
    local: SocketAddr,
    peer: SocketAddr,
    conn: super::QuicConn,
    coalesce: AckCoalesce,
) -> Result<ConnHandle> {
    let (cmd_tx, cmd_rx) = mpsc::channel(CMD_CHANNEL_CAP);
    let read_notify = Arc::new(Notify::new());
    let closed = Arc::new(AtomicBool::new(false));
    let obfs = cfg.obfs.as_ref().map(Obfs::new);
    let hop = match &socket {
        // An injected connected endpoint is bound to one front association —
        // there is no second port to hop to. The parser already clears
        // `ports`/`hop_interval` when a proxy dialer is present; skipping
        // `HopState` here keeps an unthreaded config harmless anyway.
        DriverSocket::Io { .. } => None,
        DriverSocket::Raw(_) => HopState::new(
            peer,
            &cfg.hop_ports,
            cfg.hop_interval_min_secs,
            cfg.hop_interval_max_secs,
        )?,
    };

    // GSO/GRO need the raw syscall surface: an injected `dialer-proxy`
    // association (`DriverSocket::Io`) is a `SocketIo`, so it takes the
    // one-datagram path.
    let raw = matches!(socket, DriverSocket::Raw(_));
    if let DriverSocket::Raw(socket) = &socket {
        // The option is what makes `try_recv_gro` coalesce; the bool only
        // says whether this kernel has GRO.
        let _ = udp_io::enable_gro(socket);
    }
    let udp_lifecycle = DriverUdpLifecycle::default();
    let state = State {
        socket,
        local,
        obfs,
        hop,
        cmd_tx: cmd_tx.downgrade(),
        cmd_rx,
        read_notify,
        streams: HashMap::new(),
        next_stream_id: FIRST_PROXY_STREAM_ID,
        udp_sessions: HashMap::new(),
        udp_lifecycle: udp_lifecycle.clone(),
        next_udp_session_id: Some(0),
        next_packet_id: 0,
        udp_out: Vec::new(),
        closed: Arc::clone(&closed),
        udp_dropped: 0,
        coalesce,
        gso: udp_io::GSO_SUPPORTED && raw,
        batch: Vec::new(),
        batch_seg: 0,
        batch_count: 0,
        batch_dest: None,
    };

    let (ready_tx, ready_rx) = oneshot::channel::<Result<bool>>();
    let auth = AuthCtx {
        auth: cfg.auth.clone(),
        rx_bps: cfg.rx_bps,
    };
    let closed_task = Arc::clone(&closed);
    let task = DriverTask {
        join: tokio::spawn(async move {
            run(state, conn, auth, ready_tx).await;
            closed_task.store(true, Ordering::Relaxed);
        }),
        lifecycle: udp_lifecycle,
    };

    let udp_enabled = ready_rx
        .await
        .map_err(|_| Error::Quic("connection driver exited before ready".into()))??;

    Ok(ConnHandle {
        cmd_tx,
        udp_enabled,
        closed,
        _task: task,
    })
}

async fn run(
    mut st: State,
    mut conn: super::QuicConn,
    auth: AuthCtx,
    ready_tx: oneshot::Sender<Result<bool>>,
) {
    let mut ready_tx = Some(ready_tx);
    let mut handshake: Option<Auth> = None;
    let mut auth_done = false;
    // Scratch for received datagrams, stream reads and QUIC datagrams in
    // turn; it holds any UDP payload.
    let mut buf = vec![0u8; 65535];
    let mut send_buf = vec![0u8; 1500];
    let mut keep_alive = tokio::time::interval_at(
        tokio::time::Instant::now() + KEEP_ALIVE_INTERVAL,
        KEEP_ALIVE_INTERVAL,
    );
    keep_alive.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    // quiche's timer, re-armed only when its deadline moves rather than
    // rebuilt on every wakeup.
    let timer = tokio::time::sleep(Duration::ZERO);
    tokio::pin!(timer);
    let mut armed = None;
    // ACK coalescing: datagrams received (and when the first arrived) since
    // the last flush, and its own deadline timer. quiche keeps no delayed-ACK
    // timer of its own — an ACK rides on whatever the next `send()` emits —
    // so without it a lone datagram's ACK would wait for the peer's PTO.
    let mut ack_pending: u32 = 0;
    let mut ack_since: Option<tokio::time::Instant> = None;
    let ack_timer = tokio::time::sleep(Duration::ZERO);
    tokio::pin!(ack_timer);
    // `None`: no application command yet — the app counts as quiet.
    let mut last_app_cmd: Option<tokio::time::Instant> = None;

    if let Err(e) = flush_send(&mut st, &mut conn, &mut send_buf).await {
        // `Io` carries the socket errno through `hy2_error` →
        // `MeowError::Io` so local exhaustion (ENOBUFS/ENOMEM on the
        // send) stays exempt from group dead-marking; a `Quic` string
        // would erase it (issue #668).
        fail(&mut ready_tx, &mut st, Error::Io(e));
        return;
    }

    let mut exit = Error::Closed;
    loop {
        let deadline = conn.timeout_instant();
        if deadline != armed {
            if let Some(after) = conn.timeout() {
                timer.as_mut().reset(tokio::time::Instant::now() + after);
            }
            armed = deadline;
        }
        let mut received = 0u32;
        let mut woke_on_cmd = false;
        let mut woke_on_notify = false;
        tokio::select! {
            r = st.socket.recv_from(&mut buf) => {
                match r {
                    Ok((n, from)) => {
                        received = accept(&mut st, &mut conn, &mut buf[..n], from);
                        match recv_batch(&mut st, &mut conn, &mut buf) {
                            Ok(more) => received += more,
                            Err(e) => {
                                fail(&mut ready_tx, &mut st, Error::Io(e));
                                break;
                            }
                        }
                    }
                    Err(e) => {
                        fail(&mut ready_tx, &mut st, Error::Io(e));
                        break;
                    }
                }
            }
            maybe = st.cmd_rx.recv() => {
                woke_on_cmd = true;
                match maybe {
                    Some(cmd) => {
                        handle_cmd(&mut st, &mut conn, cmd);
                        for _ in 1..CMD_BATCH {
                            let Ok(cmd) = st.cmd_rx.try_recv() else { break };
                            handle_cmd(&mut st, &mut conn, cmd);
                        }
                        purge_closed_udp_sessions(&mut st, &mut conn);
                    }
                    None => { let _ = conn.close(true, 0x0, b"done"); }
                }
            }
            () = &mut timer, if armed.is_some() => {
                armed = None;
                conn.on_timeout();
            }
            () = &mut ack_timer, if ack_since.is_some() => {}
            _ = st.read_notify.notified() => { woke_on_notify = true; }
            _ = keep_alive.tick(), if auth_done => {
                let _ = conn.send_ack_eliciting();
            }
        }

        if conn.is_established() && handshake.is_none() && !auth_done {
            match Auth::new(&auth.auth, auth.rx_bps) {
                Ok(state) => {
                    handshake = Some(state);
                }
                Err(e) => {
                    fail(&mut ready_tx, &mut st, e);
                    break;
                }
            }
        }

        if !auth_done {
            if let Some(handshake) = handshake.as_mut() {
                match handshake.poll(&mut conn) {
                    Ok(Some(enabled)) => {
                        auth_done = true;
                        if let Some(tx) = ready_tx.take() {
                            let _ = tx.send(Ok(enabled));
                        }
                    }
                    Ok(None) => {}
                    Err(e) => {
                        fail(&mut ready_tx, &mut st, e);
                        break;
                    }
                }
            }
        }

        // A wakeup that queued frames itself (STREAM data/FIN, RESET,
        // STOP_SENDING) never waits on the coalescing deadline.
        let mut queued = cleanup_streams(&mut st, &mut conn);
        // Only payload handed to the app (stream bytes/FIN, a QUIC datagram)
        // feeds a hold: an upload's inbound ACK stream never delays its own
        // stream data behind the deadline.
        let mut delivered = false;
        if auth_done {
            delivered |= pump_reads(&mut st, &mut conn, &mut buf);
            delivered |= pump_datagrams(&mut st, &mut conn, &mut buf);
        }
        queued |= pump_writes(&mut st, &mut conn);
        queued |= cleanup_streams(&mut st, &mut conn);

        // Only a payload-delivering or read-notify wakeup may skip the
        // flush, and only while it queued nothing; commands, quiche's timer,
        // keep-alive, a closing connection and the deadline always send.
        let now = tokio::time::Instant::now();
        if woke_on_cmd {
            last_app_cmd = Some(now);
        }
        if auth_done && last_app_cmd.is_none_or(|t| now.duration_since(t) >= ACK_COALESCE_APP_QUIET)
        {
            let delivered_payload = received > 0 && delivered;
            if delivered_payload {
                ack_pending += received;
                if ack_since.is_none() {
                    ack_since = Some(now);
                    ack_timer.as_mut().reset(now + st.coalesce.delay);
                }
            }
            if let Some(since) = ack_since {
                if (delivered_payload || woke_on_notify)
                    && !queued
                    && !conn.is_closed()
                    && !conn.is_draining()
                    && ack_pending < st.coalesce.pkts
                    && now.duration_since(since) < st.coalesce.delay
                {
                    continue;
                }
            }
        }
        ack_pending = 0;
        if ack_since.take().is_some() {
            ack_timer.as_mut().reset(now + ACK_TIMER_PARKED);
        }

        if let Err(e) = flush_send(&mut st, &mut conn, &mut send_buf).await {
            tracing::debug!("hysteria2 quiche send failed: {e}");
            // Pre-auth this still reaches `ready_tx` below — carry the
            // socket errno (ENOBUFS/ENOMEM under local pressure) instead
            // of reporting a context-free `Closed` (issue #668).
            exit = Error::Io(e);
            break;
        }
        if conn.is_closed() {
            break;
        }
    }

    fail(&mut ready_tx, &mut st, exit);
    // Only a received QUIC FIN is a clean EOF. Closing channels here makes
    // the stream report connection failure after any already queued data.
    st.streams.clear();
    for (_, entry) in st.udp_sessions.drain() {
        entry.close.close();
        entry.close.mark_driver_done();
    }
    st.udp_lifecycle.terminate();
    st.closed.store(true, Ordering::Relaxed);
}

fn handle_cmd(st: &mut State, conn: &mut super::QuicConn, cmd: Cmd) {
    match cmd {
        Cmd::OpenTcp {
            first_frame,
            fast_open,
            reply,
        } => {
            let id = st.next_stream_id;
            st.next_stream_id += 4;
            let (read_tx, read_rx) = mpsc::channel(STREAM_READ_CHANNEL_CAP);
            let (connected_tx, connected_rx) = oneshot::channel();
            let capacity = Arc::new(Semaphore::new(WRITE_BUFFER_BYTES as usize));
            let shutdown = Arc::new(AtomicBool::new(false));
            let Some(cmd_tx) = st.cmd_tx.upgrade() else {
                let _ = reply.send(Err(Error::Closed));
                return;
            };
            let state = StreamState::new(
                read_tx,
                first_frame,
                fast_open,
                Arc::clone(&capacity),
                connected_tx,
                Arc::clone(&shutdown),
            );
            let read_wanted = Arc::clone(&state.read_wanted);
            st.streams.insert(id, state);
            let stream = DuplexStream::new(
                id,
                read_rx,
                Arc::clone(&st.read_notify),
                cmd_tx,
                capacity,
                connected_rx,
                shutdown,
            )
            .with_read_wanted(read_wanted);
            let _ = reply.send(Ok(stream));
        }
        Cmd::Write { id, data, permit } => {
            if let Some(s) = st.streams.get_mut(&id) {
                if s.failure.is_none() {
                    s.out_buf.push_back(WriteChunk {
                        data,
                        offset: 0,
                        _permit: Some(permit),
                    });
                }
            }
        }
        Cmd::RegisterUdp { reply, close } => {
            let Some(session_id) = st.next_udp_session_id else {
                let _ = reply.send(Err(Error::Quic("UDP session id space exhausted".into())));
                return;
            };
            st.next_udp_session_id = session_id.checked_add(1);
            if !st.udp_lifecycle.register(session_id, &close) {
                let _ = reply.send(Err(Error::Closed));
                return;
            }
            let (tx, rx) = mpsc::channel(UDP_SESSION_QUEUE);
            st.udp_sessions.insert(
                session_id,
                UdpSessionEntry {
                    tx,
                    close: close.clone(),
                },
            );
            if let Err(response) = reply.send(Ok(UdpRegistration::new(session_id, rx, close))) {
                debug_assert!(response.is_ok());
                drop(response);
                cleanup_udp_session(st, conn, session_id);
            }
        }
        Cmd::UnregisterUdp { session_id } => {
            cleanup_udp_session(st, conn, session_id);
        }
        Cmd::SendUdp {
            session_id,
            addr,
            data,
            close,
        } => {
            let current = st
                .udp_sessions
                .get(&session_id)
                .is_some_and(|entry| UdpCloseState::same(&entry.close, &close));
            if current && !close.is_closed() {
                send_udp(st, conn, session_id, &addr, &data);
            }
        }
    }
}

/// `true` when a frame was queued into quiche: the flush is then not
/// ACK-only and is not held back.
fn pump_writes(st: &mut State, conn: &mut super::QuicConn) -> bool {
    let mut queued = false;
    for (&id, s) in &mut st.streams {
        // Do NOT pre-check `stream_capacity`: a stream is not created until the
        // first `stream_send`, and capacity on an unopened stream is 0. Send
        // the buffered bytes directly; quiche opens the stream and accepts as
        // much as flow control allows, returning the count.
        while let Some(chunk) = s.out_buf.front_mut() {
            match conn.stream_send(id, &chunk.data[chunk.offset..], false) {
                Ok(0) | Err(quiche::Error::Done | quiche::Error::StreamLimit) => break,
                Ok(w) => {
                    queued = true;
                    chunk.offset += w;
                    if chunk.offset == chunk.data.len() {
                        s.out_buf.pop_front();
                    }
                }
                Err(e) => {
                    tracing::debug!("hysteria2 stream {id} send failed: {e}");
                    s.fail(
                        std::io::ErrorKind::BrokenPipe,
                        Error::Quic(format!("stream send: {e}")),
                    );
                    queued |= conn.stream_shutdown(id, quiche::Shutdown::Read, 0).is_ok();
                    queued |= conn.stream_shutdown(id, quiche::Shutdown::Write, 0).is_ok();
                    break;
                }
            }
        }
        if s.out_buf.is_empty() && s.fast_open && s.failure.is_none() {
            s.connected(Ok(()));
        }
        if s.out_buf.is_empty() && s.shutdown.load(Ordering::Acquire) && !s.out_fin_sent {
            match conn.stream_send(id, &[], true) {
                Err(quiche::Error::Done | quiche::Error::StreamLimit) => {}
                Ok(_) => {
                    s.out_fin_sent = true;
                    queued = true;
                }
                Err(e) => s.fail(
                    std::io::ErrorKind::BrokenPipe,
                    Error::Quic(format!("stream finish: {e}")),
                ),
            }
        }
        let _ = flush_pending(s);
    }
    queued
}

/// `true` when stream payload (bytes or a FIN) left quiche for a reader.
fn pump_reads(st: &mut State, conn: &mut super::QuicConn, buf: &mut [u8]) -> bool {
    let mut delivered = false;
    for s in st.streams.values_mut() {
        let _ = flush_pending(s);
    }
    let ids: Vec<u64> = conn.readable().collect();
    let buf = &mut buf[..READ_CHUNK_BYTES];
    for id in ids {
        if let Some(s) = st.streams.get_mut(&id) {
            if !flush_pending(s) || s.failure.is_some() {
                continue;
            }
            loop {
                // Past the TCP response, read straight into the chunk the
                // reader gets: one copy out of quiche instead of two
                // (BPI-R4 hy2 download 484 -> 519-553 Mbit/s).
                let direct = !s.expect_response && s.failure.is_none();
                let mut chunk = Vec::new();
                let got = if direct {
                    chunk.reserve_exact(READ_CHUNK_BYTES);
                    conn.stream_recv_buf(id, bytes::BufMut::limit(&mut chunk, READ_CHUNK_BYTES))
                } else {
                    conn.stream_recv(id, buf)
                };
                match got {
                    Ok((n, fin)) => {
                        delivered |= n > 0 || fin;
                        if direct {
                            if n > 0 {
                                s.inbound_pending.push_back(chunk);
                            }
                        } else if n > 0 {
                            ingest(s, &buf[..n]);
                        }
                        if fin {
                            if s.expect_response {
                                s.fail(
                                    std::io::ErrorKind::UnexpectedEof,
                                    Error::protocol("truncated TCP response"),
                                );
                            } else {
                                s.eof_pending = true;
                            }
                        }
                        if !flush_pending(s) {
                            break;
                        }
                        if fin || s.failure.is_some() {
                            break;
                        }
                    }
                    Err(quiche::Error::Done) => break,
                    Err(e) => {
                        s.fail(
                            std::io::ErrorKind::ConnectionReset,
                            Error::Quic(format!("stream receive: {e}")),
                        );
                        let _ = flush_pending(s);
                        break;
                    }
                }
            }
        } else {
            // Unknown / uni stream (e.g. an h3 control stream): drain and drop
            // so flow control keeps moving. We no longer drive h3 post-auth.
            loop {
                match conn.stream_recv(id, buf) {
                    Ok((_, fin)) if !fin => {}
                    _ => break,
                }
            }
        }
    }
    delivered
}

/// Feed received stream bytes into a proxy stream, parsing the hysteria2 TCP
/// response before forwarding payload on either kind of stream.
fn ingest(s: &mut StreamState, bytes: &[u8]) {
    if s.expect_response {
        s.resp_buf.extend_from_slice(bytes);
        match proto::parse_tcp_response(&s.resp_buf) {
            Ok(Some(consumed)) => {
                let leftover = s.resp_buf.split_off(consumed);
                s.resp_buf = Vec::new();
                s.expect_response = false;
                s.connected(Ok(()));
                if !leftover.is_empty() {
                    s.inbound_pending.push_back(leftover);
                }
            }
            Ok(None) => {}
            Err(e) => {
                s.inbound_pending.clear();
                s.fail(std::io::ErrorKind::InvalidData, e);
            }
        }
    } else {
        s.inbound_pending.push_back(bytes.to_vec());
    }
}

/// Try to move buffered inbound chunks to the consumer. Returns `false` when the
/// consumer's channel is full (stop reading this stream — QUIC flow control then
/// throttles the peer until `read_notify` fires).
fn flush_pending(s: &mut StreamState) -> bool {
    while let Some(item) = s.inbound_pending.pop_front() {
        match s.read_tx.try_send(ReadItem::Data(item)) {
            Ok(()) => {}
            Err(TrySendError::Full(ReadItem::Data(item))) => {
                // Ask for a wake-up, then retry once: a drain that ran
                // before the flag was set saw it clear and woke nobody, but
                // it did free a slot.
                s.read_wanted.store(true, Ordering::Release);
                match s.read_tx.try_send(ReadItem::Data(item)) {
                    Ok(()) => continue,
                    Err(TrySendError::Full(ReadItem::Data(item))) => {
                        s.inbound_pending.push_front(item);
                        return false;
                    }
                    Err(TrySendError::Full(_)) => unreachable!("only Data is sent here"),
                    Err(TrySendError::Closed(_)) => {
                        s.inbound_pending.clear();
                        s.read_closed = true;
                        return true;
                    }
                }
            }
            Err(TrySendError::Full(_)) => unreachable!("only Data is sent here"),
            Err(TrySendError::Closed(_)) => {
                s.inbound_pending.clear();
                s.read_closed = true;
                return true;
            }
        }
    }
    if s.eof_pending && !s.eof_sent && !s.read_closed {
        let terminal = s.failure.map_or(ReadItem::Eof, ReadItem::Err);
        match s.read_tx.try_send(terminal) {
            Ok(()) => s.eof_sent = true,
            Err(TrySendError::Full(terminal)) => {
                s.read_wanted.store(true, Ordering::Release);
                match s.read_tx.try_send(terminal) {
                    Ok(()) => s.eof_sent = true,
                    Err(TrySendError::Full(_)) => return false,
                    Err(TrySendError::Closed(_)) => s.read_closed = true,
                }
            }
            Err(TrySendError::Closed(_)) => s.read_closed = true,
        }
    }
    true
}

/// `true` when a QUIC datagram arrived — [`pump_reads`]'s sibling for the
/// ACK-coalescing rule (even an undecodable one owes an ACK).
fn pump_datagrams(st: &mut State, conn: &mut super::QuicConn, buf: &mut [u8]) -> bool {
    let mut delivered = false;
    while let Ok(n) = conn.dgram_recv(buf) {
        delivered = true;
        tracing::trace!(bytes = n, "hysteria2 received QUIC datagram");
        match proto::decode_udp_message(&buf[..n]) {
            Ok(msg) => {
                tracing::trace!(
                    session_id = msg.session_id,
                    packet_id = msg.packet_id,
                    frag_id = msg.frag_id,
                    frag_count = msg.frag_count,
                    "hysteria2 decoded UDP fragment"
                );
                if let Some(entry) = st.udp_sessions.get(&msg.session_id) {
                    if let Err(TrySendError::Full(_)) = entry.tx.try_send(msg) {
                        st.udp_dropped += 1;
                        if st.udp_dropped.is_power_of_two() {
                            tracing::info!(
                                dropped = st.udp_dropped,
                                "hysteria2: UDP session queue full, datagrams dropped"
                            );
                        }
                    }
                }
            }
            Err(e) => tracing::debug!("dropping malformed hysteria2 UDP datagram: {e}"),
        }
    }
    delivered
}

fn purge_udp_session(conn: &mut super::QuicConn, session_id: u32) {
    let prefix = session_id.to_be_bytes();
    conn.dgram_purge_outgoing(|frame| frame.starts_with(&prefix));
}

/// Release one UDP association through the single teardown path shared by
/// explicit unregister commands and close scanning. Either event may arrive
/// first (or, for a full mailbox, never arrive as a command), so each removes
/// both lookup tables before finishing the close barrier.
fn cleanup_udp_session(st: &mut State, conn: &mut super::QuicConn, session_id: u32) {
    let entry = st.udp_sessions.remove(&session_id);
    st.udp_lifecycle.unregister(session_id);
    purge_udp_session(conn, session_id);
    if let Some(entry) = entry {
        entry.close.mark_driver_done();
    }
}

fn purge_closed_udp_sessions(st: &mut State, conn: &mut super::QuicConn) {
    let closed = st
        .udp_sessions
        .iter()
        .filter_map(|(&id, entry)| entry.close.is_closed().then_some(id))
        .collect::<Vec<_>>();
    for session_id in closed {
        cleanup_udp_session(st, conn, session_id);
    }
}

fn send_udp(st: &mut State, conn: &mut super::QuicConn, session_id: u32, addr: &str, data: &[u8]) {
    let max = conn.dgram_max_writable_len().unwrap_or(0);
    tracing::trace!(
        session_id,
        bytes = data.len(),
        max,
        "hysteria2 sending UDP packet"
    );
    let Ok(header) = proto::udp_header_len(addr) else {
        return;
    };
    let payload_limit = max.saturating_sub(header);
    if payload_limit == 0 {
        return;
    }
    let packet_id = st.next_packet_id;
    st.next_packet_id = st.next_packet_id.wrapping_add(1);

    if data.len() <= payload_limit {
        let h = proto::UdpHeader {
            session_id,
            packet_id,
            frag_id: 0,
            frag_count: 1,
        };
        let _ = send_one_udp(conn, &mut st.udp_out, h, addr, data);
        return;
    }
    let frag_count = data.len().div_ceil(payload_limit);
    if frag_count > u8::MAX as usize {
        return;
    }
    for (i, chunk) in data.chunks(payload_limit).enumerate() {
        let h = proto::UdpHeader {
            session_id,
            packet_id,
            frag_id: i as u8,
            frag_count: frag_count as u8,
        };
        if !send_one_udp(conn, &mut st.udp_out, h, addr, chunk) {
            // Later fragments meet the same queue state — the datagram
            // is already incomplete, so stop spending encode passes on it.
            break;
        }
    }
}

fn send_one_udp(
    conn: &mut super::QuicConn,
    out: &mut Vec<u8>,
    h: proto::UdpHeader,
    addr: &str,
    data: &[u8],
) -> bool {
    if proto::encode_udp_into(out, h, addr, data).is_ok() {
        if let Err(e) = conn.dgram_send(out) {
            tracing::debug!("hysteria2 could not queue UDP datagram: {e}");
            return false;
        }
        return true;
    }
    false
}

/// `true` when a RESET_STREAM/STOP_SENDING was queued — same flush rule as
/// [`pump_writes`] (a read-side `Ok` that queued nothing errs early).
fn cleanup_streams(st: &mut State, conn: &mut super::QuicConn) -> bool {
    let mut queued = false;
    let done: Vec<u64> = st
        .streams
        .iter()
        .filter(|(_, s)| {
            s.finished()
                || (s.read_tx.is_closed()
                    && (!s.shutdown.load(Ordering::Acquire) || s.out_fin_sent))
        })
        .map(|(&id, _)| id)
        .collect();
    for id in done {
        if let Some(s) = st.streams.remove(&id) {
            if !s.shutdown.load(Ordering::Acquire) || s.failure.is_some() {
                queued |= conn.stream_shutdown(id, quiche::Shutdown::Write, 0).is_ok();
            }
        }
        queued |= conn.stream_shutdown(id, quiche::Shutdown::Read, 0).is_ok();
    }
    queued
}

/// Drain quiche's send queue to the socket, applying obfs and port-hopping.
async fn flush_send(
    st: &mut State,
    conn: &mut super::QuicConn,
    out: &mut [u8],
) -> std::io::Result<()> {
    loop {
        purge_closed_udp_sessions(st, conn);
        let (write, info) = match conn.send(out) {
            Ok(v) => v,
            Err(quiche::Error::Done) => return flush_batch(st).await,
            Err(e) => {
                return Err(std::io::Error::other(format!("quiche send: {e}")));
            }
        };
        let dest = match st.hop.as_mut() {
            Some(hop) => hop.outgoing(),
            None => info.to,
        };
        tracing::trace!(
            bytes = write,
            queued = conn.dgram_send_queue_len(),
            "hysteria2 transmitting QUIC packet"
        );
        let packet = &out[..write];
        match st.obfs.as_mut() {
            Some(obfs) => {
                let wire = obfs.encode(packet);
                for datagram in wire.datagrams() {
                    queue_datagram(st, datagram, dest).await?;
                }
            }
            None => queue_datagram(st, packet, dest).await?,
        }
    }
}

/// Send `datagram`, or add it to the GSO run when it can join one: same
/// destination, no larger than the run's segment size (a shorter one
/// closes the run), within the kernel's segment and byte caps.
async fn queue_datagram(st: &mut State, datagram: &[u8], dest: SocketAddr) -> std::io::Result<()> {
    if !st.gso {
        return st.socket.send_to(datagram, dest).await.map(drop);
    }
    if st.batch_count > 0
        && (st.batch_dest != Some(dest)
            || datagram.len() > st.batch_seg
            || st.batch_count == udp_io::MAX_SEGMENTS
            || st.batch.len() + datagram.len() > udp_io::MAX_BATCH_BYTES)
    {
        flush_batch(st).await?;
    }
    if st.batch_count == 0 {
        st.batch_seg = datagram.len();
        st.batch_dest = Some(dest);
    }
    st.batch.extend_from_slice(datagram);
    st.batch_count += 1;
    if datagram.len() < st.batch_seg {
        flush_batch(st).await?;
    }
    Ok(())
}

/// Send the pending GSO run. A path that refuses GSO turns it off for the
/// connection and the run goes out one datagram at a time.
async fn flush_batch(st: &mut State) -> std::io::Result<()> {
    let Some(dest) = st.batch_dest.take() else {
        return Ok(());
    };
    let count = std::mem::take(&mut st.batch_count);
    let seg = st.batch_seg;
    let result = if count == 1 {
        st.socket.send_to(&st.batch, dest).await.map(drop)
    } else {
        match st.socket.send_batch(&st.batch, seg, dest).await {
            Err(e) if udp_io::gso_unsupported(&e) => {
                tracing::debug!("hysteria2: UDP GSO unavailable ({e}); sending per packet");
                st.gso = false;
                let mut r = Ok(());
                for datagram in st.batch.chunks(seg) {
                    r = st.socket.send_to(datagram, dest).await.map(drop);
                    if r.is_err() {
                        break;
                    }
                }
                r
            }
            other => other,
        }
    };
    st.batch.clear();
    result
}

/// Feed one received datagram to quiche, undoing obfs and port-hopping.
/// Returns 1 when quiche accepted it (counts toward ACK coalescing), 0 when
/// the datagram was rejected.
fn accept(st: &mut State, conn: &mut super::QuicConn, pkt: &mut [u8], from: SocketAddr) -> u32 {
    let from = st.hop.as_ref().map_or(from, |h| h.normalize_source(from));
    let info = quiche::RecvInfo { from, to: st.local };
    let accepted = match st.obfs.as_mut() {
        Some(obfs) => match obfs.decode(pkt, from) {
            Some(mut dgram) => conn.recv(&mut dgram, info),
            None => return 0,
        },
        None => conn.recv(pkt, info),
    };
    match accepted {
        Ok(_) => 1,
        Err(e) => {
            tracing::debug!("hysteria2 could not receive QUIC packet: {e}");
            0
        }
    }
}

/// Feed the datagrams queued on the socket to quiche, at most
/// [`RECV_BATCH`] reads of them (each read a GRO run of several when the
/// kernel coalesced them), undoing obfs and port-hopping.
/// Returns how many datagrams quiche accepted (ACK coalescing counts them).
fn recv_batch(st: &mut State, conn: &mut super::QuicConn, buf: &mut [u8]) -> std::io::Result<u32> {
    let mut accepted = 0u32;
    for _ in 0..RECV_BATCH {
        let Some((n, from, seg)) = st.socket.try_recv_gro(buf)? else {
            return Ok(accepted);
        };
        let from = st.hop.as_ref().map_or(from, |h| h.normalize_source(from));
        let info = quiche::RecvInfo { from, to: st.local };
        for datagram in buf[..n].chunks_mut(seg.unwrap_or(n.max(1))) {
            let received = match st.obfs.as_mut() {
                Some(obfs) => match obfs.decode(datagram, from) {
                    Some(mut dgram) => conn.recv(&mut dgram, info),
                    None => continue,
                },
                None => conn.recv(datagram, info),
            };
            match received {
                Ok(_) => accepted += 1,
                Err(e) => tracing::debug!("hysteria2 could not receive QUIC packet: {e}"),
            }
        }
    }
    Ok(accepted)
}

fn fail(ready_tx: &mut Option<oneshot::Sender<Result<bool>>>, _st: &mut State, err: Error) {
    if let Some(tx) = ready_tx.take() {
        let _ = tx.send(Err(err));
    }
}

#[cfg(test)]
#[path = "driver_tests.rs"]
mod tests;
