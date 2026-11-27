from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from src.db import PLACEHOLDER_JID, Beer, Database, Member
from src.engine import Action, Engine
from src.gateway import IncomingMessage
from tests.fakes import FakeClock, FakeGateway

GROUP = "group@g.us"


def bad_msg(jid, message_id="m1", caption="coucou les amis"):
    """Message non conforme quel que soit le compteur : légende illisible."""
    return IncomingMessage(
        message_id=message_id, jid=jid, push_name="X", has_image=True,
        caption=caption, timestamp=datetime(2026, 1, 1),
    )


def msg(jid, number, message_id="m1", has_image=True, is_system=False, push_name="X"):
    return IncomingMessage(
        message_id=message_id,
        jid=jid,
        push_name=push_name,
        has_image=has_image,
        caption=str(number) if number is not None else None,
        timestamp=datetime(2026, 1, 1),
        is_system=is_system,
    )


@pytest.fixture
def engine():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)
    return eng, db, gw, clock


def test_accepts_first_correct_beer(engine):
    eng, db, gw, clock = engine

    result = eng.handle(msg("a@s.whatsapp.net", 1))

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 2


def test_evenement_vide_juste_apres_une_photo_acceptee_est_ignore(engine):
    eng, db, gw, clock = engine
    jid = "a@s.whatsapp.net"

    assert eng.handle(msg(jid, 1, message_id="photo")) == Action.ACCEPTED
    clock.advance(timedelta(seconds=2))
    echo = IncomingMessage(
        message_id="echo", jid=jid, push_name="X",
        has_image=False, caption=None, timestamp=clock.now(),
    )

    assert eng.handle(echo) == Action.IGNORED_DUPLICATE
    assert db.infractions_for(jid) == []
    assert gw.deleted == []


def test_evenement_vide_trop_tard_apres_une_photo_nest_pas_ignore(engine):
    eng, db, gw, clock = engine
    jid = "a@s.whatsapp.net"

    assert eng.handle(msg(jid, 1, message_id="photo")) == Action.ACCEPTED
    clock.advance(timedelta(seconds=6))
    echo = IncomingMessage(
        message_id="later", jid=jid, push_name="X",
        has_image=False, caption=None, timestamp=clock.now(),
    )

    assert eng.handle(echo) == Action.INFRACTION
    assert len(db.infractions_for(jid)) == 1


def test_wrong_number_awaits_a_correction_then_counts_an_infraction(engine):
    eng, db, gw, clock = engine

    result = eng.handle(bad_msg("a@s.whatsapp.net", message_id="m1"))
    assert result == Action.AWAITING_CAPTION
    assert db.infractions_for("a@s.whatsapp.net") == []

    clock.advance(timedelta(minutes=10))
    swept = eng.sweep_pending_captions(clock.now())

    assert swept == ["a@s.whatsapp.net"]
    assert len(db.infractions_for("a@s.whatsapp.net")) == 1


def test_wrong_number_photo_corrected_right_after_is_accepted(engine):
    # Reproduit un cas réel : légende tapée de travers ("21 »" au lieu de
    # "210"), corrigée par un message texte ("210*") quelques secondes après.
    eng, db, gw, clock = engine

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))  # compteur -> 2
    clock.advance(timedelta(seconds=5))
    result = eng.handle(bad_msg("a@s.whatsapp.net", message_id="m2"))  # légende illisible
    assert result == Action.AWAITING_CAPTION

    clock.advance(timedelta(seconds=5))
    correction = IncomingMessage(
        message_id="m3", jid="a@s.whatsapp.net", push_name="X",
        has_image=False, caption="2", timestamp=clock.now(),
    )
    result = eng.handle(correction)

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 3


def test_dry_run_sanctions_without_touching_the_group():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=True, clock=clock)

    result = eng.handle(bad_msg("a@s.whatsapp.net"))
    assert result == Action.AWAITING_CAPTION

    clock.advance(timedelta(minutes=10))
    eng.sweep_pending_captions(clock.now())

    assert gw.dms == []


def test_duplicate_message_id_counted_once(engine):
    eng, db, gw, clock = engine

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="dup"))
    result = eng.handle(msg("a@s.whatsapp.net", 1, message_id="dup"))

    assert result == Action.IGNORED_DUPLICATE
    assert db.next_expected_number() == 2  # une seule bière comptée


def test_collision_within_grace_period_is_ignored_not_sanctioned(engine):
    eng, db, gw, clock = engine

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))
    clock.advance(timedelta(seconds=10))
    # Quelqu'un d'autre republie le même numéro 1 juste après.
    result = eng.handle(msg("b@s.whatsapp.net", 1, message_id="m2"))

    assert result == Action.IGNORED_COLLISION


def test_un_numero_deja_pris_est_ignore_meme_hors_fenetre_de_collision(engine):
    """Passé le délai de collision, ce n'est plus une simultanéité — mais
    ça reste un numéro qui existe déjà. Rien à compter, rien à reprocher."""
    eng, db, gw, clock = engine

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))
    clock.advance(timedelta(seconds=200))
    result = eng.handle(msg("b@s.whatsapp.net", 1, message_id="m2"))

    assert result == Action.IGNORED_DUPLICATE
    assert db.get_beer(1).jid == "a@s.whatsapp.net"

    clock.advance(timedelta(minutes=10))
    eng.sweep_pending_captions(clock.now())
    assert db.infractions_for("b@s.whatsapp.net") == []


def test_system_message_ignored():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    result = eng.handle(msg("system", None, has_image=False, is_system=True))

    assert result == Action.IGNORED_SYSTEM


def test_bot_own_messages_ignored():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False,
        clock=FakeClock(datetime(2026, 1, 1)), bot_jid="bot@s.whatsapp.net",
    )

    result = eng.handle(msg("bot@s.whatsapp.net", 1))

    assert result == Action.IGNORED_BOT


def test_admin_is_never_sanctioned_and_no_infraction_is_logged():
    # Les admins ont le droit de parler librement : un message non conforme
    # de leur part n'est ni sanctionné ni même journalisé comme infraction.
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False,
        clock=FakeClock(datetime(2026, 1, 1)), admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    # Une photo garde sa fenêtre de correction, même pour un admin : c'est
    # elle qui permet au numéro envoyé après de la compléter.
    assert eng.handle(bad_msg("admin@s.whatsapp.net")) == Action.AWAITING_CAPTION
    # Mais le balayage ne lui compte rien, et un texte sans numéro non plus.
    eng.sweep_pending_captions(datetime(2026, 1, 1) + timedelta(hours=1))
    assert eng.handle(
        _text("admin@s.whatsapp.net", "coucou les amis", "t1", datetime(2026, 1, 1))
    ) == Action.ADMIN_EXEMPT

    assert gw.dms == []
    assert gw.deleted == []
    assert db.infractions_for("admin@s.whatsapp.net") == []


def test_admin_beer_photos_are_still_counted():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False,
        clock=FakeClock(datetime(2026, 1, 1)), admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    result = eng.handle(msg("admin@s.whatsapp.net", 1))

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 2


def test_revoked_message_is_ignored_not_sanctioned():
    # Quelqu'un poste un numéro en conflit, supprime son message : ce n'est
    # ni une bière ni une infraction, juste un message qui n'a plus lieu d'être.
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    revoked = IncomingMessage(
        message_id="m1", jid="a@s.whatsapp.net", push_name="X",
        has_image=False, caption=None, timestamp=datetime(2026, 1, 1), is_revoked=True,
    )
    result = eng.handle(revoked)

    assert result == Action.IGNORED_REVOKED
    assert gw.dms == []
    assert db.infractions_for("a@s.whatsapp.net") == []


def test_collision_then_delete_and_repost_with_correct_number_is_accepted():
    """Reproduit le scénario réel : A poste 1, B poste 1 en même temps
    (collision, ignorée), B supprime son message puis reposte 2 (correct)."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="a1"))
    clock.advance(timedelta(seconds=5))
    collision_result = eng.handle(msg("b@s.whatsapp.net", 1, message_id="b1"))
    assert collision_result == Action.IGNORED_COLLISION

    # B supprime son message "1" : événement de suppression, rien à faire.
    clock.advance(timedelta(seconds=2))
    revoke_result = eng.handle(IncomingMessage(
        message_id="b1", jid="b@s.whatsapp.net", push_name="B",
        has_image=False, caption=None, timestamp=clock.now(), is_revoked=True,
    ))
    assert revoke_result == Action.IGNORED_REVOKED

    # B reposte avec le bon numéro : accepté normalement.
    clock.advance(timedelta(seconds=3))
    repost_result = eng.handle(msg("b@s.whatsapp.net", 2, message_id="b2"))

    assert repost_result == Action.ACCEPTED
    assert db.next_expected_number() == 3


def test_multi_number_caption_inserts_one_beer_per_number():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    multi = IncomingMessage(
        message_id="m1", jid="a@s.whatsapp.net", push_name="Karl",
        has_image=True, caption="1 2 3", timestamp=datetime(2026, 1, 1),
    )
    result = eng.handle(multi)

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 4


def test_multi_number_caption_can_cross_a_milestone():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    for i in range(1, 499):
        eng.handle(msg("a@s.whatsapp.net", i, message_id=f"m{i}"))

    catch_up = IncomingMessage(
        message_id="catchup", jid="a@s.whatsapp.net", push_name="Karl",
        has_image=True, caption="499 500 501", timestamp=datetime(2026, 1, 1),
    )
    result = eng.handle(catch_up)

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 502
    assert len(gw.group_msgs) == 1
    assert "500" in gw.group_msgs[0]


def test_milestone_celebrated_on_acceptance():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    for i in range(1, 500):
        eng.handle(msg("a@s.whatsapp.net", i, message_id=f"m{i}"))

    assert gw.group_msgs == []
    eng.handle(msg("a@s.whatsapp.net", 500, message_id="m500"))
    assert len(gw.group_msgs) == 1
    assert "500" in gw.group_msgs[0]


def _photo_no_caption(jid, message_id, ts):
    return IncomingMessage(
        message_id=message_id, jid=jid, push_name="X",
        has_image=True, caption=None, timestamp=ts,
    )


def _text(jid, text, message_id, ts):
    return IncomingMessage(
        message_id=message_id, jid=jid, push_name="X",
        has_image=False, caption=text, timestamp=ts,
    )


def test_photo_without_caption_awaits_followup_instead_of_being_sanctioned():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    result = eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", datetime(2026, 1, 1)))

    assert result == Action.AWAITING_CAPTION
    assert db.infractions_for("a@s.whatsapp.net") == []


def test_number_sent_right_after_photo_completes_it():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", clock.now()))
    clock.advance(timedelta(seconds=20))
    result = eng.handle(_text("a@s.whatsapp.net", "1", "t1", clock.now()))

    assert result == Action.ACCEPTED
    assert db.next_expected_number() == 2
    # La bière est rattachée à la photo d'origine, pas au message texte.
    beer = db.last_beer()
    assert beer.message_id == "p1"


def test_followup_outside_grace_period_does_not_complete_and_photo_gets_swept():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock,
        caption_grace_period=timedelta(minutes=5),
    )

    eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", clock.now()))
    clock.advance(timedelta(minutes=10))

    # Trop tard : le sweep périodique sanctionne la photo laissée sans suite.
    swept = eng.sweep_pending_captions(clock.now())
    assert swept == ["a@s.whatsapp.net"]
    assert len(db.infractions_for("a@s.whatsapp.net")) == 1


def test_non_matching_followup_text_is_sanctioned_like_any_other_message():
    # Le suivi ne donne pas un blanc-seing : un texte qui ne complète pas la
    # photo en attente reste un message hors-sujet, sanctionné comme un
    # autre. La photo en attente est nettoyée dans la foulée (pas de double
    # sanction au prochain sweep).
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", clock.now()))
    clock.advance(timedelta(seconds=5))
    result = eng.handle(_text("a@s.whatsapp.net", "coucou les amis", "t1", clock.now()))

    assert result == Action.INFRACTION
    assert len(db.infractions_for("a@s.whatsapp.net")) == 1

    swept = eng.sweep_pending_captions(clock.now() + timedelta(hours=1))
    assert swept == []


def test_un_admin_qui_poste_la_photo_puis_le_numero_est_compte():
    """L'exemption disait « jamais en faute » ; elle voulait aussi dire
    « jamais compté ». Placée avant les rattrapages, elle empêchait la photo
    d'un admin et son numéro, envoyés en deux messages, de se retrouver."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12))
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock,
        admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    assert eng.handle(_photo_no_caption("admin@s.whatsapp.net", "p1", clock.now())) == Action.AWAITING_CAPTION
    clock.advance(timedelta(seconds=10))
    result = eng.handle(_text("admin@s.whatsapp.net", "1", "t1", clock.now()))

    assert result == Action.ACCEPTED
    assert db.get_beer(1).jid == "admin@s.whatsapp.net"
    assert db.get_beer(1).message_id == "p1"


def test_un_admin_qui_annonce_le_numero_puis_poste_la_photo_est_compte():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12))
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock,
        admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    assert eng.handle(_text("admin@s.whatsapp.net", "1", "t1", clock.now())) == Action.AWAITING_PHOTO
    clock.advance(timedelta(seconds=10))
    result = eng.handle(_photo_no_caption("admin@s.whatsapp.net", "p1", clock.now()))

    assert result == Action.ACCEPTED
    assert db.get_beer(1).jid == "admin@s.whatsapp.net"


def test_une_photo_dadmin_restee_sans_numero_ne_vaut_toujours_rien():
    """L'exemption tient toujours là où elle compte : au balayage."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12))
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock,
        admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    eng.handle(_photo_no_caption("admin@s.whatsapp.net", "p1", clock.now()))
    clock.advance(timedelta(hours=1))
    eng.sweep_pending_captions(clock.now())

    assert db.infractions_for("admin@s.whatsapp.net") == []
    assert gw.dms == []


def test_second_uncaptioned_photo_while_one_already_pending_is_sanctioned():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", clock.now()))
    clock.advance(timedelta(seconds=5))
    result = eng.handle(_photo_no_caption("a@s.whatsapp.net", "p2", clock.now()))

    assert result == Action.INFRACTION
    assert len(db.infractions_for("a@s.whatsapp.net")) == 1


def test_legende_corrigee_leve_la_photo_en_attente(engine):
    """Une édition arrive sous l'ID du message d'origine : la photo mise en
    attente n'est plus en faute et le balayage ne doit pas la sanctionner."""
    eng, db, gw, clock = engine

    photo = msg("a@s.whatsapp.net", None, message_id="M1")
    assert eng.handle(photo) == Action.AWAITING_CAPTION

    corrigee = msg("a@s.whatsapp.net", 1, message_id="M1")
    assert eng.handle(corrigee) == Action.ACCEPTED

    clock.advance(timedelta(minutes=10))
    assert eng.sweep_pending_captions(clock.now()) == []
    assert gw.dms == []


def test_numero_saute_est_accepte_comble_et_consigne(engine):
    """Un trou ne casse pas la chaîne : « - » à la place, bière comptée,
    et pas un mot à personne."""
    eng, db, gw, clock = engine

    result = eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))

    assert result == Action.ACCEPTED_WITH_GAP
    assert db.get_beer(1).jid == PLACEHOLDER_JID
    assert db.get_beer(2).jid == PLACEHOLDER_JID
    assert db.get_beer(3).jid == "a@s.whatsapp.net"
    assert db.next_expected_number() == 4

    clock.advance(timedelta(seconds=31))
    assert eng.sweep_pending_gaps(clock.now()) == ["m1"]
    assert gw.dms == []  # le seul DM du bot est celui du rang d'avertissement
    assert [r["kind"] for r in db.notices_for("a@s.whatsapp.net")] == ["SKIPPED_NUMBER"]


def test_correction_quand_personne_na_poste_apres(engine):
    """« la personne pourra changer si personne n'a envoyé de bière après »."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))

    result = eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    assert result == Action.CORRECTED
    assert db.get_beer(1).jid == "a@s.whatsapp.net"
    assert db.get_beer(2) is None  # le « - » de tête ne tient pas le compteur
    assert db.get_beer(3) is None
    assert db.next_expected_number() == 2


def test_correction_apres_dautres_bieres_decale_le_tiret(engine):
    """Le trou se déplace vers le numéro devenu manquant, et ceux qui ont
    posté entre-temps ne sont prévenus de rien : ce n'est pas leur faute."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))
    eng.handle(msg("b@s.whatsapp.net", 4, message_id="m2"))
    dms_avant = len(gw.dms)

    result = eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    assert result == Action.CORRECTED
    assert db.get_beer(1).jid == "a@s.whatsapp.net"
    assert db.get_beer(3).jid == PLACEHOLDER_JID  # le tiret a suivi
    assert db.get_beer(4).jid == "b@s.whatsapp.net"
    assert len(gw.dms) == dms_avant


def test_correction_refusee_si_la_place_est_prise(engine):
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))
    eng.handle(msg("b@s.whatsapp.net", 4, message_id="m2"))

    result = eng.handle(msg("a@s.whatsapp.net", 4, message_id="m1"))

    assert result == Action.IGNORED_DUPLICATE
    assert db.get_beer(4).jid == "b@s.whatsapp.net"
    assert db.get_beer(3).jid == "a@s.whatsapp.net"


def test_numero_saute_en_dry_run_ne_dit_rien():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=True, clock=FakeClock(datetime(2026, 1, 1)))

    assert eng.handle(msg("a@s.whatsapp.net", 3)) == Action.ACCEPTED_WITH_GAP

    eng.sweep_pending_gaps(datetime(2026, 1, 1, 1))
    assert gw.dms == []
    assert db.infractions_for("a@s.whatsapp.net") == []
    assert [row["action"] for row in db.notices_for("a@s.whatsapp.net")] == ["dry_run"]


def test_le_membre_adopte_son_historique_importe(engine):
    """Le JID réel remplace le bouchon de l'import dès le premier message."""
    eng, db, gw, clock = engine
    db.save_member(Member(jid="arthur-parizot@unmapped.local", display_name="Arthur Parizot"))
    db.insert_beer(
        Beer(number=1, jid="arthur-parizot@unmapped.local", posted_at=datetime(2026, 1, 1), source="import")
    )

    eng.handle(msg("33651422598@s.whatsapp.net", 2, message_id="m1", push_name="Arthur Parizot"))

    assert db.get_member("arthur-parizot@unmapped.local") is None
    assert db.get_beer(1).jid == "33651422598@s.whatsapp.net"
    assert db.get_beer(2).jid == "33651422598@s.whatsapp.net"


def test_numero_saute_envoye_apres_la_photo_est_traite_pareil(engine):
    """Photo sans légende, puis un numéro qui saute un cran : même règle."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", None, message_id="m1"))

    clock.advance(timedelta(seconds=5))
    suite = IncomingMessage(
        message_id="m2", jid="a@s.whatsapp.net", push_name="X",
        has_image=False, caption="3", timestamp=clock.now(),
    )
    result = eng.handle(suite)

    assert result == Action.ACCEPTED_WITH_GAP
    assert db.get_beer(3).jid == "a@s.whatsapp.net"
    assert db.get_beer(1).jid == PLACEHOLDER_JID

    clock.advance(timedelta(seconds=31))
    eng.sweep_pending_gaps(clock.now())
    assert gw.dms == []
    assert len(db.notices_for("a@s.whatsapp.net")) == 1


def test_corriger_dans_le_delai_evite_lavertissement(engine):
    """Se rendre compte de son saut tout seul ne vaut aucun message."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))

    clock.advance(timedelta(seconds=10))
    assert eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1")) == Action.CORRECTED

    clock.advance(timedelta(minutes=5))
    assert eng.sweep_pending_gaps(clock.now()) == []
    assert gw.dms == []
    assert db.infractions_for("a@s.whatsapp.net") == []


def test_le_releve_attend_le_delai_puis_ne_dit_rien(engine):
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 3, message_id="m1"))

    clock.advance(timedelta(seconds=29))
    assert eng.sweep_pending_gaps(clock.now()) == []
    assert db.notices_for("a@s.whatsapp.net") == []

    clock.advance(timedelta(seconds=2))
    assert eng.sweep_pending_gaps(clock.now()) == ["m1"]
    assert gw.dms == []
    # Ni faute, ni message : juste une trace pour la relecture du soir.
    assert db.infractions_for("a@s.whatsapp.net") == []
    assert [row["kind"] for row in db.notices_for("a@s.whatsapp.net")] == ["SKIPPED_NUMBER"]
    assert db.get_member("a@s.whatsapp.net").infraction_count == 0


def test_un_message_prive_nest_pas_juge(engine):
    """Le bot reçoit ses DM : les juger vaudrait une infraction, voire une
    suppression, pour ce que quelqu'un a écrit ailleurs."""
    eng, db, gw, clock = engine
    prive = replace(msg("a@s.whatsapp.net", None, message_id="dm1"), chat="a@s.whatsapp.net")

    assert eng.handle(prive) == Action.IGNORED_OTHER_CHAT
    assert eng.handle(replace(msg("a@s.whatsapp.net", 1, message_id="m1"), chat=GROUP)) == Action.ACCEPTED


def test_un_autre_groupe_est_ignore(engine):
    eng, db, gw, clock = engine
    ailleurs = replace(msg("a@s.whatsapp.net", 1, message_id="m1"), chat="999@g.us")

    assert eng.handle(ailleurs) == Action.IGNORED_OTHER_CHAT
    assert db.next_expected_number() == 1


def test_lhistorique_importe_na_pas_de_chat_et_reste_traite(engine):
    """`importer.to_message` ne renseigne pas le chat : il vient du groupe."""
    eng, db, gw, clock = engine

    assert eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1")).name == "ACCEPTED"


def test_le_plafond_de_comblement_suit_la_configuration():
    """« 47 » quand on attend « 13 » est une faute de frappe, pas un trou."""
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False,
        clock=FakeClock(datetime(2026, 1, 1)), max_gap=5,
    )

    assert eng.handle(msg("a@s.whatsapp.net", 4, message_id="m1")) == Action.ACCEPTED_WITH_GAP
    assert eng.handle(msg("a@s.whatsapp.net", 47, message_id="m2")) == Action.AWAITING_CAPTION


def test_une_photo_expiree_laisse_une_trace_dans_le_journal(caplog):
    """En observation, c'est la seule trace visible d'une infraction."""
    import logging as _logging

    eng, db, gw, clock = None, None, None, None
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=True, clock=clock)
    eng.handle(msg("a@s.whatsapp.net", None, message_id="m1"))

    clock.advance(timedelta(minutes=10))
    with caplog.at_level(_logging.INFO):
        eng.sweep_pending_captions(clock.now())

    assert "expirée" in caplog.text
    assert "infraction n°1" in caplog.text


# --- le numéro annoncé avant la photo (cas réel : le 986) -----------------


def test_number_sent_before_the_photo_is_accepted():
    """Vu en vrai le 05/09 : « 986 » en texte, puis la photo sans légende.
    Ça valait deux infractions et une bière perdue."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    assert eng.handle(_text("a@s.whatsapp.net", "1", "t1", clock.now())) == Action.AWAITING_PHOTO
    clock.advance(timedelta(seconds=20))
    result = eng.handle(_photo_no_caption("a@s.whatsapp.net", "p1", clock.now()))

    assert result == Action.ACCEPTED
    assert db.infractions_for("a@s.whatsapp.net") == []
    assert db.next_expected_number() == 2
    # La bière est rattachée à la photo, pas au texte : c'est sa légende qu'on
    # corrigera si besoin.
    assert db.last_beer().message_id == "p1"


def test_number_announced_ahead_of_the_counter_still_fills_the_gap():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    assert eng.handle(_text("b@s.whatsapp.net", "3", "t1", clock.now())) == Action.AWAITING_PHOTO
    result = eng.handle(_photo_no_caption("b@s.whatsapp.net", "p1", clock.now()))

    assert result == Action.ACCEPTED_WITH_GAP
    assert db.get_beer(2).jid == PLACEHOLDER_JID
    assert db.get_beer(3).jid == "b@s.whatsapp.net"


def test_announced_number_left_without_a_photo_becomes_an_infraction():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)
    eng.handle(_text("a@s.whatsapp.net", "1", "t1", clock.now()))

    clock.advance(timedelta(minutes=10))
    swept = eng.sweep_pending_numbers(clock.now())

    assert swept == ["a@s.whatsapp.net"]
    infractions = db.infractions_for("a@s.whatsapp.net")
    assert [r["reason"] for r in infractions] == ["NOT_AN_IMAGE"]
    # Un texte qui porte un numéro reste dans le fil, même sans photo.
    assert gw.deleted == []


def test_a_photo_with_its_own_caption_ignores_the_announced_number():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(_text("a@s.whatsapp.net", "1", "t1", clock.now()))
    assert eng.handle(msg("a@s.whatsapp.net", 1, message_id="p1")) == Action.ACCEPTED

    # L'annonce a été consommée : plus rien à faire expirer.
    assert eng.sweep_pending_numbers(clock.now() + timedelta(hours=1)) == []


def test_an_off_topic_text_is_never_taken_for_an_announced_number():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    result = eng.handle(_text("a@s.whatsapp.net", "coucou les amis", "t1", datetime(2026, 1, 1)))

    assert result == Action.INFRACTION


# --- la photo qui vient reboucher un « - » (cas réel : le 902) ------------


def test_photo_reposted_for_a_skipped_number_fills_the_placeholder():
    """Vu en vrai le 03/09 : 903 posté à la place de 902, le trou bouché par
    un « - », puis la photo du 902 repostée aussitôt — et sanctionnée."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)

    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))
    assert eng.handle(msg("b@s.whatsapp.net", 3, message_id="m2")) == Action.ACCEPTED_WITH_GAP
    assert db.get_beer(2).jid == PLACEHOLDER_JID

    result = eng.handle(msg("b@s.whatsapp.net", 2, message_id="m3"))

    assert result == Action.FILLED_PLACEHOLDER
    assert db.get_beer(2).jid == "b@s.whatsapp.net"
    assert db.get_beer(3).jid == "b@s.whatsapp.net"
    assert db.next_expected_number() == 4
    assert db.infractions_for("b@s.whatsapp.net") == []


def test_placeholder_can_be_filled_by_a_number_sent_after_the_photo():
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))
    eng.handle(msg("b@s.whatsapp.net", 3, message_id="m2"))

    assert eng.handle(_photo_no_caption("b@s.whatsapp.net", "p1", clock.now())) == Action.AWAITING_CAPTION
    result = eng.handle(_text("b@s.whatsapp.net", "2", "t1", clock.now()))

    assert result == Action.FILLED_PLACEHOLDER
    assert db.get_beer(2).message_id == "p1"


def test_a_number_already_taken_by_someone_is_not_a_placeholder():
    """Reboucher un trou, oui ; écraser la bière d'un autre, jamais."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock,
        grace_period=timedelta(seconds=1),
    )
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))
    eng.handle(msg("a@s.whatsapp.net", 2, message_id="m2"))
    clock.advance(timedelta(minutes=5))

    result = eng.handle(msg("b@s.whatsapp.net", 1, message_id="m3"))

    assert result == Action.IGNORED_DUPLICATE
    assert db.get_beer(1).jid == "a@s.whatsapp.net"


def test_une_biere_deja_importee_ne_vaut_pas_une_infraction_a_son_auteur():
    """Cas réel du 09/09 : un réimport enregistre 1097-1098 à 19h14, la photo
    qui les porte arrive au bot à 19h33, et son auteur écope d'un
    « mauvais numéro » pour une bière pourtant bien à lui."""
    db = Database(":memory:")
    gw = FakeGateway()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, 0))
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=clock)
    for number in (1, 2):
        db.save_member(Member(jid="davide@s.whatsapp.net"))
        db.insert_beer(
            Beer(number=number, jid="davide@s.whatsapp.net",
                 posted_at=clock.now(), source="import")
        )

    result = eng.handle(
        replace(msg("davide@s.whatsapp.net", None, message_id="p1"), caption="1-2")
    )

    assert result == Action.IGNORED_DUPLICATE
    assert db.infractions_for("davide@s.whatsapp.net") == []
    assert gw.dms == []


def test_un_texte_qui_nomme_des_bieres_existantes_nest_pas_une_infraction():
    """Même cas, côté texte : « 1091-1092 » quand 1091 est déjà en base."""
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))
    db.save_member(Member(jid="autre@s.whatsapp.net"))
    db.insert_beer(
        Beer(number=1, jid="autre@s.whatsapp.net", posted_at=datetime(2026, 1, 1), source="import")
    )

    result = eng.handle(_text("zav@s.whatsapp.net", "1-2", "t1", datetime(2026, 1, 1)))

    assert result == Action.IGNORED_DUPLICATE
    assert db.infractions_for("zav@s.whatsapp.net") == []
    assert gw.deleted == []  # il porte des numéros : il reste dans le fil


def test_un_numero_trop_en_avance_nest_pas_une_faute_mais_une_mise_en_attente(engine):
    """Une personne seule qui annonce 500 alors qu'on en est à 2 : c'est
    probablement une faute de frappe, mais ça ne vaut pas une infraction —
    et surtout ça ne recale rien."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    eng.handle(msg("b@s.whatsapp.net", 500, message_id="m2"))
    clock.advance(timedelta(minutes=10))
    eng.sweep_pending_captions(clock.now())

    assert db.infractions_for("b@s.whatsapp.net") == []
    assert db.next_expected_number() == 2  # le compteur n'a pas bougé


def test_trois_personnes_qui_contredisent_le_compteur_le_recalent(engine):
    """Cas réel du 08/10 : le bot décroche douze heures, le groupe continue,
    et chaque bière correcte lui vaut un « mauvais numéro ». Trois voix
    concordantes suffisent désormais à admettre que c'est lui le retardataire."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))  # compteur à 1

    assert eng.handle(msg("b@s.whatsapp.net", 50, message_id="m2")) == Action.AWAITING_CAPTION
    assert eng.handle(msg("c@s.whatsapp.net", 51, message_id="m3")) == Action.AWAITING_CAPTION
    result = eng.handle(msg("d@s.whatsapp.net", 52, message_id="m4"))

    assert result == Action.RESYNCED
    # Les trois numéros annoncés reviennent à leurs auteurs...
    assert db.get_beer(50).jid == "b@s.whatsapp.net"
    assert db.get_beer(51).jid == "c@s.whatsapp.net"
    assert db.get_beer(52).jid == "d@s.whatsapp.net"
    # ...et le trou que personne n'a revendiqué devient des « - ».
    assert db.get_beer(25).jid == PLACEHOLDER_JID
    assert db.next_expected_number() == 53
    # Personne n'a été mis en faute pour le retard du bot.
    assert all(db.infractions_for(j) == [] for j in
               ("b@s.whatsapp.net", "c@s.whatsapp.net", "d@s.whatsapp.net"))


def test_le_recalage_ne_laisse_aucune_faute_derriere_lui(engine):
    """Les deux premières photos attendaient une légende quand le recalage
    est arrivé. Sans les libérer, le balayage leur comptait une faute pour
    le message même qui a servi à recaler."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    for i, (numero, qui) in enumerate(((50, "b"), (51, "c"), (52, "d")), start=2):
        clock.advance(timedelta(minutes=1))
        eng.handle(msg(f"{qui}@s.whatsapp.net", numero, message_id=f"m{i}"))

    clock.advance(timedelta(minutes=10))
    eng.sweep_pending_captions(clock.now())
    eng.sweep_pending_numbers(clock.now())

    assert all(db.infractions_for(f"{q}@s.whatsapp.net") == [] for q in "bcd")
    assert gw.dms == []


def test_une_seule_personne_ne_recale_jamais_le_compteur(engine):
    """Le quorum protège de la faute de frappe : trois messages d'un même
    auteur ne valent pas trois voix."""
    eng, db, gw, clock = engine
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    for i, numero in enumerate((50, 51, 52), start=2):
        eng.handle(msg("b@s.whatsapp.net", numero, message_id=f"m{i}"))

    assert db.next_expected_number() == 2


def test_le_quorum_de_recalage_suit_la_configuration():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False,
        clock=FakeClock(datetime(2026, 1, 1)), resync_quorum=2,
    )
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    eng.handle(msg("b@s.whatsapp.net", 50, message_id="m2"))
    assert eng.handle(msg("c@s.whatsapp.net", 51, message_id="m3")) == Action.RESYNCED


# --- suppression du bavardage --------------------------------------------


def test_off_topic_text_is_deleted_for_everyone():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))
    bavardage = replace(
        _text("a@s.whatsapp.net", "on se retrouve où ce soir ?", "t1", datetime(2026, 1, 1)),
        sender_key_jid="777@lid",
    )

    assert eng.handle(bavardage) == Action.INFRACTION

    # Supprimé sous l'identité de la clé du message (le LID), sans quoi
    # WhatsApp ignorerait la révocation.
    assert gw.deleted == [(GROUP, "777@lid", "t1")]


def test_a_text_carrying_a_number_is_left_in_place():
    """« 3211 (je m'étais trompé) » fait partie du fil : on n'efface pas."""
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))
    eng.handle(msg("a@s.whatsapp.net", 1, message_id="m1"))

    eng.handle(_text("b@s.whatsapp.net", "874 (je m'étais trompé)", "t1", datetime(2026, 1, 1)))
    eng.sweep_pending_numbers(datetime(2026, 1, 1) + timedelta(hours=1))

    assert gw.deleted == []


def test_a_photo_is_never_deleted():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))

    eng.handle(bad_msg("a@s.whatsapp.net", message_id="m1"))
    eng.sweep_pending_captions(datetime(2026, 1, 1) + timedelta(hours=1))

    assert gw.deleted == []


def test_admin_chatter_is_left_alone():
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(
        db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)),
        admin_jids=frozenset({"admin@s.whatsapp.net"}),
    )

    result = eng.handle(_text("admin@s.whatsapp.net", "rappel de la règle", "t1", datetime(2026, 1, 1)))

    assert result == Action.ADMIN_EXEMPT
    assert gw.deleted == []


def test_dry_run_deletes_nothing_but_says_what_it_would_delete(caplog):
    import logging as _logging

    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=True, clock=FakeClock(datetime(2026, 1, 1)))

    with caplog.at_level(_logging.INFO, logger="src.engine"):
        eng.handle(_text("a@s.whatsapp.net", "coucou les amis", "t1", datetime(2026, 1, 1)))

    assert gw.deleted == []
    assert "NON supprimé" in caplog.text
    assert "coucou les amis" in caplog.text


def test_a_text_from_another_chat_is_never_deleted():
    """Le bot reçoit ses DM : effacer ce que quelqu'un lui écrit en privé
    serait bien au-delà de son mandat."""
    db = Database(":memory:")
    gw = FakeGateway()
    eng = Engine(db=db, gateway=gw, group=GROUP, dry_run=False, clock=FakeClock(datetime(2026, 1, 1)))
    dm = replace(
        _text("a@s.whatsapp.net", "salut le bot", "t1", datetime(2026, 1, 1)),
        chat="a@s.whatsapp.net",
    )

    assert eng.handle(dm) == Action.IGNORED_OTHER_CHAT
    assert gw.deleted == []
