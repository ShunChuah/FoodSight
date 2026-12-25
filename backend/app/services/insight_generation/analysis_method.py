# "How I worked this out": what each analyst answer counted, compared and decided on, from the rows and policy.

from typing import Any

from ..shared.config import policy
from ..shared.messages import response, wording
from .presentation import radius_label


def _section(lines: list[str]) -> list[str]:
    return ["", f"**{response('method.title')}**", *(f"- {line}" for line in lines)] if lines else []


def _times(value: float) -> str:
    return f"{value:g}"


def _above(ratio: float) -> int:
    return round(100 * (ratio - 1))


def market_method(rows: list[dict[str, Any]]) -> list[str]:
    from .mix_answer import (DIMENSIONS, _area_figure, _focus_text, _focused, _kind_plural, _where, area_figure_sized,
                             dimension_name, on_known, pool_words, sized_kind, thin_pricing)

    first, kind = rows[0], rows[0]["analysis"]
    values, minimum = policy("market_mix"), policy("market_study")["min_restaurants"]
    plural, where, area = _kind_plural(rows), _where(rows), bool(first.get("area_name"))
    thresholds = response("method.thresholds", more=_above(values["more_ratio"]), crowded=_above(values["crowded_ratio"]),
                          less=round(100 * (1 - 1 / values["more_ratio"])),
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
    elif kind == "compare_areas" and first.get("around_m"):
        lines.append(response("method.compare_around", radius=radius_label(first["around_m"]), kind=sized_kind(rows),
                              focus=_compare_focus(rows, _focus_text)))
    elif kind == "compare_areas" and _area_figure(rows):
        figure = _area_figure(rows)
        lines.append(response("method.compare_figure", sized=area_figure_sized(rows), measure=figure["measure"],
                              order=figure["order"]))
    elif kind == "compare_areas":
        lines.append(response("method.compare_all" if first.get("by_number") else "method.compare",
                              min=first.get("min_restaurants", minimum), kind=sized_kind(rows),
                              focus=_compare_focus(rows, _focus_text)))
    elif kind == "pricing":
        every = first.get("every_place")
        if first.get("competitors_here") and area:
            lines.append(response("method.pricing_every_place" if every else "method.pricing_pool",
                                  count=f"{first['competitors_pj']:,}", here=f"{first['competitors_here']:,}",
                                  where=where))
        elif first.get("competitors_pj"):
            lines.append(response("method.pricing_every_place_pj" if every else "method.pricing_pool_pj",
                                  count=f"{first['competitors_pj']:,}"))
        lines.append(response("method.pricing_tiers"))
        thin = thin_pricing(rows)
        if thin is not None:
            lines.append(response("method.thin_prices", count=thin, **pool_words(rows)))
    elif kind == "what_to_open":
        weights = values["weights"]
        lines += [response("method.mix_count", count=f"{first['area_restaurants']:,}", kind=plural, where=where,
                           dimension="cuisine"),
                  response("method.concepts", min=values["min_pj_places"], gap=weights["gap"], demand=weights["demand"],
                           room=weights["room"]),
                  response("method.crowded", crowded=_above(values["crowded_ratio"]), min=values["crowded_min_places"],
                           more=_above(values["more_ratio"]), points=_times(values["crowded_points"]))]
    elif _focused(rows):
        group = " or ".join(first["focus"])
        if len(rows) == 1 and on_known(first):
            lines += [response("method.focus_count_known", known=f"{first['known_places']:,}", where=where,
                               dimension=dimension_name(first), group=group),
                      response("method.pj_compare_known", dimension=dimension_name(first)), thresholds]
        else:
            lines.append(response("method.focus_count", count=f"{first['area_restaurants']:,}", kind=plural,
                                  where=where, group=group))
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
    if not rows[0]["focus"]:
        return response("method.compare_count", kind=focus_text(rows))
    return response("method.compare_number" if rows[0].get("by_number") else "method.compare_share",
                    focus=" or ".join(rows[0]["focus"]))


def study_method(rows: list[dict[str, Any]]) -> list[str]:
    first = rows[0]
    # Only what was scored: around named places there are no residents or hotspots to weigh.
    scored = {name for row in rows for name in row.get("dimensions") or {}}
    weights = {name: weight for name, weight in (first.get("weights") or {}).items()
               if weight and (name in scored or not scored)}
    from .mix_answer import NEARBY_NAMES

    total, names = sum(weights.values()), dict(wording("method")["study_dimensions"])
    near = " and ".join(NEARBY_NAMES.get(kind, kind).lower() for kind in first.get("near_kinds") or [])
    if near:
        names["generators"] = f"nearby {near}"
    parts = [f"{names.get(name, name)} {round(100 * weight / total)}%"
             for name, weight in sorted(weights.items(), key=lambda item: -item[1])]
    lines = [response("method.study_scope", count=first.get("areas_scored") or len(rows))]
    if near:
        lines.append(response("method.study_near", kinds=near))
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
