"""Deterministic prompt builders (seeded): prose, multi-file source code,
documentation, needles at known positions and an end-of-prompt sentinel
that catches silent truncation (a lost final instruction).

Context sizes are binary token counts (1 Ki = 1024 tokens); the exact
token count a request really had comes from the engine's usage report.
"""
import random
import re

KI = 1024
CTX_POINTS = [1 * KI, 4 * KI, 8 * KI, 16 * KI, 32 * KI, 64 * KI, 96 * KI, 128 * KI,
              150 * KI, 192 * KI, 256 * KI, 512 * KI, 1024 * KI]

_WORDS = ('system memory latency buffer kernel thread scheduler cache vector matrix token stream '
          'request queue worker module adapter config runtime metric sample window layer tensor '
          'device host driver signal handler router service client server parser index record '
          'batch shard replica cluster region policy budget profile report summary detail value').split()


def ctx_label(tokens):
    if tokens % (KI * KI) == 0:
        return f'{tokens // (KI * KI)}Mi'
    if tokens % KI == 0:
        return f'{tokens // KI}Ki'
    return str(tokens)


def filter_ladder(max_ctx, output_tokens, user_max=None, user_points=None, mem_ok=None):
    """Candidate context points that fit: below the configured max context
    with room for the output, under the user's cap, and (optionally) a
    mem_ok(tokens) -> (bool, reason) check. Returns [{tokens, label,
    prompt_tokens, skip}] with skip=None for points to run."""
    pts = sorted(set(int(p) for p in (user_points or CTX_POINTS) if int(p) > 0))
    out = []
    for p in pts:
        prompt = p - int(output_tokens) - 64  # chat template + margin
        skip = None
        if max_ctx and p > int(max_ctx):
            skip = f'above configured context {max_ctx}'
        elif user_max and p > int(user_max):
            skip = f'above your limit {user_max}'
        elif prompt < 256:
            skip = 'no room for the output tokens'
        elif mem_ok is not None:
            ok, why = mem_ok(p)
            if not ok:
                skip = why
        out.append({'tokens': p, 'label': ctx_label(p), 'prompt_tokens': max(0, prompt), 'skip': skip})
    # the configured max itself is always a test point when it is not on the ladder
    if max_ctx and int(max_ctx) not in pts and (not user_max or int(max_ctx) <= int(user_max)):
        p = int(max_ctx)
        prompt = p - int(output_tokens) - 64
        if prompt >= 256:
            ok, why = mem_ok(p) if mem_ok else (True, None)
            out.append({'tokens': p, 'label': ctx_label(p), 'prompt_tokens': prompt,
                        'skip': None if ok else why})
    out.sort(key=lambda r: r['tokens'])
    return out


# ---------------------------------------------------------------- corpora

def prose(rng, n_chars):
    parts = []
    size = 0
    while size < n_chars:
        n = rng.randint(8, 18)
        s = ' '.join(rng.choice(_WORDS) for _ in range(n)).capitalize() + '. '
        parts.append(s)
        size += len(s)
    return ''.join(parts)[:n_chars]


def code_file(rng, idx):
    mod = f'module_{idx}'
    lines = [f'# file: project/{mod}.py', f'"""{mod}: helpers for the {rng.choice(_WORDS)} layer."""', 'import math', '']
    for j in range(rng.randint(3, 6)):
        fn = f'{rng.choice(_WORDS)}_{rng.choice(_WORDS)}_{idx}_{j}'
        a, b = rng.randint(2, 9), rng.randint(1, 50)
        lines += [f'def {fn}(values, scale={a}):',
                  f'    """Scale {rng.choice(_WORDS)} values and add an offset of {b}."""',
                  '    total = 0',
                  '    for v in values:',
                  f'        total += v * scale + {b}',
                  '    return math.floor(total)', '']
    cls = f'{rng.choice(_WORDS).capitalize()}{rng.choice(_WORDS).capitalize()}{idx}'
    lines += [f'class {cls}:', '    def __init__(self, limit):', '        self.limit = limit',
              '    def check(self, x):', '        return x <= self.limit', '']
    return '\n'.join(lines) + '\n'


def code_corpus(rng, n_chars):
    out = []
    size = 0
    i = 0
    while size < n_chars:
        f = code_file(rng, i)
        out.append(f)
        size += len(f)
        i += 1
    return ''.join(out)[:n_chars]


def docs_corpus(rng, n_chars):
    out = []
    size = 0
    i = 0
    while size < n_chars:
        s = f'\n## Section {i}: {rng.choice(_WORDS)} {rng.choice(_WORDS)}\n\n' + prose(rng, rng.randint(400, 900)) + '\n'
        out.append(s)
        size += len(s)
        i += 1
    return ''.join(out)[:n_chars]


CORPORA = {'prose': prose, 'code': code_corpus, 'docs': docs_corpus}


def _needle(rng, tag):
    code = f'{rng.randint(100, 999)}-{rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ")}{rng.randint(10, 99)}'
    name = f'{tag}-{rng.choice(_WORDS)}'
    return name, code, f'\nIMPORTANT FACT: the access code for vault {name} is {code}.\n'


def build_context_prompt(prompt_tokens, chars_per_token, kind='code', positions=(0.1, 0.5, 0.9), seed=1234):
    """A long prompt with needles at fractional positions and a final
    instruction that asks for every code plus a sentinel word. Returns
    {messages, expected, chars}."""
    rng = random.Random(f'{seed}:{kind}:{prompt_tokens}')
    instr_rng = random.Random(f'{seed}:sentinel:{prompt_tokens}')
    sentinel = f'DONE-{instr_rng.randint(1000, 9999)}'
    needles = []
    for i, pos in enumerate(positions):
        name, code, text = _needle(rng, f'v{i}')
        needles.append({'pos': pos, 'name': name, 'code': code, 'text': text})
    question = ('\n\nTASK: list the access code of every vault mentioned above, one per line as '
                '"<vault>: <code>". Then, on the last line, write exactly ' + sentinel + '.')
    budget = max(200, int(prompt_tokens * chars_per_token * 0.97) - len(question)
                 - sum(len(n['text']) for n in needles))
    body = CORPORA.get(kind, code_corpus)(rng, budget)
    # insert needles from the back so earlier offsets stay valid
    for n in sorted(needles, key=lambda n: -n['pos']):
        at = int(len(body) * n['pos'])
        nl = body.rfind('\n', 0, at)
        at = nl + 1 if nl > 0 else at
        body = body[:at] + n['text'] + body[at:]
    content = body + question
    return {
        'messages': [{'role': 'user', 'content': content}],
        'expected': {'needles': [{k: n[k] for k in ('pos', 'name', 'code')} for n in needles],
                     'sentinel': sentinel},
        'chars': len(content),
    }


def check_context_answer(text, expected):
    t = text or ''
    found = {}
    for n in expected['needles']:
        found[str(n['pos'])] = n['code'] in t
    lines = [ln.strip() for ln in t.strip().splitlines() if ln.strip()]
    sentinel_ok = bool(lines) and expected['sentinel'] in lines[-1]
    hits = sum(found.values())
    return {'retrieval': found, 'retrieved': hits, 'needles': len(found),
            'sentinel_ok': sentinel_ok,
            'passed': hits == len(found) and sentinel_ok}


def plain_prompt(prompt_tokens, chars_per_token, seed=1234, kind='prose'):
    rng = random.Random(f'{seed}:plain:{kind}:{prompt_tokens}')
    text = CORPORA[kind](rng, max(40, int(prompt_tokens * chars_per_token)))
    return [{'role': 'user', 'content': text + '\n\nSummarize the text above in a few sentences.'}]


def shared_system(seed, tokens, chars_per_token):
    rng = random.Random(f'{seed}:system')
    return ('You are a coding agent working on the project below. Follow its conventions.\n\n'
            + code_corpus(rng, int(tokens * chars_per_token)))


def agent_session(seed, agent_idx, history_tokens, chars_per_token, shared=None):
    """A coding-agent request: (shared or own) system context + own history + a task."""
    rng = random.Random(f'{seed}:agent:{agent_idx}')
    sys_txt = shared if shared is not None else shared_system(f'{seed}-{agent_idx}', history_tokens, chars_per_token)
    hist = docs_corpus(rng, int(history_tokens * chars_per_token * 0.3))
    task = (f'Agent {agent_idx}: write a Python function `clamp_{agent_idx}(x, lo, hi)` that clamps x '
            f'into [lo, hi], then explain it in two sentences.')
    return [{'role': 'system', 'content': sys_txt},
            {'role': 'user', 'content': 'Context notes:\n' + hist},
            {'role': 'assistant', 'content': 'Understood. What should I do next?'},
            {'role': 'user', 'content': task}]


def repetition_loop(text, min_len=20, repeats=4):
    """True when the tail of the output repeats one chunk `repeats` times."""
    t = re.sub(r'\s+', ' ', text or '')
    if len(t) < min_len * repeats:
        return False
    for n in range(min_len, min(400, len(t) // repeats) + 1, 5):
        chunk = t[-n:]
        if t.endswith(chunk * repeats):
            return True
    return False
