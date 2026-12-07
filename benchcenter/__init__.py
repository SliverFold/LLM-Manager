"""Benchmark & Auto-Tuning Center.

Layers (each importable on its own, no Flask in the core):
  stats / schema / store      metrics, the run record, persistence
  telemetry                   environment snapshot, live RAM/VRAM sampling, safety limits
  client / workloads          OpenAI-compatible streaming client, prompt builders
  quality / sandbox           deterministic quality fixtures and validators
  suites / presets            what a benchmark runs and how big it is
  adapters                    per-backend tunable parameters (Basalt, llama.cpp, passive)
  tuning / recommend          staged search and explainable recommendations
  apply                       preview, backup, apply, rollback
  runner                      the job process (scripts/benchcenter_run.py)
  api                         Flask blueprint (the only module that knows Flask)
"""
SCHEMA_VERSION = 1
SUITE_VERSION = '2026.12.1'
