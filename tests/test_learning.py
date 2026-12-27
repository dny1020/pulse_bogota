"""Tests for the learned draw: Thompson sampling by category, control and stats."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import engine, services
from app.database import Place, Recommendation

BOGOTA = ZoneInfo("America/Bogota")
MONDAY_10AM = datetime(2026, 6, 15, 10, tzinfo=BOGOTA)


def _add_places(db: Session, category: str, count: int) -> list[Place]:
    places = [
        Place(name=f"{category} {index}", category=category, latitude=4.6, longitude=-74.0)
        for index in range(count)
    ]
    db.add_all(places)
    db.commit()
    return places


def _add_answers(
    db: Session, place: Place, outcome: str | None, count: int, strategy: str = "uniform"
) -> None:
    """Old answers (over a year ago), so that no cooldown is involved."""
    first_attempt = len(db.query(Recommendation).all()) + 1
    shown_at = (MONDAY_10AM - timedelta(days=400)).astimezone(UTC)
    for offset in range(count):
        db.add(
            Recommendation(
                place_id=place.id,
                slot="morning",
                slot_start=shown_at,
                attempt=first_attempt + offset,
                strategy=strategy,
                selection_probability=0.5,
                outcome=outcome,
                outcome_at=shown_at if outcome else None,
                created_at=shown_at,
            )
        )
    db.commit()


def _draw_many(db: Session, places: list[Place], draws: int) -> list[tuple[Place, str, float]]:
    results = [services._choose_place(db, places, MONDAY_10AM) for _ in range(draws)]
    return [result for result in results if result is not None]


@pytest.fixture(autouse=True)
def fixed_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "_rng", random.Random(7))


# --- beliefs (pure) -------------------------------------------------------


def _mean(belief: tuple[float, float]) -> float:
    alpha, beta = belief
    return alpha / (alpha + beta)


def test_beliefs_follow_the_answers() -> None:
    answers = [("cafe", "liked")] * 5 + [("museum", "disliked")] * 5
    beliefs = engine.category_beliefs(answers, {"cafe", "museum"})
    assert _mean(beliefs["cafe"]) > 0.7
    assert _mean(beliefs["museum"]) < 0.3


def test_visits_weigh_more_than_weak_signals() -> None:
    categories = {"cafe", "park"}
    liked = engine.category_beliefs([("cafe", "liked")], categories)
    going = engine.category_beliefs([("cafe", "going")], categories)
    another = engine.category_beliefs([("cafe", "another")], categories)
    disliked = engine.category_beliefs([("cafe", "disliked")], categories)
    means = [_mean(beliefs["cafe"]) for beliefs in (liked, going, another, disliked)]
    assert means == sorted(means, reverse=True)
    assert len(set(means)) == 4


def test_unknown_category_starts_at_the_overall_average() -> None:
    mostly_liked = engine.category_beliefs([("cafe", "liked")] * 20, {"cafe", "park"})
    mostly_disliked = engine.category_beliefs([("cafe", "disliked")] * 20, {"cafe", "park"})
    assert _mean(mostly_liked["park"]) > 0.5 > _mean(mostly_disliked["park"])


def test_chances_add_up_and_favour_the_liked_category() -> None:
    beliefs = {"cafe": (9.0, 1.0), "museum": (1.0, 9.0), "park": (2.0, 2.0)}
    chances = engine.category_chances(beliefs, random.Random(1))
    assert sum(chances.values()) == pytest.approx(1.0)
    assert chances["cafe"] > chances["park"] > chances["museum"]


def test_learns_simulated_tastes_without_abandoning_variety() -> None:
    """Checks the implementation; it says nothing about real tastes."""
    rng = random.Random(3)
    tastes = {"cafe": 0.9, "park": 0.5, "museum": 0.1}
    answers: list[tuple[str, str]] = []
    chosen: list[str] = []
    for _ in range(300):
        if rng.random() < engine.CONTROL_SHARE:
            category = rng.choice(sorted(tastes))
        else:
            category = engine.sample_category(engine.category_beliefs(answers, set(tastes)), rng)
        chosen.append(category)
        answers.append((category, "liked" if rng.random() < tastes[category] else "disliked"))

    late = chosen[150:]
    assert late.count("cafe") / len(late) > 0.6
    assert set(late) == set(tastes)


# --- choosing a place -----------------------------------------------------


def test_stays_uniform_below_the_minimum_of_answers(db_session: Session) -> None:
    cafes = _add_places(db_session, "cafe", 2)
    museums = _add_places(db_session, "museum", 2)
    _add_answers(db_session, cafes[0], "liked", 29)
    _add_answers(db_session, cafes[0], None, 10)  # unanswered picks do not count

    draws = _draw_many(db_session, cafes + museums, 20)
    assert {(strategy, probability) for _, strategy, probability in draws} == {("uniform", 0.25)}


def test_learned_draw_favours_the_liked_category(db_session: Session) -> None:
    cafes = _add_places(db_session, "cafe", 2)
    museums = _add_places(db_session, "museum", 6)
    _add_answers(db_session, cafes[0], "liked", 15)
    _add_answers(db_session, museums[0], "going", 1)
    _add_answers(db_session, museums[0], "another", 14)

    draws = _draw_many(db_session, cafes + museums, 200)
    strategies = [strategy for _, strategy, _ in draws]
    assert set(strategies) == {"thompson", "control"}
    assert 0.1 < strategies.count("control") / len(draws) < 0.3

    learned = [place.category for place, strategy, _ in draws if strategy == "thompson"]
    assert learned.count("cafe") / len(learned) > 0.8


def test_selection_probability_matches_how_often_places_are_chosen(db_session: Session) -> None:
    cafes = _add_places(db_session, "cafe", 1)
    parks = _add_places(db_session, "park", 3)
    _add_answers(db_session, cafes[0], "liked", 20)
    _add_answers(db_session, parks[0], "liked", 8)
    _add_answers(db_session, parks[0], "another", 12)

    draws = _draw_many(db_session, cafes + parks, 500)
    cafe_probabilities = [p for place, _, p in draws if place.category == "cafe"]
    observed = len(cafe_probabilities) / len(draws)
    assert sum(cafe_probabilities) / len(cafe_probabilities) == pytest.approx(observed, abs=0.05)


def test_learned_draw_still_obeys_the_rules(db_session: Session) -> None:
    cafes = _add_places(db_session, "cafe", 1)
    museums = _add_places(db_session, "museum", 1)
    _add_answers(db_session, cafes[0], "liked", 40)
    _add_answers(db_session, cafes[0], "disliked", 1)  # never again

    draws = _draw_many(db_session, cafes + museums, 20)
    assert {place.id for place, _, _ in draws} == {museums[0].id}


# --- stats ----------------------------------------------------------------


def test_stats_compare_learning_with_control(client: TestClient, db_session: Session) -> None:
    cafe = _add_places(db_session, "cafe", 1)[0]
    _add_answers(db_session, cafe, "liked", 3, strategy="thompson")
    _add_answers(db_session, cafe, "disliked", 1, strategy="thompson")
    _add_answers(db_session, cafe, "another", 2, strategy="control")
    _add_answers(db_session, cafe, None, 2, strategy="control")

    response = client.get("/recommendations/stats")
    assert response.status_code == 200
    assert response.json() == {
        "answers": 6,
        "answers_needed": 30,
        "learning_active": False,
        "categories_last_30_days": 0,
        "strategies": [
            {
                "strategy": "control",
                "shown": 4,
                "answered": 2,
                "another": 2,
                "visited": 0,
                "liked": 0,
                "hit_rate": None,
            },
            {
                "strategy": "thompson",
                "shown": 4,
                "answered": 4,
                "another": 0,
                "visited": 4,
                "liked": 3,
                "hit_rate": 0.75,
            },
        ],
    }


def test_stats_count_recent_categories(client: TestClient, db_session: Session) -> None:
    _add_places(db_session, "cafe", 1)
    assert client.get("/discover/pick").status_code == 200
    assert client.get("/recommendations/stats").json()["categories_last_30_days"] == 1
