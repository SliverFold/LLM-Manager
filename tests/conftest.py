"""Session-wide isolation for suites whose modules bind env at import time.

traincenter.paths / traincenter.engines read TRAINDIR, UNSLOTH_CHECKOUT and
LLAMAFACTORY_CHECKOUT when first imported; conftest runs before any test
module, so pointing them at a scratch dir keeps every run off the real
~/train and real checkouts regardless of collection order.
"""
import os
import tempfile

_SCRATCH = tempfile.mkdtemp(prefix='llm_manager_tests_')
os.environ.setdefault('TRAINDIR', os.path.join(_SCRATCH, 'train'))
os.environ.setdefault('UNSLOTH_CHECKOUT', os.path.join(_SCRATCH, 'unsloth-missing'))
os.environ.setdefault('LLAMAFACTORY_CHECKOUT', os.path.join(_SCRATCH, 'llama-factory-missing'))

import pytest


@pytest.fixture(autouse=True)
def _services_stamp_isolation():
    """save_services_config() restamps the (mtime_ns, size) reload guard with
    whatever CONFIG_FILE pointed at when it ran. Tests that monkeypatch
    CONFIG_FILE to a scratch file would otherwise leave that stamp behind, and
    the NEXT test's first /api request reads the stamp difference as an
    external change and re-reads a different file into the previous test's
    patched SERVICES. Snapshot/restore it around every test, same guarantee
    monkeypatch gives CONFIG_FILE itself."""
    import app as A
    before = A._services_stamp
    yield
    A._services_stamp = before
