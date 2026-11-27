import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from merge_members import (  # noqa: E402
    IDENTIQUE,
    PREFIXE,
    TRONCATURE,
    cible,
    fusionne,
    groupes,
    parente,
)

from src.db import Beer, Database, Member  # noqa: E402


@pytest.fixture
def db():
    return Database(":memory:")


def peuple(db, *membres):
    """(jid, nom, nombre de bières) -> membre en base, avec ses bières."""
    numero = 1
    for jid, nom, total in membres:
        db.save_member(Member(jid=jid, display_name=nom))
        for _ in range(total):
            db.insert_beer(
                Beer(number=numero, jid=jid, posted_at=datetime(2026, 1, 1), source="live")
            )
            numero += 1


def test_parente_reconnait_les_noms_identiques():
    assert parente("karl", "karl") == IDENTIQUE
    # normalise_name gomme le « ~ » et les accents en amont
    assert parente("hugzzz", "hugzzz") == IDENTIQUE


def test_parente_reconnait_un_prenom_qui_ouvre_un_nom_complet():
    assert parente("alix", "alix peignon") == PREFIXE
    assert parente("manon menard", "manon") == PREFIXE


def test_parente_signale_les_troncatures_comme_moins_sures():
    assert parente("zav", "zavani arthur") == TRONCATURE
    assert parente("isi", "isidore") == TRONCATURE


def test_parente_ignore_les_debuts_trop_courts_ou_etrangers():
    assert parente("al", "alix") is None  # deux lettres ne prouvent rien
    assert parente("quentin", "victoire") is None
    # « paul pit » ouvre bien « paul pitiot », mais pas « paulette »
    assert parente("paul pit", "paulette") is None


def test_groupes_ferme_par_transitivite(db):
    """« Manon Menard » et « Manon VB » ne se ressemblent pas, mais tous deux
    prolongent « Manon » : les trois doivent finir dans la même grappe."""
    peuple(
        db,
        ("33670908897@s.whatsapp.net", "Manon", 4),
        ("manon-vb@unmapped.local", "Manon VB Spar & Baguette", 16),
        ("manon-menard@unmapped.local", "Manon Menard", 0),
    )

    (niveau, groupe), = groupes(db)

    assert niveau == PREFIXE
    assert {c.jid for c in groupe} == {
        "33670908897@s.whatsapp.net",
        "manon-vb@unmapped.local",
        "manon-menard@unmapped.local",
    }


def test_une_grappe_prend_le_niveau_de_son_maillon_le_plus_faible(db):
    peuple(
        db,
        ("33600000001@s.whatsapp.net", "Isidore", 5),
        ("isidore@unmapped.local", "Isidore", 3),
        ("isi@unmapped.local", "isi", 0),
    )

    (niveau, groupe), = groupes(db)

    assert niveau == TRONCATURE  # « isi » tire toute la grappe vers le doute
    assert len(groupe) == 3


def test_le_vrai_jid_garde_tout_meme_avec_moins_de_bieres(db):
    """Un bouchon d'import ne recevra plus jamais de bière : c'est le JID
    WhatsApp qui doit survivre, même s'il pèse moins lourd."""
    peuple(
        db,
        ("alix@unmapped.local", "Alix", 79),
        ("33695628824@s.whatsapp.net", "Alix Peignon", 10),
    )

    (_, groupe), = groupes(db)

    assert cible(groupe).jid == "33695628824@s.whatsapp.net"


def test_deux_bouchons_fusionnent_vers_le_plus_fourni(db):
    peuple(
        db,
        ("isidore@unmapped.local", "Isidore", 5),
        ("isi@unmapped.local", "isi", 0),
    )

    (_, groupe), = groupes(db)

    assert cible(groupe).jid == "isidore@unmapped.local"


def test_fusionne_reporte_bieres_et_infractions(db):
    peuple(
        db,
        ("alix@unmapped.local", "Alix", 3),
        ("33695628824@s.whatsapp.net", "Alix Peignon", 1),
    )
    db.insert_infraction("alix@unmapped.local", "NO_CAPTION", None, "recorded", datetime(2026, 1, 1))

    fusionne(db, ["alix@unmapped.local"], "33695628824@s.whatsapp.net")

    assert db.get_member("alix@unmapped.local") is None
    assert len(db.infractions_for("33695628824@s.whatsapp.net")) == 1
    (ligne,) = [r for r in db.leaderboard() if r["jid"] == "33695628824@s.whatsapp.net"]
    assert ligne["total"] == 4


def test_fusionne_refuse_une_cible_inconnue(db, capsys):
    """Un JID mal recopié ne doit pas faire disparaître l'historique."""
    peuple(db, ("alix@unmapped.local", "Alix", 3))

    fusionne(db, ["alix@unmapped.local"], "336faute-de-frappe@s.whatsapp.net")

    assert db.get_member("alix@unmapped.local") is not None
    assert "inconnu en base" in capsys.readouterr().out


def test_aucune_grappe_quand_les_noms_sont_distincts(db):
    peuple(
        db,
        ("33600000001@s.whatsapp.net", "Quentin", 4),
        ("33600000002@s.whatsapp.net", "Victoire Cassan", 4),
    )

    assert groupes(db) == []
