"""
PJ on a flat map in metres: the one rule stage 2 (clean_population.py) and stage 3
(population.py) use to measure the population polygons and the circles around
restaurants, so both always get the same areas.

A longitude and latitude in degrees become x and y in metres on a flat map
centred on PJ's middle latitude (PJ_LATITUDE), with the Earth's real curvature
there (the WGS84 ellipsoid, as GPS and OpenStreetMap use): about 110.6 km per
degree north-south and 111.2 km per degree east-west. PJ and the 3 km around it
span about 0.2 degrees of latitude, so a distance or an area anywhere in that box
is off by less than 0.02%. No extra library (such as pyproj) is needed.
"""

import math

from shapely.ops import transform

PJ_LATITUDE = 3.14  # the middle of PJ (about 3.07 to 3.21 degrees north)

_A = 6_378_137.0          # WGS84: the radius at the equator, in metres
_E2 = 0.00669437999014    # WGS84: the eccentricity squared
_SIN2 = math.sin(math.radians(PJ_LATITUDE)) ** 2
_EAST_WEST_RADIUS = _A / math.sqrt(1 - _E2 * _SIN2)
_NORTH_SOUTH_RADIUS = _A * (1 - _E2) / (1 - _E2 * _SIN2) ** 1.5

METRES_PER_DEGREE_LON = math.radians(1) * _EAST_WEST_RADIUS * math.cos(math.radians(PJ_LATITUDE))
METRES_PER_DEGREE_LAT = math.radians(1) * _NORTH_SOUTH_RADIUS


def _xy(lon, lat, z=None):
    """(longitude, latitude) in degrees -> (x, y) in metres; also works on arrays."""
    return lon * METRES_PER_DEGREE_LON, lat * METRES_PER_DEGREE_LAT


def to_metres(geometry):
    """A shapely geometry in degrees ([longitude, latitude], as in GeoJSON) ->
    the same shape in metres."""
    return transform(_xy, geometry)


def point_in_metres(lon, lat):
    """One point in degrees -> (x, y) in metres."""
    return _xy(lon, lat)


def area_m2(geometry):
    """The area of a shape given in degrees, in square metres."""
    return to_metres(geometry).area
