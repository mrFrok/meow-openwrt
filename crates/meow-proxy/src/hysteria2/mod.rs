mod auth;
#[cfg(hy2_quiche)]
mod bufpool;
mod client;
mod config;
#[cfg(hy2_quiche)]
mod driver;
#[cfg(not(hy2_quiche))]
#[path = "driver_quinn.rs"]
mod driver;
mod error;
mod obfs;
mod params;
mod proto;
mod qpack;
mod tcp;
#[cfg(hy2_quiche)]
mod tls;
mod udp;
#[cfg(hy2_quiche)]
mod udp_io;

/// The hysteria2 QUIC connection: quiche with recycled stream buffers.
#[cfg(hy2_quiche)]
pub(crate) type QuicConn = quiche::Connection<bufpool::PoolFactory>;

pub use client::{ReconnectableClient, DEFAULT_QUIC_CONNECTIONS, MAX_QUIC_CONNECTIONS};
pub use config::{Config, ObfsConfig, ReceiveWindows};
#[cfg(test)]
pub(crate) use driver::Cmd;
pub use error::{Error, Result};
pub(crate) use obfs::gecko_packet_sizes;
/// Adapter-side bound for `host:port` datagram addresses (issue #657).
pub use proto::MAX_ADDRESS_LENGTH;
pub use tcp::DuplexStream;
pub use udp::UdpSession;
pub(crate) use udp::{UdpCloseState, UdpSessionCloser};
