"""Small, dependency-free statistics. Missing data is None, never 0."""
import math


def _clean(values):
    out = []
    for v in values or []:
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def percentile(values, q):
    """Linear-interpolated percentile (q in 0..100); None for no data."""
    xs = sorted(_clean(values))
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    q = min(100.0, max(0.0, float(q)))
    pos = (len(xs) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def summarize(values):
    """{n, mean, median, p95, min, max, stdev} or None when there is no data.
    p95 is only reported from 5 samples up (below that it is just the max)."""
    xs = _clean(values)
    if not xs:
        return None
    n = len(xs)
    mean = sum(xs) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / (n - 1)) if n > 1 else None
    return {
        'n': n,
        'mean': mean,
        'median': percentile(xs, 50),
        'p95': percentile(xs, 95) if n >= 5 else None,
        'min': min(xs),
        'max': max(xs),
        'stdev': sd,
    }


def rate(tokens, seconds):
    """tokens / seconds, None when either is missing or seconds <= 0."""
    if tokens is None or seconds is None:
        return None
    try:
        t = float(tokens)
        s = float(seconds)
    except (TypeError, ValueError):
        return None
    if s <= 0 or not math.isfinite(t) or not math.isfinite(s):
        return None
    return t / s


def pct_change(new, old):
    """Percent difference new vs old; None if not computable."""
    if new is None or old is None:
        return None
    try:
        n = float(new)
        o = float(old)
    except (TypeError, ValueError):
        return None
    if o == 0:
        return None
    return (n - o) / abs(o) * 100.0


def progress(done, total):
    """Percent 0..100 (clamped); None when total is unknown."""
    try:
        d = float(done)
        t = float(total)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    return max(0.0, min(100.0, d / t * 100.0))


def eta_seconds(elapsed, done, total, min_done=2):
    """Remaining seconds from the average pace so far. None until at least
    min_done steps finished (an ETA from one step is a guess, not data)."""
    try:
        e = float(elapsed)
        d = float(done)
        t = float(total)
    except (TypeError, ValueError):
        return None
    if d < min_done or t <= 0 or e <= 0 or d > t:
        return None
    return e / d * (t - d)
