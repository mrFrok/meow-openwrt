//! Mirrors `meow-transport`'s backend choice for the one config-side check
//! that needs BoringSSL: the `listeners: - type: vless` certificate/key
//! pairing check runs the TLS acceptor's own validation. `meow-config`
//! always enables `meow-transport/tls`, so BoringSSL is the backend exactly
//! on a little-endian target unless `MEOW_TLS_BACKEND=rustls` forces the
//! rustls path (the host-side big-endian rehearsal).
fn main() {
    println!("cargo::rustc-check-cfg=cfg(boring)");
    println!("cargo::rerun-if-env-changed=MEOW_TLS_BACKEND");
    let little = std::env::var("CARGO_CFG_TARGET_ENDIAN").as_deref() == Ok("little");
    let forced_rustls = std::env::var("MEOW_TLS_BACKEND").as_deref() == Ok("rustls");
    if little && !forced_rustls {
        println!("cargo::rustc-cfg=boring");
    }
}
