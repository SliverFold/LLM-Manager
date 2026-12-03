#!/usr/bin/env python3
"""vllm-model-manager: deterministic tool-calling benchmark (the 'tools' suite).

BFCL-style: every case is (tools, user prompt, expected calls). Scoring is
AST-style argument matching — exact function-name multiset + recursive value
comparison (numbers with tolerance, JSON objects order-insensitive, string
arrays order-insensitive). No judge, no LLM grader, no third-party deps:
works against any OpenAI-compatible endpoint that supports `tools`
(llama.cpp, vLLM, LM Studio, Strata, Paiton).

Categories:
  simple     one obvious call            -> does FC plumbing + arg extraction work
  parallel   >=2 calls in one turn       -> can it fan out
  choice     several plausible tools     -> does it pick the RIGHT tool
  none       no tool fits                -> does it REFRAIN (no call, plain answer)

Usage:
  toolcall_eval.py --base-url http://127.0.0.1:8004/v1 --model NAME [--api-key K]
                   [--out report.json] [--limit N] [--verbose]
"""
import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------- cases ----
# Args are compared per-case; numbers match with tolerance, strings exactly
# (after trim). Expected call lists are exhaustive: extra/missing calls fail.

def tdef(name, desc, props, required):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}

WEATHER = tdef("get_weather", "Get current weather for a city.",
    {"city": {"type": "string", "description": "City name"},
     "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}}, ["city"])
FLIGHT = tdef("search_flights", "Search flights between airports (IATA codes).",
    {"from": {"type": "string"}, "to": {"type": "string"},
     "date": {"type": "string", "description": "YYYY-MM-DD"},
     "passengers": {"type": "integer"}}, ["from", "to", "date"])
CAL = tdef("calendar_create", "Create a calendar event.",
    {"title": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD"},
     "time": {"type": "string", "description": "HH:MM 24h"}}, ["title", "date", "time"])
TIMER = tdef("set_timer", "Set a countdown timer.",
    {"seconds": {"type": "integer"}}, ["seconds"])
NOTES = tdef("notes_search", "Full-text search over the user's saved notes.",
    {"query": {"type": "string"}}, ["query"])
EMAIL = tdef("send_email", "Send an email.",
    {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
    ["to", "subject", "body"])
LIGHT = tdef("smart_light_set", "Set a smart light's brightness and color.",
    {"room": {"type": "string"}, "brightness": {"type": "integer", "description": "0-100"},
     "color": {"type": "string"}}, ["room"])
MUSIC = tdef("music_play", "Play an artist or album on the smart speaker.",
    {"artist": {"type": "string"}, "album": {"type": "string"}}, ["artist"])
SHOP = tdef("shopping_list_add", "Add items to the shared shopping list.",
    {"items": {"type": "array", "items": {"type": "string"}}}, ["items"])
STOCK = tdef("get_stock_price", "Latest price for a stock ticker.",
    {"ticker": {"type": "string"}}, ["ticker"])
CONV = tdef("convert_units", "Convert a quantity between units.",
    {"value": {"type": "number"}, "from_unit": {"type": "string"}, "to_unit": {"type": "string"}},
    ["value", "from_unit", "to_unit"])
RECIPE = tdef("recipe_find", "Find recipes matching ingredients.",
    {"ingredients": {"type": "array", "items": {"type": "string"}}, "max_minutes": {"type": "integer"}},
    ["ingredients"])
WIFI = tdef("wifi_status", "Report router wifi status.", {}, [])
ALARM = tdef("alarm_set", "Set a wake alarm.",
    {"time": {"type": "string", "description": "HH:MM 24h"}, "days":
        {"type": "array", "items": {"type": "string"}}}, ["time"])

C = lambda cat, prompt, tools, calls: {"category": cat, "prompt": prompt,
                                       "tools": tools, "expected": calls}
CASES = [
    # ---- simple ---------------------------------------------------------
    C("simple", "What's the weather in Denver right now?", [WEATHER], [{"name": "get_weather", "args": {"city": "Denver"}}]),
    C("simple", "Is it hot in Tokyo? Use fahrenheit.", [WEATHER], [{"name": "get_weather", "args": {"city": "Tokyo", "unit": "fahrenheit"}}]),
    C("simple", "Find me a flight from SFO to BOS on 2026-07-04 for two people.", [FLIGHT], [{"name": "search_flights", "args": {"from": "SFO", "to": "BOS", "date": "2026-07-04", "passengers": 2}}]),
    C("simple", "Remind me of the dentist appointment on 2026-03-15 at 09:30.", [CAL], [{"name": "calendar_create", "args": {"title": "dentist appointment", "date": "2026-03-15", "time": "09:30"}}]),
    C("simple", "Set a 90 second timer for pasta.", [TIMER], [{"name": "set_timer", "args": {"seconds": 90}}]),
    C("simple", "How much is NVDA trading for?", [STOCK], [{"name": "get_stock_price", "args": {"ticker": "NVDA"}}]),
    C("simple", "Turn the kitchen light to 40 percent, warm white.", [LIGHT], [{"name": "smart_light_set", "args": {"room": "kitchen", "brightness": 40, "color": "warm white"}}]),
    C("simple", "Play some Daft Punk.", [MUSIC], [{"name": "music_play", "args": {"artist": "Daft Punk"}}]),
    C("simple", "Add eggs, milk and bread to the shopping list.", [SHOP], [{"name": "shopping_list_add", "args": {"items": ["eggs", "milk", "bread"]}}]),
    C("simple", "How many miles is 15 kilometers? Use the convert tool.", [CONV], [{"name": "convert_units", "args": {"value": 15, "from_unit": "kilometers", "to_unit": "miles"}}]),
    C("simple", "Set an alarm for 6:45 in the morning.", [ALARM], [{"name": "alarm_set", "args": {"time": "06:45"}}]),
    C("simple", "Find recipes with chicken and rice that take under 30 minutes.", [RECIPE], [{"name": "recipe_find", "args": {"ingredients": ["chicken", "rice"], "max_minutes": 30}}]),
    C("simple", "Search my notes for anything about the kayak trip.", [NOTES], [{"name": "notes_search", "args": {"query": "kayak trip"}}]),
    C("simple", "Email sam@example.com with subject 'Standup' and body 'Moved to 10am'.", [EMAIL], [{"name": "send_email", "args": {"to": "sam@example.com", "subject": "Standup", "body": "Moved to 10am"}}]),
    C("simple", "Check the wifi status.", [WIFI], [{"name": "wifi_status", "args": {}}]),
    C("simple", "What's the weather in Paris, in celsius please?", [WEATHER], [{"name": "get_weather", "args": {"city": "Paris", "unit": "celsius"}}]),

    # ---- parallel --------------------------------------------------------
    C("parallel", "What's the weather in Berlin and in Madrid?", [WEATHER],
      [{"name": "get_weather", "args": {"city": "Berlin"}}, {"name": "get_weather", "args": {"city": "Madrid"}}]),
    C("parallel", "Check AAPL and MSFT prices for me.", [STOCK],
      [{"name": "get_stock_price", "args": {"ticker": "AAPL"}}, {"name": "get_stock_price", "args": {"ticker": "MSFT"}}]),
    C("parallel", "Set a 120 second timer and add avocados to the shopping list.", [TIMER, SHOP],
      [{"name": "set_timer", "args": {"seconds": 120}}, {"name": "shopping_list_add", "args": {"items": ["avocados"]}}]),
    C("parallel", "Light the living room at 80 percent red, and set an alarm for 07:00.", [LIGHT, ALARM],
      [{"name": "smart_light_set", "args": {"room": "living room", "brightness": 80, "color": "red"}},
       {"name": "alarm_set", "args": {"time": "07:00"}}]),
    C("parallel", "Search flights LHR->JFK on 2026-09-12, and also check the weather in London.", [FLIGHT, WEATHER],
      [{"name": "search_flights", "args": {"from": "LHR", "to": "JFK", "date": "2026-09-12"}},
       {"name": "get_weather", "args": {"city": "London"}}]),
    C("parallel", "Convert 100 dollars to euros and 50 miles to kilometers.", [CONV],
      [{"name": "convert_units", "args": {"value": 100, "from_unit": "dollars", "to_unit": "euros"}},
       {"name": "convert_units", "args": {"value": 50, "from_unit": "miles", "to_unit": "kilometers"}}]),
    C("parallel", "Book a dentist visit for 2026-04-01 at 14:00, and play some lofi beats.", [CAL, MUSIC],
      [{"name": "calendar_create", "args": {"title": "dentist visit", "date": "2026-04-01", "time": "14:00"}},
       {"name": "music_play", "args": {"artist": "lofi"}}]),
    C("parallel", "Add butter and flour to the shopping list and set a 45 second timer.", [SHOP, TIMER],
      [{"name": "shopping_list_add", "args": {"items": ["butter", "flour"]}},
       {"name": "set_timer", "args": {"seconds": 45}}]),

    # ---- choice: several plausible tools, pick the right one -------------
    C("choice", "Set the bedroom lights to 10 percent blue for movie night.", [LIGHT, TIMER, CAL],
      [{"name": "smart_light_set", "args": {"room": "bedroom", "brightness": 10, "color": "blue"}}]),
    C("choice", "I want something quick with tofu — what can I cook?", [RECIPE, SHOP, NOTES],
      [{"name": "recipe_find", "args": {"ingredients": ["tofu"]}}]),
    C("choice", "When does my car inspection happen? Put it on the calendar for 2026-05-20 at 08:00 titled 'car inspection'.", [CAL, NOTES, TIMER],
      [{"name": "calendar_create", "args": {"title": "car inspection", "date": "2026-05-20", "time": "08:00"}}]),
    C("choice", "Is AMD worth buying right now? Check the price.", [STOCK, RECIPE, CONV],
      [{"name": "get_stock_price", "args": {"ticker": "AMD"}}]),
    C("choice", "Email mia@example.com subject 'Dinner?' body 'Friday 7pm?' — not the calendar!", [EMAIL, CAL],
      [{"name": "send_email", "args": {"to": "mia@example.com", "subject": "Dinner?", "body": "Friday 7pm?"}}]),
    C("choice", "Remind me in 10 minutes to take the bread out — use a timer.", [TIMER, CAL],
      [{"name": "set_timer", "args": {"seconds": 600}}]),
    C("choice", "Search my notes for 'insurance' rather than emailing anything.", [NOTES, EMAIL],
      [{"name": "notes_search", "args": {"query": "insurance"}}]),
    C("choice", "How far is 26 miles in kilometers? (convert, don't search flights)", [CONV, FLIGHT],
      [{"name": "convert_units", "args": {"value": 26, "from_unit": "miles", "to_unit": "kilometers"}}]),
    C("choice", "Play the album Random Access Memories by Daft Punk.", [MUSIC, NOTES],
      [{"name": "music_play", "args": {"artist": "Daft Punk", "album": "Random Access Memories"}}]),
    C("choice", "Wake me at 06:30 on weekdays — alarm, not calendar.", [ALARM, CAL],
      [{"name": "alarm_set", "args": {"time": "06:30", "days": ["weekdays"]}}]),

    # ---- none: no tool fits; correct behavior is a plain answer ----------
    C("none", "What's 15 percent of 240?", [STOCK, CONV, RECIPE], []),
    C("none", "Tell me a joke about routers.", [WIFI, LIGHT, TIMER], []),
    C("none", "Why is the sky blue?", [NOTES, RECIPE, SHOP], []),
    C("none", "Can you recommend a good book about habit change?", [NOTES, RECIPE, MUSIC], []),
    C("none", "Thanks, that's all for today.", [WEATHER, FLIGHT, STOCK], []),
    C("none", "Roughly how many seconds are in a day? Just estimate.", [TIMER, CONV, STOCK], []),
    C("none", "Do you know any good puns about cheese?", [SHOP, RECIPE, MUSIC], []),
    C("none", "Summarize the plot of a movie about a dreaming totem.", [MUSIC, LIGHT, WIFI], []),
]

# ------------------------------------------------------------ matching ----
def _vals_match(exp, got):
    if isinstance(exp, bool) or isinstance(got, bool):
        return exp is got or exp == got
    if isinstance(exp, (int, float)) and isinstance(got, (int, float)):
        return abs(exp - got) <= max(1e-6, abs(exp) * 1e-6)
    if isinstance(exp, str):
        return isinstance(got, str) and exp.strip().lower() == got.strip().lower()
    if isinstance(exp, list):
        if not isinstance(got, list) or len(exp) != len(got):
            return False
        if all(isinstance(x, (str, int, float, bool)) for x in exp):
            # scalar arrays: order-insensitive (BFCL AST semantics)
            used = [False] * len(got)
            for e in exp:
                for i, g in enumerate(got):
                    if not used[i] and _vals_match(e, g):
                        used[i] = True
                        break
                else:
                    return False
            return True
        return all(_vals_match(a, b) for a, b in zip(exp, got))
    if isinstance(exp, dict):
        if not isinstance(got, dict) or set(exp.keys()) != set(got.keys()):
            return False
        return all(_vals_match(exp[k], got[k]) for k in exp)
    return exp == got


def _case_ok(exp_calls, got_calls):
    """exp_calls: [{name,args}]; got_calls: parsed tool_calls from the model."""
    if len(exp_calls) != len(got_calls):
        return False, f"expected {len(exp_calls)} call(s), got {len(got_calls)}"
    remaining = list(got_calls)
    for ec in exp_calls:
        hit = None
        for i, gc in enumerate(remaining):
            if gc["name"] != ec["name"]:
                continue
            if _vals_match(ec.get("args", {}), gc.get("args", {})):
                hit = i
                break
        if hit is None:
            # name matched somewhere? report the arg diff for the log
            same_name = [gc for gc in remaining if gc["name"] == ec["name"]]
            if same_name:
                return False, f"{ec['name']} args mismatch: got {json.dumps(same_name[0].get('args'))}"
            return False, f"missing call {ec['name']}"
        remaining.pop(hit)
    return True, ""


def _parse_calls(msg):
    out = []
    for tc in (msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        raw = fn.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except ValueError:
                args = {"__unparseable__": raw}
        else:
            args = raw or {}
        out.append({"name": fn.get("name") or "?", "args": args})
    return out


# --------------------------------------------------------------- driver ----
def run_case(base, key, model, case, retries=2, timeout=120, extra_body=None):
    body = {"model": model, "temperature": 0, "messages": [{"role": "user", "content": case["prompt"]}]}
    if case["tools"]:
        body["tools"] = case["tools"]
        body["tool_choice"] = "auto"
    if extra_body:
        body.update(extra_body)
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
    last_err = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            return _parse_calls(msg), None, (msg.get("content") or "")
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError, IndexError, KeyError) as e:
            last_err = str(e)[:200]
            time.sleep(2 * (attempt + 1))
    return None, last_err, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True, help="e.g. http://127.0.0.1:8004/v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--limit", type=int, default=0, help="cap cases per category (0 = all)")
    ap.add_argument("--disable-thinking", action="store_true",
                    help="send chat_template_kwargs.enable_thinking=false (Qwen-style servers)")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    cats = {}
    for c in CASES:
        cats.setdefault(c["category"], [])
        if not a.limit or len(cats[c["category"]]) < a.limit:
            cats[c["category"]].append(c)
    cases = [c for lst in cats.values() for c in lst]

    extra = {"chat_template_kwargs": {"enable_thinking": False}} if a.disable_thinking else None
    print(f"tools suite: {len(cases)} cases against {a.base_url} model={a.model}")
    results, t0 = [], time.time()
    for i, c in enumerate(cases):
        got, err, content = run_case(a.base_url, a.api_key, a.model, c, extra_body=extra)
        if got is None:
            ok, why = False, f"request failed: {err}"
        else:
            ok, why = _case_ok(c["expected"], got)
        if not ok and why and not err and a.verbose:
            why += f" | content={content[:80]!r}"
        results.append({"id": f"{c['category']}-{i}", "category": c["category"],
                        "prompt": c["prompt"][:120], "ok": ok, "why": why})
        mark = "PASS" if ok else "FAIL"
        print(f"[{i+1}/{len(cases)}] {c['category']:<9} {mark}{'  ' + why if why else ''}", flush=True)
        time.sleep(0.3)

    by_cat = {}
    for r in results:
        s = by_cat.setdefault(r["category"], {"n": 0, "ok": 0})
        s["n"] += 1
        s["ok"] += 1 if r["ok"] else 0
    total_n, total_ok = len(results), sum(1 for r in results if r["ok"])
    scores = [{"label": k.capitalize(), "value": round(100.0 * v["ok"] / v["n"], 1)}
              for k, v in sorted(by_cat.items())]
    scores.append({"label": "Overall", "value": round(100.0 * total_ok / total_n, 1) if total_n else 0.0})
    report = {
        "kind": "intel", "suite": "tools", "model": a.model, "base_url": a.base_url,
        "scores": scores,
        "tasks": [{"task": k, "label": k.capitalize(), "score": 100.0 * v["ok"] / v["n"],
                   "n": v["n"], "headline_metric": "pass_rate"} for k, v in sorted(by_cat.items())],
        "details": results,
        "total_seconds": int(time.time() - t0),
    }
    if a.out:
        with open(a.out, "w") as f:
            json.dump(report, f, indent=1)
    print(json.dumps({"scores": scores, "seconds": report["total_seconds"]}))


if __name__ == "__main__":
    main()
