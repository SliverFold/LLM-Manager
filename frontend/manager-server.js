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
      req.headers['x-manager-remote'] =
        req.socket.remoteAddress || 'unknown';
      handler(req, res);
    };
  }
  return createServer.apply(this, args);
};

require('./server-real.js');
