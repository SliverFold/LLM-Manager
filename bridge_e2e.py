# E2E: Tauri window shell bridge (fixture page, live stack untouched)
import json, os, subprocess, sys, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 9121
results = {}

PAGE = """<!doctype html><html><body><h1>bridge fixture</h1><script>
async function post(name, val){
  try { await fetch('/result', {method:'POST', headers:{'content-type':'application/json'},
    body: JSON.stringify({name, val})}); } catch(e){}
}
(async () => {
  await new Promise(r => setTimeout(r, 600));           // let init script settle
  const api = window.pywebview && window.pywebview.api;
  post('shim_present', !!(api && api.app_kind && api.copy_text && api.open_webui && api.open_external && api.set_theme));
  if (!api) return;
  try { post('app_kind', await api.app_kind()); } catch(e){ post('app_kind', 'ERR:'+e); }
  try { post('copy_text', await api.copy_text('LM_BRIDGE_TOKEN_42')); } catch(e){ post('copy_text', 'ERR:'+e); }
  // best-effort read-back through the page's own paste path (evidence the
  // write landed in the real clipboard, not just returned Ok)
  try { await new Promise(r=>setTimeout(r,300)); post('paste_back', await navigator.clipboard.readText()); } catch(e){ post('paste_back', 'ERR:'+String(e).slice(0,60)); }
  try { post('set_theme', await api.set_theme('dark')); } catch(e){ post('set_theme', 'ERR:'+e); }
  try { post('open_webui_ok', await api.open_webui('http://127.0.0.1:%d/ui', 'Fixture Tab')); } catch(e){ post('open_webui_ok', 'ERR:'+e); }
  try { post('open_webui_bad', String(await api.open_webui('http://example.com/', 'evil'))); } catch(e){ post('open_webui_bad', 'REJECTED:'+String(e).slice(0,80)); }
  post('done', true);
})();
</script></body></html>""" % PORT

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith('/result'):
            self.send_error(404); return
        body = PAGE.encode() if self.path in ('/', '/ui') else b'{}'
        self.send_response(200); self.send_header('content-type', 'text/html')
        self.send_header('content-length', str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get('content-length', 0))
        try:
            d = json.loads(self.rfile.read(n))
            results[d['name']] = d['val']
        except Exception as e:
            print('post parse fail:', e)
        self.send_response(204); self.end_headers()

srv = HTTPServer(('127.0.0.1', PORT), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()

env = dict(os.environ, WAYLAND_DISPLAY='wayland-1', XDG_RUNTIME_DIR='/run/user/1000',
           GDK_BACKEND='wayland')
winlog = open('/tmp/lm_win.log', 'w')
proc = subprocess.Popen(['target/debug/manager-window',
    '--url', f'http://127.0.0.1:{PORT}/', '--title', 'Bridge Test'],
    env=env, stdout=winlog, stderr=winlog)

deadline = time.time() + 30
while time.time() < deadline and not results.get('done'):
    time.sleep(0.5)
time.sleep(1.0)
proc.terminate(); winlog.close(); srv.shutdown()

print('--- bridge results (JS -> Rust round trips) ---')
for k in ('shim_present','app_kind','copy_text','paste_back','set_theme','open_webui_ok','open_webui_bad'):
    print(f'{k:16} = {results.get(k, "(missing)")}')
print('--- window stderr markers ---')
log = open('/tmp/lm_win.log').read()
for m in ('copy_text', 'set_theme', 'open_webui: http', 'non-local host'):
    print(f'{m:22} ->', 'YES' if m in log else 'no')

ok = (results.get('shim_present') is True
      and results.get('app_kind') == 'rust-window'
      and results.get('copy_text') is True
      and results.get('set_theme') is True
      and results.get('open_webui_ok') is True
      and str(results.get('open_webui_bad','')).startswith('REJECTED'))
print('BRIDGE E2E:', 'PASS' if ok else 'FAIL')
sys.exit(0 if ok else 1)
