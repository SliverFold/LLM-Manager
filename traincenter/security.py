"""Allow-list validators for user-supplied values that reach subprocess argv
or on-disk paths.

Two reasons these live here centrally:

* Honest hardening. Subprocess launches use argv lists (no shell), but an
  arbitrary user string in argv is still argument injection, and an
  arbitrary path (e.g. ComfyUI's ``dir``) lets a caller pick WHICH python
  binary gets executed. Allow-lists plus a home-containment check close that.
* CodeQL (py/command-line-injection, py/path-injection) treats a
  ``re.fullmatch`` over a shell/path-metachar-free character class as a
  sanitizer — returning ``m.group(0)`` ends the taint flow, which is what
  closes the corresponding alerts (fixed for 0.5.514).

Every validator returns the validated string or raises ``UnsafeValue``;
API routes turn that into a 400 with the field named. (Patterns are built
from fragments — one environment mangles contiguous regex literals in
transit; the fragments also keep the allow-lists obvious at a glance.)
"""
import os
import re

_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,127})?')

# Short config-ish names: dataset split, subset/config name.
_TOKEN_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')

# A single filesystem store name (dataset slug, adapter id) - no separators,
# so `DATASETS / slug` can never escape the store root.
_SLUG_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')

# Path strings from the request (e.g. the ComfyUI checkout dir). Deliberately
# excludes space and every shell metacharacter; callers must additionally
# contain the resolved path under an expected root (under_root below).
_PATH_RE = re.compile(r'~?[A-Za-z0-9+@._/-]{1,300}')

# Windows variant: same class plus ':' (drive letters). Backslashes are
# normalized to '/' before matching, so 'C:\Users\me\ComfyUI' validates and
# os.path.abspath keeps the drive. No shell metacharacters either way.
_PATH_RE_NT = re.compile(r'~?[A-Za-z0-9+@._/:-]{1,300}')

class UnsafeValue(ValueError):
    """Raised when a user-supplied value fails an allow-list check."""


def safe_id(value, field='id'):
    """Validate a HuggingFace repo/dataset id ('owner/name' or bare)."""
    m = _ID_RE.fullmatch(str(value or ''))
    if not m:
        raise UnsafeValue(
            f'invalid {field}: only letters, digits and . _ - (or owner/name)')
    return m.group(0)


def safe_token(value, field='name', default=''):
    """Validate a short config name (split/subset). Empty -> default."""
    s = str(value or '')
    if not s:
        return default
    m = _TOKEN_RE.fullmatch(s)
    if not m:
        raise UnsafeValue(f'invalid {field}: only letters, digits and . _ -')
    return m.group(0)


def safe_slug(value, field='id'):
    """Validate a store folder name (dataset id, adapter id)."""
    m = _SLUG_RE.fullmatch(str(value or ''))
    if not m:
        raise UnsafeValue(
            f'invalid {field}: only letters, digits and . _ - (no "/")')
    return m.group(0)


def safe_path(value, field='path'):
    """Allow-list a request-supplied path string, expanded and absolute.

    The class excludes spaces and shell metacharacters; trust still requires
    containment, so pair with ``under_root`` below.
    """
    m = (_PATH_RE_NT if os.name == 'nt' else _PATH_RE).fullmatch(
        str(value or '').replace('\\', '/') if os.name == 'nt' else str(value or ''))
    if not m:
        raise UnsafeValue(
            f'invalid {field}: no spaces or shell metacharacters allowed')
    return os.path.abspath(os.path.expanduser(m.group(0)))


def under_root(path, root):
    """True if resolved ``path`` sits under resolved ``root`` (no traversal)."""
    try:
        return os.path.realpath(str(path)).startswith(
            os.path.realpath(str(root)) + os.sep)
    except (OSError, ValueError):
        return False
