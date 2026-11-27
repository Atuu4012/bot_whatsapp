from datetime import datetime

import pytest

from src.db import Beer, Database, Member
from src.stats import leaderboard, weekly_recap


@pytest.fixture
def db():
    database = Database(":memory:")
    database.save_member(Member(jid="a@s.whatsapp.net", push_name="Arthur"))
    database.save_member(Member(jid="b@s.whatsapp.net", push_name="Marie"))
    return database


def _post(db, jid, number, day=1):
    db.insert_beer(Beer(number=number, jid=jid, posted_at=datetime(2026, 1, day), source="live"))


def test_leaderboard_orders_by_total_desc(db):
    _post(db, "a@s.whatsapp.net", 1)
    _post(db, "a@s.whatsapp.net", 2)
    _post(db, "b@s.whatsapp.net", 3)

    rows = leaderboard(db)

    assert rows[0]["name"] == "Arthur"
    assert rows[0]["total"] == 2
    assert rows[1]["name"] == "Marie"
    assert rows[1]["total"] == 1


def test_weekly_recap_counts_only_since_given_date(db):
    _post(db, "a@s.whatsapp.net", 1, day=1)
    _post(db, "a@s.whatsapp.net", 2, day=10)

    recap = weekly_recap(db, since=datetime(2026, 1, 5))

    assert "1 bières" in recap
    assert "Arthur" in recap


def test_weekly_recap_ranks_on_the_week_not_on_all_time(db):
    """Marie a moins bu au total, mais c'est elle qui tient la semaine."""
    for number in range(1, 21):
        _post(db, "a@s.whatsapp.net", number, day=1)
    _post(db, "a@s.whatsapp.net", 21, day=10)
    for number in range(22, 26):
        _post(db, "b@s.whatsapp.net", number, day=10)

    recap = weekly_recap(db, since=datetime(2026, 1, 5))

    assert "Top de la semaine : Marie (4), Arthur (1)" in recap


def test_weekly_recap_without_a_single_beer(db):
    recap = weekly_recap(db, since=datetime(2026, 1, 5))

    assert "0 bières" in recap
    assert "personne" in recap


def test_leaderboard_since_ignores_older_beers(db):
    _post(db, "a@s.whatsapp.net", 1, day=1)
    _post(db, "b@s.whatsapp.net", 2, day=10)

    rows = leaderboard(db, since=datetime(2026, 1, 5))

    assert [(r["name"], r["total"]) for r in rows] == [("Marie", 1)]


def test_leaderboard_breaks_ties_on_the_name(db):
    """Deux ex aequo ne doivent pas permuter d'un message à l'autre."""
    _post(db, "a@s.whatsapp.net", 1)
    _post(db, "b@s.whatsapp.net", 2)

    assert [row["name"] for row in leaderboard(db)] == ["Arthur", "Marie"]
