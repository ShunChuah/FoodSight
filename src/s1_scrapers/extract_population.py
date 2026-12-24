"""
Downloads the population polygons around PJ from a public ArcGIS layer into
data/1_raw/population_raw.csv. Part of stage 1, but run only by hand:

  python run_1_extraction.py --population

The nightly update (run_update.py) never runs it: the numbers barely change
(they look census-based), and stages 2 and 3 work out the residents from this
saved file on every run, so a new restaurant still gets its residents.

The layer (LAYER_URL, on AFED Holdings' ArcGIS server) is a set of polygons, each
with the number of people living in it (Population, Male, Female) and its state,
district and mukim. It states no source, year, author or licence: ask whoever
shared it before citing it. Its own area fields (AREA, Area_m2,
Population_Density, Population_Density_m2) are wrong (AREA is km² labelled as
hectares, Area_m2 is 100 times too small), so they are not downloaded:
clean_population.py (stage 2) measures every polygon from its shape.

Which polygons: every one touching PJ's box (from data/1_raw/osm_city_raw.csv,
the last OSM extraction) widened by NEARBY_MARGIN_M (3 km, as for nearby places),
so the 500 m circle of a restaurant near the city border is fully covered. On
12 December 2026 that was 5,703 polygons, 3.1 MB, a few seconds.

How (the layer's REST API; public, no key, nothing to pay):
  1. the layer's description: its ID field, and a check that every field used
     is still there
  2. the IDs of every polygon touching the box (one request; an ID list is not
     limited by the layer's 2,000-record maximum)
  3. the polygons themselves, BATCH_SIZE at a time, as GeoJSON in longitude and
     latitude
Each request is tried again after BACKOFF_WAITS (as for OSM). The file is
written only after every request has succeeded and every polygon asked for came
back, so a failure leaves the last download as it was.
"""

import csv
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from shapely.geometry import shape

# Lets `src` be imported when this file is run directly, not through run_1_extraction.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src.s1_scrapers.extract_osm import BACKOFF_WAITS, NEARBY_MARGIN_M, OSM_CITY_CSV, USER_AGENT

LAYER_URL = "https://gis.afedholdings.com/server/rest/services/raja/Population_Density/MapServer/0"
SOURCE = "arcgis_population"  # the source column, like "osm" in osm_raw.csv
OUTPUT_CSV = os.path.join("data", "1_raw", "population_raw.csv")
BATCH_SIZE = 200  # polygons per request, well under the layer's 2,000-record maximum

# The layer's fields -> this file's columns
FIELDS = {
    "State": "state",
    "District": "district",
    "Mukim": "mukim",
    "Population": "population",
    "Male": "male",
    "Female": "female",
}
COLUMNS = ["polygon_id", *FIELDS.values(), "boundary_geojson", "source", "extracted_at"]


def _request(method, url, **kwargs):
    """One request to the layer, tried again after BACKOFF_WAITS. ArcGIS answers
    many errors with HTTP 200 and {"error": ...} in the body: those count as
    failures too. Returns the parsed JSON."""
    last = None
    for attempt, wait in enumerate(BACKOFF_WAITS + [None], start=1):
        try:
            resp = requests.request(method, url, headers={"User-Agent": USER_AGENT}, timeout=120, **kwargs)
            resp.raise_for_status()
            body = resp.json()
            if isinstance(body, dict) and body.get("error"):
                error = body["error"]
                raise RuntimeError(f"the layer answered error {error.get('code')}: {error.get('message')}")
            return body
        except Exception as exc:
            last = exc
            if wait is not None:
                print(f"  Attempt {attempt} failed ({exc}), retrying in {wait}s…")
                time.sleep(wait)
    raise RuntimeError(f"All {len(BACKOFF_WAITS) + 1} attempts failed. Last error: {last}")


def search_box():
    """(west, south, east, north) of PJ's boundary widened by NEARBY_MARGIN_M."""
    if not os.path.exists(OSM_CITY_CSV):
        raise RuntimeError(f"{OSM_CITY_CSV} not found: run python run_1_extraction.py (OSM) first")
    csv.field_size_limit(10**9)
    with open(OSM_CITY_CSV, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    raw = rows[0].get("boundary_geojson") if rows else ""
    if not raw:
        raise RuntimeError(f"{OSM_CITY_CSV} has no city boundary")
    west, south, east, north = shape(json.loads(raw)).bounds
    pad_lat = NEARBY_MARGIN_M / 111_320
    pad_lon = NEARBY_MARGIN_M / (111_320 * math.cos(math.radians((south + north) / 2)))
    return west - pad_lon, south - pad_lat, east + pad_lon, north + pad_lat


def layer_id_field():
    """The layer's ID field, after checking it is a polygon layer with every field in FIELDS."""
    info = _request("GET", LAYER_URL, params={"f": "json"})
    if info.get("geometryType") != "esriGeometryPolygon":
        raise RuntimeError(f"the layer is no longer a polygon layer ({info.get('geometryType')})")
    fields = info.get("fields") or []
    present = {field["name"] for field in fields}
    missing = [name for name in FIELDS if name not in present]
    if missing:
        raise RuntimeError(f"the layer no longer has the field(s) {', '.join(missing)}")
    # A MapServer layer marks its ID field by type (here OBJECTID_12); a FeatureServer also names it
    id_field = info.get("objectIdField") or next(
        (field["name"] for field in fields if field.get("type") == "esriFieldTypeOID"), None)
    if not id_field:
        raise RuntimeError("the layer has no ID field")
    return id_field


def polygon_ids(box):
    """The IDs of every polygon touching the box, smallest first."""
    body = _request("GET", f"{LAYER_URL}/query", params={
        "where": "1=1",
        "geometry": ",".join(f"{v:.6f}" for v in box),
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "returnIdsOnly": "true",
        "f": "json",
    })
    ids = sorted(set(body.get("objectIds") or []))
    if not ids:
        raise RuntimeError("the layer has no polygons around PJ (has it changed?)")
    return ids


def _round(coords, digits=9):
    """Round nested GeoJSON coordinates to the layer's own 9 decimals (0.1 mm), dropping only
    floating-point noise (101.64067449300006 -> 101.640674493): fewer decimals would move
    corners enough to make some outlines cross themselves."""
    if isinstance(coords, (list, tuple)):
        return [_round(c, digits) for c in coords]
    return round(float(coords), digits)


def _number(value):
    """A count as the file writes it: 525 rather than 525.0; empty when there is none."""
    if value is None or value == "":
        return ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def fetch_polygons(ids, id_field, extracted_at):
    """Download the polygons BATCH_SIZE at a time. Stops if any polygon asked for
    does not come back, rather than writing a file with polygons missing."""
    rows = []
    for start in range(0, len(ids), BATCH_SIZE):
        batch = ids[start:start + BATCH_SIZE]
        print(f"  Polygons {start + 1}-{start + len(batch)} of {len(ids)}…")
        body = _request("POST", f"{LAYER_URL}/query", data={
            "objectIds": ",".join(map(str, batch)),
            "outFields": ",".join([id_field, *FIELDS]),
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "geojson",
        })
        by_id = {}
        for feature in body.get("features") or []:
            props = feature.get("properties") or {}
            pid = props.get(id_field, feature.get("id"))
            if pid is not None:
                by_id[int(pid)] = feature
        missing = [pid for pid in batch if pid not in by_id]
        if missing:
            raise RuntimeError(f"{len(missing)} polygons asked for did not come back "
                               f"(for example {missing[0]}); nothing was written")
        for pid in batch:
            feature = by_id[pid]
            props = feature.get("properties") or {}
            geometry = feature.get("geometry")
            rows.append({
                "polygon_id": pid,
                **{column: (_number(props.get(field)) if column in ("population", "male", "female")
                            else (props.get(field) or "").strip())
                   for field, column in FIELDS.items()},
                "boundary_geojson": json.dumps(
                    {"type": geometry["type"], "coordinates": _round(geometry["coordinates"])},
                    separators=(",", ":")) if geometry else "",
                "source": SOURCE,
                "extracted_at": extracted_at,
            })
    return rows


def write_rows(rows, path=OUTPUT_CSV):
    """Write through a temporary file swapped in at the end, so the old file is
    never left half-written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temp, path)


def main():
    # UTC with its time zone, e.g. 2026-12-12T02:10:00+00:00
    extracted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"\n{'=' * 60}")
    print(f"FoodSight population download  |  {extracted_at}")
    print(f"{'=' * 60}")
    print(f"Layer: {LAYER_URL}")

    box = search_box()
    print(f"Box  : PJ widened by {NEARBY_MARGIN_M} m: "
          f"{box[0]:.4f}, {box[1]:.4f} to {box[2]:.4f}, {box[3]:.4f}")
    id_field = layer_id_field()
    ids = polygon_ids(box)
    print(f"Found: {len(ids)} polygons")
    rows = fetch_polygons(ids, id_field, extracted_at)
    write_rows(rows)

    people = sum(r["population"] for r in rows if isinstance(r["population"], (int, float)))
    no_population = sum(1 for r in rows if r["population"] == "")
    no_shape = sum(1 for r in rows if not r["boundary_geojson"])
    print(f"\n{'=' * 60}")
    print(f"Download complete: {len(rows)} polygons, {people:,.0f} people in all "
          f"(whole polygons, some only partly in the box) -> {OUTPUT_CSV} "
          f"({os.path.getsize(OUTPUT_CSV) / 1_000_000:.1f} MB)")
    if no_population or no_shape:
        print(f"  {no_population} without a population, {no_shape} without a shape "
              "(run_2_preprocessing.py leaves them out)")
    print("Next: run stages 2 to 8 (python run_2_preprocessing.py, ...). Until then nothing uses this "
          "file; the next nightly update that runs the pipeline also picks it up.")
    print(f"{'=' * 60}\n")
    return len(rows)


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[2])
    main()
