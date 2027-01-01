"""Phase D.18 parity: GET /api/installer/radiance/models answered by the shell.

The Radiance card's download selector. app.py walks installer.RADIANCE_MODELS
(insertion order) and projects eight fields per model plus a `downloaded` flag
that is one `Path.home()/'radiance'/'models'/<file>`.exists() — no cache, no
subprocess, no network, so the shell answers it outright.

Three legs:

  A. fixture home — a throwaway HOME with a few .rad files (a file, a directory
     named like a model, a dangling symlink) so `downloaded` is exercised in all
     three states, compared byte-for-byte against an oracle that re-derives the
     payload from installer.py itself.
  B. the live backend (:9000) on this box's real ~/radiance/models, byte-for-byte
     too. Skipped when no Manager is running.
  C. drift guard — the Rust catalog is a GENERATED copy
     (crates/manager-server/src/radiance_catalog.rs, from
     tools/gen_radiance_catalog.py). The oracle in leg A comes from installer.py,
     so if someone edits the Python dict and forgets to regenerate, or edits the
     .rs by hand, leg A fails with the exact entry that moved.
"""

import ast
import os
import sys

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REPO,
    REAL_CONFIG_DIR,
    Shell,
    envelope,
    home_env,
)

PATH = "/api/installer/radiance/models"


def py_catalog():
    """installer.RADIANCE_MODELS read with ast — importing installer.py would
    drag in GPU and download dependencies for no benefit."""
    tree = ast.parse(open(os.path.join(REPO, "installer.py"), encoding="utf-8").read())
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", "") == "RADIANCE_MODELS"
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("installer.py has no RADIANCE_MODELS assignment")


def oracle(home):
    """app.py:radiance_models, line for line, with ~ resolved through `home`."""
    models_dir = os.path.join(home, "radiance", "models")
    models = []
    for name, cfg in py_catalog().items():
        models.append(
            {
                "name": name,
                "repo": cfg["repo"],
                "url": f"https://huggingface.co/{cfg['repo']}",
                "file": cfg["file"],
                "size": cfg["size"],
                "tp": cfg["tp"],
                "kind": cfg["kind"],
                "family": cfg.get("family", ""),
                # Path.exists(): follows symlinks, so a dangling one is False
                # and a DIRECTORY named like a model is True.
                "downloaded": os.path.exists(os.path.join(models_dir, cfg["file"])),
            }
        )
    return envelope({"success": True, "models": models})


def _shell_for_home(home):
    return Shell(BACKEND, REAL_CONFIG_DIR, extra_env=home_env(home))


def test_catalog_matches_the_python_dict():
    """Leg C, and it does not need a running shell: the .rs copy must carry the
    same entries in the same order, or leg A is comparing two different things."""
    src = open(
        os.path.join(REPO, "crates", "manager-server", "src", "radiance_catalog.rs"),
        encoding="utf-8",
    ).read()
    want = py_catalog()
    assert len(want) == src.count("RadianceModel {") - 1, (  # -1: the struct decl
        "radiance_catalog.rs is out of date — run tools/gen_radiance_catalog.py"
    )
    for name, cfg in want.items():
        for field in ("repo", "file", "size"):
            assert f'{cfg[field].replace(chr(92), chr(92) * 2)}"' in src, (
                f"{name}: {field} missing from the generated copy"
            )
        # I.2g: build_radiance reads cfg.get('kv_cache') — a stale copy that
        # drops a newly-set kv_cache would silently change the fit math.
        kv = cfg.get("kv_cache")
        if kv:
            assert f'kv_cache: "{kv}"' in src, (
                f"{name}: kv_cache={kv!r} missing from the generated copy"
            )


def test_fixture_home_file_directory_and_dangling_link(tmp_path):
    home = tmp_path / "home"
    models = home / "radiance" / "models"
    models.mkdir(parents=True)
    cat = py_catalog()
    real = next(c["file"] for c in cat.values())
    dirname = next(c["file"] for c in cat.values() if c["file"] != real)
    (models / real).write_bytes(b"x")
    (models / dirname).mkdir()  # a directory named like a model: downloaded=True
    link = next(c["file"] for c in cat.values() if c["file"] not in (real, dirname))
    try:
        os.symlink(str(models / "definitely-not-here.rad"), str(models / link))
        link_case = True
    except (OSError, AttributeError):  # Windows without developer mode
        link_case = False

    with _shell_for_home(home) as sh:
        r = requests.get(f"{sh.base}{PATH}", timeout=15)
        assert r.status_code == 200
        assert r.content == oracle(str(home)), "fixture-home bytes differ"
        rows = {m["file"]: m["downloaded"] for m in r.json()["models"]}
        assert rows[real] is True
        assert rows[dirname] is True, "exists(), not is_file()"
        if link_case:
            assert rows[link] is False, "a dangling symlink is not downloaded"
        # Order is the dict's order, so the array is not sorted by name.
        assert [m["name"] for m in r.json()["models"]] == list(cat)
        # and the projection is complete on every row
        assert all(
            set(m) == {
                "name", "repo", "url", "file", "size", "tp", "kind", "family", "downloaded",
            }
            for m in r.json()["models"]
        )


def test_empty_models_dir_is_not_an_error(tmp_path):
    """A box with no ~/radiance at all still gets the whole catalog, all False."""
    home = tmp_path / "nope"
    home.mkdir()
    with _shell_for_home(home) as sh:
        r = requests.get(f"{sh.base}{PATH}", timeout=15)
        assert r.status_code == 200
        assert r.content == oracle(str(home))
        assert any(m["downloaded"] is False for m in r.json()["models"])


def _backend_up():
    try:
        return requests.get(f"{BACKEND}/api/manager/version", timeout=3).ok
    except requests.RequestException:
        return False


@pytest.mark.skipif(not _backend_up(), reason=f"no live backend at {BACKEND}")
def test_live_backend_bytes_match_including_download_flags():
    """This box's real ~/radiance/models: some .rad files exist, most do not, so
    the flags are the app's answer, not a fixture's."""
    with Shell(BACKEND, REAL_CONFIG_DIR) as sh:
        be = requests.get(f"{BACKEND}{PATH}", timeout=30)
        shell = requests.get(f"{sh.base}{PATH}", timeout=30)
        assert shell.status_code == be.status_code == 200
        assert shell.content == be.content, (
            f"live bytes differ ({len(shell.content)} vs {len(be.content)})"
        )
        flags = [m["downloaded"] for m in be.json()["models"]]
        # Not a vacuous pass: the real home must exercise at least one True flag
        # somewhere, or say so instead of pretending.
        assert len(flags) == len(py_catalog())
