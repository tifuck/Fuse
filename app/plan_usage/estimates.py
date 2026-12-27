"""Estimate standard-rate plan capacity and what the measured workload can use."""

from __future__ import annotations

import json
import math

from . import rules
from .cycles import GROUP_MODELS, MIXED_BILLING, _belongs, _meter
from .windows import split_key

MIN_CLEAN_PCT = 5.0
MONTH = 30.44 * 86400
_WEEK = 7 * 86400
_CONFIDENCE = ("low", "medium", "high")
_HIGH_SPREAD = 1.25
_MAX_SPREAD = 2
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
    if not parts:
        tok = [int(c[f] or 0) for f in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")]
        cost = int(c["cost_clean"] or 0)
        parts = [{"day": c["end_at"][:10], "pct": c["pct_clean"], "cost": cost, "tok": tok, "uncertain": True,
                  "mix": {m: [v, round(sum(tok) * v / cost)] for m, v in json.loads(c["model_mix"] or "{}").items()} if cost else {}}]
    for p in parts:
        if c.get("provider") in MIXED_BILLING:
            p.setdefault("mixed", True)  # Summaries predating billing evidence.
        # Model fits may use only some days. Keep the cycle's coverage ratio.
        if c.get("pct_total", 0) > c["pct_clean"] > 0:
            p["excluded_pct"] = p["pct"] * (c["pct_total"] - c["pct_clean"]) / c["pct_clean"]
    return parts


def _untrusted(c) -> bool:
    """Only unexplained losses veto a rate. Excluded rises already reduce coverage."""
    if "untrusted" in c:
        return c["untrusted"]
    if c.get("offsite_pct") and c["offsite_pct"] > round(c.get("pct_total", 0) - c["pct_clean"], 3):
        return True
    missing = c.get("unmetered", 0)
    if not missing:
        return False
    parts = json.loads(c.get("parts") or "[]")
    matched = sum(p.get("accounted_missing", 0) for p in parts if (p.get("uncertain_pct") or 0) > 0)
    if missing == matched:
        return False
    # A failed request dropped with its stretch isn't in the retained counts.
    if "pct_total" not in c or any("requests" not in p for p in parts):
        return True
    discarded = c.get("events", 0) - sum(p["requests"] for p in parts)
    return not 0 < missing - matched <= discarded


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


def _confidence(pct: float, each: list, *, reasons=None, uncertain=0) -> str:
    sparse = len(each) < 4 or pct < 150
    variable = bool(each) and max(each) > _HIGH_SPREAD * min(each)
    if reasons is not None:
        if sparse:
            reasons.add("sparse")
        elif pct - uncertain < 150:
            reasons.add("uncertain")
        if variable:
            reasons.add("variable")
    if len(each) < 2 or pct - uncertain < 20 or min(each) <= 0:
        return "low"
    return "medium" if sparse or variable or pct - uncertain < 150 else "high"


def _confirmed(parts):
    """Does removing every partly uncertain day still give the same window?"""
    clear = [p for p in parts if p["pct"] >= MIN_CLEAN_PCT and not p.get("uncertain_pct")]
    if (len({p["day"] for p in clear}) < 3 or sum(p.get("requests", 0) for p in clear) < 20
            or sum(p["pct"] for p in clear) < 20):
        return False
    full, sample = _per_window(parts), _per_window(clear)
    for a, b in ((full["usd"], sample["usd"]), (sum(full["tokens"].values()), sum(sample["tokens"].values()))):
        if min(a, b) <= 0 or max(a, b) > _HIGH_SPREAD * min(a, b):
            return False
    return True


def _quality(pct, each, parts, *, rate, observed=None, untrusted=False):
    # Only the affected rise is uncertain, not every reading on that day.
    # For a mixed fit it could all belong to the model being estimated.
    uncertain = sum(p.get("uncertain_pct") or 0 for p in parts)
    requests = sum(p.get("requests", 0) for p in parts)
    reasons = set()
    grade = _confidence(pct, each, reasons=reasons, uncertain=uncertain)
    if (requests < 20 or len({p.get("day") for p in parts}) < 3
            or len({p.get("cycle", i) for i, p in enumerate(parts)}) < 3):
        reasons.add("sparse")
    if uncertain > 0.05 * pct:
        reasons.add("uncertain")
    if any(p.get("mixed") for p in parts):
        reasons.add("mixed")
    window = observed is not None
    if not window:
        observed = pct + sum(p.get("excluded_pct", 0) for p in parts)
    unknown = untrusted or any(p.get("untrusted") or (p.get("uncertain") and p.get("uncertain_pct") is None) for p in parts)
    if unknown or pct < 0.8 * observed:
        reasons.add("coverage")
    spread = max(each) / min(each) if each and min(each) > 0 else 1
    if requests < 5 or "coverage" in reasons or spread > _MAX_SPREAD:
        grade = "low"
    elif uncertain > 0.2 * pct:
        # A directly measured workload can be checked against its clean days.
        # A fitted model's share of those days isn't independently observed.
        grade = "medium" if window and reasons <= {"uncertain", "variable"} and _confirmed(parts) else "low"
    elif grade == "high" and reasons:
        grade = "medium"
    # Only a fall from the pooled rate can make another limit bind. A high
    # outlier affects this window's own grade, not the size of that fall.
    downside = rate / min(each) if each and min(each) > 0 else 1
    scatter = math.inf if unknown or pct <= uncertain else max(downside, observed / (pct - uncertain))
    return {"confidence": grade, "reasons": reasons, "scatter": scatter,
            "matched_share": pct / observed if observed and not unknown else None,
            "uncertain_share": min(1, uncertain / pct) if pct and not unknown else None}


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


def model_values(parts: list[dict], *, detail=False) -> dict[str, dict]:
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
            quality = _quality(pct, each, mine, rate=1)
            if len(rows) - len(names) <= 1 or error > 0.1:
                quality["confidence"] = "low"
                quality["reasons"].add("mix")
        else:
            mine = [p for x, p in rows if x[i] and sum(v > 0 for v in x) == 1]
            pct = sum(p["pct"] for p in mine)
            if pct < MIN_CLEAN_PCT:
                continue
            rate = pct / sum(p["cost"] for p in mine)
            each = [p["cost"] / p["pct"] for p in mine if p["pct"] >= MIN_CLEAN_PCT]
            quality = _quality(pct, each, mine, rate=1 / rate)
        if pct >= MIN_CLEAN_PCT:
            micros, tokens = map(sum, zip(*(p["mix"][model] for p in mine)))
            out[model] = {"usd": round(1e-4 / rate, 4), "tokens": round(100 / rate * tokens / micros),
                          "pct": pct, "confidence": quality["confidence"]}
            if detail:
                out[model].update(quality)
    return out


def _good(c) -> bool:
    return c.get("clean", True) and c["pct_clean"] >= MIN_CLEAN_PCT and c.get("cost_clean", 1) > 0


def _window_quality(cycles, good, parts):
    pct = sum(c["pct_clean"] for c in good)
    each = sorted(c["cost_clean"] * 100 / c["pct_clean"] for c in good)
    samples = each
    if len(good) == 1 and (good[0].get("span") or 0) >= _WEEK:
        # A monthly meter can have weeks of independent evidence before its first reset.
        daily = [p["cost"] * 100 / p["pct"] for p in parts
                 if p["pct"] >= MIN_CLEAN_PCT and p.get("from_day", p["day"]) == p["day"]]
        if len(daily) >= 2:
            samples = daily
    observed = sum(max(c.get("pct_total", 0), c["pct_clean"]) for c in cycles)
    rate = 100 * sum(c["cost_clean"] for c in good) / pct if pct else 0
    quality = _quality(pct, samples, parts, rate=rate, observed=observed, untrusted=any(_untrusted(c) for c in cycles))
    if sum(c.get("events", 0) for c in good) < 5:
        quality["confidence"] = "low"
        quality["reasons"].add("sparse")
    return pct, each, quality


def capacity(cycles: list) -> dict | None:
    """100% of a window, weighting each clean cycle by quota moved."""
    good = [c for c in cycles if _good(c)]
    parts = [p for c in good for p in _parts(c)]
    if round(sum(p["pct"] for p in parts), 3) < MIN_CLEAN_PCT:
        return None
    pct, each, quality = _window_quality(cycles, good, parts)
    confidence = quality["confidence"]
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
        "matched_share": quality["matched_share"],
        "uncertain_share": quality["uncertain_share"],
        "sample_days": len({p["day"] for p in parts if p["pct"] > 0}),
        "cycles": len(good),
        "confidence": confidence,
        "limited": confidence == "low" or "mixed" in quality["reasons"],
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


def _monthly(limits, spans, expected=(), *, reasons=None, binding=None):
    """Only a fixed week or longer establishes a budget. The tightest
    limit sets the amount; a possible bottleneck can lower its grade."""
    if reasons is None:
        reasons = set()
    groups = {}
    anchored = set()
    for group, k, cap in limits:
        span = spans.get(k)
        if not span or not cap:
            continue
        if not k.startswith("m:") and span >= _WEEK and not cap.get("rolling"):
            anchored.add(group)
        value = cap["usd"] * 1e6 * MONTH / span
        groups.setdefault(group, []).append((value, cap, MONTH / span, k))
    incomplete = not anchored or not (set(expected) | set(groups)) <= anchored
    if incomplete:
        reasons.add("missing")
    if not anchored:
        return None, None, "low"
    tokens = {}
    confidence = "low" if incomplete else "high"
    total = 0
    for group in anchored:
        value, cap, resets, _ = min(groups[group], key=lambda item: item[0])
        total += round(value)
        for other, limit, scale, k in groups[group]:
            if binding is not None and other == value:
                binding.add("model" if k.startswith("m:") else split_key(k)[1])
            grade = limit.get("confidence", "low")
            if grade == "high":
                continue
            why = limit.get("reasons", set())
            if other > value and limit.get("observed_floor", 0) * 1e6 * scale > value:
                continue
            # Stress a weaker rate by the next grade's spread allowance or
            # its observed downside, whichever is wider. Unknowns have no bound.
            if other > value and why.isdisjoint({"mix", "mixed"}) and math.isfinite(limit.get("scatter", 1)):
                margin = _MAX_SPREAD if grade == "low" else _HIGH_SPREAD
                if other > value * max(margin, limit.get("scatter", 1)):
                    continue
                reasons.add("near")
            reasons.update(why)
            confidence = min(confidence, grade, key=_CONFIDENCE.index)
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
            untrusted = _untrusted(c)
            for p in _parts(c):
                parts.setdefault(c["k"], []).append({**p, "cycle": i, "untrusted": untrusted or bool(p.get("untrusted"))})
    return parts


def _matches(provider, k, model):
    return _belongs(provider, _meter(provider, k), model)


def _monthly_grade(confidence, reasons, binding):
    return {"confidence": confidence, "limited": bool(reasons & {"missing", "mix", "mixed", "coverage"}),
            "reasons": sorted(reasons), "binding": sorted(binding)}


def _missing(provider, keys, measured, models):
    for k in set(keys) - measured.keys():
        meter = _meter(provider, k)
        if not models or meter == "m:unknown" or (not k.startswith("m:") and (provider, meter) not in GROUP_MODELS):
            return True
        if any(_matches(provider, k, model) for model in models):
            return True
    return False


def _by_model(cycles: list, spans: dict[str, float], provider: str, tier: str, *, expected_keys=()) -> list[dict]:
    """Raw window rates, usable amounts for one model, and monthly limits.
    A model meter is already a limit, not another pool or another discount."""
    from .views import window_label

    fits = {k: model_values(rows, detail=True) for k, rows in _window_parts(cycles).items()}
    rolling = {c["k"] for c in cycles if c["rolling"] and _good(c)}
    models = {}
    for k, values in fits.items():
        if not k.startswith("m:"):
            for model in values:
                models.setdefault(model, set()).add(split_key(k)[0])
    out = []
    for model, groups in models.items():
        share = rules.model_share(provider, tier, model)
        limits, windows = [], {}
        incomplete = _missing(provider, expected_keys, fits, {model})
        for k, values in fits.items():
            specific = k.startswith("m:")
            if specific and _meter(provider, k) == "m:unknown":
                incomplete = True
            if (specific or model not in values) and not _matches(provider, k, model):
                continue
            if model not in values or not spans.get(k):
                incomplete = True
            if model not in values:
                continue
            value = values[model]
            factor = share if not specific and spans.get(k) == _WEEK else 1
            cap = {**value, "usd": value["usd"] * factor, "tokens": {"all": value["tokens"] * factor}, "rolling": k in rolling}
            # Model limits constrain the meters that measured this model.
            targets = groups if specific else (split_key(k)[0],)
            limits.extend((group, k, cap) for group in targets)
        reasons = {"missing"} if incomplete else set()
        binding = set()
        usd, tokens, confidence = _monthly(limits, spans, reasons=reasons, binding=binding)
        for group, k, cap in limits:
            value = fits[k][model]
            peers = [c for g, key, c in limits if g == group and spans.get(k) and spans.get(key) == spans[k]]
            usable = min(peers, key=lambda c: c["usd"], default=cap)
            windows[k] = {"label": window_label(k), "usd": value["usd"], "tokens": value["tokens"],
                          "confidence": min(value["confidence"], usable["confidence"], key=_CONFIDENCE.index),
                          "usable_usd": round(usable["usd"], 4), "usable_tokens": round(usable["tokens"]["all"])}
        if windows:
            out.append({"model": model, "share": share, "possible_usd": _usd(usd), "possible_tokens": tokens["all"] if tokens else None,
                        **_monthly_grade("low" if incomplete else confidence, reasons, binding), "windows": windows})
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
    reasons = set()
    scatter = 1
    # Variants can be inseparable but the family's quota directly observed.
    if same and mixed_cap and parts and all(p["mix"] and (p["mix"].keys() <= capped or capped.isdisjoint(p["mix"])) for p in parts):
        used = sum(p["pct"] for p in parts if p["mix"].keys() <= capped)
        if used > 0:
            share = min(1, share * sum(p["pct"] for p in parts) / used)
        else:
            cap["limited"] = True
            reasons.add("mix")
            confidence = "low"
    elif not same or mixed_cap:
        fits = model_values(parts, detail=True)
        if not all(fits.get(m, {}).get("usd") for m in weights):
            # Without separable rates the family could consume the entire
            # quota. Show only the conservative bound, not an assumed split.
            cap["limited"] = True
            reasons.add("mix")
            confidence = "low"
        else:
            burn = {m: v / fits[m]["usd"] for m, v in weights.items()}
            if not same:
                usd = 1 / sum(burn.values())
            if mixed_cap:
                share = min(1, share * sum(burn.values()) / sum(burn[m] for m in capped))
            for model in weights:
                fit = fits[model]
                confidence = min(confidence, fit["confidence"], key=_CONFIDENCE.index)
                reasons.update(fit["reasons"])
                scatter = max(scatter, fit["scatter"])
    usd *= share
    # A sub-meter describes only its subset's tokens. Use the full mix for
    # the rest; when the meter measured the mix directly keep its own count.
    source = cap if same and fraction > 0.99999 else anchor
    scale = usd / source["usd"] if source["usd"] else 0
    return {"usd": usd, "tokens": {name: n * scale for name, n in source["tokens"].items()},
            "confidence": confidence, "rolling": cap.get("rolling"), "reasons": reasons, "scatter": scatter}


def project(cycles: list, caps: dict, spans: dict, provider: str, tier: str, *,
            reasons: set[str] | None = None, expected_keys=(), binding=None) -> tuple[int | None, dict | None, str]:
    """Monthly USD micros, tokens and confidence. Hold the observed mix of
    each group's longest fixed meter constant across its other limits.
    Add public reason codes for the monthly grade to reasons if supplied."""
    anchors = {}
    gaps = set()
    expected = {group for p, group in GROUP_MODELS if p == provider}
    for k, cap in caps.items():
        if k.startswith("m:"):
            continue
        group = split_key(k)[0]
        expected.add(group)
        if (spans.get(k) or 0) >= _WEEK and not cap.get("rolling"):
            anchors[group] = max(anchors.get(group, k), k, key=lambda key: (spans[key], caps[key].get("pct_measured", 0), key))
    workload = {m for key in anchors.values() for m in _weights(caps[key])}
    if _missing(provider, expected_keys, caps, workload):
        gaps.add("missing")
    limits = []
    parts = None
    for group, key in anchors.items():
        anchor = caps[key]
        mix = _weights(anchor)
        for k, cap in caps.items():
            specific = k.startswith("m:")
            if not specific and split_key(k)[0] != group:
                continue
            if specific and _meter(provider, k) == "m:unknown":
                cap["limited"] = True
                gaps.add("missing")
                continue
            weights = {m: v for m, v in mix.items() if not specific or _matches(provider, k, m)}
            if mix and not weights:
                continue
            if not spans.get(k) or not mix:
                anchor["limited"] = True
                gaps.add("missing" if not spans.get(k) else "mix")
                if not specific:
                    limits.append((group, k, {**cap, "confidence": "low"}))
                continue
            shares = {}
            if not specific and spans[k] == _WEEK:
                shares = {m: rules.model_share(provider, tier, m) for m in weights}
            weak = cap.get("confidence") != "high"
            if parts is None and (weak or specific or k != key or len(set(shares.values())) > 1):
                parts = _window_parts(cycles)
            rows = (parts or {}).get(k, [])
            limit = _blend(cap, anchor, weights, rows, shares)
            downside = 1
            if weak:
                mine = [c for c in cycles if c["k"] == k]
                _, _, quality = _window_quality(mine, [c for c in mine if _good(c)], rows)
                limit["reasons"].update(quality["reasons"])
                downside = quality["scatter"]
                limit["scatter"] = max(limit["scatter"], downside)
            # A tiny shift in mix can leave a trace model impossible to fit.
            # Check the directly measured workload as well, never replacing
            # the fitted price, family cap or a dedicated model limit.
            if k != key and not specific and min(shares.values(), default=1) == 1 and "mixed" not in limit["reasons"]:
                observed = _weights(cap)
                overlap = sum(min(v, observed.get(m, 0)) for m, v in weights.items())
                if overlap >= _ALONE:
                    limit["observed_floor"] = min(cap["usd"], limit["usd"]) * overlap / max(_MAX_SPREAD, downside)
            limits.append((group, k, limit))
    if expected - anchors.keys():
        for key in anchors.values():
            caps[key]["limited"] = True
    total, tokens, confidence = _monthly(limits, spans, expected, reasons=reasons, binding=binding)
    if reasons is not None:
        reasons.update(gaps)
    return total, tokens, "low" if gaps else confidence
