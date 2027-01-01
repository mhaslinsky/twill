from datetime import date
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.database import DbSession
from app.models.user import User
from app.services.ai_service import AIDisabledError
from app.services.recommendation_service import AIRecommendationError, InsufficientWardrobeError
from app.services.trip_delete_preview import preview_trip_delete, trip_snapshot
from app.services.trip_service import TripOverlapError, TripService, packing_for_days
from app.services.wear_service import WearService
from app.services.weather_service import WeatherServiceError
from app.utils.auth import get_current_user
from app.utils.garment_vocabulary import OCCASIONS
from app.utils.rate_limit import rate_limit_by_user

router = APIRouter(prefix="/trips", tags=["Trips"])


class TripRequest(BaseModel):
    destination: str = Field(min_length=1, max_length=200)
    start_date: date
    end_date: date
    occasions: list[str] = Field(min_length=1, max_length=14)

    @model_validator(mode="after")
    def validate_trip(self):
        self.destination = self.destination.strip()
        if not self.destination or not 0 <= (self.end_date - self.start_date).days < 14:
            raise ValueError("Choose a destination and 1 to 14 days")
        if any(occasion not in OCCASIONS for occasion in self.occasions):
            raise ValueError("Unknown occasion")
        return self


class TripResponse(BaseModel):
    destination: str
    start_date: date
    end_date: date
    occasions: list[str]
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    days: list[dict]
    packing: list[dict]


@router.get("", response_model=list[TripResponse])
async def list_trips(user: Annotated[User, Depends(get_current_user)], db: DbSession):
    trips = await TripService(db).listed(user.id)
    responses = []
    for trip in trips:
        response = TripResponse.model_validate(trip)
        response.packing = await packing_for_days(db, trip.days)
        responses.append(response)
    return responses


@router.post("", response_model=TripResponse, status_code=201)
async def plan_trip(
    request: TripRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
):
    await rate_limit_by_user(str(user.id), "trip", max_requests=2, window_seconds=60)
    try:
        return await TripService(db).plan(user, request)
    except TripOverlapError as error:
        raise HTTPException(409, detail="Trip dates overlap") from error
    except AIDisabledError as error:
        raise HTTPException(503, detail="AI planning is disabled") from error
    except AIRecommendationError as error:
        raise HTTPException(503, detail="Trip planning unavailable") from error
    except (ValueError, InsufficientWardrobeError) as error:
        raise HTTPException(422, detail=str(error)) from error
    except (httpx.HTTPError, WeatherServiceError) as error:
        raise HTTPException(503, detail="Trip weather unavailable") from error


@router.get("/{trip_id}/delete-preview")
async def preview_delete_trip(
    trip_id: UUID, user: Annotated[User, Depends(get_current_user)], db: DbSession
):
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    snapshot = await trip_snapshot(db, user.id, trip_id, lock=True)
    if snapshot is None:
        raise HTTPException(404, detail="Trip not found")
    trip, revision = snapshot
    planned_days = len(trip.days)
    preview = await preview_trip_delete(db, user, trip_id)
    if preview is None:
        raise HTTPException(404, detail="Trip not found")
    return {"revision": revision, "planned_days": planned_days, **preview}


@router.delete("/{trip_id}", status_code=204)
async def delete_trip(
    trip_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
    revision: str | None = None,
    outfits_hash: str | None = None,
) -> None:
    if revision is not None or outfits_hash is not None:
        preview = await preview_delete_trip(trip_id, user, db)
        if revision != preview["revision"] or outfits_hash != preview["outfits_hash"]:
            raise HTTPException(409, detail="This has changed. Ask again.")
    if not await TripService(db).delete(user, trip_id):
        raise HTTPException(404, detail="Trip not found")
