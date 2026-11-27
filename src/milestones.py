"""Paliers et messages de félicitations."""

from __future__ import annotations

import logging
from datetime import datetime

from src.db import Database

log = logging.getLogger(__name__)

MILESTONES = [1000, 2000, 5000, 7500, 10000, 15000, 20000, 25000, 50000, 75000, 100000, 150000, 200000, 250000, 500000, 750000, 1000000]
ROUND_EVERY = 500  # célèbre aussi tous les 500, en plus des paliers ci-dessus
TOP_SIZE = 10  # taille du classement joint à un palier ordinaire
# Les milliers sont les vrais anniversaires du groupe : on y déroule tout le
# monde plutôt qu'un top. Les 500 intermédiaires reviennent trop souvent
# pour mériter un pavé de quatre-vingts lignes à chaque fois.
FULL_RANKING_EVERY = 1000


def is_milestone(n: int) -> bool:
    return n in MILESTONES or (ROUND_EVERY and n % ROUND_EVERY == 0)


def wants_full_ranking(n: int) -> bool:
    return n % FULL_RANKING_EVERY == 0


def build_celebration_message(n: int, jid: str, db: Database) -> str:
    """Message de palier, avec le classement de tous les temps.

    Chaque total est le nombre de bières comptées pour la personne depuis
    qu'elle poste — historique importé compris, bouche-trous exclus.
    """
    complet = wants_full_ranking(n)
    lignes = db.leaderboard()
    if not complet:
        lignes = lignes[:TOP_SIZE]

    # Sur plusieurs dizaines de lignes, une énumération en une seule phrase
    # devient illisible : le classement passe en liste numérotée.
    classement = "\n".join(
        f"{rang}. {row['name']} ({row['total']})"
        for rang, row in enumerate(lignes, start=1)
    )
    entete = (
        f"Classement complet, {len(lignes)} buveurs :"
        if complet
        else f"Top {TOP_SIZE} des plus gros buveurs :"
    )
    member = db.get_member(jid)
    name = (member.push_name or member.display_name or jid) if member else jid

    return (
        f"🎉 LA {n}e bière a été bue par {name} 🎉\n Bravo à tous 🍻\n\n"
        f"{entete}\n{classement}\n\n"
        "Santé à vous 🍻"
    )


def check_and_celebrate(
    n: int,
    jid: str,
    db: Database,
    gateway,
    group: str,
    now: datetime,
    dry_run: bool = False,
) -> bool:
    """Poste le message de palier si `n` en est un et n'a pas déjà été fêté.

    Retourne True si un message a été posté. Le contrôle en base
    (`milestones_hit`) évite le doublon après un redémarrage du bot.

    En mode observation (§8.4), le message est journalisé au lieu d'être
    posté : le bot ne doit rien dire dans le groupe tant que la modération
    n'est pas validée. Le palier n'est alors pas marqué comme fêté — il ne
    l'a pas été.
    """

    if not is_milestone(n):
        return False
    if db.milestone_hit(n):
        return False

    message = build_celebration_message(n, jid, db)
    if dry_run:
        log.info("DRY_RUN : palier %s atteint, message non posté :\n%s", n, message)
        return False

    gateway.send_group(group, message)
    db.record_milestone(n, now, jid)
    return True
