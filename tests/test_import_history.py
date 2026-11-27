import csv
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from import_history import _sane_numbers, import_history, reconcile  # noqa: E402

from src.db import PLACEHOLDER_JID, PLACEHOLDER_SOURCE, Beer, Database, Member  # noqa: E402
from src.importer import parse_export  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def _write_mapping(path: Path, names: list[str]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(["nom_export", "jid"])
        for name in names:
            writer.writerow([name, f"{name.lower().replace(' ', '-')}@s.whatsapp.net"])


def _import(tmp_path, export_text, authors):
    export = tmp_path / "export.txt"
    export.write_text(export_text, encoding="utf-8")
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, authors)
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    return {r["number"] for r in db.conn.execute("SELECT number FROM beers").fetchall()}


def test_photo_without_caption_completed_by_next_message(tmp_path):
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Tomas: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:00:05] Tomas: <attached: b.jpg>\n"
        "[1/1/26, 10:00:10] Tomas: 2\n",
        ["Tomas"],
    )
    assert numbers == {1, 2}


def test_number_announced_before_the_photo_arrives(tmp_path):
    # Cas réel vu deux fois dans l'export ("284", "409") : le numéro est
    # envoyé en texte, la photo (sans légende) suit quelques secondes après.
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Coucs: 1 <attached: a.jpg>\n"
        "[1/1/26, 13:19:19] Coucs: 2\n"
        "[1/1/26, 13:19:38] Coucs: <attached: b.jpg>\n",
        ["Coucs"],
    )
    assert numbers == {1, 2}


def test_two_uncaptioned_photos_resolved_by_one_message_listing_both_numbers(tmp_path):
    # Cas réel : deux photos sans légende, un autre auteur interpelle entre
    # les deux ("les numéros"), puis "563,564" résout les deux d'un coup.
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Ines: 1 <attached: a.jpg>\n"
        "[1/1/26, 22:39:46] Ines: <attached: b.jpg>\n"
        "[1/1/26, 22:39:48] Ines: <attached: c.jpg>\n"
        "[1/1/26, 22:40:49] Zav: les numeros\n"
        "[1/1/26, 22:41:31] Ines: 2,3\n",
        ["Ines", "Zav"],
    )
    assert numbers == {1, 2, 3}


def test_number_paired_with_a_video_attachment_still_counts(tmp_path):
    # Cas réel ("76") : légende envoyée en texte, suivie d'une vidéo (pas
    # une photo) la même seconde. Compté quand même, sur demande explicite.
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Toma: 1 <attached: a.jpg>\n"
        "[1/1/26, 04:21:57] Toma: 2\n"
        "[1/1/26, 04:21:57] Toma: <attached: v-VIDEO-x.mp4>\n",
        ["Toma"],
    )
    assert numbers == {1, 2}


def test_irrelevant_chat_between_photo_and_followup_does_not_block_reconciliation(tmp_path):
    # Cas réel ("260") : une photo sans légende, un "video omitted" sans
    # rapport s'intercale, puis le vrai numéro arrive.
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Manon: 1 <attached: a.jpg>\n"
        "[1/1/26, 21:39:09] Manon: <attached: b.jpg>\n"
        "[1/1/26, 21:39:10] Manon: video omitted\n"
        "[1/1/26, 21:39:13] Manon: 2\n",
        ["Manon"],
    )
    assert numbers == {1, 2}


def test_wrong_caption_treated_as_typo_when_number_already_taken(tmp_path):
    # Cas réel ("21 »" pour "210") : ce qui rend "21" suspect, ce n'est pas
    # qu'il "ne suit pas" un compteur (les trous sont permis, §6.4) — c'est
    # que 21 a déjà été posté ailleurs. On le simule en le pré-important.
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Alix: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:00:05] Alix: 21 <attached: b.jpg>\n"
        "[1/1/26, 10:00:16] Alix: 2*\n",
        encoding="utf-8",
    )
    entries = parse_export(export)

    resolved, corrected, unresolved = reconcile(entries, already_used={21})

    resolved_numbers = {n for _, _, nums in resolved for n in nums}
    assert resolved_numbers == {1, 2}  # "21" corrigé en "2", jamais réinséré comme doublon
    assert corrected == 1


def test_followup_outside_window_is_not_merged(tmp_path):
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Alix: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:00:05] Alix: <attached: b.jpg>\n"
        "[1/1/26, 10:20:00] Alix: 2\n",  # 20 min plus tard : hors fenêtre
        ["Alix"],
    )
    assert numbers == {1}  # la photo sans légende reste non comptée


def test_reconcile_resolves_665_and_667_from_the_real_shaped_fixture():
    entries = parse_export(FIXTURES / "sample_empty_message.txt")
    resolved, corrected, unresolved = reconcile(entries)

    resolved_numbers = {n for _, _, nums in resolved for n in nums}
    assert 665 in resolved_numbers
    assert 667 in resolved_numbers
    assert corrected >= 1


def test_reconcile_accepts_a_gap_in_the_sequence_without_reconciliation(tmp_path):
    # §6.4 : les trous sont permis. Un numéro qui ne suit pas immédiatement
    # le précédent doit être accepté directement, pas mis en attente.
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Karl: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Karl: 5 <attached: b.jpg>\n",  # 2,3,4 manquent : trou toléré
        encoding="utf-8",
    )
    entries = parse_export(export)
    resolved, corrected, unresolved = reconcile(entries)

    resolved_numbers = {n for _, _, nums in resolved for n in nums}
    assert resolved_numbers == {1, 5}
    assert corrected == 0
    assert unresolved == 0


def test_sane_numbers_repairs_a_typo_inside_a_consecutive_run():
    # premier et dernier encadrent une suite de N : on réécrit la suite,
    # ce qui corrige la coquille du milieu.
    assert _sane_numbers((782, 7833, 784)) == (782, 783, 784)
    assert _sane_numbers((675, 667, 677)) == (675, 676, 677)
    # déjà consécutif : inchangé
    assert _sane_numbers((181, 182, 183)) == (181, 182, 183)
    # pas une suite propre : on ne garde que le premier
    assert _sane_numbers((10, 500)) == (10,)
    assert _sane_numbers((5,)) == (5,)


def test_non_consecutive_caption_does_not_inflate_the_max(tmp_path):
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Zav: 2-9002-4 <attached: b.jpg>\n",  # coquille pour 2-3-4
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Zav"])
    db_path = tmp_path / "beerbot.db"
    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    assert db.next_expected_number() == 5  # MAX == 4, pas 9002
    reals = {r["number"] for r in db.conn.execute(
        f"SELECT number FROM beers WHERE source <> '{PLACEHOLDER_SOURCE}'"
    )}
    assert reals == {1, 2, 3, 4}


def test_batch_multiplier_caption_attributes_the_whole_run(tmp_path):
    # Cas réel ("829 (x4)" de Karl) : une photo, quatre bières rattrapées,
    # la dernière numérotée 829 → 826..829 pour Karl, aucun trou « - ».
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Zav: 825 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Karl: 829 (x4) <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Zav", "Karl"])
    db_path = tmp_path / "beerbot.db"
    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    rows = db.conn.execute(
        "SELECT number, jid, source FROM beers WHERE number >= 825 ORDER BY number"
    ).fetchall()
    assert [r["number"] for r in rows] == [825, 826, 827, 828, 829]
    assert all(r["source"] != PLACEHOLDER_SOURCE for r in rows)  # aucun trou « - »
    karl = {r["number"] for r in rows if r["jid"] == "karl@s.whatsapp.net"}
    assert karl == {826, 827, 828, 829}


def test_gap_in_the_sequence_is_filled_with_a_placeholder_row(tmp_path):
    # 2, 3, 4 n'ont jamais été retrouvés mais 5 prouve que la séquence a
    # continué : la base doit compter 5 lignes, dont 3 « - ».
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Karl: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:05:00] Karl: 5 <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Karl"])
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    rows = db.conn.execute(
        "SELECT number, jid, source FROM beers ORDER BY number"
    ).fetchall()

    assert [r["number"] for r in rows] == [1, 2, 3, 4, 5]
    placeholders = [r for r in rows if r["source"] == PLACEHOLDER_SOURCE]
    assert [r["number"] for r in placeholders] == [2, 3, 4]
    assert all(r["jid"] == PLACEHOLDER_JID for r in placeholders)
    # id réaligné sur number : une vue triée par id montre les « - » en place
    id_rows = db.conn.execute("SELECT id, number FROM beers ORDER BY id").fetchall()
    assert [r["number"] for r in id_rows] == [1, 2, 3, 4, 5]
    assert all(r["id"] == r["number"] for r in id_rows)
    # le compteur de référence reste MAX(number), pas le nombre de lignes
    assert db.next_expected_number() == 6
    # horodatage hérité de la première bière réelle qui suit (le "5")
    ts = {r["number"]: r["posted_at"] for r in db.conn.execute(
        "SELECT number, posted_at FROM beers"
    ).fetchall()}
    assert ts[2] == ts[5] == ts[3] == ts[4]


def test_filled_gaps_are_excluded_from_the_leaderboard(tmp_path):
    from src.stats import leaderboard

    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Karl: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:05:00] Karl: 4 <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Karl"])
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    names = {row["name"] for row in leaderboard(db)}
    assert "-" not in names


def test_import_is_idempotent_on_gap_filling(tmp_path):
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Karl: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:05:00] Karl: 3 <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Karl"])
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))
    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    rows = db.conn.execute("SELECT number FROM beers ORDER BY number").fetchall()
    assert [r["number"] for r in rows] == [1, 2, 3]


def test_reconcile_accepts_a_multi_number_caption_even_with_a_gap_before_it(tmp_path):
    # Le cas réel exact qui a régressé : "181 , 182 , 183" arrive après un
    # trou (177 manquant, 178 jamais résolu) et doit quand même être compté.
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Hugo: 176 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Hugo: 178 <attached: b.jpg>\n"  # 177 manque : trou
        "[1/1/26, 10:02:00] Hugo: 181 , 182 , 183 <attached: c.jpg>\n",
        encoding="utf-8",
    )
    entries = parse_export(export)
    resolved, corrected, unresolved = reconcile(entries)

    resolved_numbers = {n for _, _, nums in resolved for n in nums}
    assert resolved_numbers == {176, 178, 181, 182, 183}
    assert corrected == 0


def test_une_liste_qui_encadre_ses_photos_les_attribue_toutes(tmp_path):
    """Cas réel du 09/09 (« 1091-1092 ») : une photo, le texte qui annonce
    les deux numéros, puis la seconde photo. Le second numéro tombait dans le
    vide et la bière devenait un « - »."""
    numbers = _import(
        tmp_path,
        "[9/9/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[9/9/26, 13:56:09] Zav: <attached: b.jpg>\n"
        "[9/9/26, 13:56:15] Zav: 2-3\n"
        "[9/9/26, 13:56:16] Zav: <attached: c.jpg>\n",
        ["Zav"],
    )
    assert numbers == {1, 2, 3}


def test_une_liste_encadrant_ses_photos_nen_perd_aucune_en_attribution(tmp_path):
    export = tmp_path / "export.txt"
    export.write_text(
        "[9/9/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[9/9/26, 13:56:09] Zav: <attached: b.jpg>\n"
        "[9/9/26, 13:56:15] Zav: 2-3\n"
        "[9/9/26, 13:56:16] Zav: <attached: c.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Zav"])
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    auteurs = {r["number"]: r["jid"] for r in db.conn.execute("SELECT number, jid FROM beers")}
    assert auteurs[2] == "zav@s.whatsapp.net"
    assert auteurs[3] == "zav@s.whatsapp.net"  # plus de « - » à la place
    assert PLACEHOLDER_JID not in auteurs.values()


def test_plus_de_numeros_que_de_photos_ne_gonfle_pas_le_compteur(tmp_path):
    """Sans photo derrière, le numéro en trop ne doit pas s'inventer une
    bière : il reste en attente et ressort comme un trou."""
    numbers = _import(
        tmp_path,
        "[9/9/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[9/9/26, 13:56:09] Zav: <attached: b.jpg>\n"
        "[9/9/26, 13:56:15] Zav: 2-3\n",
        ["Zav"],
    )
    assert numbers == {1, 2}


def test_reimport_ne_ressuscite_pas_les_membres_fusionnes(tmp_path):
    """Un réimport sur une base à jour ne doit rien recréer.

    Sinon les bouchons recollés à la main par `scripts/merge_members.py`
    réapparaissent à zéro bière et le rapprochement est à refaire.
    """
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Alix: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:05:00] Alix: 2 <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, [])  # aucun jid : Alix part en bouchon
    db_path = tmp_path / "beerbot.db"

    import_history(str(export), str(mapping), str(db_path))

    # Le bouchon est fusionné vers le vrai JID, comme le ferait merge_members.
    db = Database(str(db_path))
    db.save_member(Member(jid="336@s.whatsapp.net", push_name="Alix Peignon"))
    db.merge_member("alix@unmapped.local", "336@s.whatsapp.net")
    db.close()

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    assert db.get_member("alix@unmapped.local") is None
    assert {r["jid"] for r in db.conn.execute("SELECT DISTINCT jid FROM beers")} == {
        "336@s.whatsapp.net"
    }


def test_un_import_reprend_les_bieres_cachees_derriere_un_tiret(tmp_path):
    """Un « - » dit « cette bière existe, on ignore par qui ». L'export le
    sait : il doit pouvoir la lui reprendre. Sans ça, tout ce que le bot a
    manqué en direct — les bières d'admin, notamment — restait anonyme."""
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Arthur: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Arthur: 2 <attached: b.jpg>\n"
        "[1/1/26, 10:02:00] Arthur: 3 <attached: c.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Arthur"])
    db_path = tmp_path / "beerbot.db"

    # état de départ : le bot n'a vu que la 1 et la 3, la 2 est un « - »
    db = Database(str(db_path))
    db.save_member(Member(jid="arthur@s.whatsapp.net"))
    db.insert_beer(Beer(number=1, jid="arthur@s.whatsapp.net",
                        posted_at=datetime(2026, 1, 1), source="live"))
    db.insert_beer(Beer(number=3, jid="arthur@s.whatsapp.net",
                        posted_at=datetime(2026, 1, 1), source="live"))
    db.restore_sequence(datetime(2026, 1, 1))
    assert db.get_beer(2).jid == PLACEHOLDER_JID
    db.close()

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    assert db.get_beer(2).jid == "arthur@s.whatsapp.net"
    assert db.next_expected_number() == 4


def test_un_import_necrase_jamais_la_biere_de_quelquun(tmp_path):
    """Reprendre un « - », oui ; réattribuer la bière d'un autre, jamais."""
    export = tmp_path / "export.txt"
    export.write_text(
        "[1/1/26, 10:00:00] Arthur: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Arthur: 2 <attached: b.jpg>\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "membres.csv"
    _write_mapping(mapping, ["Arthur"])
    db_path = tmp_path / "beerbot.db"

    db = Database(str(db_path))
    db.save_member(Member(jid="quelquun@s.whatsapp.net"))
    db.insert_beer(Beer(number=2, jid="quelquun@s.whatsapp.net",
                        posted_at=datetime(2026, 1, 1), source="live"))
    db.close()

    import_history(str(export), str(mapping), str(db_path))

    db = Database(str(db_path))
    assert db.get_beer(2).jid == "quelquun@s.whatsapp.net"


def test_un_numero_aberrant_ne_fabrique_pas_un_desert_de_tirets(tmp_path):
    """Cas réel du 15/10 : deux messages annoncent 2787 et 2788 alors que le
    compteur en était à 2686. Sans plafond, l'import les acceptait et
    comblait les cinquante-deux numéros intermédiaires par des « - »."""
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Zav: 2 <attached: b.jpg>\n"
        "[1/1/26, 10:02:00] Zav: 500 <attached: c.jpg>\n"   # coquille
        "[1/1/26, 10:03:00] Zav: 3 <attached: d.jpg>\n",
        ["Zav"],
    )

    assert numbers == {1, 2, 3}  # ni 500, ni les 497 « - » derrière lui


def test_un_trou_plausible_reste_accepte(tmp_path):
    """Le plafond ne doit pas tuer le rattrapage légitime : un saut court
    reste un trou, pas une coquille."""
    numbers = _import(
        tmp_path,
        "[1/1/26, 10:00:00] Zav: 1 <attached: a.jpg>\n"
        "[1/1/26, 10:01:00] Zav: 6 <attached: b.jpg>\n",   # 5 d'écart
        ["Zav"],
    )

    assert 6 in numbers
