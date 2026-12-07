#!/usr/bin/env python3
"""Run basalt-bench once and save the result with the options it ran with.

Args: <out.json> <request-json>
  request: {exe, model, model_name, options, suite, gpu}
basalt-bench writes its progress to stderr (streamed here, so the job log
shows it live) and the JSON report to stdout (captured and saved).
"""
import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import basalt_tools  # noqa: E402


def main():
    out, req = sys.argv[1], json.loads(sys.argv[2])
    cmd = basalt_tools.bench_command(req['exe'], req['model'], req['options'], req['suite'])
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=str(req.get('gpu', 0)))
    print('$ ' + ' '.join(cmd), flush=True)
    started = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                            cwd=os.path.dirname(os.path.dirname(req['exe'])))
    chunks = []
    reader = threading.Thread(target=lambda: chunks.append(proc.stdout.read()), daemon=True)
    reader.start()
    for line in iter(proc.stderr.readline, b''):
        sys.stdout.write(line.decode('utf-8', errors='replace'))
        sys.stdout.flush()
    proc.wait()
    reader.join(timeout=30)
    text = b''.join(chunks).decode('utf-8', errors='replace')
    rec = {'model': req['model_name'], 'options': req['options'], 'suite': req['suite'],
           'gpu': req.get('gpu', 0), 'started': started, 'seconds': round(time.time() - started),
           'exit_code': proc.returncode}
    try:
        report = json.loads(text[text.index('{'):]) if '{' in text else None
    except ValueError:
        report = None
    if proc.returncode != 0 or not report:
        rec['status'] = 'failed'
        rec['error'] = f'basalt-bench exit {proc.returncode}' if proc.returncode else 'no JSON report'
    else:
        rec['status'] = 'done'
        rec['summary'] = basalt_tools.summarize(report)
        rec['engine_args'] = report.get('engine_args', '')
        rec['report'] = report
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(rec, f, indent=1)
    if rec['status'] == 'done':
        s = rec['summary']
        print(f"\nRESULT decode {s['decode_tps']} tok/s; " +
              ', '.join(f'{k} {v}' for k, v in s['tests'].items()), flush=True)
        return 0
    print('\nFAILED: ' + rec['error'], flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
