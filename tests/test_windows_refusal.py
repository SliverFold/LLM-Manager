"""The Windows refusal sentence: what it claims must match what is ported.

`_windows_unsupported` is the text a Windows user sees when a card is not (yet)
portable. Its first version hand-listed six backends and stayed that way long
after LocalAI, llamafile and InvokeAI were ported -- so the error message told
people the port did not exist. These tests run on both shards and make the
sentence derive from the real gate (`WIN_INSTALLER_KINDS` / `_windows_job_cmd`),
which is the only way a string like that stays true.
"""
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import installer


def test_refusal_lists_every_portable_kind_by_display_name():
    msg = installer._windows_unsupported('something_new')
    for kind in installer.WIN_INSTALLER_KINDS:
        label = installer._windows_kind_label(kind)
        assert label in msg, f'{kind} ({label}) missing from: {msg}'


def test_refusal_never_keeps_a_stale_hand_written_list():
    """Guard against the exact regression: a kind is ported, the sentence does
    not know it. Derived lists cannot drift; a re-added literal could."""
    msg = installer._windows_unsupported('anything')
    assert 'Installable on Windows:' in msg
    listed = msg.split('Installable on Windows:')[1].strip().rstrip('.').split(', ')
    assert sorted(listed) == sorted(installer._windows_kind_label(k)
                                    for k in installer.WIN_INSTALLER_KINDS)


def test_unported_kinds_explain_themselves():
    for kind, why in installer.WINDOWS_UNPORTED_WHY.items():
        assert why.strip(), kind
        msg = installer._windows_unsupported(kind)
        assert why in msg, msg
        # The reason table must not claim a kind is missing when it is portable.
        assert installer._windows_job_cmd(kind, {}, 'install') is None, \
            f'{kind} is installable but has a "why not" entry'


def test_gate_and_reason_agree_on_the_training_and_memory_kinds():
    for kind in ('llamafactory', 'unsloth'):
        assert installer._windows_job_cmd(kind, {}, 'install') is None, kind
        assert '--' in installer._windows_unsupported(kind), \
            f'{kind} is refused with a shrug instead of a reason'
    # OpenViking crossed the gate (0.5.575): the package has a Windows wheel and
    # the Manager runs it as its own child where there is no service manager. If it
    # ever regresses behind the gate, the reason table has to say why again.
    assert installer._windows_job_cmd('openviking', {}, 'install') is not None
    assert 'openviking' not in installer.WINDOWS_UNPORTED_WHY
