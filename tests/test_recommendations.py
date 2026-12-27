"""Tests for the slot-based pick: rules, stability, outcomes and endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import engine, services
from app.database import History, Place, Recommendation

BOGOTA = ZoneInfo("America/Bogota")
MONDAY_10AM = datetime(2026, 6, 15, 10, tzinfo=BOGOTA)


def _add_place(db: Session, name: str, category: str = "cafe", latitude: float = 4.6) -> Place:
    place = Place(name=name, category=category, latitude=latitude, longitude=-74.0)
    db.add(place)
    db.commit()
    db.refresh(place)
    return place


def _pick(
    db: Session, now: datetime, origin: tuple[float, float] | None = None
) -> Recommendation | None:
    return services.current_pick(db, now=now, origin=origin)


def _picked_place(db: Session, now: datetime) -> int:
    record = _pick(db, now)
    assert record is not None
    return record.place_id


def _add_past_pick(db: Session, place: Place, shown_at: datetime, outcome: str | None) -> None:
    slot, slot_start, _ = engine.slot_for(shown_at)
    db.add(
        Recommendation(
            place_id=place.id,
            slot=slot,
            slot_start=slot_start.astimezone(UTC),
            attempt=1,
            strategy="uniform",
            selection_probability=1.0,
            outcome=outcome,
            outcome_at=shown_at.astimezone(UTC) if outcome else None,
            created_at=shown_at.astimezone(UTC),
        )
    )
    db.commit()


def _add_weekly_activity(
    db: Session, place: Place, score: int, *, weeks: int = 2, traffic: float | None = 80.0
) -> None:
    """Four readings in the 10:00 hour of each of the previous Mondays."""
    for week in range(1, weeks + 1):
        for quarter in range(4):
            moment = MONDAY_10AM - timedelta(weeks=week) + timedelta(minutes=15 * quarter)
            db.add(
                History(
                    place_id=place.id,
                    activity_score=score,
                    traffic_score=traffic,
                    confidence=0.8,
                    created_at=moment.astimezone(UTC),
                )
            )
    db.commit()


# --- slots and category hours (pure) --------------------------------------


@pytest.mark.parametrize(
    ("moment", "slot", "start", "end"),
    [
        (datetime(2026, 6, 15, 6), "morning", (15, 6), (15, 12)),
        (datetime(2026, 6, 15, 11, 59), "morning", (15, 6), (15, 12)),
        (datetime(2026, 6, 15, 12), "afternoon", (15, 12), (15, 18)),
        (datetime(2026, 6, 15, 18), "night", (15, 18), (16, 6)),
        # The small hours still belong to the previous evening.
        (datetime(2026, 6, 16, 5, 59), "night", (15, 18), (16, 6)),
    ],
)
def test_slot_boundaries(
    moment: datetime, slot: str, start: tuple[int, int], end: tuple[int, int]
) -> None:
    name, slot_start, slot_end = engine.slot_for(moment.replace(tzinfo=BOGOTA))
    assert name == slot
    assert (slot_start.day, slot_start.hour) == start
    assert (slot_end.day, slot_end.hour) == end


def test_category_hours() -> None:
    assert engine.is_open_in_slot("museum", "afternoon") is True
    assert engine.is_open_in_slot("Museum", "night") is False
    assert engine.is_open_in_slot("cafe", "night") is True
    assert engine.is_open_in_slot("something new", "night") is True


# --- stability within a slot ----------------------------------------------


def test_pick_is_stable_within_the_slot(db_session: Session) -> None:
    for index in range(8):
        _add_place(db_session, f"Café {index}")

    first = _pick(db_session, MONDAY_10AM)
    again = _pick(db_session, MONDAY_10AM + timedelta(minutes=90))

    assert first is not None and again is not None
    assert first.id == again.id
    assert db_session.scalar(select(func.count()).select_from(Recommendation)) == 1


def test_next_slot_gets_a_different_place(db_session: Session) -> None:
    _add_place(db_session, "A")
    _add_place(db_session, "B")
    morning = _picked_place(db_session, MONDAY_10AM)
    afternoon = _picked_place(db_session, MONDAY_10AM + timedelta(hours=4))
    assert morning != afternoon


def test_pick_records_how_it_was_selected(db_session: Session) -> None:
    for index in range(4):
        _add_place(db_session, f"Café {index}")
    for place in db_session.scalars(select(Place)).all():
        db_session.add(History(place_id=place.id, activity_score=37, confidence=0.8))
    db_session.commit()

    record = _pick(db_session, MONDAY_10AM)

    assert record is not None
    assert (record.slot, record.attempt, record.strategy) == ("morning", 1, "uniform")
    assert record.selection_probability == 0.25
    assert record.activity_score == 37
    assert record.outcome is None


def test_database_rejects_two_picks_for_the_same_slot(db_session: Session) -> None:
    place = _add_place(db_session, "A")
    _add_past_pick(db_session, place, MONDAY_10AM, None)
    with pytest.raises(IntegrityError):
        _add_past_pick(db_session, place, MONDAY_10AM, None)


def test_concurrent_request_returns_the_pick_that_won(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    winner = _add_place(db_session, "Winner")
    loser = _add_place(db_session, "Loser")

    def choose_after_rival(*args: object, **kwargs: object) -> tuple[Place, str, float]:
        _add_past_pick(db_session, winner, MONDAY_10AM, None)
        return loser, "uniform", 0.5

    monkeypatch.setattr(services, "_choose_place", choose_after_rival)
    assert _picked_place(db_session, MONDAY_10AM) == winner.id


# --- rules ----------------------------------------------------------------


def test_never_picks_a_museum_at_night(db_session: Session) -> None:
    _add_place(db_session, "Museo", category="museum")
    night = MONDAY_10AM.replace(hour=20)
    assert _pick(db_session, night) is None

    cafe = _add_place(db_session, "Café")
    assert _picked_place(db_session, night) == cafe.id


def test_distance_filter_applies_only_with_a_location(db_session: Session) -> None:
    far = _add_place(db_session, "Far", latitude=4.8)  # ~22 km away
    assert _pick(db_session, MONDAY_10AM, origin=(4.6, -74.0)) is None
    assert _picked_place(db_session, MONDAY_10AM) == far.id


@pytest.mark.parametrize(
    ("outcome", "days_ago", "is_available"),
    [
        (None, 6, False),
        (None, 8, True),
        ("another", 6, False),
        ("another", 8, True),
        ("going", 6, False),
        ("liked", 29, False),
        ("liked", 31, True),
        ("disliked", 31, False),
    ],
)
def test_repetition_rules(
    db_session: Session, outcome: str | None, days_ago: int, is_available: bool
) -> None:
    seen = _add_place(db_session, "Seen")
    _add_past_pick(db_session, seen, MONDAY_10AM - timedelta(days=days_ago), outcome)
    _add_place(db_session, "New")

    record = _pick(db_session, MONDAY_10AM)
    assert record is not None
    # With both places available each one has probability 1/2; otherwise 1.
    assert record.selection_probability == (0.5 if is_available else 1.0)


def test_falls_back_to_the_least_recently_shown(db_session: Session) -> None:
    recent = _add_place(db_session, "Recent")
    oldest = _add_place(db_session, "Oldest")
    _add_past_pick(db_session, recent, MONDAY_10AM - timedelta(days=1), None)
    _add_past_pick(db_session, oldest, MONDAY_10AM - timedelta(days=3), None)

    record = _pick(db_session, MONDAY_10AM)
    assert record is not None
    assert (record.place_id, record.strategy) == (oldest.id, "least_recent")


def test_disliked_place_never_returns_even_as_fallback(db_session: Session) -> None:
    place = _add_place(db_session, "Bad")
    _add_past_pick(db_session, place, MONDAY_10AM - timedelta(days=400), "disliked")
    assert _pick(db_session, MONDAY_10AM) is None


def test_skips_places_usually_busy_at_this_hour(db_session: Session) -> None:
    busy = _add_place(db_session, "Busy")
    calm = _add_place(db_session, "Calm")
    _add_weekly_activity(db_session, busy, 90)
    _add_weekly_activity(db_session, calm, 20)

    record = _pick(db_session, MONDAY_10AM)
    assert record is not None
    assert (record.place_id, record.selection_probability) == (calm.id, 1.0)


@pytest.mark.parametrize(("weeks", "traffic"), [(1, 80.0), (2, None)])
def test_busy_rule_needs_enough_history_with_traffic(
    db_session: Session, weeks: int, traffic: float | None
) -> None:
    """Without traffic every place looks busy on a sunny day, so it is no proof."""
    place = _add_place(db_session, "Maybe busy")
    _add_place(db_session, "Unknown")
    _add_weekly_activity(db_session, place, 90, weeks=weeks, traffic=traffic)

    record = _pick(db_session, MONDAY_10AM)
    assert record is not None
    assert record.selection_probability == 0.5


def test_no_pick_when_every_place_is_busy(db_session: Session) -> None:
    for name in ("Busy A", "Busy B"):
        _add_weekly_activity(db_session, _add_place(db_session, name), 90)
    assert _pick(db_session, MONDAY_10AM) is None


def test_relaxing_the_cooldown_still_skips_busy_places(db_session: Session) -> None:
    busy = _add_place(db_session, "Busy")
    calm = _add_place(db_session, "Calm")
    _add_weekly_activity(db_session, busy, 90)
    _add_past_pick(db_session, busy, MONDAY_10AM - timedelta(days=3), None)
    _add_past_pick(db_session, calm, MONDAY_10AM - timedelta(days=1), None)
    assert _picked_place(db_session, MONDAY_10AM) == calm.id


def test_new_location_replaces_a_pick_that_is_too_far(db_session: Session) -> None:
    far = _add_place(db_session, "Far", latitude=4.8)
    assert _picked_place(db_session, MONDAY_10AM) == far.id
    near = _add_place(db_session, "Near")

    record = _pick(db_session, MONDAY_10AM, origin=(4.6, -74.0))
    assert record is not None
    assert (record.place_id, record.attempt) == (near.id, 2)
    # Asking again without a location keeps the replacement.
    assert _picked_place(db_session, MONDAY_10AM) == near.id


def test_new_location_keeps_a_pick_that_is_close_enough(db_session: Session) -> None:
    _add_place(db_session, "A")
    _add_place(db_session, "B")
    first = _pick(db_session, MONDAY_10AM)
    again = _pick(db_session, MONDAY_10AM, origin=(4.61, -74.0))
    assert first is not None and again is not None
    assert again.id == first.id


def test_new_location_does_not_replace_an_accepted_pick(db_session: Session) -> None:
    far = _add_place(db_session, "Far", latitude=4.8)
    record = _pick(db_session, MONDAY_10AM)
    assert record is not None
    services.record_outcome(db_session, record, "going", now=MONDAY_10AM)
    _add_place(db_session, "Near")

    again = _pick(db_session, MONDAY_10AM, origin=(4.6, -74.0))
    assert again is not None
    assert again.place_id == far.id


# --- outcomes -------------------------------------------------------------


def test_another_replaces_the_pick_and_is_safe_to_retry(db_session: Session) -> None:
    for name in ("A", "B", "C"):
        _add_place(db_session, name)
    first = _pick(db_session, MONDAY_10AM)
    assert first is not None

    services.record_outcome(db_session, first, "another", now=MONDAY_10AM)
    second = _pick(db_session, MONDAY_10AM)
    services.record_outcome(db_session, first, "another", now=MONDAY_10AM)
    third = _pick(db_session, MONDAY_10AM)

    assert second is not None and third is not None
    assert second.place_id != first.place_id
    assert second.attempt == 2
    assert third.id == second.id


def test_another_with_a_single_place_does_not_repeat_it(db_session: Session) -> None:
    _add_place(db_session, "Only")
    first = _pick(db_session, MONDAY_10AM)
    assert first is not None
    services.record_outcome(db_session, first, "another", now=MONDAY_10AM)
    assert _pick(db_session, MONDAY_10AM) is None


def test_visit_replaces_going_but_not_the_other_way(db_session: Session) -> None:
    _add_place(db_session, "A")
    record = _pick(db_session, MONDAY_10AM)
    assert record is not None

    assert services.record_outcome(db_session, record, "going", now=MONDAY_10AM) is True
    assert services.record_outcome(db_session, record, "liked", now=MONDAY_10AM) is True
    assert services.record_outcome(db_session, record, "going", now=MONDAY_10AM) is False
    assert record.outcome == "liked"


# --- endpoints ------------------------------------------------------------


def test_pick_endpoint_returns_everything_a_widget_needs(
    client: TestClient, db_session: Session
) -> None:
    place = _add_place(db_session, "Café")
    db_session.add(History(place_id=place.id, activity_score=37, confidence=0.8))
    db_session.commit()

    response = client.get("/discover/pick")
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Café"
    assert body["activity_score"] == 37
    assert body["maps_url"].startswith("https://")
    assert body["outcome"] is None
    # Both dates carry an offset, whatever the database returns.
    assert datetime.fromisoformat(body["data_at"]).tzinfo is not None
    assert datetime.fromisoformat(body["expires_at"]) > datetime.now(UTC)
    assert client.get("/discover/pick").json() == body


def test_pick_endpoint_without_candidates_is_404(client: TestClient) -> None:
    assert client.get("/discover/pick").status_code == 404


@pytest.mark.parametrize("params", [{"lat": 4.6}, {"lon": -74.0}, {"lat": 95, "lon": -74.0}])
def test_pick_endpoint_rejects_an_invalid_location(
    client: TestClient, params: dict[str, float]
) -> None:
    assert client.get("/discover/pick", params=params).status_code == 422


def test_outcome_endpoint_another_returns_the_next_pick(
    client: TestClient, db_session: Session
) -> None:
    _add_place(db_session, "A")
    _add_place(db_session, "B")
    first = client.get("/discover/pick").json()

    url = f"/recommendations/{first['recommendation_id']}/outcome"
    response = client.post(url, json={"outcome": "another"})
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "another"
    assert body["next"]["id"] != first["id"]
    assert client.get("/discover/pick").json() == body["next"]


def test_outcome_endpoint_validates_input(client: TestClient, db_session: Session) -> None:
    _add_place(db_session, "A")
    pick = client.get("/discover/pick").json()
    url = f"/recommendations/{pick['recommendation_id']}/outcome"

    assert client.post(url, json={"outcome": "meh"}).status_code == 422
    unknown = client.post("/recommendations/999/outcome", json={"outcome": "liked"})
    assert unknown.status_code == 404

    liked = client.post(url, json={"outcome": "liked"})
    assert liked.json() == {
        "recommendation_id": pick["recommendation_id"],
        "outcome": "liked",
        "next": None,
    }
    assert client.post(url, json={"outcome": "going"}).status_code == 409


def test_deleting_a_place_removes_its_recommendations(
    client: TestClient, db_session: Session
) -> None:
    _add_place(db_session, "A")
    pick = client.get("/discover/pick").json()
    assert client.delete(f"/places/{pick['id']}").status_code == 204
    assert db_session.scalar(select(func.count()).select_from(Recommendation)) == 0
