"""
Residents, worked out from the population polygons (stage 2's
data/2_cleaned/population_cleaned.csv) for merge_data.py (stage 3). No AI and no
internet: the polygons were downloaded once, by hand (run_1_extraction.py
--population), and are reused on every run, so a new or moved restaurant gets
its residents on the night it is added.

The rule is the area-weighted estimate of the population layer's FYP example
(Population_Estimator_ArcGIS.html): for each polygon that overlaps the area, its
population × (the overlap's area ÷ the polygon's whole area), all added up. It
assumes a polygon's people live evenly spread over it; the polygons are small
(median about 2 ha around PJ), so a 500 m circle covers dozens of them. Land no
polygon covers counts as nobody (in PJ: open land, such as a forest). Polygons
that overlap one another each count their own people (at most about 0.4% of PJ's
people twice). Areas are measured with src/flat_metres.py, as in stage 2.

  residents_500m       each restaurant: people within RESIDENTS_RADIUS_M of its pin
                       (in its nearby_context, beside offices_500m and the others)
  residents            each section: people inside its outline
  population_density   each section: residents per km² of the section

Every number is rounded to a whole number. With no cleaned file every one is
None: unknown, never 0.
"""

import csv
import json
import os

from shapely import STRtree
from shapely.geometry import Point, shape

from src.flat_metres import point_in_metres, to_metres

POPULATION_CSV = os.path.join("data", "2_cleaned", "population_cleaned.csv")
# Also in the column's name (nearby_context.residents_500m): changing it needs a
# migration, the validator schema and the ontology too
RESIDENTS_RADIUS_M = 500
RESIDENTS_COLUMN = "residents_500m"
# A circle drawn with 4 x 64 = 256 sides: its area is within 0.01% of a true circle's
CIRCLE_QUAD_SEGS = 64
# A restaurant whose circle is less covered than this is named in the summary
WELL_COVERED = 0.95


class Population:
    """The cleaned polygons in metres, with an index to find the ones an area overlaps."""

    def __init__(self, shapes, populations, areas):
        self.shapes = shapes
        self.populations = populations
        self.areas = areas
        self.tree = STRtree(shapes)

    def __len__(self):
        return len(self.shapes)

    def residents_in(self, area):
        """(residents, covered share) of a shape in metres: the area-weighted
        estimate, and how much of the shape the polygons cover (0 to 1)."""
        residents = covered = 0.0
        for i in self.tree.query(area, predicate="intersects"):
            overlap = self.shapes[i].intersection(area).area
            if overlap > 0:
                residents += self.populations[i] * overlap / self.areas[i]
                covered += overlap
        return residents, min(1.0, covered / area.area) if area.area else 0.0

    def around(self, lat, lon, radius_m=RESIDENTS_RADIUS_M):
        """(residents, covered share) within radius_m of a pin."""
        circle = Point(point_in_metres(lon, lat)).buffer(radius_m, quad_segs=CIRCLE_QUAD_SEGS)
        return self.residents_in(circle)

    def in_section(self, boundary_geojson):
        """(residents, people per km², covered share) of a section's outline
        (GeoJSON text in degrees), or (None, None, None) without a usable outline."""
        try:
            outline = shape(json.loads(boundary_geojson))
        except (TypeError, ValueError, AttributeError, KeyError):
            return None, None, None
        if not outline.is_valid:
            outline = outline.buffer(0)
        area = to_metres(outline)
        if area.is_empty or area.area <= 0:
            return None, None, None
        residents, covered = self.residents_in(area)
        return residents, residents / (area.area / 1_000_000), covered


def load_population(path=POPULATION_CSV):
    """The cleaned polygons, or None when the file is missing or has none."""
    if not os.path.exists(path):
        return None
    csv.field_size_limit(10**9)
    shapes, populations, areas = [], [], []
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            area = float(row["area_m2"])
            if area <= 0:
                continue
            shapes.append(to_metres(shape(json.loads(row["boundary_geojson"]))))
            populations.append(float(row["population"]))
            areas.append(area)
    return Population(shapes, populations, areas) if shapes else None


def add_residents(restaurants, population):
    """Set residents_500m in each restaurant's nearby_context (None without
    population data). Returns [(covered share, name)] of the restaurants whose
    circle the polygons cover less than WELL_COVERED, least covered first."""
    poorly_covered = []
    for record in restaurants:
        context = record.get("nearby_context")
        if context is None:  # no pin, or no nearby places at all: no nearby_context row
            continue
        lat, lon = record.get("latitude"), record.get("longitude")
        if population is None or lat is None or lon is None:
            context[RESIDENTS_COLUMN] = None
            continue
        residents, covered = population.around(lat, lon)
        context[RESIDENTS_COLUMN] = round(residents)
        if covered < WELL_COVERED:
            poorly_covered.append((covered, record.get("name") or "(unnamed)"))
    return sorted(poorly_covered)


def section_residents(area, population):
    """{"residents", "population_density"} of one section (both None without
    population data or a usable outline)."""
    if population is None:
        return {"residents": None, "population_density": None}
    residents, density, _ = population.in_section(area.get("boundary_geojson"))
    if residents is None:
        return {"residents": None, "population_density": None}
    return {"residents": round(residents), "population_density": round(density)}
