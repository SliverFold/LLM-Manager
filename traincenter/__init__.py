"""Training Center (LLM-Manager): LoRA/QLoRA fine-tuning subsystem.

Mirrors the benchcenter/ pattern: a self-contained package with its own Flask
blueprint (/api/traincenter/*) that reaches the rest of the manager only
through the objects app.py passes to init_app (installer, services, gpu_info).

P1 scope: Unsloth (+ Studio web UI) as the training backend, dataset library
(local import + HF download), run jobs with live logs, and an adapter library.
Attaching adapters to services (vLLM hot-load / llama.cpp GGUF LoRA) is P2.
"""
