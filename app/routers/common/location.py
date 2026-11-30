"""
Location (Google Maps, server-side key) — any signed-in user.
POST /api/common/location/resolve   {latitude, longitude} → city / locality / PIN
GET  /api/common/location/search?q= area search (India) → [{place_id, title, subtitle}]
POST /api/common/location/place     {place_id} → same shape as /resolve
503 "Location service is not set up yet" while GOOGLE_MAPS_API_KEY is empty.
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.home_tuition import LocationPin, PlaceRequest
from app.services import geo_service

router = APIRouter()


@router.post("/resolve")
def resolve_location(body: LocationPin, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    return geo_service.reverse_geocode(db, body.latitude, body.longitude).as_dict()


@router.get("/search")
def search_location(q: str = Query(..., min_length=2, max_length=100),
                    user: User = Depends(get_current_user)):
    return {"results": geo_service.search_places(q)}


@router.post("/place")
def place_location(body: PlaceRequest, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    lat, lng = geo_service.place_location(body.place_id)
    return geo_service.reverse_geocode(db, lat, lng).as_dict()
