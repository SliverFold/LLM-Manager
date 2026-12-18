"""The Strata card's Picture-reading value has to reach the container.

The card offers on / gpu / cpu / off and ships `default: 'on'`, but
build_service used to skip `-e VISION` for exactly that value, assuming "on"
was the image's own default. It is not: the unset default is the image's own
auto rule, and its GPU reader wants a >=24 GB card (docs/strata-plan.md), so
on a split-card host (a 16 GB and a 32 GB card) "on" silently resolved to
*off* -- while the resolved value echoed back into default_params still read
'on'. Every layer then looked correct: card says on, script has no VISION=,
container runs without --vision, and the only symptom is a model that cannot
see pictures.

So the rule this pins down: every explicit value travels to the container,
and only an explicit 'auto' may be left out. The default case (params with no
'vision' key at all) is the one that used to ship broken, so it is asserted
first.
"""
import os

import pytest

from loaders.base import DEFAULT_PLATFORM_CONFIG
from loaders.strata import STRATA_MODELS, StrataLoader

MODEL = 'Qwen3.8-Flash-Next IQ3_S'
assert MODEL in STRATA_MODELS, (
    'STRATA_MODELS no longer carries '
    f'{MODEL!r} - pick another entry (have: {sorted(STRATA_MODELS)})')


def _build(tmp_path, monkeypatch, vision):
    """Generate one Strata start script and hand back its text.

    Redirected to tmp_path on purpose: build_service writes the start/stop
    scripts and a per-service API key, and the key lives in the shared config
    tree (~/.local/share/llm-manager) that the installed Manager and the
    AppImage both use. A test must not mint keys in there.
    """
    cfg = dict(DEFAULT_PLATFORM_CONFIG,
               generated_scripts_dir=str(tmp_path / 'scripts'),
               service_key_dir=str(tmp_path / 'keys'))
    monkeypatch.setattr('loaders.base.load_platform_config', lambda: cfg)
    monkeypatch.setattr('loaders.strata.load_platform_config', lambda: cfg)
    monkeypatch.setattr('loaders.base.PLATFORM_CONFIG_DIR', str(tmp_path / 'config'))
    monkeypatch.setenv('HOME', str(tmp_path))          # the log path is ~/logs/...
    # A CI shard has no ROCm/CUDA to probe, and the loader refuses to guess an
    # image family it cannot identify. Pin the family so the test is about the
    # env line, not about the host running it.
    monkeypatch.setenv('STRATA_IMAGE_FAMILY', 'rocm')

    params = {} if vision is None else {'vision': vision}
    key = f'vision_probe_{vision or "unset"}'
    res = StrataLoader().build_service(key, MODEL, params)
    with open(res['start_script'], encoding='utf-8') as f:
        script = f.read()
    return script, res['service']


def test_default_vision_travels_to_the_container(tmp_path, monkeypatch):
    """A card created with the shipped default ('on', no explicit key)."""
    script, service = _build(tmp_path, monkeypatch, None)
    assert '-e VISION="on"' in script, (
        'the vision default never reached the container; the image then falls '
        'back to its own auto rule, which turns vision off on a split-card host')
    assert service['default_params'].get('vision') == 'on', (
        'the card must be shown the value that is really in the container')


@pytest.mark.parametrize('value', ['on', 'off', 'gpu', 'cpu'])
def test_every_explicit_vision_value_travels(tmp_path, monkeypatch, value):
    script, service = _build(tmp_path, monkeypatch, value)
    assert f'-e VISION="{value}"' in script, f'{value} was dropped from the env'
    assert service['default_params'].get('vision') == value


def test_auto_defers_to_the_image(tmp_path, monkeypatch):
    """'auto' is the only value allowed to stay out of the container env."""
    script, _service = _build(tmp_path, monkeypatch, 'auto')
    assert '-e VISION=' not in script


def test_no_layer_of_the_card_assumes_on_again():
    """Guard the shape of the bug itself, not just its current fix.

    `if vision != 'on'` (or any variant keyed on 'on') re-introduces it, and so
    does a param_schema default that the generator does not honour.
    """
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'loaders', 'strata.py')
    with open(src, encoding='utf-8') as f:
        code = f.read()
    assert "if vision != 'on'" not in code, (
        "build_service is skipping the vision flag for 'on' again")
    assert "if vision != 'auto'" in code, (
        'the generator is supposed to emit every value except an explicit auto')
