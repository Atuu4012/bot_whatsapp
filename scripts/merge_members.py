#!/usr/bin/env python
"""Recolle les membres en double dans une base déjà en service.

L'adoption automatique (§6.3, `src/identity.py`) ne rapproche que des noms
strictement identiques, et seulement à la première apparition d'un JID. Tout
le reste lui échappe et se retrouve compté deux fois :

  - le nom d'export est plus court que le push_name (« Alix » / « Alix
    Peignon », « Manon » / « Manon Menard ») ;
  - le bouchon d'import est né *après* le JID live, l'adoption n'a donc
    jamais été tentée (« Hugzzz ») ;
  - un JID bouchon écrit à la main porte une coquille (`@unmappped.local`)
    et n'est vu par personne.

Ce script ne devine jamais tout seul : par défaut il **propose** et n'écrit
rien. `--auto` n'applique que les groupes de noms strictement identiques —
les seuls sans risque. Tout le reste passe par `--merge`, à la main, parce
qu'un prénom seul (« Romain », « Paul ») désigne souvent deux personnes
différentes et qu'une fusion à tort est bien plus pénible à défaire qu'à
éviter.

Usage :
    python scripts/merge_members.py data/beerbot.db
    python scripts/merge_members.py data/beerbot.db --auto
    python scripts/merge_members.py data/beerbot.db \\
        --merge alix@unmapped.local 33695628824@s.whatsapp.net
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from src.db import PLACEHOLDER_JID, Database  # noqa: E402
from src.identity import normalise_name  # noqa: E402

REAL_SUFFIX = "@s.whatsapp.net"

# En deçà, un début commun ne prouve rien : « Al » rapprocherait Alix, Alan
# et Alex.
MIN_PREFIX = 3

# Du plus sûr au plus douteux. Seul IDENTIQUE se fusionne sans relecture.
IDENTIQUE, PREFIXE, TRONCATURE = "identique", "préfixe", "troncature"

LEGENDES = {
    IDENTIQUE: "noms strictement identiques — sans risque, --auto les traite",
    PREFIXE: "un nom en commence un autre sur un mot entier (« Manon » / « Manon Menard »)",
    TRONCATURE: "un nom en abrège un autre au milieu d'un mot (« Zav » / « Zavani Arthur ») "
                "— à vérifier une par une, c'est là que se cachent les faux jumeaux",
}


class Candidat:
    def __init__(self, jid: str, nom: str, total: int, derniere: str | None):
        self.jid, self.nom, self.total, self.derniere = jid, nom, total, derniere
        self.cle = normalise_name(nom)

    @property
    def is_real(self) -> bool:
        return self.jid.endswith(REAL_SUFFIX)

    def __repr__(self) -> str:
        vu = f", vu le {self.derniere[:10]}" if self.derniere else ", jamais posté"
        return f"{self.nom!r} <{self.jid}> — {self.total} bière(s){vu}"


def _candidats(db: Database) -> list[Candidat]:
    rows = db.conn.execute(
        """
        SELECT m.jid,
               COALESCE(m.push_name, m.display_name, m.jid) AS nom,
               (SELECT COUNT(*) FROM beers b
                 WHERE b.jid = m.jid AND b.source <> 'placeholder') AS total,
               (SELECT MAX(b.posted_at) FROM beers b WHERE b.jid = m.jid) AS derniere
        FROM members m
        WHERE m.jid <> ?
        """,
        (PLACEHOLDER_JID,),
    ).fetchall()
    candidats = [Candidat(r["jid"], r["nom"], r["total"], r["derniere"]) for r in rows]
    return [c for c in candidats if c.cle]


def parente(a: str, b: str) -> str | None:
    """Comment deux noms normalisés s'apparentent, ou None s'ils s'ignorent."""
    if not a or not b:
        return None
    if a == b:
        return IDENTIQUE
    court, long = sorted((a, b), key=len)
    if len(court) < MIN_PREFIX or not long.startswith(court):
        return None
    if long[len(court)] == " ":
        return PREFIXE
    # « isi » ouvre « isidore » : plausible, mais c'est aussi ce qui
    # rapproche « Léo » de « Leon ». Un nom court tronqué au milieu d'un mot
    # ne vaut jamais mieux qu'une piste.
    return TRONCATURE if " " not in court else None


def groupes(db: Database) -> list[tuple[str, list[Candidat]]]:
    """Grappes de membres apparentés, avec le niveau de parenté le plus faible.

    La parenté n'est pas transitive — « Manon Menard » et « Manon VB Spar &
    Baguette » ne se ressemblent pas, mais tous deux prolongent « Manon ».
    On ferme donc les grappes par transitivité, sinon la troisième Manon
    resterait invisible.
    """
    candidats = _candidats(db)
    parent = {c.jid: c.jid for c in candidats}
    niveaux = {c.jid: IDENTIQUE for c in candidats}

    def racine(jid: str) -> str:
        while parent[jid] != jid:
            parent[jid] = parent[parent[jid]]
            jid = parent[jid]
        return jid

    for i, a in enumerate(candidats):
        for b in candidats[i + 1:]:
            lien = parente(a.cle, b.cle)
            if lien is None:
                continue
            ra, rb = racine(a.jid), racine(b.jid)
            pire = _pire(niveaux[ra], niveaux[rb], lien)
            parent[rb] = ra
            niveaux[ra] = pire

    grappes: dict[str, list[Candidat]] = {}
    for c in candidats:
        grappes.setdefault(racine(c.jid), []).append(c)

    trouves = [
        (niveaux[tete], sorted(membres, key=lambda c: (-c.total, c.jid)))
        for tete, membres in grappes.items()
        if len(membres) > 1
    ]
    ordre = {IDENTIQUE: 0, PREFIXE: 1, TRONCATURE: 2}
    return sorted(trouves, key=lambda g: (ordre[g[0]], -sum(c.total for c in g[1])))


def _pire(*niveaux: str) -> str:
    for niveau in (TRONCATURE, PREFIXE, IDENTIQUE):
        if niveau in niveaux:
            return niveau
    return IDENTIQUE


def cible(groupe: list[Candidat]) -> Candidat:
    """Le membre qui garde tout : un vrai JID WhatsApp d'abord, sinon le
    plus fourni. Un bouchon d'import ne recevra jamais de nouvelle bière."""
    reels = [c for c in groupe if c.is_real]
    return max(reels or groupe, key=lambda c: c.total)


def sauvegarde(db_path: str) -> Path:
    copie = Path(db_path).with_suffix(f".avant-fusion-{datetime.now():%Y%m%d-%H%M%S}.db")
    shutil.copy(db_path, copie)
    return copie


def fusionne(db: Database, anciens: list[str], nouveau: str) -> None:
    if db.get_member(nouveau) is None:
        print(f"  ! {nouveau} : inconnu en base, rien fusionné")
        return
    for ancien in anciens:
        if db.get_member(ancien) is None:
            print(f"  ! {ancien} : inconnu en base, ignoré")
            continue
        db.merge_member(ancien, nouveau)
        print(f"  {ancien} -> {nouveau}")


def propose(db: Database) -> None:
    trouves = groupes(db)
    if not trouves:
        print("Aucun doublon apparent.")
        return

    print(f"{len(trouves)} grappe(s) à regarder.\n")
    niveau_courant = None

    for niveau, groupe in trouves:
        if niveau != niveau_courant:
            niveau_courant = niveau
            print(f"\n=== {niveau.upper()} — {LEGENDES[niveau]} ===\n")

        garde = cible(groupe)
        print(f"  total cumulé : {sum(c.total for c in groupe)} bières")
        for c in groupe:
            print(f"    {'GARDE ' if c is garde else 'fusion'} {c!r}")

        autres = [c.jid for c in groupe if c is not garde]
        if len(groupe) > 2:
            print("    /!\\ plus de deux : vérifie qu'il s'agit bien d'une seule "
                  "personne avant de tout réunir")
        print(f"    --merge {' '.join(autres)} {garde.jid}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Fusionne les membres en double.")
    parser.add_argument("db_path", help="base du bot (data/beerbot.db)")
    parser.add_argument(
        "--auto",
        action="store_true",
        help="applique les grappes dont tous les noms sont strictement identiques",
    )
    parser.add_argument(
        "--merge",
        nargs="+",
        metavar="JID",
        help="fusionne explicitement : ancien [ancien...] nouveau (le dernier garde tout)",
    )
    args = parser.parse_args()

    if not args.auto and not args.merge:
        propose(Database(args.db_path))
        return

    if args.merge and len(args.merge) < 2:
        parser.error("--merge attend au moins un ancien JID et le JID qui garde tout")

    copie = sauvegarde(args.db_path)
    print(f"Sauvegarde : {copie}\n")
    db = Database(args.db_path)

    if args.merge:
        *anciens, nouveau = args.merge
        fusionne(db, anciens, nouveau)

    if args.auto:
        for niveau, groupe in groupes(db):
            if niveau != IDENTIQUE:
                continue
            garde = cible(groupe)
            fusionne(db, [c.jid for c in groupe if c is not garde], garde.jid)


if __name__ == "__main__":
    main()
