"""brain.py - the newsroom brain for AISecurityDaily.

A feed reader posts "the next item". A person running a news account does something different:
they look at what the *world* is talking about, notice when something suddenly blows up, remember
what they already said, and decide whether the moment is worth speaking in. This models that:

  attention   world_signals(): what Hacker News, Bluesky trending and our own 110+ feeds are on RIGHT NOW
  surprise    burst detection: a term that jumps far above its own baseline across many outlets
  convergence the same story from many independent outlets (quality._breaking_clusters)
  memory      what we covered, when, and how big the story was then (habituation + "developing story")
  duty        if the biggest relevant story in the world is one we have NOT covered, we cover it
  decision    integrate-and-fire: salience must cross a threshold that is high just after we spoke
              (refractory period), falls as silence grows, is higher at night, and is bypassed by
              genuinely big news. Slight random jitter so the rhythm is not robotic.

Everything fails soft: if the brain errors, bot.py falls back to the classic scheduler.
"""
import json
import math
import random
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import feedparser
import requests

import quality as Q

STATE_FILE = "brain_state.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; AISecurityDailyBrain/1.0)"}

HN_URL = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=40"
BSKY_TRENDING = "https://public.api.bsky.app/xrpc/app.bsky.unspecced.getTrendingTopics?limit=25"


def _now():
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- memory
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("runs", 0)
    s.setdefault("ema", {})
    s.setdefault("best_ema", 20.0)
    s.setdefault("covered", [])
    return s


def save_state(s):
    s["ema"] = {k: round(v, 3) for k, v in sorted(s["ema"].items(), key=lambda kv: -kv[1])[:4000] if v >= 0.02}
    s["covered"] = s["covered"][-60:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f)


# ---------------------------------------------------------------- attention: what is the world on?
def _get(url, timeout=12):
    r = requests.get(url, headers=UA, timeout=timeout)
    r.raise_for_status()
    return r


def _clean_headline(t):
    return re.sub(r"\s+[-\u2013|]\s+[^-\u2013|]{2,40}$", "", t or "").strip()


def world_signals():
    """Returns (items, trending_token_sets). Each item: {tokens, outlet, weight, title}."""
    items, trending = [], []
    try:  # Hacker News front page: real humans voting
        for h in _get(HN_URL).json().get("hits", []):
            title = h.get("title") or ""
            url = h.get("url") or ""
            outlet = urlparse(url).netloc.lower().replace("www.", "") or "news.ycombinator.com"
            items.append({"tokens": Q._tokens(title), "outlet": outlet, "title": title,
                          "weight": 1 + math.log10((h.get("points") or 0) + 1)})
    except Exception as ex:
        print(f"   [brain] HN signal unavailable: {str(ex)[:50]}")
    try:  # Bluesky's own trending topics
        for t in _get(BSKY_TRENDING).json().get("topics", []):
            tk = Q._tokens(t.get("topic", ""))
            if tk:
                trending.append(tk)
    except Exception as ex:
        print(f"   [brain] Bluesky trending unavailable: {str(ex)[:50]}")
    return items, trending


def feed_items(entries):
    """Our own RSS entries (fresh, <=36h) as world signals: the same story across many outlets IS the signal."""
    out = []
    for e in entries:
        a = Q._age_hours(e)
        if a is not None and a > 36:
            continue
        out.append({"tokens": Q._tokens(e["title"]), "outlet": Q._domain(e) or e.get("source", "").lower(),
                    "title": e["title"], "weight": 1.0})
    return out


def world_clusters(items):
    """Group headlines about the same story. Big clusters = what everyone is talking about."""
    n = len(items)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        if not items[i]["tokens"]:
            continue
        for j in range(i + 1, n):
            if items[j]["tokens"] and Q._same_story(items[i]["tokens"], items[j]["tokens"], 0.3):
                parent[find(j)] = find(i)
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out = []
    for members in groups.values():
        if len(members) < 3:
            continue
        outlets = {items[i]["outlet"] for i in members}
        counts = {}
        for i in members:
            for t in items[i]["tokens"]:
                counts[t] = counts.get(t, 0) + 1
        need = max(2, math.ceil(0.3 * len(members)))
        core = {t for t, c in counts.items() if c >= need}
        text = " ".join(items[i]["title"].lower() for i in members)
        relevant = sum(w for k, w in Q.HOT.items() if k in text) >= 4 or Q._ai_hits(text) >= 6
        if len(core) >= 2 and relevant:
            rep = max(members, key=lambda i: len(items[i]["tokens"] & core))
            titles = []
            for i in sorted(members, key=lambda i: -len(items[i]["tokens"] & core)):
                if items[i]["title"] not in titles:
                    titles.append(items[i]["title"])
            out.append({"core": core, "outlets": len(outlets), "weight": sum(items[i]["weight"] for i in members),
                        "title": items[rep]["title"], "titles": titles[:6]})
    out.sort(key=lambda c: (c["outlets"], c["weight"]), reverse=True)
    return out[:12]


def _match(tokens, core):
    ov = len(tokens & core)
    return ov >= 2 and (ov >= 3 or ov / max(1, len(core)) >= 0.25)


# ---------------------------------------------------------------- surprise: burst detection
def _distinct_domain_counts(entries):
    seen = {}
    for e in entries:
        a = Q._age_hours(e)
        if a is not None and a > 24:
            continue
        d = Q._domain(e)
        for t in Q._tokens(e["title"]):
            seen.setdefault(t, set()).add(d)
    return {t: len(ds) for t, ds in seen.items()}


def _burst(tokens, cur, ema):
    best = 0.0
    for t in tokens:
        c = cur.get(t, 0)
        if c >= 3:
            best = max(best, (c - ema.get(t, 0.0)) / (math.sqrt(ema.get(t, 0.0)) + 1))
    return best


# ---------------------------------------------------------------- memory: have we covered it?
def _cover_info(core, st):
    """(hours since we last covered this story or None, outlet count back then)."""
    best_age, outlets = None, 0
    now = time.time()
    for c in st["covered"]:
        if len(set(c["tokens"]) & core) >= 2:
            age = (now - c["ts"]) / 3600
            if best_age is None or age < best_age:
                best_age, outlets = age, c.get("outlets", 0)
    for age, rt in Q._recent_posted(72):
        if rt and len(rt & core) >= 2 and (best_age is None or age < best_age):
            best_age = age
    return best_age, outlets


def after_post(entry):
    """Remember that we spoke about this, and how big the story was at that moment."""
    try:
        st = load_state()
        cl = entry.get("_cluster")
        st["covered"].append({"tokens": sorted(cl["core"]) if cl else sorted(Q._tokens(entry["title"]))[:8],
                              "ts": time.time(), "outlets": cl["outlets"] if cl else 0})
        save_state(st)
    except Exception as ex:
        print(f"   [brain] after_post skipped: {str(ex)[:60]}")


# ---------------------------------------------------------------- learning: what has worked for THIS account
LEARN_K = 6        # shrinkage: a bucket needs real samples before it is allowed to move the needle
LEARN_MIN = 40     # measured posts needed before the brain trusts its own history over its priors


def learn():
    """Shrunken performance multipliers (1.0 = average) by hour of day and by category, learned from our own
    measured posts. Small samples are pulled toward the mean so one lucky post cannot rewrite the schedule."""
    out = {"n": 0, "hour": [1.0] * 24, "cat": {}}
    try:
        posts = [p for p in Q._load()["posts"] if p.get("checked")]
    except Exception:
        return out
    out["n"] = len(posts)
    if len(posts) < LEARN_MIN:
        return out
    mean = sum(p.get("score", 0) or 0 for p in posts) / len(posts)
    if mean <= 0:
        return out

    def shrunk(vals):
        return ((sum(vals) + LEARN_K * mean) / (len(vals) + LEARN_K)) / mean

    for h in range(24):  # 3-hour window so each hour sees more than a handful of posts
        vals = [p.get("score", 0) or 0 for p in posts if p.get("hour") in ((h - 1) % 24, h, (h + 1) % 24)]
        out["hour"][h] = max(0.7, min(1.5, shrunk(vals)))
    cats = {}
    for p in posts:
        cats.setdefault(p.get("category"), []).append(p.get("score", 0) or 0)
    out["cat"] = {c: max(0.85, min(1.25, shrunk(v))) for c, v in cats.items() if c}
    return out


def _crossover(e):
    """AI x security stories (agent frameworks hijacked, model-serving RCE, prompt injection in the wild) are
    this account's best performers; give them a nudge."""
    text = ((e.get("title") or "") + " " + (e.get("summary") or "")).lower()
    return Q._ai_hits(text) >= 3 and sum(w for k, w in Q.HOT.items() if k in text) >= 4


# ---------------------------------------------------------------- decision: integrate and fire
def _hours_since_last_post(now):
    posts = Q._load()["posts"]
    if not posts:
        return None
    return (now - datetime.fromisoformat(posts[-1]["ts"])).total_seconds() / 3600


def _fire(best, st, gap, now, lrn=None):
    v = best["_sal"]
    breaking = best.get("_breaking") or best.get("_duty")
    if breaking:
        if gap is None or gap >= 0.4:
            return True, f"{best.get('_why', 'breaking')} (salience {v:.0f})"
        return False, f"breaking story waiting out the refractory period ({gap:.1f}h since last post)"
    if v < 8:
        return False, f"nothing worth saying (best salience {v:.0f})"
    mean = max(10.0, st["best_ema"])
    night = not (3 <= now.hour < 21)
    lrn = lrn or {"n": 0, "hour": [1.0] * 24}
    if lrn["n"] >= LEARN_MIN:  # our own results decide which hours are good, not a guess about the night
        hf = lrn["hour"][now.hour]
        hour_mult, hourtxt = 1.0 / hf, f", hour x{hf:.2f}"
    else:
        hour_mult, hourtxt = (1.45 if night else 1.0), (", night" if night else "")
    if gap is None:
        a = 0.7
    elif gap < 1.0:
        a = 9.0
    elif gap < 2.5:
        a = 1.7
    elif gap < 4:
        a = 1.25
    elif gap < 7:
        a = 1.0
    elif gap < 12:
        a = 0.8
    else:
        a = 0.5
    theta = mean * a * hour_mult * random.uniform(0.92, 1.08)
    gaptxt = "no previous post" if gap is None else f"{gap:.1f}h since last post"
    return v >= theta, f"salience {v:.0f} vs threshold {theta:.0f} ({gaptxt}{hourtxt})"


# ---------------------------------------------------------------- the whole loop
def think(new_entries, all_entries=None, persist=True):
    """Rank the unposted entries with world awareness and decide whether to speak now.
    Returns (ranked_entries, verdict). verdict = {fire, why, log}."""
    now = _now()
    st = load_state()
    all_entries = all_entries or new_entries
    log = []

    items, trending = world_signals()
    items += feed_items(all_entries)
    clusters = world_clusters(items)
    for c in clusters[:5]:
        log.append(f"world: {c['outlets']:>2} outlets | {c['title'][:70]}")

    ranked = Q.rank_entries(new_entries) if new_entries else []
    cur = _distinct_domain_counts(all_entries)
    warm = st["runs"] >= 12  # need a baseline before "surprise" means anything
    lrn = learn()
    if lrn["n"] >= LEARN_MIN:
        best_h = sorted(range(24), key=lambda h: -lrn["hour"][h])[:3]
        log.append(f"learn: {lrn['n']} measured posts | best hours UTC " + ", ".join(f"{h}h x{lrn['hour'][h]:.2f}" for h in best_h))

    for e in ranked:
        toks = Q._tokens(e["title"])
        why = []
        sal = e.get("_score", 0.0)
        z = _burst(toks, cur, st["ema"]) if warm else 0.0
        if z >= 1.5:
            sal += min(12.0, 2.5 * z)
            why.append(f"burst x{z:.1f}")
        for c in clusters:
            if _match(toks, c["core"]):
                e["_cluster"] = {"core": c["core"], "outlets": c["outlets"]}
                e["_related"] = c["titles"]
                if c["outlets"] >= 3:
                    sal += min(30.0, 3.0 * c["outlets"])
                    why.append(f"world story ({c['outlets']} outlets)")
                break
        if any(len(toks & t) >= 2 or (len(t) == 1 and (toks & t)) for t in trending):
            sal += 5
            why.append("trending on Bluesky")
        if e.get("_breaking"):
            why.append("multi-outlet breaking cluster")
        if _crossover(e):
            sal += 6
            why.append("AI x security")
        cf = lrn["cat"].get(e.get("category"), 1.0)
        if cf != 1.0:
            sal *= cf
            if abs(cf - 1.0) >= 0.1:
                why.append(f"{e.get('category')} x{cf:.2f}")
        e["_sal"] = sal
        e["_why"] = ", ".join(why) or "routine"

    # duty: the biggest relevant story in the world, if we have not covered it, is ours to cover
    for c in clusters[:5]:
        if c["outlets"] < 4:
            continue
        age, was = _cover_info(c["core"], st)
        update = age is not None and age >= 8 and c["outlets"] >= 8 and c["outlets"] >= 1.8 * max(was, 1)
        if age is not None and not update:
            continue
        cands = [e for e in ranked if _match(Q._tokens(e["title"]), c["core"])
                 and not any(j in e["title"].lower() for j in Q.JUNK)]  # never newsletters/roundups
        if cands:
            # the entry that best represents the story, not just the one with the loudest score
            top = max(cands, key=lambda e: (len(Q._tokens(e["title"]) & c["core"]), e["_sal"]))
            top["_duty"] = True
            top["_breaking"] = True
            top["_sal"] += 60
            top["_why"] = ("developing story, bigger than when we last covered it" if update
                           else f"the world is talking about this ({c['outlets']} outlets) and we have not covered it")
            log.append(f"duty: {top['_why']} -> {top['title'][:60]}")
            break

    ranked.sort(key=lambda e: e.get("_sal", 0), reverse=True)
    for e in ranked[:4]:
        log.append(f"cand: {e['_sal']:5.1f} [{e['_why']}] {e['title'][:60]}")

    gap = _hours_since_last_post(now)
    if ranked:
        fire, why = _fire(ranked[0], st, gap, now, lrn)
        v = min(ranked[0]["_sal"], 2 * max(10.0, st["best_ema"]))  # one huge story must not warp the baseline
        st["best_ema"] = 0.9 * st["best_ema"] + 0.1 * v
    else:
        fire, why = False, "nothing new"

    # habituation: every term's baseline drifts toward what we saw this run
    ema = st["ema"]
    for t in list(ema):
        ema[t] *= 0.98
    for t, c in cur.items():
        ema[t] = ema.get(t, 0.0) + 0.02 * c
    st["runs"] += 1
    if persist:
        save_state(st)
    return ranked, {"fire": fire, "why": why, "log": log, "gap": gap,
                    "world": [(c["title"], c["outlets"]) for c in clusters[:6]]}
