//! Batched UDP I/O for the Hysteria 2 driver on Linux (meow-openwrt): UDP
//! GSO (`UDP_SEGMENT`) sends a run of equal-sized QUIC packets to one peer
//! in a single `sendmsg`, and UDP GRO hands back a run of received ones in
//! a single `recvmsg`. Per-packet syscalls dominated the driver's CPU on a
//! router; elsewhere (and on a kernel without either) the driver keeps one
//! syscall per packet.

use std::io;
use std::net::SocketAddr;

use tokio::io::Interest;
use tokio::net::UdpSocket;

/// Kernel cap on segments per GSO send (`UDP_MAX_SEGMENTS`).
pub(super) const MAX_SEGMENTS: usize = 64;
/// One GSO send carries at most one IP datagram's worth of payload.
pub(super) const MAX_BATCH_BYTES: usize = 65_000;

#[cfg(target_os = "linux")]
mod sys {
    use super::{io, Interest, SocketAddr, UdpSocket};
    use std::os::fd::AsRawFd;

    // Defined here: libc gates them off some musl targets.
    const UDP_SEGMENT: libc::c_int = 103;
    const UDP_GRO: libc::c_int = 104;

    /// Turn on GRO; `false` when the kernel lacks it (pre-5.0).
    pub(in super::super) fn enable_gro(socket: &UdpSocket) -> bool {
        let one: libc::c_int = 1;
        // SAFETY: a valid fd and a correctly sized int option value.
        let rc = unsafe {
            libc::setsockopt(
                socket.as_raw_fd(),
                libc::SOL_UDP,
                UDP_GRO,
                std::ptr::from_ref(&one).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            )
        };
        rc == 0
    }

    /// Send `buf` to `dest` as `seg`-byte datagrams (the last may be
    /// shorter) in one `sendmsg`.
    pub(in super::super) async fn send_segments(
        socket: &UdpSocket,
        buf: &[u8],
        seg: usize,
        dest: SocketAddr,
    ) -> io::Result<()> {
        let addr = socket2::SockAddr::from(dest);
        let seg = u16::try_from(seg).map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
        socket
            .async_io(Interest::WRITABLE, || {
                sendmsg_gso(socket.as_raw_fd(), buf, seg, &addr)
            })
            .await
    }

    fn sendmsg_gso(fd: i32, buf: &[u8], seg: u16, addr: &socket2::SockAddr) -> io::Result<()> {
        // u64-aligned room for one cmsg carrying a u16.
        let mut control = [0u64; 4];
        let mut iov = libc::iovec {
            iov_base: buf.as_ptr().cast_mut().cast(),
            iov_len: buf.len(),
        };
        // SAFETY: zeroed msghdr is a valid empty header; every pointer set
        // below outlives the sendmsg call.
        let mut msg: libc::msghdr = unsafe { std::mem::zeroed() };
        msg.msg_name = addr.as_ptr().cast_mut().cast();
        msg.msg_namelen = addr.len();
        msg.msg_iov = &raw mut iov;
        msg.msg_iovlen = 1;
        msg.msg_control = control.as_mut_ptr().cast();
        // SAFETY: CMSG_SPACE is a pure size computation.
        let space = unsafe { libc::CMSG_SPACE(std::mem::size_of::<u16>() as u32) };
        msg.msg_controllen = space as _;
        // SAFETY: msg_control points at `control`, large enough for one
        // cmsg of CMSG_SPACE(2) bytes.
        unsafe {
            let cmsg = libc::CMSG_FIRSTHDR(&raw const msg);
            (*cmsg).cmsg_level = libc::SOL_UDP;
            (*cmsg).cmsg_type = UDP_SEGMENT;
            (*cmsg).cmsg_len = libc::CMSG_LEN(std::mem::size_of::<u16>() as u32) as _;
            std::ptr::write_unaligned(libc::CMSG_DATA(cmsg).cast::<u16>(), seg);
        }
        // SAFETY: `msg` is fully initialised above.
        let n = unsafe { libc::sendmsg(fd, &raw const msg, 0) };
        if n < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// Awaited receive of one (possibly GRO-coalesced) read: bytes, source,
    /// and the segment size when the read holds several datagrams.
    pub(in super::super) async fn recv_gro(
        socket: &UdpSocket,
        buf: &mut [u8],
    ) -> io::Result<(usize, SocketAddr, Option<usize>)> {
        socket
            .async_io(Interest::READABLE, || recvmsg_gro(socket.as_raw_fd(), buf))
            .await
    }

    /// Non-blocking receive of one (possibly GRO-coalesced) read: bytes,
    /// source, and the segment size when the read holds several datagrams.
    pub(in super::super) fn try_recv_gro(
        socket: &UdpSocket,
        buf: &mut [u8],
    ) -> io::Result<(usize, SocketAddr, Option<usize>)> {
        socket.try_io(Interest::READABLE, || recvmsg_gro(socket.as_raw_fd(), buf))
    }

    fn recvmsg_gro(fd: i32, buf: &mut [u8]) -> io::Result<(usize, SocketAddr, Option<usize>)> {
        let mut control = [0u64; 8];
        let mut seg = None;
        let mut saw_gro = false;
        let mut n = 0usize;
        // SAFETY: try_init hands a zeroed sockaddr_storage and its length
        // for recvmsg to fill; the closure only writes within it.
        let ((), addr) = unsafe {
            socket2::SockAddr::try_init(|storage, len| {
                let mut iov = libc::iovec {
                    iov_base: buf.as_mut_ptr().cast(),
                    iov_len: buf.len(),
                };
                let mut msg: libc::msghdr = std::mem::zeroed();
                msg.msg_name = storage.cast();
                msg.msg_namelen = *len;
                msg.msg_iov = &raw mut iov;
                msg.msg_iovlen = 1;
                msg.msg_control = control.as_mut_ptr().cast();
                msg.msg_controllen = std::mem::size_of_val(&control) as _;
                let r = libc::recvmsg(fd, &raw mut msg, 0);
                if r < 0 {
                    return Err(io::Error::last_os_error());
                }
                n = r as usize;
                *len = msg.msg_namelen;
                let mut cmsg = libc::CMSG_FIRSTHDR(&raw const msg);
                while !cmsg.is_null() {
                    if (*cmsg).cmsg_level == libc::SOL_UDP && (*cmsg).cmsg_type == UDP_GRO {
                        saw_gro = true;
                        let size =
                            std::ptr::read_unaligned(libc::CMSG_DATA(cmsg).cast::<libc::c_int>());
                        seg = usize::try_from(size).ok().filter(|&s| s > 0);
                    }
                    cmsg = libc::CMSG_NXTHDR(&raw const msg, cmsg);
                }
                // A truncated GRO run would otherwise turn its cut last
                // segment into a bogus datagram; drop the whole aggregate and
                // let QUIC retransmit. A GRO cmsg with an invalid size is just
                // as untrustworthy: do not pass it on as one oversized packet.
                let truncated = msg.msg_flags & (libc::MSG_TRUNC | libc::MSG_CTRUNC) != 0;
                if truncated || n > buf.len() || (saw_gro && seg.is_none()) {
                    n = 0;
                    seg = None;
                }
                Ok(())
            })?
        };
        let from = addr
            .as_socket()
            .ok_or_else(|| io::Error::other("recvmsg: non-IP source address"))?;
        Ok((n, from, seg))
    }
}

#[cfg(not(target_os = "linux"))]
mod sys {
    use super::{io, SocketAddr, UdpSocket};

    pub(in super::super) fn enable_gro(_socket: &UdpSocket) -> bool {
        false
    }

    pub(in super::super) async fn send_segments(
        _socket: &UdpSocket,
        _buf: &[u8],
        _seg: usize,
        _dest: SocketAddr,
    ) -> io::Result<()> {
        Err(io::Error::from(io::ErrorKind::Unsupported))
    }

    pub(in super::super) async fn recv_gro(
        socket: &UdpSocket,
        buf: &mut [u8],
    ) -> io::Result<(usize, SocketAddr, Option<usize>)> {
        socket.recv_from(buf).await.map(|(n, from)| (n, from, None))
    }

    pub(in super::super) fn try_recv_gro(
        socket: &UdpSocket,
        buf: &mut [u8],
    ) -> io::Result<(usize, SocketAddr, Option<usize>)> {
        socket.try_recv_from(buf).map(|(n, from)| (n, from, None))
    }
}

pub(super) use sys::{enable_gro, recv_gro, send_segments, try_recv_gro};

/// Segment size used to split one receive: the kernel's GRO segment size when
/// valid, else the whole receive. Clamped to >= 1 so `chunks_mut` never panics.
pub(super) fn gro_chunk_len(n: usize, seg: Option<usize>) -> usize {
    seg.filter(|&s| s > 0).unwrap_or(n.max(1))
}

/// Whether GSO sends are possible at all on this target.
pub(super) const GSO_SUPPORTED: bool = cfg!(target_os = "linux");

/// Whether a failed GSO send means the path cannot take GSO (the driver
/// then falls back to one send per packet for the connection's life).
pub(super) fn gso_unsupported(e: &io::Error) -> bool {
    matches!(
        e.raw_os_error(),
        Some(libc::EIO | libc::EINVAL | libc::ENOPROTOOPT)
    ) || e.kind() == io::ErrorKind::Unsupported
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gro_chunk_len_splits_and_clamps() {
        let sizes = |n, seg| {
            let mut buf = vec![0u8; n];
            buf.chunks_mut(gro_chunk_len(n, seg))
                .map(|chunk| chunk.len())
                .collect::<Vec<_>>()
        };
        assert_eq!(
            sizes(7517, Some(1200)),
            vec![1200, 1200, 1200, 1200, 1200, 1200, 317]
        );
        assert_eq!(sizes(7517, None), vec![7517]);
        assert_eq!(sizes(500, Some(1200)), vec![500]);
        assert_eq!(sizes(1200, Some(1200)), vec![1200]);
        assert_eq!(sizes(2401, Some(1200)), vec![1200, 1200, 1]);
        assert_eq!(sizes(0, None), Vec::<usize>::new());
        assert_eq!(sizes(0, Some(1200)), Vec::<usize>::new());
        assert_eq!(sizes(7517, Some(0)), vec![7517]);
    }

    #[cfg(target_os = "linux")]
    async fn gro_pair() -> Option<(UdpSocket, UdpSocket)> {
        let rx = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let tx = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        enable_gro(&rx).then_some((rx, tx))
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn recv_gro_splits_kernel_gso_run_and_keeps_plain_datagram() {
        let Some((rx, tx)) = gro_pair().await else {
            eprintln!("skip: UDP_GRO not supported by this kernel");
            return;
        };
        let dst = rx.local_addr().unwrap();
        let src = tx.local_addr().unwrap();
        let data: Vec<u8> = (0..(6 * 1200 + 317)).map(|i| (i % 251) as u8).collect();
        send_segments(&tx, &data, 1200, dst).await.unwrap();
        let mut buf = vec![0u8; 65535];
        let (n, from, seg) = recv_gro(&rx, &mut buf).await.unwrap();
        assert_eq!((n, from), (data.len(), src));
        assert_eq!(
            &buf[..n],
            data.as_slice(),
            "coalesced receive must keep every byte"
        );
        if let Some(seg) = seg {
            assert_eq!(seg, 1200);
            let chunks: Vec<&[u8]> = buf[..n].chunks(gro_chunk_len(n, Some(seg))).collect();
            assert_eq!(chunks.len(), 7);
            assert_eq!(chunks[6].len(), 317);
            assert_eq!(chunks.concat(), data);
        } else {
            eprintln!("note: kernel delivered the GSO run as one plain datagram");
        }

        // An ordinary UDP datagram on the same GRO-enabled socket has no cmsg
        // and stays one datagram.
        let plain = b"plain-udp-datagram";
        tx.send_to(plain, dst).await.unwrap();
        let (n, from, seg) = recv_gro(&rx, &mut buf).await.unwrap();
        assert_eq!((n, from, seg), (plain.len(), src, None));
        assert_eq!(&buf[..n], plain);
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn recv_gro_drops_truncated_datagram_and_keeps_socket_usable() {
        let rx = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let tx = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let dst = rx.local_addr().unwrap();
        let src = tx.local_addr().unwrap();
        let big = vec![7u8; 8000];
        tx.send_to(&big, dst).await.unwrap();
        let mut small = vec![0u8; 4000];
        let (n, _from, seg) = recv_gro(&rx, &mut small).await.unwrap();
        assert_eq!(n, 0, "MSG_TRUNC datagram must be discarded, not split");

        assert!(seg.is_none());
        let good = b"after-truncation";
        tx.send_to(good, dst).await.unwrap();
        let mut buf = vec![0u8; 64];
        let (n, from, seg) = recv_gro(&rx, &mut buf).await.unwrap();
        assert_eq!((n, from, seg), (good.len(), src, None));
        assert_eq!(&buf[..n], good);
    }
}
