"""Tests for the TransMilenio bus collector (offline, with built feeds)."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from google.transit import gtfs_realtime_pb2

from app import collectors
from app.collectors import BusPosition, bus_movements
from app.database import Place


class _FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


def _place(latitude: float = 4.6) -> Place:
    return Place(id=1, name="Test", category="park", latitude=latitude, longitude=-74.07)


def _feed(buses: dict[str, tuple[float, float]], feed_age: float = 0) -> bytes:
    """Build a feed from ``{bus id: (latitude, age in seconds)}``."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(time.time() - feed_age)
    for bus_id, (latitude, age) in buses.items():
        entity = feed.entity.add()
        entity.id = bus_id
        entity.vehicle.vehicle.id = bus_id
        entity.vehicle.position.latitude = latitude
        entity.vehicle.position.longitude = -74.07
        entity.vehicle.timestamp = int(time.time() - age)
    return feed.SerializeToString()


def _serve(monkeypatch: pytest.MonkeyPatch, *feeds: bytes) -> None:
    """Answer each download with the next feed, without waiting between them."""
    pending = iter(feeds)
    monkeypatch.setattr(collectors.httpx, "get", lambda *a, **k: _FakeResponse(next(pending)))
    monkeypatch.setattr(collectors, "_BUS_SAMPLE_GAP_SECONDS", 0)


def test_bus_movements_computes_speed() -> None:
    before = {"a": BusPosition(4.600, -74.07, 1000)}
    after = {"a": BusPosition(4.601, -74.07, 1060)}
    [movement] = bus_movements(before, after)
    # 0.001 degrees of latitude is ~111 m; in 60 s that is ~6.7 km/h.
    assert movement.speed_kmh == pytest.approx(6.67, abs=0.01)


def test_bus_movements_skips_unusable_buses() -> None:
    before = {
        "not_updated": BusPosition(4.6, -74.07, 1000),
        "gps_jump": BusPosition(4.6, -74.07, 1000),
        "gone": BusPosition(4.6, -74.07, 1000),
    }
    after = {
        "not_updated": BusPosition(4.6, -74.07, 1000),
        "gps_jump": BusPosition(4.7, -74.07, 1060),
        "new": BusPosition(4.6, -74.07, 1060),
    }
    assert bus_movements(before, after) == []


def test_sample_then_fetch_counts_only_nearby_buses(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        _feed({"stopped": (4.600, 60), "moving": (4.600, 60), "far": (4.65, 60)}),
        _feed({"stopped": (4.600, 0), "moving": (4.602, 0), "far": (4.65, 0)}),
    )
    assert collectors.sample_buses() == 3
    reading = collectors.fetch_buses(_place())
    assert reading is not None
    assert reading.bus_count == 2
    # Median of a stopped bus and one at ~13.3 km/h.
    assert reading.speed_kmh == pytest.approx(6.67, abs=0.3)


def test_no_bus_nearby_is_zero_not_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _feed({"a": (4.6, 60)}), _feed({"a": (4.6, 0)}))
    collectors.sample_buses()
    reading = collectors.fetch_buses(_place(latitude=4.7))
    assert reading == collectors.BusReading(bus_count=0, speed_kmh=None)


@pytest.mark.parametrize("buses", [{}, {"ghost": (4.6, 3600)}])
def test_live_feed_without_active_buses_is_zero(
    monkeypatch: pytest.MonkeyPatch, buses: dict[str, tuple[float, float]]
) -> None:
    _serve(monkeypatch, _feed(buses))
    assert collectors.sample_buses() == 0
    assert collectors.fetch_buses(_place()) == collectors.BusReading(bus_count=0, speed_kmh=None)


def test_frozen_or_broken_feed_drops_the_previous_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    good = (_feed({"a": (4.6, 60)}), _feed({"a": (4.6, 0)}))
    frozen = _feed({"a": (4.6, 30)})
    outdated = _feed({}, feed_age=3600)
    for bad in ((frozen, frozen), (outdated,), (b"<html>maintenance</html>",)):
        _serve(monkeypatch, *good)
        assert collectors.sample_buses() == 1
        _serve(monkeypatch, *bad)
        assert collectors.sample_buses() is None
        assert collectors.fetch_buses(_place()) is None


def test_network_error_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise collectors.httpx.HTTPError("network down")

    monkeypatch.setattr(collectors.httpx, "get", boom)
    assert collectors.sample_buses() is None


def test_expired_sample_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _feed({"a": (4.6, 60)}), _feed({"a": (4.6, 0)}))
    collectors.sample_buses()
    monkeypatch.setattr(collectors, "_BUS_SAMPLE_MAX_AGE", timedelta(seconds=-1))
    assert collectors.fetch_buses(_place()) is None
