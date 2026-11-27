"""Calculs de classements, rythmes et récap périodique."""

from __future__ import annotations

from datetime import datetime

from src.db import PLACEHOLDER_SOURCE, Database


def leaderboard(db: Database, since: datetime | None = None) -> list[dict]:
    return [dict(row) for row in db.leaderboard(since)]


def weekly_recap(db: Database, since: datetime) -> str:
    row = db.conn.execute(
        "SELECT COUNT(*) AS n FROM beers WHERE posted_at >= ? AND source <> ?",
        (since.isoformat(), PLACEHOLDER_SOURCE),
    ).fetchone()
    count = row["n"]

    # Le classement porte sur la même fenêtre que le décompte : afficher le
    # total de tous les temps sous un titre hebdomadaire donnait un podium
    # qui ne bougeait jamais, où les gros buveurs de l'année écrasaient ceux
    # de la semaine.
    top = leaderboard(db, since)[:3]
    top_text = ", ".join(f"{row['name']} ({row['total']})" for row in top) or "personne"

    return f"📊 Cette semaine : {count} bières.\nTop de la semaine : {top_text}\n\nSanté 🍻"
