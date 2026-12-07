"""Running model-written code safely enough for unit checks.

Two layers, both required:
1. Static whitelist: the code may only define functions and use plain
   expressions, loops and a fixed set of builtins/methods. No import, no
   attribute starting with '_', no class, no with/global, no exec/eval/open.
   Anything else is rejected before it runs.
2. Separate interpreter: `python -I -S` in a temp dir, empty environment,
   restricted __builtins__, a wall-clock timeout, and on POSIX CPU/memory
   rlimits. With no import and no open() the code cannot reach the network
   or the file system.
"""
import ast
import json
import os
import subprocess
import sys
import tempfile

SAFE_BUILTINS = ('len', 'range', 'min', 'max', 'sum', 'abs', 'sorted', 'reversed', 'enumerate',
                 'zip', 'list', 'dict', 'set', 'tuple', 'str', 'int', 'float', 'bool', 'isinstance',
                 'any', 'all', 'map', 'filter', 'round', 'divmod', 'ValueError', 'TypeError',
                 'KeyError', 'IndexError', 'ZeroDivisionError', 'Exception', 'None', 'True', 'False',
                 'ord', 'chr', 'pow', 'frozenset')
SAFE_METHODS = ('append', 'extend', 'pop', 'insert', 'get', 'items', 'keys', 'values', 'split',
                'join', 'strip', 'lstrip', 'rstrip', 'lower', 'upper', 'startswith', 'endswith',
                'replace', 'count', 'index', 'sort', 'add', 'update', 'setdefault', 'find',
                'isdigit', 'isalpha', 'isalnum', 'isspace', 'copy', 'remove', 'discard',
                'title', 'capitalize', 'zfill', 'reverse', 'clear', 'union', 'intersection', 'difference')
_ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign, ast.AugAssign,
    ast.AnnAssign, ast.For, ast.While, ast.If, ast.Compare, ast.BoolOp, ast.BinOp, ast.UnaryOp,
    ast.Name, ast.Load, ast.Store, ast.Del, ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.Subscript,
    ast.Slice, ast.Call, ast.Attribute, ast.Expr, ast.Pass, ast.Break, ast.Continue, ast.IfExp,
    ast.keyword, ast.Raise, ast.Assert, ast.Try, ast.ExceptHandler, ast.Lambda, ast.Starred,
    ast.JoinedStr, ast.FormattedValue, ast.operator, ast.boolop, ast.cmpop, ast.unaryop,
    ast.expr_context,
)


def check_code(code):
    """None when the code passes the whitelist, else the reason."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f'syntax error: {e.msg} (line {e.lineno})'
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    params = {a.arg for n in ast.walk(tree) if isinstance(n, ast.arguments)
              for a in n.args + n.kwonlyargs + ([n.vararg] if n.vararg else []) + ([n.kwarg] if n.kwarg else [])}
    assigned = {t.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                for t in [n]}
    for n in ast.walk(tree):
        if not isinstance(n, _ALLOWED_NODES):
            return f'not allowed: {type(n).__name__}'
        if isinstance(n, ast.Attribute):
            if n.attr.startswith('_'):
                return f'not allowed: attribute {n.attr}'
        if isinstance(n, ast.Name) and n.id.startswith('__'):
            return f'not allowed: name {n.id}'
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                if f.id not in SAFE_BUILTINS and f.id not in defined and f.id not in params and f.id not in assigned:
                    return f'not allowed: call {f.id}()'
            elif isinstance(f, ast.Attribute):
                if f.attr not in SAFE_METHODS:
                    return f'not allowed: method .{f.attr}()'
            else:
                return 'not allowed: indirect call'
    return None


_RUNNER = r'''
import json, sys
spec = json.loads(sys.stdin.read())
import builtins as _b
safe = {k: getattr(_b, k) for k in spec["builtins"] if hasattr(_b, k)}
ns = {"__builtins__": safe}
out = {"error": None, "results": []}
try:
    exec(compile(spec["code"], "<model>", "exec"), ns)
    fn = ns.get(spec["func"])
    if fn is None:
        out["error"] = "function %s not defined" % spec["func"]
    else:
        for args, want in spec["cases"]:
            try:
                got = fn(*args)
                out["results"].append([got == want or (isinstance(want, float) and isinstance(got, (int, float)) and abs(got - want) < 1e-6), repr(got)[:200]])
            except Exception as e:
                out["results"].append([False, type(e).__name__ + ": " + str(e)[:150]])
except Exception as e:
    out["error"] = type(e).__name__ + ": " + str(e)[:200]
sys.stdout.write(json.dumps(out))
'''


def _limits():  # pragma: no cover - POSIX only
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except (ValueError, OSError):
        pass


def run_cases(code, func, cases, timeout=10):
    """Run `func` from `code` on [(args, expected)] in the sandbox.
    Returns {ok, passed, total, error, results}."""
    why = check_code(code)
    if why:
        return {'ok': False, 'passed': 0, 'total': len(cases), 'error': f'rejected by sandbox: {why}', 'results': []}
    spec = json.dumps({'code': code, 'func': func, 'cases': cases, 'builtins': list(SAFE_BUILTINS)})
    with tempfile.TemporaryDirectory(prefix='bc-sbx-') as tmp:
        kw = {}
        if os.name == 'posix':
            kw['preexec_fn'] = _limits
        else:
            kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        env = {'PYTHONHASHSEED': '0'}
        if os.name == 'nt':
            env['SYSTEMROOT'] = os.environ.get('SYSTEMROOT', r'C:\Windows')
        try:
            r = subprocess.run([sys.executable, '-I', '-S', '-c', _RUNNER], input=spec, capture_output=True,
                               text=True, timeout=timeout, cwd=tmp, env=env, **kw)
        except subprocess.TimeoutExpired:
            return {'ok': False, 'passed': 0, 'total': len(cases), 'error': 'timeout', 'results': []}
    try:
        out = json.loads(r.stdout or '{}')
    except ValueError:
        return {'ok': False, 'passed': 0, 'total': len(cases), 'error': (r.stderr or 'no output')[-300:], 'results': []}
    res = out.get('results') or []
    passed = sum(1 for ok, _ in res if ok)
    return {'ok': out.get('error') is None and passed == len(cases), 'passed': passed, 'total': len(cases),
            'error': out.get('error'), 'results': res}
