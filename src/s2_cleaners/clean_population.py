"""
Builds data/2_cleaned/population_cleaned.csv: the population polygons around PJ,
ready for stage 3 to work out residents from.

Input (downloaded by hand: python run_1_extraction.py --population):
  data/1_raw/population_raw.csv   one row per polygon: its people and its shape

Step 1 — A polygon with no shape, or a shape that cannot be read, is dropped.
Step 2 — A shape whose outline crosses itself (like a figure 8; 4 on the
          December 2026 download) is redrawn so it no longer does (shapely's
          make_valid): the same land and the same area, but now its overlap with
          a circle can be worked out. Only its polygon parts are kept.
Step 3 — A polygon with no population (empty, not a number, or below 0) is
          dropped: its people are unknown, and counting them as 0 would say
          nobody lives there. A population of 0 is kept: that is a real answer
          (an industrial estate, for example).
Step 4 — The same polygon twice (same polygon_id) is kept once.
Step 5 — Each polygon's area is measured from its shape, in square metres
          (src/flat_metres.py), never taken from the layer, whose own area
          fields are wrong. A polygon with no area left is dropped.

Polygons that overlap one another are kept as they are: the layer has some (291
pairs on the December 2026 download, none of them exact copies), and nothing says
which one is right. The summary gives the overlapping share of the area; inside
PJ they count at most about 0.4% of people twice.

No raw file (never downloaded): a warning, any old cleaned file is removed, and
stage 3 leaves the residents empty. merge_data.py (stage 3) then works out the
residents of each restaurant and section (src/s3_mergers/population.py).
"""

import csv
import json
import math
import os
import sys
from pathlib import Path

from shapely.geometry import mapping, shape
from shapely.ops import unary_union
from shapely.validation import make_valid

# Lets `src` be imported when this file is run directly, not through run_2_preprocessing.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src.flat_metres import to_metres

INPUT_CSV = os.path.join("data", "1_raw", "population_raw.csv")
OUTPUT_CSV = os.path.join("data", "2_cleaned", "population_cleaned.csv")
COLUMNS = ["polygon_id", "state", "district", "mukim", "population", "area_m2",
           "boundary_geojson", "extracted_at"]


def _population(value):
    """A population as a number (int when whole), or None when it is missing,
    not a number or below 0."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or number < 0:
        return None
    return int(number) if number.is_integer() else number


def _polygon_parts(geometry):
    """Only the polygon parts of a shape (make_valid can also return lines and
    points where an outline touched itself), or None if there are none."""
    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        return geometry
    if geometry.geom_type == "GeometryCollection":
        parts = [g for g in geometry.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        if parts:
            return unary_union(parts)
    return None


def _round(coords, digits=9):
    if isinstance(coords, (list, tuple)):
        return [_round(c, digits) for c in coords]
    return round(float(coords), digits)


def _geojson(geometry):
    g = mapping(geometry)
    return json.dumps({"type": g["type"], "coordinates": _round(g["coordinates"])}, separators=(",", ":"))


def main():
    if not os.path.exists(INPUT_CSV):
        if os.path.exists(OUTPUT_CSV):
            os.remove(OUTPUT_CSV)
        print(f"WARNING: {INPUT_CSV} not found, so no restaurant or section gets residents. "
              "Download the population polygons once: python run_1_extraction.py --population")
        return None

    csv.field_size_limit(10**9)
    with open(INPUT_CSV, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    kept, seen, shapes_m = [], set(), []
    no_shape = fixed = no_population = repeats = no_area = 0
    for row in rows:
        # Step 1 — a shape that can be read
        try:
            geometry = shape(json.loads(row["boundary_geojson"])) if row.get("boundary_geojson") else None
        except (ValueError, TypeError, KeyError, AttributeError):
            geometry = None
        if geometry is None or geometry.is_empty:
            no_shape += 1
            continue
        # Step 2 — an outline that crosses itself is redrawn
        redrawn = False
        if not geometry.is_valid:
            geometry = _polygon_parts(make_valid(geometry))
            if geometry is None or geometry.is_empty:
                no_shape += 1
                continue
            redrawn = True
        # Step 3 — a population that is known
        population = _population(row.get("population"))
        if population is None:
            no_population += 1
            continue
        # Step 4 — each polygon once
        if row.get("polygon_id") in seen:
            repeats += 1
            continue
        # Step 5 — the area, measured from the shape
        in_metres = to_metres(geometry)
        if in_metres.area <= 0:
            no_area += 1
            continue
        seen.add(row.get("polygon_id"))
        fixed += redrawn
        shapes_m.append(in_metres)
        kept.append({
            "polygon_id": row.get("polygon_id"),
            "state": row.get("state", ""),
            "district": row.get("district", ""),
            "mukim": row.get("mukim", ""),
            "population": population,
            "area_m2": round(in_metres.area, 1),
            "boundary_geojson": _geojson(geometry) if redrawn else row["boundary_geojson"],
            "extracted_at": row.get("extracted_at", ""),
        })

    # Through a temporary file swapped in at the end, so a failure never leaves half a file
    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
    temp = OUTPUT_CSV + ".tmp"
    with open(temp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(kept)
    os.replace(temp, OUTPUT_CSV)

    # Summary
    total_area = sum(s.area for s in shapes_m)
    covered = unary_union(shapes_m).area if shapes_m else 0
    overlap = 100 * (total_area - covered) / covered if covered else 0
    people = sum(r["population"] for r in kept)
    print(f"  Input  : {len(rows)} polygons from {INPUT_CSV} "
          f"(downloaded {rows[0].get('extracted_at', '?') if rows else '?'})")
    print(f"    No shape, or one that cannot be read, removed : {no_shape}")
    print(f"    Outline crossing itself, redrawn               : {fixed}")
    print(f"    No population removed                          : {no_population}")
    print(f"    Same polygon twice removed                     : {repeats}")
    print(f"    No area removed                                : {no_area}")
    print(f"  After  : {len(kept)} polygons, {people:,.0f} people, {covered / 1_000_000:.1f} sq km "
          f"(polygons overlapping one another: {overlap:.2f}% of that area, kept as they are) -> {OUTPUT_CSV}")
    return len(kept)


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[2])
    main()
