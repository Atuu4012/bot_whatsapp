import logging
from datetime import datetime, timedelta

import pytest

from src.db import Database, Member
from src.moderation import (
    REASONS,
    build_warning_dm,
    count_infraction,
    moderate,
    record_skipped_numbers,
)
from tests.fakes import FakeGateway

GROUP = "group@g.us"
NOW = datetime(2026, 1, 1, 12)
ALICE = "a@s.whatsapp.net"


@pytest.fixture
def db():
    return Database(":memory:")


def test_first_infraction_stays_silent(db):
    gw = FakeGateway()

    moderate(db, gw, ALICE, "WRONG_NUMBER", "650", NOW, dry_run=False)

    assert gw.dms == []
    infractions = db.infractions_for(ALICE)
    assert len(infractions) == 1
    assert infractions[0]["action"] == "recorded"
    assert db.get_member(ALICE).infraction_count == 1


def test_second_infraction_sends_the_only_dm(db):
    gw = FakeGateway()
    moderate(db, gw, ALICE, "WRONG_NUMBER", "650", NOW, dry_run=False, send_warnings=True)

    moderate(
        db, gw, ALICE, "NO_CAPTION", None, NOW + timedelta(minutes=1),
        dry_run=False, send_warnings=True,
    )

    assert len(gw.dms) == 1
    assert gw.dms[0][0] == ALICE
    assert "il faut le numéro avec" in gw.dms[0][1]
    assert db.infractions_for(ALICE)[1]["action"] == "warned"


def test_third_infraction_says_nothing_more(db):
    """Répéter le même DM à quelqu'un qui n'en tient pas compte, c'est du
    harcèlement : le bot ne le dit qu'une fois."""
    gw = FakeGateway()
    for i in range(4):
        moderate(
            db, gw, ALICE, "NOT_AN_IMAGE", "coucou", NOW + timedelta(minutes=i),
            dry_run=False, send_warnings=True,
        )

    assert len(gw.dms) == 1
    assert db.get_member(ALICE).infraction_count == 4
    assert [r["action"] for r in db.infractions_for(ALICE)] == [
        "recorded", "warned", "recorded", "recorded",
    ]


def test_la_passerelle_ne_sait_plus_retirer_personne_du_groupe():
    """La garantie la plus solide n'est pas « le bot n'expulse pas », c'est
    « le bot ne sait pas expulser » : aucune méthode ne l'expose."""
    import src.gateway as gateway

    interdits = {"remove_participant", "add_participant", "revoke_invite_link"}
    assert interdits.isdisjoint(dir(gateway.NeonizeGateway))
    assert interdits.isdisjoint(dir(gateway.WhatsAppGateway))


def test_repeter_les_infractions_ne_declenche_jamais_rien_de_plus(db):
    gw = FakeGateway()

    for i in range(5):
        moderate(
            db, gw, ALICE, "WRONG_NUMBER", "650", NOW + timedelta(minutes=i),
            dry_run=False, send_warnings=True,
        )

    assert len(gw.dms) == 1
    assert db.get_member(ALICE).infraction_count == 5


def test_warning_rank_is_configurable(db):
    gw = FakeGateway()

    moderate(
        db, gw, ALICE, "NO_CAPTION", None, NOW, dry_run=False,
        warning_rank=1, send_warnings=True,
    )

    assert len(gw.dms) == 1


def test_avertissements_desactives_par_defaut(db):
    gw = FakeGateway()

    for i in range(3):
        moderate(
            db, gw, ALICE, "NOT_AN_IMAGE", None, NOW + timedelta(minutes=i),
            dry_run=False,
        )

    assert gw.dms == []
    assert [row["action"] for row in db.infractions_for(ALICE)] == [
        "recorded", "recorded", "recorded",
    ]


def test_prescription_resets_the_counter_after_90_days():
    member = Member(jid=ALICE, infraction_count=2, last_infraction_at=datetime(2026, 1, 1))

    count_infraction(member, datetime(2026, 1, 1) + timedelta(days=91))

    assert member.infraction_count == 1  # remis à zéro puis incrémenté


def test_prescription_not_triggered_before_90_days():
    member = Member(jid=ALICE, infraction_count=2, last_infraction_at=datetime(2026, 1, 1))

    count_infraction(member, datetime(2026, 1, 1) + timedelta(days=89))

    assert member.infraction_count == 3


def test_moderate_dry_run_touches_nothing_real(db):
    gw = FakeGateway()

    moderate(db, gw, ALICE, "NO_CAPTION", None, NOW, dry_run=True, send_warnings=True)
    moderate(
        db, gw, ALICE, "NO_CAPTION", None, NOW + timedelta(minutes=1),
        dry_run=True, send_warnings=True,
    )

    assert gw.dms == []
    assert [r["action"] for r in db.infractions_for(ALICE)] == ["dry_run", "dry_run"]
    assert db.get_member(ALICE).infraction_count == 2


def test_dry_run_journalise_le_texte_exact_du_dm(db, caplog):
    """Avant d'activer, on doit pouvoir relire ce qui partirait vraiment."""
    gw = FakeGateway()
    moderate(db, gw, ALICE, "NO_CAPTION", None, NOW, dry_run=True)

    with caplog.at_level(logging.INFO, logger="src.moderation"):
        moderate(
            db, gw, ALICE, "NO_CAPTION", None, NOW + timedelta(minutes=1),
            dry_run=True, send_warnings=True,
        )

    assert gw.dms == []
    assert "NON envoyé" in caplog.text
    assert "il faut le numéro avec" in caplog.text  # le corps de l'avertissement
    assert "une photo de ta bière" in caplog.text


def test_le_numero_saute_est_journalise_sans_etre_envoye(db, caplog):
    gw = FakeGateway()

    with caplog.at_level(logging.INFO, logger="src.moderation"):
        record_skipped_numbers(db, ALICE, [7], "8", NOW, dry_run=False)

    assert gw.dms == []
    assert "numéro sauté par" in caplog.text
    assert "aucun message envoyé" in caplog.text


def test_un_numero_saute_ne_cree_meme_pas_de_membre(db):
    """Rien n'est reproché, rien n'est envoyé : il n'y a aucun compteur à
    ouvrir pour quelqu'un qui a simplement sauté un cran."""
    record_skipped_numbers(db, ALICE, [7], "8", NOW, dry_run=False)

    assert db.get_member(ALICE) is None


def test_un_numero_saute_ne_touche_jamais_la_table_des_infractions(db):
    """Ranger un avis parmi les infractions se lisait « il a reçu un DM dès
    sa première infraction » alors qu'il n'en avait aucune."""
    gw = FakeGateway()

    record_skipped_numbers(db, ALICE, [7], "8", NOW, dry_run=False)

    assert db.infractions_for(ALICE) == []
    (avis,) = db.notices_for(ALICE)
    assert avis["kind"] == "SKIPPED_NUMBER"
    assert avis["action"] == "recorded"
    assert avis["raw_content"] == "8"


def test_infractions_et_avis_ne_se_melangent_pas(db):
    gw = FakeGateway()

    record_skipped_numbers(db, ALICE, [7], "8", NOW, dry_run=False)
    moderate(db, gw, ALICE, "NO_CAPTION", None, NOW, dry_run=False, send_warnings=True)
    moderate(
        db, gw, ALICE, "NO_CAPTION", None, NOW,
        dry_run=False, send_warnings=True,
    )
    assert len(gw.dms) == 1  # un seul message en tout : celui du rang 2

    assert [r["action"] for r in db.infractions_for(ALICE)] == ["recorded", "warned"]
    assert len(db.notices_for(ALICE)) == 1
    # Le numéro sauté n'a pas fait avancer le compteur d'un cran.
    assert db.get_member(ALICE).infraction_count == 2


@pytest.mark.parametrize("reason", list(REASONS))
def test_aucun_dm_ne_double_sa_ponctuation(reason):
    """Les motifs finissent déjà par « ! » ou « . »."""
    texte = build_warning_dm(reason)

    assert " !." not in texte
    assert ".." not in texte


@pytest.mark.parametrize("reason", list(REASONS))
def test_aucun_dm_ne_menace_dexpulsion(reason):
    """La règle a changé : plus personne n'est retiré du groupe, et aucun
    texte ne doit laisser croire le contraire."""
    texte = build_warning_dm(reason)

    assert "retiré du groupe" not in texte
    assert "réintégré" not in texte
