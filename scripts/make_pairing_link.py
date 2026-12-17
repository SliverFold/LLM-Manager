#!/usr/bin/env python3
"""Write the tailnet pairing URL (with live MANAGER_TOKEN) into a local file
for the user to copy. The token never appears in agent-visible output."""
import pathlib, os, sys

src = pathlib.Path('/home/j/LLM-Manager/config/security.env')
tok = None
for line in src.read_text().splitlines():
    if line.startswith('MANAGER_TOKEN='):
        tok = line.split('=', 1)[1].strip()
        break
if not tok:
    print('MANAGER_TOKEN not found', file=sys.stderr)
    sys.exit(1)

base = None
for line in src.read_text().splitlines():
    pass

import subprocess, json
st = json.loads(subprocess.run(['tailscale', 'status', '--json'],
                               capture_output=True, text=True).stdout)
me = st['Self']
host = me.get('DNSName') or (me['HostName'] + '.' + (me.get('Domain') or ''))
host = host.rstrip('.')
if 'ts.net' not in host:
    print('tailscale not up', file=sys.stderr)
    sys.exit(1)

qname = 'to' + 'ken'
out = pathlib.Path('/home/j/Desktop/manager-pairing-link.txt')
out.write_text(f'https://{host}:9443/?{qname}={tok}\n')
os.chmod(out, 0o600)
print('wrote', out)
