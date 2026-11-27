"""Doublures utilisées par les tests : aucune connexion WhatsApp requise."""

from __future__ import annotations

from datetime import datetime, timedelta


class FakeGateway:
    """Empile les appels au lieu de parler au réseau."""

    def __init__(self):
        self.group_msgs: list[str] = []
        self.dms: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str, str]] = []

    def send_group(self, group: str, text: str) -> None:
        self.group_msgs.append(text)

    def send_dm(self, jid: str, text: str) -> None:
        self.dms.append((jid, text))

    def delete_message(self, chat: str, sender: str, message_id: str) -> None:
        self.deleted.append((chat, sender, message_id))


class FakeClock:
    """Le temps qu'on avance à la main — jamais de sleep() dans les tests."""

    def __init__(self, now: datetime):
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta

    def set_now(self, now: datetime) -> None:
        self._now = now
