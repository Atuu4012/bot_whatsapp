"""Schéma SQLite et accès aux données.

Le compteur courant n'est jamais une variable en mémoire : il se recalcule
toujours depuis `MAX(number)` sur la table beers, pour ne jamais désynchroniser
après un redémarrage.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    jid                 TEXT PRIMARY KEY,
    display_name        TEXT,
    push_name           TEXT,
    joined_at           TEXT,
    is_active           INTEGER NOT NULL DEFAULT 1,
    infraction_count    INTEGER NOT NULL DEFAULT 0,
    last_infraction_at  TEXT
);

CREATE TABLE IF NOT EXISTS beers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    number        INTEGER NOT NULL UNIQUE,
    jid           TEXT NOT NULL REFERENCES members(jid),
    message_id    TEXT,
    posted_at     TEXT NOT NULL,
    source        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS infractions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    jid           TEXT NOT NULL,
    reason        TEXT NOT NULL,
    raw_content   TEXT,
    action        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Les messages que le bot envoie sans rien reprocher à personne : pour
-- l'instant, l'avis « tu as sauté un numéro, tu peux encore réparer ». Table
-- à part, et pas une ligne de plus dans `infractions` : y ranger un avis
-- revenait à lire « il a reçu un DM dès sa première infraction » là où il
-- n'en avait aucune.
CREATE TABLE IF NOT EXISTS notices (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    jid           TEXT NOT NULL,
    kind          TEXT NOT NULL,
    raw_content   TEXT,
    action        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS milestones_hit (
    value         INTEGER PRIMARY KEY,
    hit_at        TEXT NOT NULL,
    jid           TEXT
);

CREATE INDEX IF NOT EXISTS idx_beers_jid ON beers(jid);
CREATE INDEX IF NOT EXISTS idx_beers_posted ON beers(posted_at);
"""

# Ligne « bouche-trou » : un numéro jamais retrouvé dans l'historique mais que
# la suite de la séquence prouve avoir existé (§6.4). Elle est rattachée à un
# membre fictif « - » et exclue des classements et des rythmes.
PLACEHOLDER_JID = "-@placeholder.local"
PLACEHOLDER_SOURCE = "placeholder"


def _dt_to_str(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _str_to_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


@dataclass
class Member:
    jid: str
    display_name: str | None = None
    push_name: str | None = None
    joined_at: datetime | None = None
    is_active: bool = True
    infraction_count: int = 0
    last_infraction_at: datetime | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Member":
        return cls(
            jid=row["jid"],
            display_name=row["display_name"],
            push_name=row["push_name"],
            joined_at=_str_to_dt(row["joined_at"]),
            is_active=bool(row["is_active"]),
            infraction_count=row["infraction_count"],
            last_infraction_at=_str_to_dt(row["last_infraction_at"]),
        )


@dataclass
class Beer:
    number: int
    jid: str
    posted_at: datetime
    source: str
    message_id: str | None = None
    id: int | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Beer":
        return cls(
            id=row["id"],
            number=row["number"],
            jid=row["jid"],
            message_id=row["message_id"],
            posted_at=_str_to_dt(row["posted_at"]),
            source=row["source"],
        )


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # Trois familles de threads touchent cette connexion : le thread
        # principal au démarrage, celui sur lequel neonize livre les messages,
        # et ceux du planificateur. `check_same_thread` lève la garde de
        # sqlite3, `lock` la remplace — mais au niveau de l'opération métier,
        # pas de la requête : un balayage ne doit pas s'intercaler au milieu
        # d'un « lire le compteur puis insérer ».
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Aligne une base antérieure sur le schéma courant.

        `kick_count` datait du temps où une infraction valait une expulsion.
        Le bot ne retire plus personne du groupe : le compteur n'a pas changé
        de sens, seulement de conséquence, et garder son ancien nom
        laisserait croire à un kick qui n'arrive jamais. `banned_until` et
        `readd_failed`, eux, ne servent plus à rien — on les laisse en place
        plutôt que de les supprimer, une colonne oubliée ne coûte rien alors
        qu'un DROP est irréversible.
        """
        colonnes = {r["name"] for r in self.conn.execute("PRAGMA table_info(members)")}
        if "kick_count" in colonnes and "infraction_count" not in colonnes:
            self.conn.execute(
                "ALTER TABLE members RENAME COLUMN kick_count TO infraction_count"
            )

        # Les avis « numéro sauté » ont d'abord été rangés parmi les
        # infractions. Ils n'en sont pas : ils ne font pas avancer le
        # compteur et partent à chaque fois. On les déménage.
        self.conn.execute(
            """
            INSERT INTO notices (jid, kind, raw_content, action, created_at)
            SELECT jid, reason, raw_content,
                   CASE action WHEN 'dry_run' THEN 'dry_run' ELSE 'sent' END,
                   created_at
            FROM infractions WHERE reason = 'SKIPPED_NUMBER'
            """
        )
        self.conn.execute("DELETE FROM infractions WHERE reason = 'SKIPPED_NUMBER'")

    def close(self) -> None:
        self.conn.close()

    # --- members ---------------------------------------------------

    def get_member(self, jid: str) -> Member | None:
        row = self.conn.execute(
            "SELECT * FROM members WHERE jid = ?", (jid,)
        ).fetchone()
        return Member.from_row(row) if row else None

    def save_member(self, member: Member) -> None:
        self.conn.execute(
            """
            INSERT INTO members (
                jid, display_name, push_name, joined_at, is_active,
                infraction_count, last_infraction_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(jid) DO UPDATE SET
                display_name = excluded.display_name,
                push_name = excluded.push_name,
                joined_at = excluded.joined_at,
                is_active = excluded.is_active,
                infraction_count = excluded.infraction_count,
                last_infraction_at = excluded.last_infraction_at
            """,
            (
                member.jid,
                member.display_name,
                member.push_name,
                _dt_to_str(member.joined_at),
                int(member.is_active),
                member.infraction_count,
                _dt_to_str(member.last_infraction_at),
            ),
        )
        self.conn.commit()

    # --- beers ------------------------------------------------------

    def next_expected_number(self) -> int:
        row = self.conn.execute("SELECT MAX(number) AS m FROM beers").fetchone()
        return (row["m"] or 0) + 1

    def last_beer(self) -> Beer | None:
        row = self.conn.execute(
            "SELECT * FROM beers ORDER BY number DESC LIMIT 1"
        ).fetchone()
        return Beer.from_row(row) if row else None

    def insert_beer(self, beer: Beer) -> Beer:
        cur = self.conn.execute(
            """
            INSERT INTO beers (number, jid, message_id, posted_at, source)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                beer.number,
                beer.jid,
                beer.message_id,
                _dt_to_str(beer.posted_at),
                beer.source,
            ),
        )
        self.conn.commit()
        beer.id = cur.lastrowid
        return beer

    def beers_for_message(self, message_id: str | None) -> list[Beer]:
        """Toutes les bières nées d'un même message (une légende peut en
        lister plusieurs), triées par numéro."""
        if message_id is None:
            return []
        return [
            Beer.from_row(row)
            for row in self.conn.execute(
                "SELECT * FROM beers WHERE message_id = ? ORDER BY number", (message_id,)
            )
        ]

    def get_beer(self, number: int) -> Beer | None:
        row = self.conn.execute("SELECT * FROM beers WHERE number = ?", (number,)).fetchone()
        return Beer.from_row(row) if row else None

    def delete_beers(self, numbers: list[int]) -> None:
        self.conn.executemany("DELETE FROM beers WHERE number = ?", [(n,) for n in numbers])
        self.conn.commit()

    def restore_sequence(self, now: datetime) -> tuple[list[int], list[int]]:
        """Rétablit l'invariant : la séquence va de 1 au MAX, sans trou.

        Deux gestes, dans cet ordre :
        1. on retire les bouche-trous qui traînent en haut de séquence — un
           « - » ne doit jamais tenir le compteur à lui seul, sinon une
           correction vers le bas laisserait le compteur bloqué en l'air ;
        2. on comble par un « - » tout numéro manquant sous le MAX.

        Retourne (numéros comblés, numéros libérés). Idempotent : un second
        passage ne trouve plus rien à faire.
        """
        retires: list[int] = []
        while True:
            row = self.conn.execute(
                "SELECT number, jid FROM beers ORDER BY number DESC LIMIT 1"
            ).fetchone()
            if row is None or row["jid"] != PLACEHOLDER_JID:
                break
            self.conn.execute("DELETE FROM beers WHERE number = ?", (row["number"],))
            retires.append(row["number"])

        rows = self.conn.execute("SELECT number FROM beers ORDER BY number").fetchall()
        combles: list[int] = []
        if rows:
            presents = {r["number"] for r in rows}
            manquants = [n for n in range(1, rows[-1]["number"]) if n not in presents]
            if manquants:
                self._ensure_placeholder_member()
                self.conn.executemany(
                    "INSERT INTO beers (number, jid, message_id, posted_at, source) "
                    "VALUES (?, ?, NULL, ?, ?)",
                    [(n, PLACEHOLDER_JID, _dt_to_str(now), PLACEHOLDER_SOURCE) for n in manquants],
                )
                combles = manquants

        self.conn.commit()
        return combles, retires

    def _ensure_placeholder_member(self) -> None:
        if self.get_member(PLACEHOLDER_JID) is None:
            self.save_member(Member(jid=PLACEHOLDER_JID, display_name="-"))

    def merge_member(self, ancien_jid: str, nouveau_jid: str, push_name: str | None = None) -> None:
        """Bascule tout l'historique d'un JID vers un autre.

        Sert à l'adoption automatique (§6.3) : le membre bouchon issu de
        l'import disparaît au profit du JID réel. Les clés étrangères
        interdisent de renommer la clé primaire en place, d'où l'ordre
        insérer / déplacer / supprimer.
        """
        ancien = self.get_member(ancien_jid)
        if ancien is None or ancien_jid == nouveau_jid:
            return

        cible = self.get_member(nouveau_jid)
        if cible is None:
            cible = Member(
                jid=nouveau_jid,
                display_name=ancien.display_name,
                push_name=push_name or ancien.push_name,
                joined_at=ancien.joined_at,
            )
        else:
            # Le compteur de sanctions du membre vivant fait foi ; on ne
            # récupère du bouchon que son nom d'export, utile aux stats.
            cible.display_name = cible.display_name or ancien.display_name
            cible.push_name = push_name or cible.push_name or ancien.push_name
        self.save_member(cible)

        self.conn.execute("UPDATE beers SET jid = ? WHERE jid = ?", (nouveau_jid, ancien_jid))
        self.conn.execute("UPDATE infractions SET jid = ? WHERE jid = ?", (nouveau_jid, ancien_jid))
        self.conn.execute("DELETE FROM members WHERE jid = ?", (ancien_jid,))
        self.conn.commit()

    # --- infractions --------------------------------------------------

    def insert_infraction(
        self,
        jid: str,
        reason: str,
        raw_content: str | None,
        action: str,
        created_at: datetime,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO infractions (jid, reason, raw_content, action, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (jid, reason, raw_content, action, _dt_to_str(created_at)),
        )
        self.conn.commit()

    def infractions_for(self, jid: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM infractions WHERE jid = ? ORDER BY created_at", (jid,)
        ).fetchall()

    # --- avis (rien à reprocher, juste un message envoyé) --------------

    def insert_notice(
        self,
        jid: str,
        kind: str,
        raw_content: str | None,
        action: str,
        created_at: datetime,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO notices (jid, kind, raw_content, action, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (jid, kind, raw_content, action, _dt_to_str(created_at)),
        )
        self.conn.commit()

    def notices_for(self, jid: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM notices WHERE jid = ? ORDER BY created_at", (jid,)
        ).fetchall()

    # --- milestones ------------------------------------------------

    def milestone_hit(self, value: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM milestones_hit WHERE value = ?", (value,)
        ).fetchone()
        return row is not None

    def record_milestone(self, value: int, hit_at: datetime, jid: str | None) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO milestones_hit (value, hit_at, jid) VALUES (?, ?, ?)",
            (value, _dt_to_str(hit_at), jid),
        )
        self.conn.commit()

    # --- stats -------------------------------------------------------

    def leaderboard(self, since: datetime | None = None) -> list[sqlite3.Row]:
        """Classement par nombre de bières, tous temps ou depuis `since`.

        À égalité, l'ordre suit le nom : sans ça, deux personnes à 104 bières
        échangeraient leurs places d'un message à l'autre sans que rien
        n'ait bougé.
        """
        borne = _dt_to_str(since)
        return self.conn.execute(
            """
            SELECT m.jid,
                   COALESCE(m.push_name, m.display_name, m.jid) AS name,
                   COUNT(*) AS total
            FROM beers b JOIN members m ON m.jid = b.jid
            WHERE b.source <> ? AND (? IS NULL OR b.posted_at >= ?)
            GROUP BY b.jid
            ORDER BY total DESC, name
            """,
            (PLACEHOLDER_SOURCE, borne, borne),
        ).fetchall()
