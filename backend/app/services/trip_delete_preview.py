import hashlib
import json

from sqlalchemy import literal_column, or_, select

from app.models.outfit_record import OutfitSuggestion, OutfitWear
from app.models.trip import Trip
from app.services.outfit_references import OUTFIT_EXEMPT, trip_day_ids
from app.services.trip_service import TripService


async def trip_snapshot(db, user_id, trip_id, *, lock=False):
    query = select(Trip, literal_column("trips.xmin::text")).where(
        Trip.id == trip_id, Trip.user_id == user_id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).one_or_none()


async def preview_trip_delete(db, user, trip_id):
    trip = await db.scalar(select(Trip).where(Trip.id == trip_id, Trip.user_id == user.id))
    if trip is None:
        return None
    suggestion_ids = trip_day_ids(trip.days, "suggestion_id")
    suggestions = (
        await db.execute(
            select(
                OutfitSuggestion.id,
                OutfitSuggestion.outfit_id,
                literal_column("outfit_suggestions.xmin::text"),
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
        rows = await db.execute(
            select(column, *keys, literal_column(f"{table.name}.xmin::text"))
            .where(column.in_(candidate_ids))
            .order_by(column, *keys)
        )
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
    savepoint = await db.begin_nested()
    try:
        service = TripService(db)
        if not await service.delete(user, trip_id, commit=False):
            return None
        revisions = service.deleted_revisions
        deleted_ids = {row[0] for row in revisions}
        affected_trips = [
            (str(row.id), row[2])
            for row in other_trips
            if deleted_ids.intersection(
                str(outfit_id)
                for outfit_id in trip_day_ids(row.days, "outfit_id", "legacy_outfit_id")
            )
        ]
        state = [
            revisions,
            service.moved_revisions,
            [(str(row.id), row[2]) for row in suggestions],
            [(str(row.id), row[1]) for row in wears],
            [row for row in related if row[0] in deleted_ids],
            affected_trips,
        ]
        token = hashlib.sha256(json.dumps(state).encode()).hexdigest()
        return {"unused_outfits": len(revisions), "outfits_hash": token}
    finally:
        await savepoint.rollback()
