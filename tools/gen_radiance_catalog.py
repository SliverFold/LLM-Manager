#!/usr/bin/env python3
"""Regenerate crates/manager-server/src/radiance_catalog.rs from installer.py.

The Radiance card's model list is a Python dict (installer.RADIANCE_MODELS) that
the Rust shell has to answer without a backend. Rather than invent a second
catalog, the shell ships a generated copy of it and the parity test
(tests/test_shell_parity_radiance_models.py) fails the moment installer.py
drifts from the copy. Run this after editing the catalog:

    python3 tools/gen_radiance_catalog.py

It reads the dict with `ast`, so installer.py is never imported (no deps).
"""

import ast
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
OUT = REPO / "crates" / "manager-server" / "src" / "radiance_catalog.rs"


def load_catalog():
    tree = ast.parse((REPO / "installer.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", "") == "RADIANCE_MODELS"
        ):
            return ast.literal_eval(node.value)
    raise SystemExit("installer.py has no RADIANCE_MODELS assignment")


def rs(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def main():
    catalog = load_catalog()
    lines = [
        "//! The Radiance model catalog, generated from installer.py's",
        "//! `RADIANCE_MODELS` by tools/gen_radiance_catalog.py. Do not hand-edit:",
        "//! the shell answers the card from this copy, and",
        "//! tests/test_shell_parity_radiance_models.py compares it against the",
        "//! Python dict every run, so an unregenerated copy fails the suite.",
        "//!",
        "//! Order is the dict's insertion order — the card lists models in it.",
        "//! `family` is `cfg.get('family', '')`, so the empty string is a real",
        "//! value here, not a missing field.",
        "",
        "pub struct RadianceModel {",
        "    pub name: &'static str,",
        "    pub repo: &'static str,",
        "    pub file: &'static str,",
        "    /// app.py passes this through as a STRING ('43 GiB'), not bytes.",
        "    pub size: &'static str,",
        "    pub tp: i64,",
        "    pub kind: &'static str,",
        "    pub family: &'static str,",
        "    /// `cfg.get('kv_cache', '')` — only a few entries set it; the",
        "    /// empty string means 'not specified' (build_service falls back",
        "    /// to params/kv-cache 'fp8' like cfg.get('kv_cache') -> None).",
        "    pub kv_cache: &'static str,",
        "}",
        "",
        "pub const RADIANCE_MODELS: &[RadianceModel] = &[",
    ]
    for name, cfg in catalog.items():
        lines.append("    RadianceModel {")
        lines.append(f"        name: {rs(name)},")
        lines.append(f"        repo: {rs(cfg['repo'])},")
        lines.append(f"        file: {rs(cfg['file'])},")
        lines.append(f"        size: {rs(cfg['size'])},")
        lines.append(f"        tp: {cfg['tp']},")
        lines.append(f"        kind: {rs(cfg['kind'])},")
        lines.append(f"        family: {rs(cfg.get('family', ''))},")
        lines.append(f"        kv_cache: {rs(cfg.get('kv_cache', ''))},")
        lines.append("    },")
    lines.append("];")
    lines.append("")
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {OUT} ({len(catalog)} models)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
