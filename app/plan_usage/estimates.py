"""Estimate standard-rate plan capacity and what the measured workload can use."""

from __future__ import annotations

import json
import math

from . import rules
from .cycles import GROUP_MODELS, _belongs, _meter
from .windows import split_key

MIN_CLEAN_PCT = 5.0
MONTH = 30.44 * 86400
_WEEK = 7 * 86400
_CONFIDENCE = ("low", "medium", "high")
# A model under this share of the cost is a trace: its own rate would be noise.
_TRACE = 0.02
# A day is on one model when at least this much of its cost is.
_ALONE = 0.95
# How far off a model's rate may be (one standard error) and still be shown.
_MAX_ERROR = 0.2


def _usd(micros) -> float | None:
    return None if micros is None else round(micros / 1e6, 4)


def _parts(c) -> list[dict]:
    """UTC days, or one observation at the last reading for legacy cycles."""
    parts = json.loads(c.get("parts") or "[]")
    if parts:
        return parts
    tok = [int(c[f] or 0) for f in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")]
    cost = int(c["cost_clean"] or 0)
    return [{"day": c["end_at"][:10], "pct": c["pct_clean"], "cost": cost, "tok": tok, "uncertain": True,
             "mix": {m: [v, round(sum(tok) * v / cost)] for m, v in json.loads(c["model_mix"] or "{}").items()} if cost else {}}]


def _per_window(parts: list[dict]) -> dict:
    pct = sum(p["pct"] for p in parts)
    return {
        "usd": _usd(round(sum(p["cost"] for p in parts) * 100 / pct)),
        "tokens": {name: round(sum(p["tok"][i] for p in parts) * 100 / pct)
                   for i, name in enumerate(("input", "cache_read", "cache_write", "output"))},
    }


def _solve(a: list[list[float]]) -> list[list[float]] | None:
    """The inverse of a small symmetric matrix, or None when it has none."""
    n = len(a)
    m = [[*row, *(1.0 if i == j else 0.0 for j in range(n))] for i, row in enumerate(a)]
    for i in range(n):
        top = max(range(i, n), key=lambda r: abs(m[r][i]))
        if abs(m[top][i]) <= 1e-9 * abs(a[i][i] or 1):
            return None
        m[i], m[top] = m[top], m[i]
        m[i] = [v / m[i][i] for v in m[i]]
        for r in range(n):
            if r != i and m[r][i]:
                m[r] = [v - m[r][i] * w for v, w in zip(m[r], m[i])]
    return [row[n:] for row in m]


def _confidence(pct: float, each: list) -> str:
    if len(each) < 2 or pct < 20 or min(each) <= 0:
        return "low"
    if len(each) >= 4 and pct >= 150 and max(each) <= 1.25 * min(each):
        return "high"
    return "medium"


def _quality(pct, each, parts):
    requests = sum(p.get("requests", 0) for p in parts)
    if requests < 5 or any(p.get("untrusted") or (p.get("uncertain") and "uncertain_pct" not in p) for p in parts):
        return "low"
    # Only the affected rise is uncertain, not every reading on that day.
    # For a mixed fit it could all belong to the model being estimated.
    uncertain = sum(p.get("uncertain_pct", 0) for p in parts)
    if uncertain > 0.2 * pct or (each and max(each) > 2 * min(each)):
        return "low"
    grade = _confidence(pct - uncertain, each)
    if grade == "high" and (uncertain > 0.05 * pct or requests < 20 or len({p.get("day") for p in parts}) < 3
                            or len({p.get("cycle", i) for i, p in enumerate(parts)}) < 3):
        return "medium"
    return grade


def _fit(rows, n):
    """Percent = sum(model cost × rate). Weight by cost, leaving at least
    one degree of freedom to estimate error. Never drop an inconvenient
    model and attribute its quota to the others."""
    if n < 2 or len(rows) <= n:
        return {}
    gram = [[sum(x[i] * x[j] / p["cost"] for x, p in rows) for j in range(n)] for i in range(n)]
    inverse = _solve(gram)
    # Nearly proportional columns can fit rounded readings perfectly but
    # amplify noise tenfold or worse (variance inflation >= 100).
    if inverse is None or any(gram[i][i] * inverse[i][i] >= 100 for i in range(n)):
        return {}
    b = [sum(x[i] * p["pct"] / p["cost"] for x, p in rows) for i in range(n)]
    rates = [sum(v * w for v, w in zip(line, b)) for line in inverse]
    if min(rates) <= 0:
        return {}
    residuals = [(p["pct"] - sum(v * r for v, r in zip(x, rates))) ** 2 / p["cost"] for x, p in rows]
    variance = sum(residuals) / (len(rows) - n)
    return {i: (r, math.sqrt(max(0, variance * inverse[i][i])) / r) for i, r in enumerate(rates)}


def model_values(parts: list[dict]) -> dict[str, dict]:
    """100% of a window per model. Prefer the ratio of sums on a single
    model. Mixed days need varying proportions to separate their rates."""
    cost = {}
    for p in parts:
        for model, (micros, _) in p["mix"].items():
            cost[model] = cost.get(model, 0) + micros
    total = sum(cost.values())
    names = [m for m in cost if m and cost[m] > 0 and cost[m] >= _TRACE * total]
    rows = []
    for p in parts:
        seen = [p["mix"].get(m, (0, 0))[0] for m in names]
        size = sum(seen)
        if p["cost"] > 0 and size >= _ALONE * p["cost"]:
            # A trace's cost goes with the models it ran beside.
            rows.append(([v * p["cost"] / size for v in seen], p))
    mixed = any(sum(v > 0 for v in x) > 1 for x, _ in rows)
    fit = _fit(rows, len(names)) if mixed else {}
    out = {}
    for i, model in enumerate(names):
        rate, error = fit.get(i, (0, 1))
        if error <= _MAX_ERROR:
            mine = [p for x, p in rows if x[i]]
            pct = rate * sum(x[i] for x, _ in rows)
            # Check fit scatter and evidence for this model, not the total
            # number of rows (one appearance can have zero residual).
            each = [sum(v * fit[j][0] for j, v in enumerate(x)) / p["pct"]
                    for x, p in rows if x[i] >= _TRACE * p["cost"] and min(rate * x[i], p["pct"]) >= MIN_CLEAN_PCT]
            confidence = _quality(pct, each, mine)
            if len(rows) - len(names) <= 1 or error > 0.1:
                confidence = "low"
        else:
            mine = [p for x, p in rows if x[i] and sum(v > 0 for v in x) == 1]
            pct = sum(p["pct"] for p in mine)
            if pct < MIN_CLEAN_PCT:
                continue
            rate = pct / sum(p["cost"] for p in mine)
            each = [p["cost"] / p["pct"] for p in mine if p["pct"] >= MIN_CLEAN_PCT]
            confidence = _quality(pct, each, mine)
        if pct >= MIN_CLEAN_PCT:
            micros, tokens = map(sum, zip(*(p["mix"][model] for p in mine)))
            out[model] = {"usd": round(1e-4 / rate, 4), "tokens": round(100 / rate * tokens / micros),
                          "pct": pct, "confidence": confidence}
    return out


def _good(c) -> bool:
    return c.get("clean", True) and c["pct_clean"] >= MIN_CLEAN_PCT and c.get("cost_clean", 1) > 0


def capacity(cycles: list) -> dict | None:
    """100% of a window, weighting each clean cycle by quota moved."""
    good = [c for c in cycles if _good(c)]
    parts = [p for c in good for p in _parts(c)]
    if round(sum(p["pct"] for p in parts), 3) < MIN_CLEAN_PCT:
        return None
    pct = sum(c["pct_clean"] for c in good)
    each = sorted(c["cost_clean"] * 100 / c["pct_clean"] for c in good)
    confidence = _quality(pct, each, parts)
    observed = sum(c.get("pct_total", c["pct_clean"]) for c in cycles)
    if (pct < 0.8 * observed or any(c["unmetered"] or c["offsite_pct"] for c in cycles)
            or sum(c.get("events", 0) for c in good) < 5):
        confidence = "low"
    lows = [round(sum(c[k] for k in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")) * 100 / c["pct_clean"])
            for c in good if c["pct_clean"] >= 20 and not c["unmetered"] and not c["offsite_pct"]]
    metered = [c for c in good if c["used_clean"] is not None]
    metered_pct = sum(c["pct_clean"] for c in metered)
    mix: dict[str, int] = {}
    for c in good:
        for model, micros in json.loads(c["model_mix"] or "{}").items():
            mix[model] = mix.get(model, 0) + int(micros)
    cost = sum(p["cost"] for p in parts)
    long_share = None
    if cost and all(p.get("long_cost") is not None for p in parts):
        long_share = min(1.0, max(0.0, sum(p["long_cost"] for p in parts) / cost))
    return {
        **_per_window(parts),
        "min_tokens": min(lows) if len(lows) >= 2 else None,
        "units": round(sum(c["used_clean"] for c in metered) * 100 / metered_pct, 1) if metered_pct else None,
        "pct_measured": round(pct, 1),
        "cycles": len(good),
        "confidence": confidence,
        "limited": confidence == "low",
        "long_share": long_share,
        "spread": [_usd(each[len(each) // 4]), _usd(each[(3 * len(each)) // 4])] if len(each) >= 4 else None,
        "mix": mix,
    }


def by_window(caps: dict[str, dict]) -> dict[str, dict]:
    """100% of each window length, summed over separately metered groups
    (Antigravity's Gemini and Claude/GPT weeks): what plans compare on."""
    from .views import window_label

    tightest: dict[tuple[str, str], dict] = {}
    for k, cap in caps.items():
        slot = split_key(k)
        # Two limits of one length on the same meter: the tighter one binds.
        if not k.startswith("m:") and (slot not in tightest or cap["usd"] < tightest[slot]["usd"]):
            tightest[slot] = cap
    out: dict[str, dict] = {}
    for (_, base), cap in tightest.items():
        w = out.setdefault(base, {"label": window_label(base), "usd": 0.0, "tokens": dict.fromkeys(cap["tokens"], 0),
                                  "confidence": cap["confidence"], "rolling": False})
        w["limited"] = w.get("limited", False) or cap.get("limited", False)
        share = cap.get("long_share")
        if w["usd"] and share is not None and w.get("long_share") is not None:
            w["long_share"] = (w["long_share"] * w["usd"] + share * cap["usd"]) / (w["usd"] + cap["usd"])
        else:
            w["long_share"] = None if w["usd"] else share
        w["usd"] = round(w["usd"] + cap["usd"], 4)
        for name, n in cap["tokens"].items():
            w["tokens"][name] += n
        w["confidence"] = min(w["confidence"], cap["confidence"], key=_CONFIDENCE.index)
        w["rolling"] = w["rolling"] or bool(cap.get("rolling"))
    return out


def _spans(cycles: list) -> dict[str, float]:
    """Normalize by the quota fraction observed in each cycle. Calendar
    months differ in length, even on a single plan."""
    seconds, moved = {}, {}
    for c in cycles:
        if not c["span"] or not _good(c):
            continue
        k = c["k"]
        seconds[k] = seconds.get(k, 0) + c["span"] * c["pct_clean"]
        moved[k] = moved.get(k, 0) + c["pct_clean"]
    return {k: round(s / moved[k], 3) for k, s in seconds.items()}


def _monthly(limits, spans, expected=()):
    """A fixed week or longer establishes a budget. Shorter and model
    limits can only reduce it. Use the binding limit's tokens and grade."""
    groups = {}
    anchored = set()
    for group, k, cap in limits:
        span = spans.get(k)
        if not span or not cap:
            continue
        if not k.startswith("m:") and span >= _WEEK and not cap.get("rolling"):
            anchored.add(group)
        value = cap["usd"] * 1e6 * MONTH / span
        if group not in groups or value < groups[group][0]:
            groups[group] = value, cap, MONTH / span
    if not anchored:
        return None, None, "low"
    tokens = {}
    confidence = "low" if (set(expected) | set(groups)) - anchored else "high"
    total = 0
    for group in anchored:
        value, cap, resets = groups[group]
        total += round(value)
        confidence = min(confidence, cap.get("confidence", "low"), key=_CONFIDENCE.index)
        for name, n in cap["tokens"].items():
            tokens[name] = tokens.get(name, 0) + round(n * resets)
    return total, tokens, confidence


def _possible(windows: dict[str, dict], spans: dict[str, float]) -> tuple[int | None, dict | None]:
    limits = [(split_key(k)[0], k, cap) for k, cap in windows.items() if not k.startswith("m:")]
    return _monthly(limits, spans)[:2]


def _window_parts(cycles):
    parts = {}
    for i, c in enumerate(cycles):
        if _good(c):
            for p in _parts(c):
                untrusted = p.get("untrusted") or c.get("unmetered") or c.get("offsite_pct")
                parts.setdefault(c["k"], []).append({**p, "cycle": i, "untrusted": bool(untrusted)})
    return parts


def _matches(provider, k, model):
    return _belongs(provider, _meter(provider, k), model)


def _by_model(cycles: list, spans: dict[str, float], provider: str, tier: str) -> list[dict]:
    """Raw window rates, usable amounts for one model, and monthly limits.
    A model meter is already a limit, not another pool or another discount."""
    from .views import window_label

    fits = {k: model_values(rows) for k, rows in _window_parts(cycles).items()}
    rolling = {c["k"] for c in cycles if c["rolling"]}
    models = {}
    for k, values in fits.items():
        if not k.startswith("m:"):
            for model in values:
                models.setdefault(model, set()).add(split_key(k)[0])
    out = []
    for model, groups in models.items():
        share = rules.model_share(provider, tier, model)
        limits, windows = [], {}
        incomplete = False
        for k, values in fits.items():
            specific = k.startswith("m:")
            if (specific or model not in values) and not _matches(provider, k, model):
                continue
            if model not in values or not spans.get(k):
                incomplete = True
            if model not in values:
                continue
            value = values[model]
            factor = share if not specific and spans.get(k) == _WEEK else 1
            cap = {"usd": value["usd"] * factor, "tokens": {"all": value["tokens"] * factor},
                   "confidence": value["confidence"], "rolling": k in rolling}
            # Model limits constrain the meters that measured this model.
            targets = groups if specific else (split_key(k)[0],)
            limits.extend((group, k, cap) for group in targets)
        usd, tokens, confidence = _monthly(limits, spans)
        for group, k, cap in limits:
            value = fits[k][model]
            peers = [c for g, key, c in limits if g == group and spans.get(k) and spans.get(key) == spans[k]]
            usable = min(peers, key=lambda c: c["usd"], default=cap)
            windows[k] = {"label": window_label(k), "usd": value["usd"], "tokens": value["tokens"],
                          "confidence": min(value["confidence"], usable["confidence"], key=_CONFIDENCE.index),
                          "usable_usd": round(usable["usd"], 4), "usable_tokens": round(usable["tokens"]["all"])}
        if windows:
            out.append({"model": model, "share": share, "possible_usd": _usd(usd), "possible_tokens": tokens["all"] if tokens else None,
                        "confidence": "low" if incomplete else confidence, "windows": windows})
    return sorted(out, key=lambda m: -(m["possible_usd"] or 0))


def _weights(cap):
    mix = cap.get("mix", {})
    total = sum(mix.values())
    if not total or mix.get(""):
        return {}
    return {m: v / total for m, v in mix.items() if v > 0}


def _blend(cap, anchor, weights, parts, shares):
    """Each dollar of the fixed workload consumes weight / model capacity
    windows. Translate a family quota fraction, never a spend fraction."""
    fraction = sum(weights.values())
    observed = _weights(cap)
    same = weights.keys() == observed.keys() and all(abs(v / fraction - observed[m]) < 1e-5 for m, v in weights.items())
    share = min(shares.values(), default=1)
    capped = {m for m in weights if shares.get(m, 1) < 1}
    mixed_cap = 0 < len(capped) < len(weights)
    usd = cap["usd"] / fraction
    confidence = cap.get("confidence", "low")
    # Variants can be inseparable but the family's quota directly observed.
    if same and mixed_cap and parts and all(p["mix"] and (p["mix"].keys() <= capped or capped.isdisjoint(p["mix"])) for p in parts):
        used = sum(p["pct"] for p in parts if p["mix"].keys() <= capped)
        if used > 0:
            share = min(1, share * sum(p["pct"] for p in parts) / used)
        else:
            cap["limited"] = True
            confidence = "low"
    elif not same or mixed_cap:
        fits = model_values(parts)
        if not all(fits.get(m, {}).get("usd") for m in weights):
            # Without separable rates the family could consume the entire
            # quota. Show only the conservative bound, not an assumed split.
            cap["limited"] = True
            confidence = "low"
        else:
            burn = {m: v / fits[m]["usd"] for m, v in weights.items()}
            if not same:
                usd = 1 / sum(burn.values())
            if mixed_cap:
                share = min(1, share * sum(burn.values()) / sum(burn[m] for m in capped))
            confidence = min([confidence, *(fits[m]["confidence"] for m in weights)], key=_CONFIDENCE.index)
    usd *= share
    # A sub-meter describes only its subset's tokens. Use the full mix for
    # the rest; when the meter measured the mix directly keep its own count.
    source = cap if same and fraction > 0.99999 else anchor
    scale = usd / source["usd"] if source["usd"] else 0
    return {"usd": usd, "tokens": {name: n * scale for name, n in source["tokens"].items()},
            "confidence": confidence, "rolling": cap.get("rolling")}


def project(cycles: list, caps: dict, spans: dict, provider: str, tier: str) -> tuple[int | None, dict | None, str]:
    """Monthly USD micros, tokens and confidence. Hold the observed mix of
    each group's longest fixed meter constant across its other limits."""
    anchors = {}
    expected = {group for p, group in GROUP_MODELS if p == provider}
    for k, cap in caps.items():
        if k.startswith("m:"):
            continue
        group = split_key(k)[0]
        expected.add(group)
        if (spans.get(k) or 0) >= _WEEK and not cap.get("rolling"):
            anchors[group] = max(anchors.get(group, k), k, key=lambda key: (spans[key], caps[key].get("pct_measured", 0), key))
    limits = []
    parts = None
    for group, key in anchors.items():
        anchor = caps[key]
        mix = _weights(anchor)
        for k, cap in caps.items():
            specific = k.startswith("m:")
            if not specific and split_key(k)[0] != group:
                continue
            if not spans.get(k) or not mix:
                anchor["limited"] = True
                if not specific:
                    limits.append((group, k, {**cap, "confidence": "low"}))
                continue
            weights = {m: v for m, v in mix.items() if not specific or _matches(provider, k, m)}
            if not weights:
                continue
            shares = {}
            if not specific and spans[k] == _WEEK:
                shares = {m: rules.model_share(provider, tier, m) for m in weights}
            if parts is None and (specific or k != key or len(set(shares.values())) > 1):
                parts = _window_parts(cycles)
            limit = _blend(cap, anchor, weights, (parts or {}).get(k, []), shares)
            limits.append((group, k, limit))
    if expected - anchors.keys():
        for key in anchors.values():
            caps[key]["limited"] = True
    total, tokens, confidence = _monthly(limits, spans, expected)
    if any(cap.get("limited") for cap in caps.values()):
        confidence = "low"
    return total, tokens, confidence
