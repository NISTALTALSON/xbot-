"""llm.py v3 - one place that talks to Gemini, built to survive flaky capacity and retired models.

Why v3 exists (Dec 2026): the newest models (gemini-3.8-flash, 3.7-flash) are often overloaded and answer
HTTP 503 or hang until the read timeout. v2 retried each of them 3 times with a long timeout, used up its
whole time budget on the top two models and never reached the healthy ones further down the list, then
alerted "Gemini is failing" and posted template text even though gemini-3.6-flash was fine.

What changed:
  * a timeout or a 5xx moves to the NEXT model straight away (only a 429 earns one retry)
  * a model that failed is skipped for the next few minutes of the same run
  * the last model that worked goes first on the next run, and models that keep failing are cooled down for
    2 hours (all remembered in llm_status.json)
  * circuit breaker: when every model has failed, later calls in the same run return None immediately instead
    of stalling the workflow
  * alerts only after ALERT_AFTER failed runs in a row, and one recovery alert after that - no more
    down/up/down flapping for a blip that fixes itself on the next run
  * the model list is discovered from the API, so new versions in 2027 are picked up without code changes
"""
import json
import os
import random
import re
import time

import requests

API = "https://generativelanguage.googleapis.com/v1beta"
STATIC_FALLBACK = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
RETIRED = {"gemini-2.0-flash", "gemini-2.5-flash"}
STATUS_FILE = "llm_status.json"
COOLDOWN_S = 2 * 3600     # a model that failed 2+ runs in a row goes to the back of the line for 2 h
SICK_S = 300              # within one run, skip a model for 5 minutes after it failed
BREAKER_S = 90            # after every model failed, answer None instantly for 90 s
ALERT_AFTER = 3           # failed runs in a row before the first alert (~1.5 h at 2 runs/hour)
MAX_MODELS = 6

_state = {"models": None, "last_error": "", "last_model": "", "errors": {}, "dead": set(),
          "sick": {}, "down_until": 0.0, "outage_runs": 0}


def _load_status():
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _version(name):
    m = re.search(r"gemini-(\d+(?:\.\d+)?)-flash", name)
    return float(m.group(1)) if m else 0.0


def _brief(ex):
    if isinstance(ex, requests.Timeout):
        return "timeout"
    if isinstance(ex, requests.ConnectionError):
        return "connection error"
    return (str(ex)[:40] or ex.__class__.__name__)


def models(key):
    """Order: last model that worked, then newest stable Flash, Flash-Lite, static fallbacks.
    Models that keep failing are moved to the back. Cached per process."""
    if _state["models"] is not None:
        return _state["models"]
    st = _load_status()
    health = st.get("health") if isinstance(st.get("health"), dict) else {}
    last_good = str(st.get("last_good", "") or "")
    out = []
    try:
        r = requests.get(f"{API}/models", params={"key": key, "pageSize": 200}, timeout=(6, 15))
        r.raise_for_status()
        names = [m["name"].split("/")[-1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        flash = sorted((n for n in names if re.fullmatch(r"gemini-\d+(?:\.\d+)?-flash", n)), key=_version, reverse=True)
        lite = sorted((n for n in names if re.fullmatch(r"gemini-\d+(?:\.\d+)?-flash-lite", n)), key=_version, reverse=True)
        out = flash + lite
    except Exception as ex:
        _state["last_error"] = f"model list failed: {_brief(ex)}"
        print(f"   [llm] {_state['last_error']}")
    pref = os.environ.get("GEMINI_MODEL", "").strip()
    chain = ([pref] if pref else []) + ([last_good] if last_good else []) + out + STATIC_FALLBACK
    seen, ordered = set(), []
    for m in chain:
        if m and m not in seen and m not in RETIRED:
            seen.add(m)
            ordered.append(m)
    now = time.time()

    def cooling(m):
        h = health.get(m) or {}
        return int(h.get("fails", 0) or 0) >= 2 and now - float(h.get("fail_ts", 0) or 0) < COOLDOWN_S

    healthy = [m for m in ordered if not cooling(m)]
    cool = [m for m in ordered if cooling(m)]
    if not pref and last_good in healthy:
        healthy.remove(last_good)
        healthy.insert(0, last_good)
    _state["models"] = (healthy + cool)[:MAX_MODELS]
    return _state["models"]


def _note(model, msg):
    _state["errors"][model] = msg
    _state["last_error"] = f"{model}: {msg}"
    print(f"   [llm] {_state['last_error']}")


def _is_sick(model):
    t = _state["sick"].get(model)
    return t is not None and time.monotonic() - t < SICK_S


def outage_runs():
    """Consecutive runs (including this one) in which every Gemini model failed. 0 when healthy."""
    return _state["outage_runs"]


def generate(prompt, json_mode=True, temperature=0.7, timeout=45, force=False):
    """Returns the model's text or None. Fails over model to model fast; never stalls a run for minutes."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        _state["last_error"] = "GEMINI_API_KEY not set"
        return None
    if not force and time.monotonic() < _state["down_until"]:
        return None  # circuit breaker: every model just failed, do not burn more time
    cfg = {"temperature": temperature}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    deadline = time.monotonic() + max(timeout * 3, 75)
    attempted = False
    for model in models(key):
        if model in _state["dead"] or _is_sick(model):
            continue
        if time.monotonic() > deadline:
            break
        attempted = True
        for attempt in range(2):
            try:
                r = requests.post(f"{API}/models/{model}:generateContent", params={"key": key},
                                  json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg},
                                  timeout=(6, timeout))
            except Exception as ex:
                _note(model, _brief(ex))
                break  # a timeout already cost a full wait: go to the next model, do not repeat it
            if r.status_code == 200:
                try:
                    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                except Exception:
                    _note(model, "empty or blocked response")
                    break
                _state["last_model"], _state["last_error"] = model, ""
                _state["errors"].pop(model, None)
                _state["sick"].pop(model, None)
                return text
            _note(model, f"HTTP {r.status_code}")
            if r.status_code == 404:
                _state["dead"].add(model)  # retired or unavailable for this key
                break
            if r.status_code == 429 and attempt == 0:
                time.sleep(3 + random.random() * 2)  # rate limit: one short retry, then another model
                continue
            break  # 5xx (overloaded) or anything else: next model
        if model not in _state["dead"]:
            _state["sick"][model] = time.monotonic()
    if attempted:
        _state["down_until"] = time.monotonic() + BREAKER_S
    return None


def _alert(text):
    """Best-effort heads-up on Signal and the Telegram draft chat. Plain ASCII only (CallMeBot mangles $ and ')."""
    sphone = os.environ.get("SIGNAL_PHONE", "").strip()
    skey = os.environ.get("SIGNAL_APIKEY", "").strip()
    if sphone and skey:
        try:
            requests.get("https://signal.callmebot.com/signal/send.php",
                         params={"phone": sphone, "apikey": skey, "text": text}, timeout=20)
        except Exception:
            pass
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_DRAFT_CHAT_ID", "").strip()
    if token and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text}, timeout=20)
        except Exception:
            pass


def health_check():
    """One tiny live call per run. Remembers what worked, cools down models that keep failing, and alerts
    only on a real outage (ALERT_AFTER failed runs in a row) plus one recovery message. Returns True if a
    model answered."""
    prev = _load_status()
    prev_fail = int(prev.get("consecutive_fail", 0) or 0)
    prev_alerted = bool(prev.get("alerted", False))
    _state["down_until"] = 0.0
    t = generate('Reply with the JSON {"ok": true}', json_mode=True, temperature=0, timeout=20, force=True)
    ok = bool(t)
    fails = 0 if ok else prev_fail + 1
    _state["outage_runs"] = fails

    now = int(time.time())
    health = dict(prev.get("health") or {})
    for m in list(_state["errors"]):
        h = health.get(m) or {}
        health[m] = {"fails": int(h.get("fails", 0) or 0) + 1, "fail_ts": now}
    if ok:
        health.pop(_state["last_model"], None)
    health = {m: h for m, h in health.items() if now - int(h.get("fail_ts", 0) or 0) < 24 * 3600}

    alerted = prev_alerted
    detail = "; ".join(f"{m}: {e[:30]}" for m, e in list(_state["errors"].items())[:3]) or _state["last_error"]
    if not ok and fails >= ALERT_AFTER and not prev_alerted:
        _alert(f"AISecurityDaily: Gemini has failed {fails} runs in a row. AI posts are on hold; after 6 failed "
               f"runs the bot falls back to plain summaries. Errors: {detail}")
        alerted = True
    elif ok and prev_alerted:
        _alert(f"AISecurityDaily: Gemini is back ({_state['last_model']}), AI-written posts resumed.")
        alerted = False

    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": ok,
                       "model": _state["last_model"],
                       "last_good": _state["last_model"] if ok else prev.get("last_good", ""),
                       "tried": _state["models"], "error": _state["last_error"], "errors": _state["errors"],
                       "consecutive_fail": fails, "alerted": alerted, "health": health}, f)
    except Exception:
        pass
    print(f"   [llm] health: {'OK ' + _state['last_model'] if ok else 'FAILED (run ' + str(fails) + ') - ' + _state['last_error']}")
    return ok