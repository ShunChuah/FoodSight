# Restaurant photos live in PostgreSQL (restaurant_photo); the map only carries where to fetch them and who took them.
import logging
from typing import Any, Callable

from sqlalchemy import text

logger = logging.getLogger("foodsight")

PHOTO_CREDITS = text(
    "SELECT restaurant_id, position, author_name, author_uri FROM restaurant_photo "
    "WHERE restaurant_id = ANY(:ids) ORDER BY restaurant_id, position")
PHOTO_IMAGE = text(
    "SELECT image, content_type FROM restaurant_photo WHERE restaurant_id = :restaurant_id AND position = :position")


def photo_path(restaurant_id: int, position: int) -> str:
    return f"/restaurants/{restaurant_id}/photos/{position}"


def photo_credits(ids: list[int]) -> dict[str, list[dict[str, Any]]]:
    from ...database import SessionLocal

    with SessionLocal() as db:
        rows = db.execute(PHOTO_CREDITS, {"ids": ids}).mappings().all()
    photos: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        photo = {"url": photo_path(row["restaurant_id"], row["position"])}
        if row["author_name"]:
            photo["author"] = row["author_name"]
        if row["author_uri"]:
            photo["author_uri"] = row["author_uri"]
        photos.setdefault(str(row["restaurant_id"]), []).append(photo)
    return photos


def with_photos(map_data: dict, lookup: Callable[[list[int]], dict[str, list[dict]]] = photo_credits) -> dict:
    features = (map_data.get("feature_collection") or {}).get("features") or []
    ids = sorted({int(feature["id"]) for feature in features if str(feature.get("id", "")).isdigit()})
    if not ids:
        return map_data
    try:
        photos = lookup(ids)
    except Exception:  # Photos are extra: the answer still stands without them.
        logger.exception("Restaurant photos could not be read")
        return map_data
    if not photos:
        return map_data
    marked = [{**feature, "properties": {**(feature.get("properties") or {}), "photos": photos[str(feature["id"])]}}
              if str(feature.get("id")) in photos else feature for feature in features]
    return {**map_data, "feature_collection": {**map_data["feature_collection"], "features": marked}}
