//! `UdpSession`: proxied UDP over hysteria2 QUIC datagrams, bridged to the
//! driver over channels. Sending forwards `(addr, data)` to the driver, which
//! fragments and encodes; receiving pulls decoded `UdpMessage`s the driver
//! routed here and reassembles fragments.

use super::driver::Cmd;
use super::proto::{UdpMessage, MAX_UDP_SIZE};
use super::{Error, Result};
use meow_common::atomic::{AtomicU, Uint};
use std::collections::HashMap;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};
use tokio::sync::{mpsc, watch};

const FRAGMENT_TTL: Duration = Duration::from_secs(10);

const CLOSE_BIT: u8 = 1;
const SESSION_DONE_BIT: u8 = 2;
const DRIVER_DONE_BIT: u8 = 4;

/// Shared close/settlement state for one UDP association. `close` is
/// synchronous admission control; the two done bits are independent
/// barriers for the adapter command task and the driver's QUIC queue.
#[derive(Clone)]
pub(crate) struct UdpCloseState {
    inner: std::sync::Arc<UdpCloseInner>,
}

struct UdpCloseInner {
    bits: AtomicU,
    changed: watch::Sender<u8>,
}

impl UdpCloseState {
    pub(crate) fn new() -> Self {
        let (changed, _) = watch::channel(0u8);
        Self {
            inner: std::sync::Arc::new(UdpCloseInner {
                bits: AtomicU::new(0),
                changed,
            }),
        }
    }

    fn bits(&self) -> u8 {
        self.inner.bits.load(Ordering::Acquire) as u8
    }

    fn set(&self, bit: u8) {
        self.inner.bits.fetch_or(Uint::from(bit), Ordering::AcqRel);
        self.inner.changed.send_modify(|bits| *bits |= bit);
    }

    pub(crate) fn close(&self) {
        self.set(CLOSE_BIT);
    }

    pub(crate) fn is_closed(&self) -> bool {
        self.bits() & CLOSE_BIT != 0
    }

    pub(crate) fn mark_session_done(&self) {
        self.set(SESSION_DONE_BIT);
    }

    pub(crate) fn mark_driver_done(&self) {
        self.set(DRIVER_DONE_BIT);
    }

    pub(crate) fn same(a: &Self, b: &Self) -> bool {
        std::sync::Arc::ptr_eq(&a.inner, &b.inner)
    }

    pub(crate) async fn wait_closed(&self) {
        if self.is_closed() {
            return;
        }
        let mut rx = self.inner.changed.subscribe();
        while !self.is_closed() {
            if rx.changed().await.is_err() {
                return;
            }
        }
    }

    pub(crate) async fn quiesced(&self) {
        const DONE: u8 = SESSION_DONE_BIT | DRIVER_DONE_BIT;
        if self.bits() & DONE != DONE {
            let mut rx = self.inner.changed.subscribe();
            while self.bits() & DONE != DONE {
                if rx.changed().await.is_err() {
                    return;
                }
            }
        }
    }
}

/// A lightweight close handle that survives moving the session into its
/// adapter task.
#[derive(Clone)]
pub(crate) struct UdpSessionCloser {
    session_id: u32,
    cmd_tx: mpsc::Sender<Cmd>,
    close: UdpCloseState,
}

impl UdpSessionCloser {
    pub(crate) fn close(&self) {
        self.close.close();
        if matches!(
            self.cmd_tx.try_send(Cmd::UnregisterUdp {
                session_id: self.session_id,
            }),
            Err(mpsc::error::TrySendError::Closed(_))
        ) {
            self.close.mark_driver_done();
        }
    }

    pub(crate) fn state(&self) -> &UdpCloseState {
        &self.close
    }
}

/// The reply object owns admission until the receiver explicitly unpacks it;
/// cancellation before that point therefore closes the inserted session and
/// lets the driver's ordinary close scan reclaim both registries.
pub(crate) struct UdpRegistration {
    session_id: u32,
    packets: Option<mpsc::Receiver<UdpMessage>>,
    close: Option<UdpCloseState>,
}

impl UdpRegistration {
    pub(crate) fn new(
        session_id: u32,
        packets: mpsc::Receiver<UdpMessage>,
        close: UdpCloseState,
    ) -> Self {
        Self {
            session_id,
            packets: Some(packets),
            close: Some(close),
        }
    }

    pub(crate) fn into_parts(mut self) -> (u32, mpsc::Receiver<UdpMessage>, UdpCloseState) {
        let packets = self.packets.take().expect("registration packets once");
        let close = self.close.take().expect("registration close state once");
        (self.session_id, packets, close)
    }
}

impl Drop for UdpRegistration {
    fn drop(&mut self) {
        if let Some(close) = self.close.take() {
            close.close();
        }
    }
}

pub struct UdpSession {
    session_id: u32,
    cmd_tx: mpsc::Sender<Cmd>,
    packets: mpsc::Receiver<UdpMessage>,
    close: UdpCloseState,
    defragger: UdpDefragger,
}

impl UdpSession {
    pub(crate) fn new(
        session_id: u32,
        cmd_tx: mpsc::Sender<Cmd>,
        packets: mpsc::Receiver<UdpMessage>,
        close: UdpCloseState,
    ) -> Self {
        Self {
            session_id,
            cmd_tx,
            packets,
            close,
            defragger: UdpDefragger::new(),
        }
    }

    /// Queue one datagram for `addr` — the session form of
    /// [`UdpSender::send`], for callers that do not need the separate half.
    pub fn send(&self, data: &[u8], addr: impl Into<smol_str::SmolStr>) -> Result<()> {
        self.sender().send(data, addr)
    }

    /// The send half, usable while a reader awaits [`Self::recv`].
    pub fn sender(&self) -> UdpSender {
        UdpSender {
            session_id: self.session_id,
            cmd_tx: self.cmd_tx.clone(),
            close: self.close.clone(),
        }
    }

    pub(crate) fn close_state(&self) -> UdpCloseState {
        self.close.clone()
    }

    pub(crate) fn closer(&self) -> UdpSessionCloser {
        UdpSessionCloser {
            session_id: self.session_id,
            cmd_tx: self.cmd_tx.clone(),
            close: self.close.clone(),
        }
    }

    pub async fn recv(&mut self) -> Result<(Vec<u8>, smol_str::SmolStr)> {
        loop {
            let message = self.packets.recv().await.ok_or(Error::Closed)?;
            // A malformed fragment set is one bad datagram, not a reason to
            // tear down the whole UDP association (upstream drops it too).
            match self.defragger.feed(message) {
                Ok(Some(message)) => return Ok((message.data, message.addr)),
                Ok(None) | Err(_) => continue,
            }
        }
    }
}

/// The send half of a [`UdpSession`] (meow-openwrt): sending is a
/// non-blocking hand-off to the driver, so it needs no task of its own.
#[derive(Clone)]
pub struct UdpSender {
    session_id: u32,
    cmd_tx: mpsc::Sender<Cmd>,
    close: UdpCloseState,
}

impl UdpSender {
    pub fn send(&self, data: &[u8], addr: impl Into<smol_str::SmolStr>) -> Result<()> {
        send_udp(
            &self.cmd_tx,
            self.session_id,
            data,
            addr.into(),
            self.close.clone(),
        )
    }
}

fn send_udp(
    cmd_tx: &mpsc::Sender<Cmd>,
    session_id: u32,
    data: &[u8],
    addr: smol_str::SmolStr,
    close: UdpCloseState,
) -> Result<()> {
    if close.is_closed() {
        return Err(Error::Closed);
    }
    if data.len() > MAX_UDP_SIZE {
        return Err(Error::protocol("UDP payload is too large"));
    }
    if cmd_tx.capacity() == 0 && !cmd_tx.is_closed() {
        return Ok(());
    }
    match cmd_tx.try_send(Cmd::SendUdp {
        session_id,
        addr,
        data: data.to_vec(),
        close,
    }) {
        // A full driver queue is congestion, not a dead session: drop
        // the datagram as UDP would (meow-openwrt). Reporting `Closed`
        // made the caller tear the association down and open a new one
        // — a new server-side socket and source port mid-flow, which
        // connected UDP peers (iperf3, QUIC, games) then ignore.
        Ok(()) | Err(mpsc::error::TrySendError::Full(_)) => Ok(()),
        Err(mpsc::error::TrySendError::Closed(_)) => Err(Error::Closed),
    }
}

impl Drop for UdpSession {
    fn drop(&mut self) {
        self.close.close();
        if matches!(
            self.cmd_tx.try_send(Cmd::UnregisterUdp {
                session_id: self.session_id,
            }),
            Err(mpsc::error::TrySendError::Closed(_))
        ) {
            self.close.mark_driver_done();
        }
    }
}

const MAX_PENDING_DEFRAG_PACKETS: usize = 64;
/// Cap fragments held across all pending packet IDs. A legitimate 4 KiB
/// message needs only a handful of fragments; 1024 bounds metadata even
/// when a peer sends 255-fragment packets.
const MAX_PENDING_DEFRAG_FRAGMENTS: usize = 1024;

struct UdpDefragger {
    packets: HashMap<u16, FragmentPacket>,
}

impl UdpDefragger {
    fn new() -> Self {
        Self {
            packets: HashMap::new(),
        }
    }

    fn feed(&mut self, message: UdpMessage) -> Result<Option<UdpMessage>> {
        if message.frag_count == 0 {
            // A zero-fragment packet cannot be reassembled; drop it like
            // any other single bad datagram.
            return Ok(None);
        }
        if message.frag_count == 1 {
            return Ok(Some(message));
        }
        // Only fragmented messages touch the map; whole ones (nearly all)
        // skip the clock read and the scan.
        self.evict_stale();
        if message.frag_id >= message.frag_count {
            return Ok(None);
        }
        if !self.packets.contains_key(&message.packet_id)
            && self.packets.len() >= MAX_PENDING_DEFRAG_PACKETS
        {
            return Ok(None);
        }
        let pending_fragments: usize = self.packets.values().map(|p| p.fragments.len()).sum();
        if pending_fragments >= MAX_PENDING_DEFRAG_FRAGMENTS {
            return Ok(None);
        }

        let total = message.frag_count;
        let packet_id = message.packet_id;
        let item = self
            .packets
            .entry(packet_id)
            .or_insert_with(|| FragmentPacket::new(total));
        if item.total != total {
            *item = FragmentPacket::new(total);
        }
        if item.fragments.iter().any(|(id, _)| *id == message.frag_id) {
            return Ok(None);
        }
        if item.bytes.saturating_add(message.data.len()) > MAX_UDP_SIZE {
            // Drop the malformed set wholesale instead of growing it.
            self.packets.remove(&message.packet_id);
            return Ok(None);
        }
        item.bytes += message.data.len();
        item.fragments.push((message.frag_id, message));
        item.received += 1;
        if item.received != usize::from(total) {
            return Ok(None);
        }
        let item = self
            .packets
            .remove(&packet_id)
            .expect("fragment packet exists");
        Ok(reassemble(item))
    }

    fn evict_stale(&mut self) {
        let now = Instant::now();
        self.packets
            .retain(|_, item| now.duration_since(item.created) <= FRAGMENT_TTL);
    }
}

struct FragmentPacket {
    created: Instant,
    total: u8,
    fragments: Vec<(u8, UdpMessage)>,
    received: usize,
    bytes: usize,
}

impl FragmentPacket {
    fn new(total: u8) -> Self {
        Self {
            created: Instant::now(),
            total,
            fragments: Vec::with_capacity(usize::from(total).min(16)),
            received: 0,
            bytes: 0,
        }
    }
}

/// Reassemble a complete sparse fragment set; `None` if fragments are
/// missing/duplicated or the summed payload exceeds the protocol limit.
fn reassemble(mut item: FragmentPacket) -> Option<UdpMessage> {
    let total = usize::from(item.total);
    if item.fragments.len() != total {
        return None;
    }
    item.fragments.sort_unstable_by_key(|(id, _)| *id);
    if item
        .fragments
        .iter()
        .enumerate()
        .any(|(i, (id, _))| usize::from(*id) != i)
    {
        return None;
    }
    let first = &item.fragments[0].1;
    if item.bytes > MAX_UDP_SIZE {
        return None;
    }
    let mut data = Vec::with_capacity(item.bytes);
    for (_, fragment) in &item.fragments {
        data.extend_from_slice(&fragment.data);
    }
    Some(UdpMessage {
        session_id: first.session_id,
        packet_id: first.packet_id,
        frag_id: 0,
        frag_count: 1,
        addr: first.addr.clone(),
        data,
    })
}

#[cfg(test)]
mod tests {
    /// A full driver queue drops the datagram; only a gone driver fails.
    #[test]
    fn send_drops_on_full_queue_and_fails_only_when_closed() {
        let (tx, rx) = mpsc::channel(1);
        let (_ptx, prx) = mpsc::channel(1);
        let udp_session = super::UdpSession::new(7, tx, prx, super::UdpCloseState::new());
        let session = udp_session.sender();
        let to = || smol_str::SmolStr::new("1.2.3.4:5");
        session.send(b"a", to()).expect("queued");
        session
            .send(b"b", to())
            .expect("full queue drops, session stays up");
        drop(rx);
        assert!(session.send(b"c", to()).is_err(), "driver gone");
    }

    use super::*;

    #[test]
    fn defragger_reassembles_in_order() {
        let mut defragger = UdpDefragger::new();
        let first = UdpMessage {
            session_id: 1,
            packet_id: 2,
            frag_id: 0,
            frag_count: 2,
            addr: "127.0.0.1:53".into(),
            data: b"he".to_vec(),
        };
        let second = UdpMessage {
            frag_id: 1,
            data: b"llo".to_vec(),
            ..first.clone()
        };
        assert!(defragger.feed(first).unwrap().is_none());
        let complete = defragger.feed(second).unwrap().unwrap();
        assert_eq!(complete.data, b"hello");
    }

    #[test]
    fn defragger_caps_pending_bytes_and_drops_oversized_sets() {
        let mut defragger = UdpDefragger::new();
        let mut total = 0usize;
        for frag_id in 0..=1 {
            let message = UdpMessage {
                session_id: 1,
                packet_id: 9,
                frag_id,
                frag_count: 2,
                addr: "127.0.0.1:53".into(),
                data: vec![0u8; MAX_UDP_SIZE / 2 + 1],
            };
            total += message.data.len();
            assert!(defragger.feed(message).unwrap().is_none());
        }
        assert!(total > MAX_UDP_SIZE);
        assert!(
            !defragger.packets.contains_key(&9),
            "oversized fragment set must be dropped once it exceeds MAX_UDP_SIZE"
        );

        // A valid fragmented datagram still reassembles afterwards.
        let a = UdpMessage {
            session_id: 1,
            packet_id: 10,
            frag_id: 0,
            frag_count: 2,
            addr: "127.0.0.1:53".into(),
            data: b"ok".to_vec(),
        };
        let b = UdpMessage {
            frag_id: 1,
            data: b"!".to_vec(),
            ..a.clone()
        };
        assert!(defragger.feed(a).unwrap().is_none());
        let done = defragger.feed(b).unwrap().unwrap();
        assert_eq!(done.data, b"ok!");
    }

    #[test]
    fn defragger_rejects_fragments_past_the_session_fragment_cap() {
        let mut defragger = UdpDefragger::new();
        for pid in 0..MAX_PENDING_DEFRAG_PACKETS as u16 {
            for frag in 0..20u8 {
                let message = UdpMessage {
                    session_id: 1,
                    packet_id: pid,
                    frag_id: frag,
                    frag_count: 255,
                    addr: "127.0.0.1:53".into(),
                    data: vec![1],
                };
                assert!(defragger.feed(message).unwrap().is_none());
            }
        }
        let held: usize = defragger.packets.values().map(|p| p.fragments.len()).sum();
        assert!(
            held <= MAX_PENDING_DEFRAG_FRAGMENTS,
            "fragment metadata must stay bounded: {held}"
        );
    }

    #[test]
    fn defragger_drops_zero_frag_count_and_caps_pending_entries() {
        let mut defragger = UdpDefragger::new();
        let zero = UdpMessage {
            session_id: 1,
            packet_id: 1,
            frag_id: 0,
            frag_count: 0,
            addr: "127.0.0.1:53".into(),
            data: b"bad".to_vec(),
        };
        assert!(defragger.feed(zero).unwrap().is_none());

        // Fill table to MAX_PENDING_DEFRAG_PACKETS; extra packet IDs must be dropped.
        for pid in 0..(MAX_PENDING_DEFRAG_PACKETS as u16 + 10) {
            let frag = UdpMessage {
                session_id: 1,
                packet_id: pid,
                frag_id: 0,
                frag_count: 2,
                addr: "127.0.0.1:53".into(),
                data: b"x".to_vec(),
            };
            assert!(defragger.feed(frag).unwrap().is_none());
        }
        assert_eq!(defragger.packets.len(), MAX_PENDING_DEFRAG_PACKETS);
    }
}
