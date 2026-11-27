"""Compte les infractions et n'avertit que sur activation explicite.

Le bot n'expulse plus personne : le risque d'exclure quelqu'un à tort pour
une légende mal tapée dépasse largement le bénéfice. Ce qui reste est un
compteur d'infractions. Les DM d'avertissement sont désactivés par défaut ;
ils ne partent qu'avec `send_warnings=True`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from src.db import Database, Member
from src.gateway import WhatsAppGateway

log = logging.getLogger(__name__)

DEFAULT_PRESCRIPTION = timedelta(days=90)

# Rang de l'infraction qui déclenche le DM. Le premier écart ne mérite pas
# qu'on écrive à quelqu'un ; au-delà du deuxième, répéter le même message ne
# ferait que harceler celui qui n'en tient pas compte.
DEFAULT_WARNING_RANK = 2

REASONS = {
    "NOT_AN_IMAGE": "ton message ne contenait pas de photo, il faut une preuve à l'appui !",
    "NO_CAPTION": "ta photo n'avait pas de légende, il faut le numéro avec !",
    "CAPTION_NOT_NUMERIC": (
        "il ne faut pas écrire de texte, on ne raconte pas sa vie ici, juste le numéro de la bière. Pour parler il y a le groupe général."
    ),
    "WRONG_NUMBER": "le numéro ne suivait pas le compteur, on ne peut pas tricher !",
}

SKIPPED_NUMBER = "SKIPPED_NUMBER"


def send_dm_or_log(
    gateway: WhatsAppGateway, jid: str, text: str, dry_run: bool, what: str
) -> None:
    """Envoie un DM, ou journalise son contenu exact en mode observation.

    Relire les textes avant activation est le seul moyen de vérifier qu'on
    n'enverra pas une explication à côté de la plaque — un DM part chez de
    vraies personnes, on ne le découvre pas le jour du basculement.
    """
    if dry_run:
        log.info("DRY_RUN : DM à %s (%s) NON envoyé, contenu :\n%s", jid, what, text)
        return
    gateway.send_dm(jid, text)


def build_warning_dm(reason: str) -> str:
    return (
        # Les motifs portent déjà leur ponctuation finale : en rajouter une
        # donnait « il faut le numéro avec !. »
        f"🍺 C'est le cinquième message hors règle de ta part : {REASONS[reason]}\n\n"
        "Règle unique : une photo de ta bière, en légende le bon numéro suivant. "
        "Rien d'autre."
    )


def count_infraction(
    member: Member, now: datetime, prescription: timedelta | None = None
) -> Member:
    """Incrémente le compteur d'infractions, prescription comprise.

    Au-delà de `prescription` sans récidive, le compteur repart de zéro :
    quelqu'un qui a mal légendé une photo il y a trois mois ne mérite pas de
    recevoir le DM au premier faux pas suivant.
    """

    prescription = DEFAULT_PRESCRIPTION if prescription is None else prescription

    if member.last_infraction_at and now - member.last_infraction_at > prescription:
        member.infraction_count = 0

    member.infraction_count += 1
    member.last_infraction_at = now
    return member


def moderate(
    db: Database,
    gateway: WhatsAppGateway,
    jid: str,
    reason: str,
    raw_content: str | None,
    now: datetime,
    dry_run: bool,
    prescription: timedelta | None = None,
    warning_rank: int = DEFAULT_WARNING_RANK,
    send_warnings: bool = False,
) -> Member:
    """Enregistre l'infraction et envoie un DM seulement si activé."""

    member = db.get_member(jid) or Member(jid=jid)
    count_infraction(member, now, prescription)

    avertit = send_warnings and member.infraction_count == warning_rank
    action = "dry_run" if dry_run else ("warned" if avertit else "recorded")
    db.insert_infraction(jid, reason, raw_content, action, now)
    db.save_member(member)

    # Une infraction muette n'est pas relisible le soir : en observation,
    # c'est la seule trace visible de ce que le bot aurait fait.
    log.info(
        "infraction n°%s de %s pour %s (légende=%r) : %s",
        member.infraction_count, jid, reason, raw_content,
        "avertissement" if avertit else "enregistrée sans avertir",
    )

    if avertit:
        send_dm_or_log(gateway, jid, build_warning_dm(reason), dry_run, "avertissement")
    return member


def record_skipped_numbers(
    db: Database,
    jid: str,
    missing: list[int],
    raw_content: str | None,
    now: datetime,
    dry_run: bool,
) -> None:
    """Garde la trace d'un numéro sauté. N'envoie rien, ne reproche rien.

    Le bot n'écrit qu'une fois à quelqu'un, au `warning_rank`-ième écart
    réel. Un trou dans la séquence n'en est pas un : la bière est comptée, le
    « - » tient la place, et la ligne posée ici sert à relire le soir qui a
    sauté quoi — pas à le lui dire.
    """

    if not missing:
        return

    # Table `notices`, surtout pas `infractions` : une ligne rangée là-bas se
    # lisait « il a reçu un DM dès sa première infraction » alors qu'il n'en
    # a aucune. Rien ici ne fait avancer le moindre compteur.
    db.insert_notice(
        jid, SKIPPED_NUMBER, raw_content, "dry_run" if dry_run else "recorded", now
    )
    log.info(
        "numéro sauté par %s : %s à %s manquants, comblés par des « - » (aucun message envoyé)",
        jid, missing[0], missing[-1],
    )
