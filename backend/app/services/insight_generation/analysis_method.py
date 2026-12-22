# "How I worked this out": what each analyst answer counted, compared and decided on, from the rows and policy.

from typing import Any

from ..shared.config import policy
from ..shared.messages import response, wording


def _section(lines: list[str]) -> list[str]:
    return ["", f"**{response('method.title')}**", *(f"- {line}" for line in lines)] if lines else []


def _times(value: float) -> str:
    return f"{value:g}"


def _above(ratio: float) -> int:
    return round(100 * (ratio - 1))


def market_method(rows: list[dict[str, Any]]) -> list[str]:
    from .mix_answer import DIMENSIONS, _focus_text, _focused, _kind_plural, _where, thin_pricing

    first, kind = rows[0], rows[0]["analysis"]
    values, minimum = policy("market_mix"), policy("market_study")["min_restaurants"]
    plural, where, area = _kind_plural(rows), _where(rows), bool(first.get("area_name"))
    thresholds = response("method.thresholds", more=_above(values["more_ratio"]), crowded=_above(values["crowded_ratio"]),
                          under=round(100 * (1 - values["under_ratio"])),
                          gap=_times(values["min_place_gap"]))
    lines = []
    if kind == "density":
        ranked = next((row["ranked_areas"] for row in rows if row.get("ranked_areas")), None)
        lines.append(response("method.density"))
        if ranked:
            lines.append(response("method.density_rank", count=ranked, min=minimum))
        if first.get("compared"):
            lines.append(response("method.density_margin", margin=values["density_same_within_pct"]))
        lines.append(response("method.hotspots"))
    elif kind == "compare_areas":
        lines.append(response("method.compare", min=minimum, kind=plural, focus=_compare_focus(rows, _focus_text)))
    elif kind == "pricing":
        if first.get("competitors_here") and area:
            lines.append(response("method.pricing_pool", count=f"{first['competitors_pj']:,}",
                                  here=f"{first['competitors_here']:,}", where=where))
        elif first.get("competitors_pj"):
            lines.append(response("method.pricing_pool_pj", count=f"{first['competitors_pj']:,}"))
        lines.append(response("method.pricing_tiers"))
        thin = thin_pricing(rows)
        if thin is not None:
            lines.append(response("method.thin_prices", count=thin))
    elif kind == "what_to_open":
        weights = values["weights"]
        lines += [response("method.mix_count", count=f"{first['area_restaurants']:,}", kind=plural, where=where,
                           dimension="cuisine"),
                  response("method.concepts", min=values["min_pj_places"], gap=weights["gap"], demand=weights["demand"],
                           room=weights["room"]),
                  response("method.crowded", crowded=_above(values["crowded_ratio"]))]
    elif _focused(rows):
        lines.append(response("method.focus_count", count=f"{first['area_restaurants']:,}", kind=plural, where=where,
                              group=" or ".join(first["focus"])))
        if area:
            lines += [response("method.pj_compare", count=f"{first['pj_restaurants']:,}", kind=plural), thresholds]
        if any(row.get("median_reviews") and row.get("all_median_reviews") for row in rows):
            lines.append(response("method.interest"))
        if any(row.get("demand") for row in rows):
            lines.append(response("method.demand", min=values["min_demand_places"], busy=_above(values["busy_ratio"]),
                                  quiet=round(100 * (1 - values["quiet_ratio"]))))
    else:
        dimension = DIMENSIONS.get(first.get("mix_by"), DIMENSIONS["type"])[1].lower()
        lines.append(response("method.mix_count", count=f"{first['area_restaurants']:,}", kind=plural, where=where,
                              dimension=dimension))
        if area:
            lines += [response("method.pj_compare", count=f"{first['pj_restaurants']:,}", kind=plural), thresholds]
    return _section(lines)


def _compare_focus(rows: list[dict[str, Any]], focus_text) -> str:
    if rows[0]["mix_by"] in ("nearby", "residents"):
        return focus_text(rows)
    return response("method.compare_share", focus=" or ".join(rows[0]["focus"]))


def study_method(rows: list[dict[str, Any]]) -> list[str]:
    first = rows[0]
    weights = {name: weight for name, weight in (first.get("weights") or {}).items() if weight}
    total, names = sum(weights.values()), wording("method")["study_dimensions"]
    parts = [f"{names.get(name, name)} {round(100 * weight / total)}%"
             for name, weight in sorted(weights.items(), key=lambda item: -item[1])]
    lines = [response("method.study_scope", count=first.get("areas_scored") or len(rows))]
    if parts:
        lines.append(response("method.study_weights", weights=", ".join(parts[:-1]) + " and " + parts[-1]
                              if len(parts) > 1 else parts[0]))
    if first.get("pj", {}).get("competitors") is not None:
        lines.append(response("method.study_competitors", count=f"{first['pj']['competitors']:,}"))
    return _section(lines)


def analysis_method(rows: list[dict[str, Any]], kind: str) -> list[str]:
    if kind == "reviews":
        count = sum(1 for row in rows if row.get("review"))
        return _section([response("method.reviews", count=count)]) if count else []
    if kind == "restaurants":
        return _section([response("method.competitors", count=len(rows))])
    return []
