from datetime import datetime

import pytest

from src.db import Database, Member, Beer
from src.milestones import build_celebration_message, check_and_celebrate, is_milestone
from tests.fakes import FakeGateway


@pytest.mark.parametrize(
    "n,expected",
    [
        (1000, True),
        (2500, True),
        (500, True),  # ROUND_EVERY
        (1500, True),  # ROUND_EVERY
        (999, False),
        (1001, False),
    ],
)
def test_is_milestone(n, expected):
    assert is_milestone(n) is expected


@pytest.fixture
def db():
    database = Database(":memory:")
    database.save_member(Member(jid="a@s.whatsapp.net", push_name="Arthur"))
    return database


def test_milestone_posts_once(db):
    gw = FakeGateway()
    now = datetime(2026, 1, 1)

    posted = check_and_celebrate(1000, "a@s.whatsapp.net", db, gw, "group", now)

    assert posted is True
    assert len(gw.group_msgs) == 1
    assert "1000" in gw.group_msgs[0]


def test_non_milestone_does_not_post(db):
    gw = FakeGateway()
    posted = check_and_celebrate(1001, "a@s.whatsapp.net", db, gw, "group", datetime(2026, 1, 1))

    assert posted is False
    assert gw.group_msgs == []


def test_milestone_not_repeated_after_restart(db):
    """Simule un redémarrage : milestones_hit doit empêcher le doublon."""
    gw1 = FakeGateway()
    check_and_celebrate(1000, "a@s.whatsapp.net", db, gw1, "group", datetime(2026, 1, 1))

    # Nouveau gateway = comme si le process avait redémarré, mais la même db.
    gw2 = FakeGateway()
    posted_again = check_and_celebrate(1000, "a@s.whatsapp.net", db, gw2, "group", datetime(2026, 1, 2))

    assert posted_again is False
    assert gw2.group_msgs == []


def test_celebration_message_includes_leaderboard(db):
    db.insert_beer(Beer(number=1, jid="a@s.whatsapp.net", posted_at=datetime(2026, 1, 1), source="live"))
    gw = FakeGateway()

    check_and_celebrate(1000, "a@s.whatsapp.net", db, gw, "group", datetime(2026, 1, 1))

    assert "Arthur" in gw.group_msgs[0]


def test_milestone_silencieux_en_dry_run(db):
    """Mode observation (§8.4) : le bot ne parle pas dans le groupe."""
    gw = FakeGateway()
    now = datetime(2026, 1, 1)

    posted = check_and_celebrate(1000, "a@s.whatsapp.net", db, gw, "group", now, dry_run=True)

    assert posted is False
    assert gw.group_msgs == []
    # Le palier n'est pas marqué comme fêté : il ne l'a pas été.
    assert db.milestone_hit(1000) is False


def _peuple(db, combien, bieres_par_personne=1):
    from src.db import Beer, Member
    numero = 1
    for i in range(combien):
        jid = f"p{i:03d}@s.whatsapp.net"
        db.save_member(Member(jid=jid, push_name=f"Buveur {i:03d}"))
        for _ in range(bieres_par_personne):
            db.insert_beer(
                Beer(number=numero, jid=jid, posted_at=datetime(2026, 1, 1), source="live")
            )
            numero += 1


def test_un_palier_de_mille_deroule_tout_le_monde(db):
    """« Pour les paliers de 1000 je veux le classement complet » : les
    buveurs discrets y figurent aussi, pas seulement les dix premiers."""
    _peuple(db, 25)

    message = build_celebration_message(1000, "p000@s.whatsapp.net", db)

    assert "Classement complet, 25 buveurs" in message
    assert "25. Buveur 024 (1)" in message
    assert "1. Buveur 000 (1)" in message


def test_un_palier_de_cinq_cents_garde_le_top_dix(db):
    """Les 500 intermédiaires reviennent trop souvent pour un pavé complet."""
    _peuple(db, 25)

    message = build_celebration_message(1500, "p000@s.whatsapp.net", db)

    assert "Top 10 des plus gros buveurs" in message
    assert "10. " in message
    assert "11. " not in message


def test_le_classement_compte_toutes_les_bieres_de_la_personne(db):
    """« le nombre total bu par personne depuis qu'ils sont sur le groupe »."""
    from src.db import Beer, Member
    db.save_member(Member(jid="gros@s.whatsapp.net", push_name="Gros"))
    db.save_member(Member(jid="petit@s.whatsapp.net", push_name="Petit"))
    for n in range(1, 8):
        db.insert_beer(Beer(number=n, jid="gros@s.whatsapp.net",
                            posted_at=datetime(2026, 1, 1), source="import"))
    db.insert_beer(Beer(number=8, jid="petit@s.whatsapp.net",
                        posted_at=datetime(2026, 1, 1), source="live"))

    message = build_celebration_message(1000, "petit@s.whatsapp.net", db)

    assert "1. Gros (7)" in message   # l'historique importé compte
    assert "2. Petit (1)" in message
