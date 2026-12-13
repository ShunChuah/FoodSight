# Restaurant photos for the place cards. Public listing data, so no sign-in: an <img> tag cannot send one.

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from ..database import get_db
from ..services.maps.photos import PHOTO_IMAGE

router = APIRouter(prefix="/restaurants", tags=["photos"])

PHOTO_HEADERS = {"Cache-Control": "public, max-age=86400"}


@router.get("/{restaurant_id}/photos/{position}", response_class=Response)
def restaurant_photo(restaurant_id: int, position: int, db: Session = Depends(get_db)) -> Response:
    row = db.execute(PHOTO_IMAGE, {"restaurant_id": restaurant_id, "position": position}).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return Response(bytes(row.image), media_type=row.content_type, headers=PHOTO_HEADERS)
