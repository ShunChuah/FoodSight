import math
import re
from typing import Any

from ..shared.messages import response

COMPARISON_METRICS = {
    "average_price": ("lowest_average_price", min, "lowest average price"),
    "average_rating": ("highest_rating", max, "highest rating"),
    "distance_m": ("closest", min, "shortest distance"),
    "review_count": ("most_reviews", max, "most reviews"),
}


def distance_label(value: Any) -> str | None:
    if not _number(value):
        return None
    if value < 25:
        return "less than 50 m"
    step = 50 if value < 500 else 100
    metres = math.floor(value / step + 0.5) * step if value < 1000 else value
    return f"{metres} m" if metres < 1000 else f"{metres / 1000:.1f} km"


# A set distance as written: "500 m", "1.5 km".
def radius_label(metres: Any) -> str | None:
    if not _finite(metres) or metres <= 0:
        return None
    return f"{metres / 1000:g} km" if metres >= 1000 else f"{metres:g} m"


# "300 m", or from each place a search was around ("300 m from Paradigm Mall, 800 m from The Starling").
def distance_display(row: dict[str, Any]) -> str | None:
    distances = row.get("distances_m") if isinstance(row.get("distances_m"), dict) else {}
    named = [response("search_point.distance_from", distance=distance_label(metres), place=name)
             for name, metres in distances.items() if distance_label(metres)]
    return ", ".join(named) if named else distance_label(row.get("distance_m"))


def distance_phrase(row: dict[str, Any]) -> str | None:
    shown, named = distance_display(row), isinstance(row.get("distances_m"), dict) and bool(row["distances_m"])
    return None if not shown else f"about {shown}" if named else f"about {shown} away"


def money_label(value: Any, currency: str | None) -> str | None:
    if not _number(value):
        return None
    prefix = "RM" if currency == "MYR" else f"{currency} " if currency else ""
    return prefix + (f"{value:.0f}" if value == int(value) else f"{value:.2f}")


# Stored hours are 24-hour ranges; answers show "9:00 am – 2:00 pm".
def time_label(hour: int, minute: int) -> str:
    return f"{(hour % 12) or 12}:{minute:02d} {'am' if hour % 24 < 12 else 'pm'}"


def hours_label(hours: Any) -> Any:
    if not isinstance(hours, str):
        return hours
    text = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda match: time_label(int(match[1]), int(match[2])), hours)
    return re.sub(r"(?<=[ap]m)\s*[-–]\s*(?=\d)", " – ", text)


def comparison_evidence(rows: list[dict]) -> list[dict]:
    result = []
    for field, (key, choose, label) in COMPARISON_METRICS.items():
        values = [row.get(field) for row in rows]
        if len(rows) < 2 or not all(_finite(value) for value in values):
            continue
        if field == "average_price" and (len({row.get("currency") for row in rows}) != 1 or not rows[0].get("currency")):
            continue
        best = choose(values)
        winners = [row["restaurant_name"] for row in rows if row[field] == best and row.get("restaurant_name")]
        result.append({"metric": field, "key": key, "description": label, "names": winners, "value": best,
                       "tied": len(winners) > 1})
    return result


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(value: Any) -> bool:
    return _finite(value) and value >= 0
