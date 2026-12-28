//! Binding a port so that the process which bound it actually owns it.
//!
//! Every listener in this project (the shell's frontend port, the shim's
//! public ports, the shim's admin port) goes through [`bind_owned`], because
//! the socket options that decide port ownership are the one place where
//! Windows and POSIX disagree in a way that silently breaks the manager:
//!
//! * POSIX: SO_REUSEADDR is about TIME_WAIT only. The kernel refuses an
//!   overlap on its own, so a second bind of a live port fails.
//! * Windows: SO_REUSEADDR is the *permissive* flag. Another socket that sets
//!   it can bind the very address:port you are already serving and take over
//!   its traffic, and there is no wildcard/specific overlap rule either, so a
//!   bind on 0.0.0.0:port succeeds on top of someone else's 127.0.0.1:port.
//!   The first Windows CI run of the Rust port hit this: the "listener that
//!   cannot bind is dropped from /stats" test (the Dec 7 rule) never triggered
//!   because the shim's bind over the squatter just worked.
//!   The Windows answer is SO_EXCLUSIVEADDRUSE — set BEFORE bind() (socket2:
//!   "This option must be set before calling bind() to have any effect"), and
//!   never together with SO_REUSEADDR, which cancels it.
//!
//! What exclusivity guarantees is about OUR sockets: the listener that bound a
//! port first owns it, so a second instance — a restart that raced a shutdown,
//! or two cards sharing a public_port — is refused instead of quietly
//! split-serving the port while both report healthy. A third-party socket that
//! never asked for exclusivity can still shadow the port on Windows; no option
//! on the *later* bind prevents that.
//!
//! shim.py's `_Server` does the same thing on the Python side
//! (allow_reuse_address on POSIX, SO_EXCLUSIVEADDRUSE on Windows), so a Rust
//! shim and a Python shim cannot out-bind each other either.

use std::io;
use std::net::{IpAddr, SocketAddr, ToSocketAddrs};

use socket2::{Domain, Socket, Type};
use tokio::net::TcpListener;

/// Bind `host:port` and claim the port for this process.
///
/// `host` may be an IP literal or a name; an IPv4 answer is preferred so the
/// listener shape matches what the Python backend and the cards expect.
// ...and one more thing that has to agree across crates: where `~` is
// (`mod home`). The shell, the shim's pidfile default and the backend all
// expand it, and on Windows `$HOME` is NOT the answer — see that module.
pub mod home;

pub fn bind_owned(host: &str, port: u16) -> io::Result<TcpListener> {
    let addr = resolve(host, port)?;
    let domain = if addr.is_ipv4() {
        Domain::IPV4
    } else {
        Domain::IPV6
    };
    let sock = Socket::new(domain, Type::STREAM, None)?;
    set_ownership(&sock)?;
    sock.bind(&addr.into())?;
    sock.listen(128)?;
    sock.set_nonblocking(true)?;
    // socket2 hands the bound, listening socket to std and tokio adopts it
    // (tokio's own builder would not let us set the Windows-only option).
    let std_listener: std::net::TcpListener = sock.into();
    TcpListener::from_std(std_listener)
}

/// The platform-specific half, split out so the option rules are testable and
/// visible on their own.
fn set_ownership(sock: &Socket) -> io::Result<()> {
    #[cfg(unix)]
    sock.set_reuse_address(true)?;
    // On Windows SO_REUSEADDR is the flag that lets another socket take the
    // port over, so the flag here is the opposite one.
    #[cfg(windows)]
    sock.set_exclusive_address(true)?;
    Ok(())
}

fn resolve(host: &str, port: u16) -> io::Result<SocketAddr> {
    if let Ok(ip) = host.parse::<IpAddr>() {
        return Ok(SocketAddr::new(ip, port));
    }
    let mut fallback = None;
    for addr in host.to_socket_addrs()? {
        if addr.is_ipv4() {
            return Ok(addr);
        }
        fallback.get_or_insert(addr);
    }
    fallback.ok_or_else(|| {
        io::Error::new(io::ErrorKind::AddrNotAvailable, format!("cannot resolve {host}"))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_literals_and_names() {
        assert_eq!(
            resolve("127.0.0.1", 3000).unwrap(),
            "127.0.0.1:3000".parse::<SocketAddr>().unwrap()
        );
        assert_eq!(
            resolve("::1", 3000).unwrap(),
            "[::1]:3000".parse::<SocketAddr>().unwrap()
        );
        assert!(resolve("no-such-host.invalid", 1).is_err());
    }

    #[tokio::test]
    async fn the_first_bind_owns_the_port_on_both_os() {
        // The whole point of the module: a second bind of a port another
        // instance is still holding must FAIL, not "succeed" and split the
        // traffic. On Windows this only holds because the first bind set
        // SO_EXCLUSIVEADDRUSE before binding — exactly what bind_owned does.
        let probe = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = probe.local_addr().unwrap().port();
        drop(probe);

        let first = bind_owned("127.0.0.1", port).expect("first bind");
        let second = bind_owned("127.0.0.1", port);
        assert!(
            second.is_err(),
            "a second bind of a held port must be refused, got a listener"
        );
        drop(first);

        // and once it is released, the bind works again (no permanent lock)
        let again = bind_owned("127.0.0.1", port).expect("rebind after release");
        assert_eq!(again.local_addr().unwrap().port(), port);
    }

    #[tokio::test]
    async fn wildcard_bind_is_refused_over_a_held_specific_port() {
        // The Windows hole this module exists for: 0.0.0.0 stacked over
        // 127.0.0.1 on the same port. Our own binds refuse it on both OSes.
        let probe = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = probe.local_addr().unwrap().port();
        drop(probe);

        let held = bind_owned("127.0.0.1", port).expect("specific bind");
        let stacked = bind_owned("0.0.0.0", port);
        assert!(
            stacked.is_err(),
            "0.0.0.0 must not stack over a port we already own"
        );
        drop(held);
    }
}
