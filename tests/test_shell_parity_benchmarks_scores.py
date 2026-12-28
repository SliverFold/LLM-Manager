"""Phase D.19 parity: GET /api/benchmarks/scores.

The scorecard is the widest file-only GET left: it joins three different
sources on disk — `~/logs/benchmarks` archives (with `.preset` sidecars), the
GuideLLM perf reports among them, the Benchmark Center JSON store in
`~/logs/benchcenter`, and `config/bench_reference.json` — and returns one entry
per service key. Nothing here is process state, so the shell's answer must be
byte-identical to the backend's.

Same contract as the D.1 tests: a throwaway-port shell against the LIVE backend
on :9000, read-only paths only. This one asserts raw bytes, not parsed JSON:
the route's keys are sorted by the responder on both sides, so any drift in the
payload's order or float formatting shows up here rather than hiding behind
`==`. The live box's own data is the fixture — including whatever services have
no archives at all.
"""

import pytest

requests = pytest.importorskip("requests")

from tests.test_shell_parity_phase_d1 import BACKEND, Shell  # reuse harness

PATHS = [
    "/api/benchmarks/scores",
    # A second fetch: the route re-reads the disk every time, so a stale cached
    # body on either side would fail here rather than pass by accident.
    "/api/benchmarks/scores?retry=1",
]


@pytest.fixture(scope="module")
def shell():
    s = Shell()
    yield s
    s.stop()


@pytest.mark.parametrize("path", PATHS)
def test_scores_bytes_match_backend(shell, path):
    be = requests.get(f"{BACKEND}{path}", timeout=30)
    sh = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=30)
    assert sh.status_code == be.status_code == 200, (
        f"{path}: shell {sh.status_code} vs backend {be.status_code}"
    )
    assert sh.headers.get("content-type") == be.headers.get("content-type")
    assert sh.content == be.content, (
        f"{path}: shell {len(sh.content)} B vs backend {len(be.content)} B\n"
        f"shell[:400]={sh.content[:400]!r}\n"
        f"backend[:400]={be.content[:400]!r}"
    )


def test_scores_answered_locally_not_relayed(shell):
    """The route must be the shell's own, not a proxy pass-through.

    A relay would also produce identical bytes, so byte parity alone proves
    nothing here. With the backend origin pointed at a closed port, a relayed
    route 502s while this one still answers from disk — and its body still
    matches what the live backend serves, because both read the same files.
    """
    dead = Shell(backend="http://127.0.0.1:1", require_live_backend=False)
    try:
        # /api/logs is NOT in the shell's answered list: it is the relay arm.
        relayed = requests.get(f"http://127.0.0.1:{dead.port}/api/logs", timeout=5)
        assert relayed.status_code >= 500, (
            f"expected the relay to fail against a dead backend, got {relayed.status_code}"
        )
        sh = requests.get(f"http://127.0.0.1:{dead.port}/api/benchmarks/scores", timeout=30)
        assert sh.status_code == 200, sh.text[:300]
    finally:
        dead.stop()
    be = requests.get(f"{BACKEND}/api/benchmarks/scores", timeout=30)
    assert sh.content == be.content, (
        f"cold shell vs live backend: {len(sh.content)} B vs {len(be.content)} B"
    )
