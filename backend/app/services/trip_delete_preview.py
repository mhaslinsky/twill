import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import literal_column, or_, select

from app.models.outfit_record import OutfitSuggestion, OutfitWear
from app.models.trip import Trip
from app.models.user import User
from app.services.outfit_references import OUTFIT_EXEMPT, trip_day_ids
from app.services.trip_service import TripService
from app.services.wear_service import WearService


async def trip_snapshot(db, user_id, trip_id, *, lock=False):
    query = select(Trip, literal_column("trips.xmin::text")).where(
        Trip.id == trip_id, Trip.user_id == user_id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).one_or_none()


async def trip_delete_state(db, user, trip_id):
    trip = await db.scalar(select(Trip).where(Trip.id == trip_id, Trip.user_id == user.id))
    if trip is None:
        return None
    suggestion_ids = trip_day_ids(trip.days, "suggestion_id")
    suggestions = (
        await db.execute(
            select(
                OutfitSuggestion.id,
                OutfitSuggestion.outfit_id,
            )
            .where(OutfitSuggestion.user_id == user.id, OutfitSuggestion.id.in_(suggestion_ids))
            .order_by(OutfitSuggestion.id)
        )
    ).all()
    candidate_ids = trip_day_ids(trip.days, "outfit_id", "legacy_outfit_id")
    candidate_ids.update(row.outfit_id for row in suggestions if row.outfit_id is not None)
    related = []
    for column in OUTFIT_EXEMPT:
        table = column.table
        keys = list(table.primary_key.columns)
        query = select(column, *keys, literal_column(f"{table.name}.xmin::text")).where(
            column.in_(candidate_ids)
        )
        if table is OutfitSuggestion.__table__:
            query = query.where(OutfitSuggestion.id.not_in(suggestion_ids))
        rows = await db.execute(query.order_by(column, *keys))
        related.extend((str(row[0]), table.name, [str(value) for value in row[1:]]) for row in rows)
    other_trips = (
        await db.execute(
            select(Trip.id, Trip.days, literal_column("trips.xmin::text"))
            .where(Trip.user_id == user.id, Trip.id != trip.id)
            .order_by(Trip.id)
        )
    ).all()
    wears = (
        await db.execute(
            select(OutfitWear.id, literal_column("outfit_wears.xmin::text"))
            .where(
                OutfitWear.user_id == user.id,
                or_(
                    OutfitWear.suggestion_id.in_(suggestion_ids),
                    OutfitWear.swapped_suggestion_id.in_(suggestion_ids),
                ),
            )
            .order_by(OutfitWear.id)
        )
    ).all()
    return {"related": related, "other_trips": other_trips, "wears": wears}


def trip_delete_summary(state, service):
    revisions = service.deleted_revisions
    deleted_ids = {row[0] for row in revisions}
    affected_trips = [
        (str(row.id), row[2])
        for row in state["other_trips"]
        if deleted_ids.intersection(
            str(outfit_id) for outfit_id in trip_day_ids(row.days, "outfit_id", "legacy_outfit_id")
        )
    ]
    values = [
        revisions,
        service.moved_revisions,
        service.deleted_suggestions,
        [(str(row.id), row[1]) for row in state["wears"]],
        [row for row in state["related"] if row[0] in deleted_ids],
        affected_trips,
    ]
    token = hashlib.sha256(json.dumps(values).encode()).hexdigest()
    return {"unused_outfits": len(revisions), "outfits_hash": token}


async def preview_trip_delete(db, user, trip_id):
    state = await trip_delete_state(db, user, trip_id)
    if state is None:
        return None
    savepoint = await db.begin_nested()
    try:
        service = TripService(db)
        if not await service.delete(user, trip_id, commit=False):
            return None
        return trip_delete_summary(state, service)
    finally:
        await savepoint.rollback()


async def delete_trip_checked(db, user, trip_id, revision, outfits_hash, unused_outfits=None):
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    snapshot = await trip_snapshot(db, user.id, trip_id, lock=True)
    if snapshot is None:
        raise HTTPException(404, "Trip not found")
    if snapshot[1] != revision:
        await db.rollback()
        raise HTTPException(409, "This has changed. Ask again.")
    state = await trip_delete_state(db, user, trip_id)
    service = TripService(db)
    try:
        if not await service.delete(user, trip_id, commit=False):
            raise HTTPException(404, "Trip not found")
        summary = trip_delete_summary(state, service)
        if summary["outfits_hash"] != outfits_hash or (
            unused_outfits is not None and summary["unused_outfits"] != unused_outfits
        ):
            raise HTTPException(409, "This has changed. Ask again.")
    except Exception:
        await db.rollback()
        raise
    return service
