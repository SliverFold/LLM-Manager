"""Every Windows 'this kind is not installable here' refusal must explain itself.

A refusal is the whole experience for a Windows user who clicks a Linux-only
card, so two things are pinned here: the sentence always carries a reason and
the list of what IS installable, and the reasons we assert about the big engines
(vLLM, Strata, the benchmark runners) stay pointed at the path that actually
works (WSL2 + a service card) rather than a shrug. Also anti-rot: no
WINDOWS_UNPORTED_WHY entry may name a kind the POSIX dispatcher does not handle,
because a stale key is invisible until someone hits the bare refusal.

Cross-platform on purpose: the string builder has no OS dependency, so this
guards on Linux CI too, not only in the Windows job.
"""
import inspect
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import installer

# Kinds a Windows user can plausibly click, all refused on Windows.
REFUSED = ['vllm', 'strata', 'hermes', 'guidellm', 'benchmark', 'intel_bench',
           'intel', 'unsloth', 'llamafactory', 'sglang', 'tensorrt', 'aider',
           'codex', 'opencode', 'qwen', 'vcc']

POSIX_ONLY = ['vllm', 'strata', 'guidellm', 'benchmark', 'intel_bench']


def test_every_refusal_gives_a_reason_and_the_alternatives():
    for kind in REFUSED:
        msg = installer._windows_unsupported(kind)
        assert msg.startswith(f'{kind}: not available on Windows yet -- '), kind
        assert 'Installable on Windows:' in msg, kind
        # A reason, not an empty clause, and never an exception's text.
        reason = msg.split(' -- ', 1)[1].split('. Installable on Windows:', 1)[0]
        assert len(reason) > 20, kind
        assert 'Error' not in reason, kind


def test_the_reason_for_the_linux_only_stack_shows_the_way_out():
    """vLLM/Strata/benchmarks are the clicks that matter: the message has to
    name WSL2 (upstream's own recommendation) and the service-card workaround,
    or the user is left with a dead end."""
    for kind in POSIX_ONLY:
        msg = installer._windows_unsupported(kind)
        assert 'WSL2' in msg, kind
    assert 'service card' in installer._windows_unsupported('vllm')


def test_an_unknown_kind_still_gets_a_true_reason():
    """No researched entry: the fallback names the shell script the POSIX job
    would have run, so it cannot claim anything about upstream's platforms."""
    msg = installer._windows_unsupported('codex')
    assert 'install_codex.sh' in msg and 'PowerShell' in msg
    # a kind with no script of that name gets the honest generic clause
    assert 'no PowerShell equivalent' in installer._windows_unsupported('totmadeup')


def test_the_alternatives_are_listed_the_way_the_ui_names_them():
    """The list is the actionable half of the message; a slug in the middle of
    proper names reads like a bug and hides the thing the user can install."""
    tail = installer._windows_unsupported('vllm').split('Installable on Windows: ', 1)[1]
    for want in ('OpenViking', 'llama.cpp', 'Ollama', 'LM Studio'):
        assert want in tail, tail
    assert 'openviking' not in tail, tail


def _known_kinds():
    """Every kind the installer module can dispatch to: the if/elif clauses in
    either dispatcher, plus the media-backend catalog they consult."""
    src = open(os.path.join(REPO, 'installer.py'), encoding='utf-8').read()
    kinds = set(re.findall(r"(?:kind|slug)\s*==\s*'([a-z0-9_-]+)'", src))
    return kinds | set(installer.MEDIA_BACKENDS)


def test_no_orphan_reason_entries():
    """A WINDOWS_UNPORTED_WHY key that no longer matches a dispatched kind is a
    message nobody can ever read - and the real gap it hides (a kind with no
    reason at all) stays invisible."""
    src = inspect.getsource(installer._build_install_cmd)
    assert re.findall(r"kind\s*==\s*'([a-z0-9_-]+)'", src), \
        'the dispatcher shape changed; update this test'
    orphans = set(installer.WINDOWS_UNPORTED_WHY) - _known_kinds()
    assert not orphans, orphans
    # and the kinds users click are all accounted for
    missing = [k for k in POSIX_ONLY if k not in installer.WINDOWS_UNPORTED_WHY]
    assert not missing, missing


def test_refused_kinds_really_produce_no_command():
    """The refusal text is only reachable if these kinds build no command on
    Windows; if one ever starts returning a script, the WHY entry goes stale."""
    for kind in REFUSED + ['sglang', 'tensorrt']:
        assert installer._windows_job_cmd(kind, {}, 'install') is None, kind
    # the ones Windows CAN install must not be swept into the refusal
    for kind in ('llamacpp', 'koboldcpp', 'comfyui', 'litellm', 'ollama', 'lmstudio'):
        assert installer._windows_job_cmd(kind, {}, 'install'), kind


# The media engines a Windows user reaches for after ComfyUI (parity-plan audit,
# docs/windows-parity-plan.md section 5c). The media card lists every catalog row
# with an Install button, so these need a real sentence on the row itself.
MEDIA_UNPORTED = ['wangp', 'fugue', 'acestep', 'diffrhythm', 'musicgpt',
                  'sglang', 'tensorrt']


def test_the_training_center_card_stays_out_of_the_windows_dashboard():
    """The dashboard hides the Training Center section on Windows by asking
    whether either of its engine kinds is in `windows_kinds` - and that field IS
    WIN_INSTALLER_KINDS (app.py), so this tuple is the single authority for the
    card's visibility. Pinning it here is what keeps the two honest: port an
    engine and add it below, and the frontend gate lifts by itself, at which
    point the training RUN path (traincenter/runs.py builds the command line)
    has to be ported in the same change or this card offers a button that fails.
    """
    for engine in ('unsloth', 'llamafactory'):
        assert engine not in installer.WIN_INSTALLER_KINDS, engine
        assert installer._windows_job_cmd(engine, {}, 'install') is None, engine


def test_the_refusal_for_the_training_engines_points_at_the_real_blocker():
    """'Same reason as X' copy rots the moment X's reason changes, and these two
    are the sentences a Windows user reads if they reach the engines at all
    (paired peer, bookmarked job). They must name the actual blocker: the torch
    CUDA/ROCm extras, not a generic 'unsupported'."""
    for engine in ('unsloth', 'llamafactory'):
        why = installer.WINDOWS_UNPORTED_WHY[engine].lower()
        assert 'torch' in why or 'training stack' in why, engine
        assert 'unsupported' not in why, engine


def test_each_unported_media_engine_names_its_actual_blocker():
    """Six of the seven are genuinely absent from Windows; the sentence must come
    from what our installer does with upstream (Linux wheels, an AppImage, a CUDA
    Docker image), not from the generic 'it is a shell script' fallback that
    covers everything and explains nothing."""
    for slug in MEDIA_UNPORTED:
        assert slug not in installer.WIN_INSTALLER_KINDS, slug
        assert installer.windows_install_note(slug), slug
    unexplained = [s for s in MEDIA_UNPORTED if s not in installer.WINDOWS_UNPORTED_WHY]
    assert unexplained == ['musicgpt'], unexplained


def test_musicgpt_admits_the_gap_is_ours_not_upstreams():
    """Upstream publishes musicgpt-x86_64-pc-windows-msvc.exe, so claiming Windows
    is unsupported upstream would be false: the true sentence is that WE have no
    PowerShell equivalent yet. Pinned so the port (when it lands) has to update
    this rather than let a wrong excuse age out."""
    note = installer.windows_install_note('musicgpt')
    assert 'install_musicgpt.sh' in note and 'no PowerShell equivalent' in note


def test_the_media_catalog_publishes_the_answer_the_card_needs():
    """The card builds its Install buttons from this payload. Before this, the
    refusal lived only behind the click, so Windows users saw a live Install
    button on engines the backend would turn down."""
    import app as appmod
    rows = appmod.app.test_client().get('/api/installer/media/backends').get_json()['backends']
    by = {r['slug']: r for r in rows}
    assert by, rows
    for slug in MEDIA_UNPORTED:
        assert by[slug]['win_installable'] is False, slug
        assert by[slug]['win_note'], slug
    for slug in ('invokeai', 'koboldcpp', 'llamafile', 'localai', 'litellm', 'basalt'):
        assert by[slug]['win_installable'] is True, slug
        assert by[slug]['win_note'] == '', slug
