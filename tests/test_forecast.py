"""Tests for activity forecasting: pure engine, service and endpoint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import joblib
import pytest
from fastapi.testclient import TestClient
from sklearn.ensemble import HistGradientBoostingRegressor
from sqlalchemy.orm import Session

from app import engine, services
from app.core import get_settings
from app.database import History, Place
from app.services import train_model

BOGOTA = ZoneInfo("America/Bogota")


def _make_place(db: Session) -> Place:
    place = Place(name="Café", category="cafe", latitude=4.6, longitude=-74.0)
    db.add(place)
    db.commit()
    db.refresh(place)
    return place


def _add_history(db: Session, place_id: int, points: list[tuple[datetime, int]]) -> None:
    for moment, score in points:
        db.add(History(place_id=place_id, activity_score=score, confidence=0.5, created_at=moment))
    db.commit()


# --- pure engine ----------------------------------------------------------


def test_baseline_profile_averages_same_cell() -> None:
    base = datetime(2026, 7, 6, 8, 0)
    rows = [(base, 40), (base + timedelta(days=7), 60)]  # same hour & weekday
    profile = engine.baseline_profile(rows)
    assert list(profile.values()) == [(50.0, 2)]


def test_predict_baseline_cell_then_average_then_neutral() -> None:
    base = datetime(2026, 7, 6, 8, 0)
    profile = engine.baseline_profile([(base, 40)])

    assert engine.predict_baseline(profile, 30.0, base) == (40, 0.25)
    # empty cell -> place average with a low fixed confidence
    assert engine.predict_baseline(profile, 30.0, base.replace(hour=9)) == (30, 0.2)
    # no history at all -> neutral 50, zero confidence
    assert engine.predict_baseline({}, None, base) == (50, 0.0)


def test_feature_row_flags_colombian_holiday() -> None:
    holiday = datetime(2026, 7, 20, 10, 0)  # Independence Day
    assert engine.is_colombian_holiday(holiday) is True
    row = engine.build_feature_row(target=holiday, latitude=4.6, longitude=-74.0, recent_mean=50.0)
    assert len(row) == len(engine.FEATURE_NAMES)
    assert row[3] == 1.0  # is_holiday


def test_feature_row_imputes_missing_raw_signals() -> None:
    target = datetime(2026, 7, 6, 8, 0)
    row = engine.build_feature_row(target=target, latitude=4.6, longitude=-74.0, recent_mean=50.0)
    # Missing raw signals get neutral values: Bogotá temp, dry, free flow, no events.
    assert row[-4:] == [15.0, 0.0, 1.0, 0.0]

    row = engine.build_feature_row(
        target=target,
        latitude=4.6,
        longitude=-74.0,
        recent_mean=50.0,
        temperature_c=22.0,
        precipitation_mm=3.5,
        speed_ratio=0.4,
        event_count=2,
    )
    assert row[-4:] == [22.0, 3.5, 0.4, 2.0]


def test_speed_ratio_from_handles_missing_speeds() -> None:
    assert engine.speed_ratio_from(30.0, 60.0) == 0.5
    assert engine.speed_ratio_from(None, 60.0) is None
    assert engine.speed_ratio_from(30.0, None) is None
    assert engine.speed_ratio_from(30.0, 0.0) is None


# --- service --------------------------------------------------------------


def test_forecast_returns_hourly_points_from_baseline(db_session: Session) -> None:
    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    _add_history(db_session, place.id, [(base + timedelta(hours=i), 40) for i in range(30)])

    response = services.forecast_place(db_session, place, hours=24)

    assert len(response.points) == 24
    assert all(point.model == "baseline" for point in response.points)
    assert all(0 <= point.score <= 100 for point in response.points)
    assert all(0.0 <= point.confidence <= 1.0 for point in response.points)


def test_forecast_peak_keeps_its_bogota_hour(db_session: Session) -> None:
    """History is stored in UTC, but an 18:00 Bogotá peak is forecast at 18:00."""
    place = _make_place(db_session)
    monday = datetime(2026, 6, 1, tzinfo=BOGOTA)
    week = [monday + timedelta(hours=i) for i in range(24 * 7)]
    _add_history(
        db_session,
        place.id,
        [(moment.astimezone(UTC), 90 if moment.hour == 18 else 10) for moment in week],
    )

    response = services.forecast_place(db_session, place, hours=24)
    assert [p.timestamp.hour for p in response.points if p.score == 90] == [18]
    assert services.best_time(db_session, place, hours=24).worst.timestamp.hour == 18


def test_forecast_peak_keeps_its_bogota_weekday(db_session: Session) -> None:
    """Sunday 20:00 in Bogotá is already Monday 01:00 in UTC."""
    place = _make_place(db_session)
    sunday_8pm = datetime(2026, 6, 7, 20, tzinfo=BOGOTA)
    _add_history(
        db_session,
        place.id,
        [
            (sunday_8pm.astimezone(UTC), 90),
            ((sunday_8pm - timedelta(days=3)).astimezone(UTC), 10),
        ],
    )

    response = services.forecast_place(db_session, place, hours=24 * 7)
    peaks = [p.timestamp for p in response.points if p.score == 90]
    assert [(peak.weekday(), peak.hour) for peak in peaks] == [(6, 20)]


def test_training_features_use_bogota_time(db_session: Session) -> None:
    """In UTC this row would be Monday 20 July 01:00: a weekday and a holiday."""
    place = _make_place(db_session)
    sunday_8pm = datetime(2026, 7, 19, 20, tzinfo=BOGOTA)
    _add_history(db_session, place.id, [(sunday_8pm.astimezone(UTC), 40)])

    moment, features, _ = services._build_training_samples(db_session)[0]
    assert (moment.hour, moment.weekday()) == (20, 6)
    # hour, day_of_week, is_weekend, is_holiday
    assert features[:4] == [20.0, 6.0, 1.0, 0.0]


def test_forecast_without_history_is_neutral(db_session: Session) -> None:
    place = _make_place(db_session)
    response = services.forecast_place(db_session, place, hours=3)
    assert len(response.points) == 3
    assert all(point.score == 50 and point.confidence == 0.0 for point in response.points)


def test_train_model_skips_without_enough_data(db_session: Session) -> None:
    result = train_model(db_session)
    assert result["trained"] is False
    assert result["reason"] == "insufficient_data"


def test_train_model_runs_with_enough_data(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("FORECAST_MIN_SAMPLES", "50")
    monkeypatch.setenv("FORECAST_MODEL_PATH", str(tmp_path / "model.joblib"))  # type: ignore[operator]
    get_settings.cache_clear()

    place = _make_place(db_session)
    base = datetime(2026, 1, 1, 0, tzinfo=UTC)
    _add_history(
        db_session, place.id, [(base + timedelta(hours=i), (i * 7) % 100) for i in range(120)]
    )

    result = train_model(db_session)
    assert result["rows"] == 120
    assert "trained" in result and "mae" in result


def _fit_dummy_model() -> HistGradientBoostingRegressor:
    """A model that depends only on the hour, so predictions must track it."""
    model = HistGradientBoostingRegressor(max_iter=10)
    features = [
        [float(h), 0.0, 0.0, 0.0, 4.6, -74.0, 50.0, 15.0, 0.0, 1.0, 0.0] for h in range(24)
    ] * 3
    targets = [h * 2 for h in range(24)] * 3
    model.fit(features, targets)
    return model


def test_forecast_uses_model_when_available(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    path = tmp_path / "model.joblib"  # type: ignore[operator]
    services._persist_model(_fit_dummy_model(), 5.0, str(path))

    monkeypatch.setenv("FORECAST_MODEL_PATH", str(path))
    monkeypatch.setenv("FORECAST_MIN_SAMPLES", "5")
    get_settings.cache_clear()

    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    _add_history(db_session, place.id, [(base + timedelta(hours=i), 40) for i in range(10)])

    response = services.forecast_place(db_session, place, hours=6)
    assert all(point.model == "gbm" for point in response.points)
    assert all(0 <= point.score <= 100 for point in response.points)


def test_feature_names_hold_nothing_unknowable_at_forecast_time() -> None:
    """Every feature must mean the same thing when fitting and when predicting.

    A short-horizon lag ("the score 15 minutes ago") does not: training reads it
    from the previous row, but a forecast only knows the score at request time
    and reuses it for every horizon. The model then echoes it and the forecast
    comes out flat, so the feature layout must stay free of one.
    """
    assert "last_activity" not in engine.FEATURE_NAMES
    assert "recent_mean" in engine.FEATURE_NAMES


def test_forecast_is_not_flat_when_the_model_tracks_the_hour(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """A forecast must have shape: the dummy model depends only on the hour."""
    path = tmp_path / "model.joblib"  # type: ignore[operator]
    services._persist_model(_fit_dummy_model(), 5.0, str(path))
    monkeypatch.setenv("FORECAST_MODEL_PATH", str(path))
    monkeypatch.setenv("FORECAST_MIN_SAMPLES", "5")
    get_settings.cache_clear()

    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    # A flat history: only the hour of the target may move the prediction.
    _add_history(db_session, place.id, [(base + timedelta(hours=i), 40) for i in range(10)])

    response = services.forecast_place(db_session, place, hours=12)
    scores = [point.score for point in response.points]
    assert len(set(scores)) > 1, f"forecast collapsed to a flat line: {scores}"


def test_stale_model_falls_back_to_baseline(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """A bundle trained on an older feature layout must be ignored, not crash."""
    path = tmp_path / "model.joblib"  # type: ignore[operator]
    # Old-format bundle: no feature_names (pre-versioning) -> stale.
    joblib.dump({"model": _fit_dummy_model(), "mae": 5.0, "timezone": "America/Bogota"}, path)

    monkeypatch.setenv("FORECAST_MODEL_PATH", str(path))
    monkeypatch.setenv("FORECAST_MIN_SAMPLES", "5")
    get_settings.cache_clear()

    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    _add_history(db_session, place.id, [(base + timedelta(hours=i), 40) for i in range(10)])

    response = services.forecast_place(db_session, place, hours=6)
    assert all(point.model == "baseline" for point in response.points)


def test_model_trained_on_utc_hours_falls_back_to_baseline(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """Same feature names, but no timezone mark: it learned UTC hours."""
    path = tmp_path / "model.joblib"  # type: ignore[operator]
    joblib.dump(
        {"model": _fit_dummy_model(), "mae": 5.0, "feature_names": engine.FEATURE_NAMES}, path
    )
    monkeypatch.setenv("FORECAST_MODEL_PATH", str(path))
    monkeypatch.setenv("FORECAST_MIN_SAMPLES", "5")
    get_settings.cache_clear()

    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    _add_history(db_session, place.id, [(base + timedelta(hours=i), 40) for i in range(10)])

    response = services.forecast_place(db_session, place, hours=6)
    assert all(point.model == "baseline" for point in response.points)

    # Retraining replaces the file with a bundle that is accepted again.
    services._persist_model(_fit_dummy_model(), 5.0, str(path))
    response = services.forecast_place(db_session, place, hours=6)
    assert all(point.model == "gbm" for point in response.points)


# --- endpoint -------------------------------------------------------------


def test_forecast_endpoint(client: TestClient, db_session: Session) -> None:
    place = _make_place(db_session)
    response = client.get(f"/forecast/{place.id}", params={"hours": 6})
    assert response.status_code == 200
    body = response.json()
    assert body["place_id"] == place.id
    assert len(body["points"]) == 6


def test_forecast_endpoint_unknown_place(client: TestClient) -> None:
    assert client.get("/forecast/999").status_code == 404


def test_best_time_endpoint(client: TestClient, db_session: Session) -> None:
    place = _make_place(db_session)
    base = datetime(2026, 6, 1, 8, tzinfo=UTC)
    points = [(base + timedelta(hours=i), (i * 10) % 100) for i in range(48)]
    _add_history(db_session, place.id, points)

    response = client.get(f"/forecast/{place.id}/best-time", params={"hours": 24})
    assert response.status_code == 200
    body = response.json()
    assert body["place_id"] == place.id
    assert body["best"]["score"] <= body["worst"]["score"]


def test_best_time_endpoint_unknown_place(client: TestClient) -> None:
    assert client.get("/forecast/999/best-time").status_code == 404
