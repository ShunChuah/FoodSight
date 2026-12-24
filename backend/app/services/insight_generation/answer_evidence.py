from typing import Any

from ..shared.config import policy
from .graph_reads import DETAIL_COLUMNS
from .presentation import comparison_evidence, distance_display, hours_label, money_label
from .opening_hours import WEEKDAYS, weekday_today

# Shown to the model in words instead.
RAW_COLUMNS = ("distance_m", "distances_m", "reviews_mentioning_dish", "dish_named", "near_landmarks")


# The day asked about, when it is not today.
def asked_day(intent: dict[str, Any] | None) -> str | None:
    day = (intent or {}).get("day")
    return day if day in WEEKDAYS and day != weekday_today() else None


# Hours for the day asked (today by default); the model mentions them only when relevant.
# asked_for: per place, what it shows of the user's request (ledger.evidence).
def _restaurant_evidence(rows: list[dict[str, Any]], card: bool = False, day: str | None = None,
                         asked_for: list[list[str]] | None = None) -> list[dict[str, Any]]:
    comparisons = comparison_evidence(rows)
    evidence = []
    for index, row in enumerate(rows):
        timed = not day
        # A profile guessed from the name says nothing about mood or who it suits.
        profiled = not row.get("profile_is_a_guess")
        item = {
            **{key: value for key, value in row.items() if key not in DETAIL_COLUMNS and key not in RAW_COLUMNS},
            "asked_for": asked_for[index] if asked_for and index < len(asked_for) else None,
            "restaurant_name": row.get("restaurant_name"),
            "area": row.get("area"),
            "distance_display": distance_display(row),
            "average_rating": row.get("average_rating"),
            "review_count": row.get("review_count"),
            "few_reviews": True if isinstance(row.get("average_rating"), (int, float))
            and (row.get("review_count") or 0) < policy("ranking")["rated_minimum_reviews"] else None,
            "price_display": (f"around {money_label(row['average_price'], 'MYR')} on average"
                              if isinstance(row.get("average_price"), (int, float)) else None),
            "price_tier": row.get("price_tier"),
            "cuisines": row.get("cuisines"),
            "venue_type": row.get("venue_type"),
            "restaurant_type": row.get("restaurant_type"),
            "halal_status": _halal_evidence(row),
            "good_for": row.get("good_for") if profiled else None,
            "ambiance": row.get("ambiance") if profiled else None,
            "service_style": row.get("service_style") if profiled and row.get("service_style") != "unknown" else None,
            "facilities": row.get("facilities"),
            "google_summary": row.get("summary"),
            "nearest_station": row.get("nearest_station"),
            "address": row.get("address"),
            "hours_today": hours_label(row.get("hours_today")) if timed else None,
            "open_now": row.get("open_now") if timed else None,
            "opens_at": row.get("opens_at") if timed else None,
            "comparison_facts": [("joint " if item["tied"] else "") + item["description"] for item in comparisons
                                 if row.get("restaurant_name") in item["names"] and len(item["names"]) < len(rows)],
        }
        if day:
            weekly = row.get("weekly_hours") if isinstance(row.get("weekly_hours"), dict) else {}
            item[f"hours_on_{day}"] = hours_label(weekly[day]) if weekly.get(day) else "not known"
        if card:
            item.update(phone=row.get("phone"), address=row.get("address"), website=row.get("website"),
                        weekly_hours={day: hours_label(hours) for day, hours in (row.get("weekly_hours") or {}).items()}
                        or None)
        evidence.append({key: value for key, value in item.items() if value not in (None, "", [])})
    return evidence


# A halal status guessed from the name alone carries its caveat, so the answer never states it as fact.
def _halal_evidence(row: dict[str, Any]) -> str | None:
    status = row.get("halal_status")
    if not status or status == "unknown":
        return None
    return f"{status} (guessed from the name only, not confirmed)" if row.get("profile_is_a_guess") else status


def _group_evidence(row: dict[str, Any]) -> dict[str, Any]:
    evidence = {key: value for key, value in row.items() if value not in (None, "", [])}
    shares = [key for key, value in evidence.items() if key.endswith("share_pct") and isinstance(value, (int, float))]
    pj = next((key for key in shares if key.startswith("pj_")), None)
    area = next((key for key in shares if not key.startswith("pj_")), None)
    if pj and area:
        difference = evidence[area] - evidence[pj]
        evidence["compared_with_pj"] = ("about the same as PJ overall" if abs(difference) < 1
                                        else "more crowded than PJ overall" if difference > 0
                                        else "less crowded than PJ overall")
    return evidence


def _business_evidence(row: dict[str, Any]) -> dict[str, Any]:
    evidence = _restaurant_evidence([row])[0]
    return {key: value for key, value in evidence.items() if key not in ("hours_today", "open_now", "opens_at")}
