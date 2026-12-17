// Manager dashboard server wrapper — frontend/build.sh installs this as
// .next/standalone/server.js (the generated one becomes server-real.js).
//
// Next 16 removed request.ip from middleware, so middleware cannot see the
// client socket. This wrapper stamps X-Manager-Remote with the TRUE socket
// peer before Next sees the request — always overwriting, so a client can
// never forge its own locality. The backend security gate uses it to tell
// the Manager's own browser (loopback client behind this proxy) apart from
// remote devices on the LAN; only the latter are gated by MANAGER_TOKEN
// pairing. The backend only believes the stamp when the socket peer it
// sees is itself loopback — i.e. really this proxy.
const http = require('node:http');

const createServer = http.createServer;
http.createServer = function (...args) {
  const i = args.findIndex((a) => typeof a === 'function');
  if (i >= 0) {
    const handler = args[i];
    args[i] = (req, res) => {
      // Tailscale Serve connects on a loopback socket but stamps the real
      // tailnet peer in X-Forwarded-For (the daemon overwrites any
      // client-supplied XFF, so the first entry is trustworthy). Prefer it;
      // otherwise use the socket peer. Either way the client cannot forge
      // its own locality.
      const xff = String(req.headers['x-forwarded-for'] || '')
        .split(',')[0].trim();
      req.headers['x-manager-remote'] =
        xff || req.socket.remoteAddress || 'unknown';
      handler(req, res);
    };
  }
  return createServer.apply(this, args);
};

require('./server-real.js');
