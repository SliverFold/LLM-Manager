#!/usr/bin/env python3
"""Generate crates/manager-server/src/model_catalog_gen.rs from model_catalog.py.

Run with the PYTHON repo's interpreter:

    ../LLM-Manager/.venv/bin/python tools/gen_model_catalog.py

Both curated tables feed installer._start_model_job: the slug decides which
entry (and therefore which repo/file reaches the download script), so a drift
here is a drift in what gets downloaded. Field order = the python dict order,
and every row is checked for the exact key set — a new field in model_catalog.py
fails the build rather than going unnoticed in Rust.
"""
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent.parent / "LLM-Manager"
OUT = (
    pathlib.Path(__file__).resolve().parent.parent
    / "crates"
    / "manager-server"
    / "src"
    / "model_catalog_gen.rs"
)

sys.path.insert(0, str(REPO))
import model_catalog  # noqa: E402
import installer  # noqa: E402  (the download-job catalogs)
from loaders.strata import STRATA_MODELS  # noqa: E402

if not str(pathlib.Path(installer.__file__).resolve()).startswith(str(REPO)):
    raise SystemExit(f"imported installer from {installer.__file__}, not {REPO}")

VLLM_KEYS = ["slug", "name", "repo", "size", "vram", "family"]
LMSTUDIO_KEYS = ["slug", "name", "repo", "file", "size", "vram", "family"]

# The download-job catalogs are checked the same way, but 'known' rather than
# 'exact': several of their fields are per-row optional, and the ones the shell
# never reads (family/kind/size/note/tp/bits/…) still must not appear silently —
# a new field means the generator has to decide whether the shell needs it.
MEDIA_KEYS = {"name", "family", "kind", "size", "note", "files", "managed",
              "gallery", "launch"}
COMFY_KEYS = {"name", "family", "kind", "size", "note", "files", "alt_installed"}
RADIANCE_KEYS = {"repo", "file", "size", "tp", "kind", "family", "kv_cache"}
STRATA_KEYS = {"family", "model", "size", "bits", "repo", "nvidia"}


def rs(s):
    # Rust string literal: json's escaping is a subset of Rust's for our data
    # (both use \" \\ \n \t and \uXXXX), and ensure_ascii=False keeps the
    # names readable in the source.
    return json.dumps(s, ensure_ascii=False)


def emit_table(name, struct, rows, keys, opt_keys=(), int_opt_keys=()):
    """vram is 'None or GB', so it is the one numeric column; everything else is
    a string. A column that is absent/None on some row is Option."""
    out = [f"pub struct {struct} {{"]
    for k in keys:
        if k in int_opt_keys:
            ty = "Option<i64>"
        else:
            ty = "Option<&'static str>" if k in opt_keys else "&'static str"
        out.append(f"    pub {k}: {ty},")
    out.append("}")
    out.append("")
    out.append(f"pub const {name}: &[{struct}] = &[")
    seen = set()
    for row in rows:
        if sorted(row) != sorted(keys):
            raise SystemExit(f"{name}: row keys {sorted(row)} != {sorted(keys)}")
        slug = row["slug"]
        if slug in seen:
            raise SystemExit(f"{name}: duplicate slug {slug!r}")
        seen.add(slug)
        out.append("    " + struct + " {")
        for k in keys:
            v = row[k]
            if k in int_opt_keys:
                if v is None:
                    val = "None"
                elif isinstance(v, bool) or not isinstance(v, int):
                    raise SystemExit(f"{name}: {slug!r}.{k} must be an int or None, got {v!r}")
                else:
                    val = f"Some({v})"
            elif k in opt_keys:
                val = "None" if v is None else rs(v)
            else:
                if v is None:
                    raise SystemExit(f"{name}: {slug!r} has None in required field {k!r}")
                if not isinstance(v, str):
                    raise SystemExit(f"{name}: {slug!r}.{k} must be a str, got {v!r}")
                val = rs(v)
            out.append(f"        {k}: {val},")
        out.append("    },")
    out.append("];")
    return "\n".join(out)


def check_keys(label, row, known):
    extra = set(row) - known
    if extra:
        raise SystemExit(f"{label}: unexpected field(s) {sorted(extra)} — decide "
                         f"whether the shell needs them, then extend the generator")


def files_lit(label, entry):
    """cfg['files'] is a list of [repo, pattern, dest] triples; the download
    scripts get json.dumps(...) of it as ONE argv item, so the shape here has to
    be exact."""
    files = entry.get("files") or []
    if not isinstance(files, list):
        raise SystemExit(f"{label}: files must be a list, got {type(files).__name__}")
    parts = []
    for f in files:
        if not isinstance(f, list) or len(f) != 3 or any(not isinstance(x, str) for x in f):
            raise SystemExit(f"{label}: file entry must be [repo, pattern, dest] of str, got {f!r}")
        parts.append("(" + ", ".join(rs(x) for x in f) + ")")
    return "&[" + ", ".join(parts) + "]"


def emit_download_catalogs():
    out = [
        "// The four download-job catalogs (installer.start_*_download_job).",
        "//",
        "// MEDIA_MODELS and COMFY_MODELS are the EXPANDED tables: installer.py",
        "// builds them at import from the curated catalog plus the media-backend",
        "// generators, so the generator imports installer and reads the finished",
        "// dicts. Only the fields the shell reads are emitted (name for the",
        "// 'managed' message, files for the download argv, gallery/managed for",
        "// the LocalAI branch); every row's full key set is still checked.",
        "",
        "#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs",
        "pub type CatFile = (&'static str, &'static str, &'static str);",
        "",
        "#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs",
        "pub struct MediaEntry {",
        "    pub name: &'static str,",
        "    pub files: &'static [CatFile],",
        "    // `managed: false` means the app fetches the file itself on first run;",
        "    // the route refuses with the entry name in the message.",
        "    pub managed: Option<bool>,",
        "    // a `gallery` id means LocalAI's own gallery installer runs instead of the",
        "    // download script.",
        "    pub gallery: Option<&'static str>,",
        "    // the artifact Start launches for a catalog entry; absent means",
        "    // `files[-1].dest` (media_model_launch_path, installer.py:6213).",
        "    pub launch: Option<&'static str>,",
        "}",
        "",
        "#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs",
        "pub struct MediaGroup {",
        "    pub slug: &'static str,",
        "    pub models: &'static [(&'static str, MediaEntry)],",
        "}",
    ]
    rows = []
    for slug in sorted(installer.MEDIA_MODELS):
        group = installer.MEDIA_MODELS[slug]
        entries = []
        for model in sorted(group):
            e = group[model]
            check_keys(f"MEDIA_MODELS[{slug}][{model}]", e, MEDIA_KEYS)
            if not isinstance(e.get("name"), str):
                raise SystemExit(f"MEDIA_MODELS[{slug}][{model}]: name must be str")
            managed = e.get("managed")
            if managed is not None and not isinstance(managed, bool):
                raise SystemExit(f"MEDIA_MODELS[{slug}][{model}]: managed must be bool or absent")
            gallery = e.get("gallery")
            if gallery is not None and not isinstance(gallery, str):
                raise SystemExit(f"MEDIA_MODELS[{slug}][{model}]: gallery must be str or absent")
            launch = e.get("launch")
            if launch is not None and not isinstance(launch, str):
                raise SystemExit(f"MEDIA_MODELS[{slug}][{model}]: launch must be str or absent")
            entries.append(
                '        (%s, MediaEntry { name: %s, files: %s, managed: %s, gallery: %s, '                'launch: %s }),'
                % (
                    rs(model),
                    rs(e["name"]),
                    files_lit(f"MEDIA_MODELS[{slug}][{model}]", e),
                    "None" if managed is None else f"Some({str(bool(managed)).lower()})",
                    "None" if gallery is None else f"Some({rs(gallery)})",
                    "None" if launch is None else f"Some({rs(launch)})",
                )
            )
        rows.append(
            f"    MediaGroup {{\n        slug: {rs(slug)},\n        models: &[\n"
            + "\n".join(entries)
            + "\n        ],\n    },"
        )
    out.append("")
    out.append("#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs")
    out.append("pub const MEDIA_MODELS: &[MediaGroup] = &[")
    out.extend(rows)
    out.append("];")

    def flat(label, table, struct, fields, known):
        lines = ["", "#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs",
                 f"pub struct {struct} {{"]
        for k in fields:
            lines.append(f"    pub {k}: &'static str,")
        lines.append("}")
        lines.append("")
        lines.append("#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs")
        lines.append(f"pub const {label}: &[(&'static str, {struct})] = &[")
        for name in sorted(table):
            e = table[name]
            check_keys(f"{label}[{name}]", e, known)
            for k in fields:
                if not isinstance(e.get(k), str):
                    raise SystemExit(f"{label}[{name}].{k} must be str, got {e.get(k)!r}")
            args = ", ".join(f"{k}: {rs(e[k])}" for k in fields)
            lines.append(f"    ({rs(name)}, {struct} {{ {args} }}),")
        lines.append("];")
        return lines

    # ComfyUI carries a files list, so it gets its own block rather than flat().
    out.append("")
    out.append("#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs")
    out.append("pub struct ComfyEntry {")
    out.append("    pub name: &'static str,")
    out.append("    pub files: &'static [CatFile],")
    out.append("}")
    out.append("")
    out.append("#[allow(dead_code)] // consumed by the download handlers in installer_jobs.rs")
    out.append("pub const COMFY_MODELS: &[(&'static str, ComfyEntry)] = &[")
    for name in sorted(installer.COMFY_MODELS):
        e = installer.COMFY_MODELS[name]
        check_keys(f"COMFY_MODELS[{name}]", e, COMFY_KEYS)
        if not isinstance(e.get("name"), str):
            raise SystemExit(f"COMFY_MODELS[{name}].name must be str")
        out.append(f"    ({rs(name)}, ComfyEntry {{ name: {rs(e['name'])}, "
                   f"files: {files_lit(f'COMFY_MODELS[{name}]', e)} }}),")
    out.append("];")
    out.extend(flat("RADIANCE_MODELS", installer.RADIANCE_MODELS, "RadianceEntry",
                    ["repo", "file"], RADIANCE_KEYS))
    out.extend(flat("STRATA_MODELS", STRATA_MODELS, "StrataEntry",
                    ["family", "model"], STRATA_KEYS))
    return "\n".join(out)


def main():
    vllm, lmstudio = model_catalog.VLLM_MODELS, model_catalog.LMSTUDIO_MODELS
    body = [
        "// @generated by tools/gen_model_catalog.py — do not edit.",
        "//",
        "// The two curated download catalogs, exported from the python module that",
        "// owns them (model_catalog.py). installer._start_model_job resolves the",
        "// request slug against these tables, and the entry it finds becomes the",
        "// repo/file argument of the download script — so this table is a security",
        "// bound, not just a list. tools/gen_model_catalog.py fails if a row grows a",
        "// field, loses a field, or repeats a slug.",
        "",
        "// vLLM: safetensors repos pulled by download_vllm_model.sh.",
        emit_table("VLLM_MODELS", "VllmModel", vllm, VLLM_KEYS, int_opt_keys={"vram"}),
        "",
        "// Curated GGUF: download_lmstudio_model.sh, download_gguf_model.sh",
        "// (llamacpp) and download_ollama_model.sh (which turns 'file' into a",
        "// quant tag with gguf_quant_tag). Ollama and llama.cpp reuse THIS table.",
        emit_table("LMSTUDIO_MODELS", "LmstudioModel", lmstudio, LMSTUDIO_KEYS, int_opt_keys={"vram"}),
        "",
        emit_download_catalogs(),
        "",
    ]
    text = "\n".join(body)
    if "--check" in sys.argv:
        # CI/harness gate: the committed table must be what the python module
        # produces today. Regenerate rather than hand-edit either side.
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print(f"DRIFT: {OUT} != model_catalog.py — run tools/gen_model_catalog.py")
            return 1
        print(
            f"model_catalog_gen.rs matches the python catalogs ({len(vllm)} vllm + "
            f"{len(lmstudio)} lmstudio + {len(installer.MEDIA_MODELS)} media groups/"
            f"{sum(len(g) for g in installer.MEDIA_MODELS.values())} models + "
            f"{len(installer.COMFY_MODELS)} comfy + {len(installer.RADIANCE_MODELS)} radiance + "
            f"{len(STRATA_MODELS)} strata)"
        )
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}: VLLM_MODELS {len(vllm)} rows, LMSTUDIO_MODELS {len(lmstudio)} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())