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
