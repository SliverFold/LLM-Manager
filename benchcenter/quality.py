"""Versioned quality fixtures with deterministic validators.

Nothing here asks another LLM for a verdict; every check is a known answer,
a unit test run in the sandbox, or a structural check (tool call, JSON).
"""
import json
import re

from . import sandbox
from .workloads import repetition_loop

QUALITY_VERSION = '1'

# ---------------------------------------------------------------- helpers


def extract_code(text):
    t = text or ''
    m = re.findall(r'```(?:python|py)?\s*\n(.*?)```', t, re.S)
    if m:
        return max(m, key=len)
    return t


def _norm(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip().lower()


def validate_schema(obj, schema):
    """Tiny JSON-Schema subset: type, properties, required, enum, items,
    minimum, maximum, additionalProperties=false. Returns error or None."""
    t = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float), 'boolean': bool}
    if t:
        py = types[t]
        if isinstance(obj, bool) and t in ('integer', 'number'):
            return f'expected {t}, got boolean'
        if not isinstance(obj, py):
            return f'expected {t}'
    if 'enum' in schema and obj not in schema['enum']:
        return f'{obj!r} not in enum'
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if 'minimum' in schema and obj < schema['minimum']:
            return f'{obj} < minimum'
        if 'maximum' in schema and obj > schema['maximum']:
            return f'{obj} > maximum'
    if t == 'object':
        for r in schema.get('required') or []:
            if r not in obj:
                return f'missing {r}'
        props = schema.get('properties') or {}
        if schema.get('additionalProperties') is False:
            extra = set(obj) - set(props)
            if extra:
                return f'unexpected keys {sorted(extra)}'
        for k, sub in props.items():
            if k in obj:
                e = validate_schema(obj[k], sub)
                if e:
                    return f'{k}: {e}'
    if t == 'array' and 'items' in schema:
        for i, it in enumerate(obj):
            e = validate_schema(it, schema['items'])
            if e:
                return f'[{i}]: {e}'
    return None


def parse_json_answer(text):
    t = (text or '').strip()
    m = re.search(r'```(?:json)?\s*\n(.*?)```', t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t), True
    except ValueError:
        m = re.search(r'\{.*\}', t, re.S)
        if m:
            try:
                return json.loads(m.group(0)), False  # parsed, but not strict
            except ValueError:
                pass
    return None, False


# ---------------------------------------------------------------- fixtures

def _code_task(id_, prompt, func, cases, category='coding', lang='en'):
    return {'id': id_, 'category': category, 'lang': lang, 'kind': 'code', 'prompt': prompt,
            'func': func, 'cases': cases}


_BUGGY = '''def running_max(xs):
    out = []
    best = 0
    for x in xs:
        if x > best:
            best = x
        out.append(best)
    return out
'''
_REFACTOR = '''def f(a):
    r = []
    for i in range(len(a)):
        if a[i] % 2 == 0:
            if a[i] > 0:
                r.append(a[i] * a[i])
    return r
'''
_MULTI = '''# file: shop/config.py
TAX_RATE = 0.23
ROUNDING = 2

# file: shop/models.py
# An item is a dict: {"name": str, "price": float (net), "qty": int}
'''
_TRACE = '''Traceback (most recent call last):
  File "stats.py", line 9, in <module>
    print(average([]))
  File "stats.py", line 3, in average
    return sum(xs) / len(xs)
ZeroDivisionError: division by zero

def average(xs):
    return sum(xs) / len(xs)
'''

CODE_SUFFIX = ' Reply with only the Python code in one ```python block. Do not use imports.'

FIXTURES = [
    _code_task('code.implement', 'Write a Python function `is_palindrome(s)` that returns True when s reads the same '
               'backwards ignoring case and every non-alphanumeric character.' + CODE_SUFFIX, 'is_palindrome',
               [[['A man, a plan, a canal: Panama'], True], [['race a car'], False], [[''], True], [['Ab1 1bA'], True]]),
    _code_task('code.bugfix', 'This function must return the running maximum of a list, but it is wrong for '
               'negative numbers. Fix it and keep the name.\n\n' + _BUGGY + CODE_SUFFIX, 'running_max',
               [[[[-3, -5, -1, -7]], [-3, -3, -1, -1]], [[[1, 3, 2]], [1, 3, 3]], [[[]], []]]),
    _code_task('code.complete', 'Complete this function so it merges overlapping closed intervals and returns them '
               'sorted:\n\ndef merge_intervals(intervals):\n    """[[1,3],[2,6],[8,10]] -> [[1,6],[8,10]]"""\n'
               + CODE_SUFFIX, 'merge_intervals',
               [[[[[1, 3], [2, 6], [8, 10]]], [[1, 6], [8, 10]]], [[[[5, 7], [1, 2], [2, 4]]], [[1, 4], [5, 7]]], [[[]], []]]),
    _code_task('code.refactor', 'Refactor this function into clear idiomatic Python with a descriptive name '
               '`positive_even_squares(values)`; behaviour must not change.\n\n' + _REFACTOR + CODE_SUFFIX,
               'positive_even_squares', [[[[1, 2, -4, 6, 0]], [4, 36]], [[[]], []], [[[3, 5]], []]]),
    _code_task('code.multifile', 'Using the project files below, write `total_price(items)` for shop/cart.py: the sum '
               'of price*qty for all items plus tax at TAX_RATE, rounded to ROUNDING decimals. Inline the two '
               'constants (no imports).\n\n' + _MULTI + CODE_SUFFIX, 'total_price',
               [[[[{'name': 'a', 'price': 10.0, 'qty': 2}]], 24.6], [[[]], 0.0],
                [[[{'name': 'b', 'price': 2.0, 'qty': 3}, {'name': 'c', 'price': 4.0, 'qty': 1}]], 12.3]]),
    _code_task('code.debug', 'The program crashed with the log below. Fix `average` so an empty list returns 0.0 '
               'and everything else still works.\n\n' + _TRACE + CODE_SUFFIX, 'average',
               [[[[]], 0.0], [[[2, 4]], 3.0], [[[5]], 5.0]]),
    {'id': 'code.tests', 'category': 'coding', 'lang': 'en', 'kind': 'gen_tests',
     'prompt': 'Write a Python function `test_cases()` that returns a list of at least 5 (n, expected) tuples for '
               'fizzbuzz(n): returns "FizzBuzz" if n divisible by 15, "Fizz" if by 3, "Buzz" if by 5, else str(n). '
               'Include each of the four kinds of result.' + CODE_SUFFIX},
    _code_task('pl.code', 'Napisz funkcję w Pythonie `policz_samogloski(tekst)`, która zwraca liczbę samogłosek '
               '(a, e, i, o, u, y, ą, ę, ó) w tekście, bez względu na wielkość liter.'
               ' Odpowiedz tylko kodem w jednym bloku ```python, bez importów.', 'policz_samogloski',
               [[['Ala ma kota'], 5], [['ĄĘÓ'], 3], [['xyz'], 1]], category='multilingual', lang='pl'),
    # --- agent reliability (simulated tools: nothing runs)
    {'id': 'tool.select', 'category': 'tools', 'lang': 'en', 'kind': 'tool',
     'prompt': 'Show me the contents of src/app.py.',
     'tools': ['read_file', 'write_file', 'list_dir'], 'expect': {'name': 'read_file', 'args': {'path': 'src/app.py'}}},
    {'id': 'tool.args', 'category': 'tools', 'lang': 'en', 'kind': 'tool',
     'prompt': 'What is the weather in Krakow right now, in celsius?',
     'tools': ['get_weather', 'read_file'], 'expect': {'name': 'get_weather', 'args': {'city': 'krak', 'unit': 'celsius'}}},
    {'id': 'tool.multistep', 'category': 'tools', 'lang': 'en', 'kind': 'tool', 'prompt': None,
     'history': [
         {'role': 'user', 'content': 'Open the YAML config file of this project.'},
         {'role': 'assistant', 'content': None, 'tool_calls': [
             {'id': 'call_1', 'type': 'function', 'function': {'name': 'list_dir', 'arguments': '{"path": "."}'}}]},
         {'role': 'tool', 'tool_call_id': 'call_1', 'content': '["README.md", "config.yaml", "main.py"]'},
     ],
     'tools': ['read_file', 'write_file', 'list_dir'], 'expect': {'name': 'read_file', 'args': {'path': 'config.yaml'}}},
    {'id': 'tool.pl', 'category': 'multilingual', 'lang': 'pl', 'kind': 'tool',
     'prompt': 'Pokaż mi listę plików w katalogu tests.',
     'tools': ['read_file', 'list_dir'], 'expect': {'name': 'list_dir', 'args': {'path': 'tests'}}},
    # --- structured output
    {'id': 'json.schema', 'category': 'structured', 'lang': 'en', 'kind': 'json',
     'prompt': 'Return only a JSON object (no prose) describing a task with keys "title" (string), "priority" '
               '(one of "low", "medium", "high"), "estimate_hours" (integer 1-40) and "tags" (array of strings). '
               'Make it a high priority task "Fix login bug" estimated at 3 hours with tags auth and bug.',
     'schema': {'type': 'object', 'required': ['title', 'priority', 'estimate_hours', 'tags'], 'additionalProperties': False,
                'properties': {'title': {'type': 'string'}, 'priority': {'type': 'string', 'enum': ['low', 'medium', 'high']},
                               'estimate_hours': {'type': 'integer', 'minimum': 1, 'maximum': 40},
                               'tags': {'type': 'array', 'items': {'type': 'string'}}}},
     'expect_values': {'priority': 'high', 'estimate_hours': 3}},
    {'id': 'exact.output', 'category': 'instructions', 'lang': 'en', 'kind': 'exact',
     'prompt': 'Reply with exactly this text and nothing else: OK-7781', 'answer': 'OK-7781'},
    {'id': 'instr.format', 'category': 'instructions', 'lang': 'en', 'kind': 'regex',
     'prompt': 'List three primary colors of light as a numbered list, each in UPPERCASE, nothing else.',
     'regex': r'^\s*1[.)]\s*[A-Z]+\s*\n\s*2[.)]\s*[A-Z]+\s*\n\s*3[.)]\s*[A-Z]+\s*$',
     'contains': ['RED', 'GREEN', 'BLUE']},
    # --- reasoning (known answers)
    {'id': 'math.arith', 'category': 'reasoning', 'lang': 'en', 'kind': 'number',
     'prompt': 'Compute 17 * 23 + 5. Answer with the number only.', 'answer': 396},
    {'id': 'math.word', 'category': 'reasoning', 'lang': 'en', 'kind': 'number',
     'prompt': 'A box holds 12 pencils. A class of 27 pupils needs 2 pencils each. How many boxes must be bought? '
               'Answer with the number only.', 'answer': 5},
    {'id': 'logic.order', 'category': 'reasoning', 'lang': 'en', 'kind': 'word',
     'prompt': 'Anna is taller than Ben. Ben is taller than Carl. Dora is shorter than Carl. Who is the shortest? '
               'Answer with the name only.', 'answer': ['dora']},
    {'id': 'context.dep', 'category': 'reasoning', 'lang': 'en', 'kind': 'word',
     'prompt': 'In this story the sky is green and grass is purple. In the story, what colour is the grass? One word.',
     'answer': ['purple']},
    {'id': 'pl.math', 'category': 'multilingual', 'lang': 'pl', 'kind': 'number',
     'prompt': 'Ile to jest 12 razy 12? Odpowiedz jedną liczbą.', 'answer': 144},
    {'id': 'pl.word', 'category': 'multilingual', 'lang': 'pl', 'kind': 'word',
     'prompt': 'Odpowiedz jednym słowem po polsku: jakiego koloru jest niebo w pogodny dzień?',
     'answer': ['niebieski', 'niebieskie', 'błękitny', 'błękitne', 'niebieska']},
]

SUITES = {
    'basic': ['code.implement', 'tool.select', 'json.schema', 'exact.output', 'math.arith'],
    'coding': [f['id'] for f in FIXTURES if f['category'] == 'coding'],
    'agent': [f['id'] for f in FIXTURES if f['category'] in ('tools', 'structured', 'instructions')],
    'reasoning': [f['id'] for f in FIXTURES if f['category'] == 'reasoning'],
    'multilingual': [f['id'] for f in FIXTURES if f['category'] == 'multilingual'],
}
SUITES['all'] = [f['id'] for f in FIXTURES]
_BY_ID = {f['id']: f for f in FIXTURES}


def fixtures_for(suites):
    ids = []
    for s in suites or ['basic']:
        for i in SUITES.get(s, []):
            if i not in ids:
                ids.append(i)
    return [_BY_ID[i] for i in ids]


def tool_defs(names):
    lib = {
        'read_file': ('Read a text file', {'path': {'type': 'string'}}, ['path']),
        'write_file': ('Write a text file', {'path': {'type': 'string'}, 'content': {'type': 'string'}}, ['path', 'content']),
        'list_dir': ('List a directory', {'path': {'type': 'string'}}, ['path']),
        'get_weather': ('Current weather for a city', {'city': {'type': 'string'},
                                                      'unit': {'type': 'string', 'enum': ['celsius', 'fahrenheit']}}, ['city']),
    }
    out = []
    for n in names:
        desc, props, req = lib[n]
        out.append({'type': 'function', 'function': {'name': n, 'description': desc,
                                                     'parameters': {'type': 'object', 'properties': props, 'required': req}}})
    return out


def request_for(fx):
    """(messages, kwargs for client.chat)."""
    if fx['kind'] == 'tool':
        msgs = list(fx.get('history') or [])
        if fx.get('prompt'):
            msgs.append({'role': 'user', 'content': fx['prompt']})
        return msgs, {'tools': tool_defs(fx['tools']), 'tool_choice': 'auto'}
    return [{'role': 'user', 'content': fx['prompt']}], {}


# ---------------------------------------------------------------- validation

def _fizz(n):
    return 'FizzBuzz' if n % 15 == 0 else 'Fizz' if n % 3 == 0 else 'Buzz' if n % 5 == 0 else str(n)


def validate(fx, res, max_tokens):
    """Deterministic verdict for one fixture and one client result."""
    text = res.get('text') or ''
    out = {'id': fx['id'], 'category': fx['category'], 'lang': fx.get('lang'), 'passed': False,
           'strict': False, 'detail': None, 'empty': False, 'truncated': False, 'repetition': False,
           'invalid': False, 'tool_valid': None, 'latency_ms': (res.get('metrics') or {}).get('e2e_ms')}
    if not res.get('ok'):
        out['detail'] = res.get('error')
        out['invalid'] = True
        return out
    out['truncated'] = res.get('finish_reason') == 'length'
    out['repetition'] = repetition_loop(text)
    kind = fx['kind']
    if kind != 'tool' and not text.strip():
        out['empty'] = True
        out['detail'] = 'empty answer' + (' (only reasoning; raise max tokens)' if res.get('reasoning_text') else '')
        return out
    if kind == 'code':
        r = sandbox.run_cases(extract_code(text), fx['func'], fx['cases'])
        out['passed'] = r['ok']
        out['strict'] = r['ok'] and '```' in text
        out['detail'] = r['error'] or f'{r["passed"]}/{r["total"]} unit tests'
    elif kind == 'gen_tests':
        code = extract_code(text)
        why = sandbox.check_code(code)
        if why:
            out['detail'] = f'rejected by sandbox: {why}'
            return out
        r = sandbox.run_cases(code, 'test_cases', [[[], None]])
        # run_cases compares to None; we need the value, so re-run returning repr
        got = (r['results'] or [[False, '']])[0][1]
        try:
            import ast as _ast
            cases = _ast.literal_eval(got)
        except Exception:
            out['detail'] = r['error'] or 'test_cases() did not return a literal list'
            return out
        ok = isinstance(cases, list) and len(cases) >= 5
        kinds = set()
        if ok:
            for c in cases:
                if not (isinstance(c, (list, tuple)) and len(c) == 2 and isinstance(c[0], int)
                        and _fizz(c[0]) == c[1]):
                    ok = False
                    break
                kinds.add(c[1] if c[1] in ('Fizz', 'Buzz', 'FizzBuzz') else 'num')
        out['passed'] = ok and len(kinds) == 4
        out['strict'] = out['passed']
        out['detail'] = f'{len(cases) if isinstance(cases, list) else 0} cases, kinds {sorted(kinds)}'
    elif kind == 'tool':
        calls = res.get('tool_calls') or []
        allowed = set(fx['tools'])
        if not calls:
            out['tool_valid'] = False
            out['detail'] = 'no tool call' + (f' (answered: {text[:80]!r})' if text else '')
            return out
        c = calls[0]
        valid = all(x.get('name') in allowed for x in calls)
        try:
            args = json.loads(c.get('arguments') or '{}')
            args_ok = isinstance(args, dict)
        except ValueError:
            args, args_ok = {}, False
        out['tool_valid'] = valid and args_ok
        exp = fx['expect']
        right = c.get('name') == exp['name'] and all(
            _norm(v) in _norm(args.get(k)) for k, v in exp['args'].items()) if args_ok else False
        out['passed'] = bool(valid and right)
        out['strict'] = out['passed'] and len(calls) == 1
        if not valid:
            out['detail'] = f'unknown tool: {[x.get("name") for x in calls]}'
        elif not args_ok:
            out['detail'] = 'arguments are not a JSON object'
        else:
            out['detail'] = f'{c.get("name")}({c.get("arguments")})'[:200]
    elif kind == 'json':
        obj, strict = parse_json_answer(text)
        if obj is None:
            out['detail'] = 'not JSON'
            return out
        err = validate_schema(obj, fx['schema'])
        vals_ok = all(obj.get(k) == v for k, v in (fx.get('expect_values') or {}).items()) if isinstance(obj, dict) else False
        out['passed'] = err is None and vals_ok
        out['strict'] = out['passed'] and strict
        out['detail'] = err or ('values differ' if not vals_ok else 'schema ok')
    elif kind == 'exact':
        out['strict'] = text.strip() == fx['answer']
        out['passed'] = fx['answer'] in text
        out['detail'] = repr(text.strip()[:80])
    elif kind == 'regex':
        out['strict'] = bool(re.match(fx['regex'], text.strip()))
        out['passed'] = all(w in text for w in fx.get('contains') or [])
        out['detail'] = repr(text.strip()[:80])
    elif kind == 'number':
        nums = re.findall(r'-?\d+(?:\.\d+)?', text.replace(',', ''))
        out['strict'] = text.strip().rstrip('.') == str(fx['answer'])
        out['passed'] = bool(nums) and float(nums[-1]) == float(fx['answer'])
        out['detail'] = repr(text.strip()[:60])
    elif kind == 'word':
        words = re.findall(r'\w+', text.lower())
        out['passed'] = any(a in words for a in fx['answer'])
        out['strict'] = out['passed'] and len(words) <= 3
        out['detail'] = repr(text.strip()[:60])
    if out['repetition'] or out['truncated']:
        out['strict'] = False
    return out


def score(results):
    """Per-category pass rates (0-100), overall = mean of categories, tool-call
    validity separately. None when nothing in a category ran."""
    cats = {}
    for r in results:
        cats.setdefault(r['category'], []).append(r)
    per = {c: 100.0 * sum(1 for r in rs if r['passed']) / len(rs) for c, rs in cats.items()}
    strict = {c: 100.0 * sum(1 for r in rs if r['strict']) / len(rs) for c, rs in cats.items()}
    tv = [r['tool_valid'] for r in results if r['tool_valid'] is not None]
    unit = [r for r in results if r['id'].startswith('code.') or r['id'] == 'pl.code']
    return {
        'version': QUALITY_VERSION,
        'overall': (sum(per.values()) / len(per)) if per else None,
        'strict_overall': (sum(strict.values()) / len(strict)) if strict else None,
        'categories': per, 'strict_categories': strict,
        'tool_call_validity': (100.0 * sum(1 for x in tv if x) / len(tv)) if tv else None,
        'unit_test_pass_rate': (100.0 * sum(1 for r in unit if r['passed']) / len(unit)) if unit else None,
        'empty': sum(1 for r in results if r['empty']),
        'truncated': sum(1 for r in results if r['truncated']),
        'repetition': sum(1 for r in results if r['repetition']),
        'invalid': sum(1 for r in results if r['invalid']),
        'n': len(results),
    }
