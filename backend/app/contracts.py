from dataclasses import dataclass, field
from typing import Any, Literal

from .services.shared.config import policy

RetrievalStatus = Literal[
    "success",
    "no_results",
    "preview",
    "clarification_required",
    "unsupported",
    "invalid_query",
    "execution_error",
]
MapStatus = Literal["ready", "empty", "unavailable"]
AnswerStatus = Literal[
    "success",
    "fallback",
    "no_results",
    "clarification_required",
    "unsupported",
]


@dataclass(frozen=True)
class GuardrailDecision:
    status: str
    scope: str | None = None
    message: str | None = None
    # near_user, named, outside or anywhere.
    location_kind: str = "anywhere"
    detected_location: str | None = None
    suggestions: tuple[str, ...] = ()

    @property
    def location_required(self) -> bool:
        return self.location_kind == "near_user"


@dataclass(frozen=True)
class QueryPlan:
    cypher: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    requested_fields: tuple[str, ...] = ()
    result_limit: int = policy("results")["default_limit"]
    business: bool = False
    intent: dict[str, Any] = field(default_factory=dict)
    # The places the user named that the query measures from ({name, latitude, longitude}); () for the user's position.
    centres: tuple[dict[str, Any], ...] = ()
    # With several centres, how their results join: any, all, between or compare.
    joined: str = ""
    food: bool = True   # the query model judged it about food or drink


@dataclass(frozen=True)
class MapPoint:
    latitude: float
    longitude: float

    def to_dict(self) -> dict[str, float]:
        return {"latitude": self.latitude, "longitude": self.longitude}


@dataclass(frozen=True)
class MapBounds:
    south: float
    west: float
    north: float
    east: float

    def to_dict(self) -> dict[str, float]:
        return {"south": self.south, "west": self.west, "north": self.north, "east": self.east}


@dataclass(frozen=True)
class MapFeature:
    feature_id: str
    label: str
    latitude: float
    longitude: float
    properties: dict[str, Any] = field(default_factory=dict)

    def to_geojson(self) -> dict[str, Any]:
        return {
            "type": "Feature",
            "id": self.feature_id,
            "geometry": {"type": "Point", "coordinates": [self.longitude, self.latitude]},
            "properties": {"feature_type": "restaurant", "label": self.label, **self.properties},
        }


MapOverlayKind = Literal["area", "radius", "clusters"]
MapTour = Literal["picks", "market"] | None


@dataclass(frozen=True)
class MapOverlay:
    overlay_id: str
    kind: MapOverlayKind
    label: str
    geometry: dict[str, Any]
    properties: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.overlay_id, "kind": self.kind, "label": self.label, "geometry": self.geometry,
                "properties": self.properties}


@dataclass(frozen=True)
class MapResult:
    status: MapStatus
    features: tuple[MapFeature, ...] = ()
    center: MapPoint | None = None
    bounds: MapBounds | None = None
    message: str | None = None
    overlays: tuple[MapOverlay, ...] = ()
    tour: MapTour = "picks"
    # The kinds of place the answer is about (a station, a petrol station, parking): their map layers start on.
    context: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "version": 3,
            "map_mode": "restaurant_markers",
            "tour": self.tour,
            "context": list(self.context),
            "feature_collection": {
                "type": "FeatureCollection",
                "features": [feature.to_geojson() for feature in self.features],
            },
            "overlays": [overlay.to_dict() for overlay in self.overlays],
            "center": self.center.to_dict() if self.center else None,
            "bounds": self.bounds.to_dict() if self.bounds else None,
            "message": self.message,
        }


@dataclass(frozen=True)
class EvidenceScope:
    restaurant_ids: tuple = ()
    areas: tuple = ()
    hotspots: bool = False
    matched: tuple = ()


@dataclass
class RetrievalResult:
    status: RetrievalStatus
    query_plan: QueryPlan = field(default_factory=QueryPlan)
    records: list[dict[str, Any]] = field(default_factory=list)
    message: str | None = None
    map_result: MapResult = field(default_factory=lambda: MapResult(status="empty"))
    # Why the turn failed, so the app can offer Try again; None when it did not fail.
    failure: "FailureReason | None" = None
    evidence: EvidenceScope | None = None
    # What the user asked for (ledger.Need), judged against these records by the answer.
    needs: tuple = ()
    # The question that ends the answer: a change to the search the graph showed finds what was missing.
    follow_up: str | None = None


FailureReason = Literal["timeout", "model", "search", "unexpected", "stopped"]


@dataclass(frozen=True)
class AnswerResult:
    status: AnswerStatus
    text: str
    used_llm: bool = False
    places: tuple[str, ...] = ()
