"""Tests for the noise map lookup: parsing, filling and invalidation (offline)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import collectors, services
from app.collectors import OsmPlace
from app.database import Place
from app.schemas import PlaceUpdate


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


def _place(name: str = "Test", noise_db: float | None = None) -> Place:
    return Place(name=name, category="park", latitude=4.6, longitude=-74.07, noise_db=noise_db)


def _bands(*bands: tuple[str, str]) -> dict:
    return {"features": [{"attributes": {"db_lo": low, "db_hi": high}} for low, high in bands]}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_bands(("60", "65")), 62.5),
        (_bands(("0", "35")), 35.0),
        (_bands(("80", "150")), 80.0),
        # The lowest band is ignored next to louder ones.
        (_bands(("0", "35"), ("60", "65"), ("65", "70"), ("70", "75")), 67.5),
        ({"features": []}, None),
        ({"error": {"code": 400}}, None),
    ],
)
def test_fetch_noise_parses_bands(
    monkeypatch: pytest.MonkeyPatch, payload: dict, expected: float | None
) -> None:
    monkeypatch.setattr(collectors.httpx, "get", lambda *a, **k: _FakeResponse(payload))
    assert collectors.fetch_noise(_place()) == expected


def test_fetch_noise_degrades_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise collectors.httpx.HTTPError("network down")

    monkeypatch.setattr(collectors.httpx, "get", boom)
    assert collectors.fetch_noise(_place()) is None


def test_fill_only_looks_up_missing_places(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    known, missing, unmapped = _place("known", 50.0), _place("missing"), _place("unmapped")
    db_session.add_all([known, missing, unmapped])
    db_session.commit()
    asked: list[str] = []

    def fake_noise(place: Place) -> float | None:
        asked.append(place.name)
        return 62.5 if place.name == "missing" else None

    monkeypatch.setattr(collectors, "fetch_noise", fake_noise)
    assert services.fill_missing_noise(db_session) == 1
    assert sorted(asked) == ["missing", "unmapped"]
    assert (known.noise_db, missing.noise_db, unmapped.noise_db) == (50.0, 62.5, None)


def test_only_moving_a_place_clears_its_noise(db_session: Session) -> None:
    place = _place(noise_db=50.0)
    db_session.add(place)
    db_session.commit()
    services.update_place(db_session, place, PlaceUpdate(name="Otro", latitude=4.6))
    assert place.noise_db == 50.0
    services.update_place(db_session, place, PlaceUpdate(latitude=4.7))
    assert place.noise_db is None


def test_osm_import_clears_noise_when_location_changes(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = _place("Parque", noise_db=50.0)
    db_session.add(place)
    db_session.commit()

    def candidate(latitude: float) -> OsmPlace:
        return OsmPlace("node/1", "Parque", "park", latitude, -74.07)

    monkeypatch.setattr(collectors, "fetch_osm_places", lambda limit: [candidate(4.6)])
    services.import_osm_places(db_session)
    assert place.noise_db == 50.0
    monkeypatch.setattr(collectors, "fetch_osm_places", lambda limit: [candidate(4.7)])
    services.import_osm_places(db_session)
    assert place.noise_db is None


def test_quieter_place_ranks_first_in_discover(client: TestClient, db_session: Session) -> None:
    db_session.add_all([_place("ruidoso", 80.0), _place("silencioso", 35.0)])
    db_session.commit()
    recs = client.get("/discover/hidden").json()["recommendations"]
    assert [rec["name"] for rec in recs] == ["silencioso", "ruidoso"]
    noise = {place["name"]: place["noise_db"] for place in client.get("/places").json()}
    assert noise == {"silencioso": 35.0, "ruidoso": 80.0}
