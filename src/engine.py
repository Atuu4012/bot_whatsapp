"""Orchestration : reçoit un message, décide, agit.

C'est le seul module qui connaît la règle métier complète — validation,
fenêtre de grâce pour les collisions, photo dont le numéro ne correspond
pas (légende absente ou fausse) corrigée par le message suivant, numéro
annoncé avant la photo, photo qui vient boucher un « - » laissé par un
saut, exceptions (système/admin/bot), idempotence, et le déclenchement de
l'unique avertissement / des paliers.

Personne n'est jamais expulsé : l'infraction est comptée, le bavardage est
effacé du groupe, et c'est tout.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum, auto

from src import identity, milestones, moderation
from src.db import PLACEHOLDER_JID, Beer, Database, Member
from src.gateway import IncomingMessage, WhatsAppGateway
from src.validator import MAX_GAP

log = logging.getLogger(__name__)

DEFAULT_GRACE_PERIOD = timedelta(seconds=90)
DEFAULT_CAPTION_GRACE_PERIOD = timedelta(minutes=5)
# Un numéro sauté se remarque souvent tout seul : on laisse à l'auteur le
# temps de corriger sa légende avant de consigner le trou.
DEFAULT_GAP_WARNING_DELAY = timedelta(seconds=30)
# Combien de personnes differentes doivent contredire le compteur avant
# qu'on admette que c'est lui qui a tort. Trois : une faute de frappe est
# courante, trois faisant suite les unes aux autres ne le sont pas.
DEFAULT_RESYNC_QUORUM = 3
# Au-dela, deux annonces n'ont plus rien a voir l'une avec l'autre.
DEFAULT_RESYNC_WINDOW = timedelta(hours=2)
DUPLICATE_ECHO_WINDOW = timedelta(seconds=5)


class Action(Enum):
    ACCEPTED = auto()
    IGNORED_SYSTEM = auto()
    IGNORED_BOT = auto()
    IGNORED_DUPLICATE = auto()
    IGNORED_COLLISION = auto()
    IGNORED_OTHER_CHAT = auto()
    ACCEPTED_WITH_GAP = auto()
    FILLED_PLACEHOLDER = auto()
    CORRECTED = auto()
    IGNORED_REVOKED = auto()
    AWAITING_CAPTION = auto()
    AWAITING_PHOTO = auto()
    AWAITING_RESYNC = auto()
    RESYNCED = auto()
    ADMIN_EXEMPT = auto()
    INFRACTION = auto()


class Clock:
    """Horloge par défaut, adossée à l'heure système."""

    def now(self) -> datetime:
        return datetime.now()


@dataclass
class _PendingGap:
    jid: str
    missing: list[int]
    caption: str | None
    posted_at: datetime


@dataclass
class _PendingPhoto:
    message_id: str | None
    posted_at: datetime
    raw_caption: str | None
    reason: str


@dataclass
class _AheadProposal:
    """Un numero annonce trop haut pour le compteur, mis de cote."""

    number: int
    jid: str
    message_id: str | None
    caption: str | None
    posted_at: datetime


@dataclass
class _PendingNumber:
    """Un numéro annoncé en texte, qui attend encore sa photo."""

    message_id: str | None
    posted_at: datetime
    caption: str | None


@dataclass
class Engine:
    db: Database
    gateway: WhatsAppGateway
    group: str
    dry_run: bool = True
    send_warnings: bool = False
    clock: Clock | None = None
    admin_jids: frozenset[str] = frozenset()
    bot_jid: str | None = None
    grace_period: timedelta = DEFAULT_GRACE_PERIOD
    caption_grace_period: timedelta = DEFAULT_CAPTION_GRACE_PERIOD
    gap_warning_delay: timedelta = DEFAULT_GAP_WARNING_DELAY
    max_gap: int = MAX_GAP
    warning_rank: int = moderation.DEFAULT_WARNING_RANK
    resync_quorum: int = DEFAULT_RESYNC_QUORUM
    resync_window: timedelta = DEFAULT_RESYNC_WINDOW
    prescription: timedelta | None = None
    _pending: dict[str, _PendingPhoto] = field(default_factory=dict, init=False, repr=False)
    _pending_numbers: dict[str, _PendingNumber] = field(
        default_factory=dict, init=False, repr=False
    )
    _consumed_followups: set[str] = field(default_factory=set, init=False, repr=False)
    _pending_gaps: dict[str, _PendingGap] = field(
        default_factory=dict, init=False, repr=False
    )
    _ahead: dict[int, _AheadProposal] = field(default_factory=dict, init=False, repr=False)
    _recent_accepted_photos: dict[str, datetime] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.clock is None:
            self.clock = Clock()

    def handle(self, msg: IncomingMessage) -> Action:
        """Point d'entrée, appelé depuis le thread de callback de neonize
        pendant que le planificateur balaie sur les siens : tout le
        traitement d'un message est atomique vis-à-vis de la base."""
        with self.db.lock:
            return self._handle(msg)

    def _handle(self, msg: IncomingMessage) -> Action:
        if msg.chat is not None and msg.chat != self.group:
            # Le bot reçoit tout ce qui arrive sur son compte : ses DM, les
            # autres groupes où on l'a mis. Rien de tout ça n'est une bière,
            # et juger un message privé reviendrait à effacer, ou à compter
            # contre quelqu'un, ce qu'il a écrit ailleurs.
            return Action.IGNORED_OTHER_CHAT

        if msg.is_system:
            return Action.IGNORED_SYSTEM

        if msg.is_revoked:
            # L'auteur a supprimé son propre message (ex: il a posté un
            # numéro en conflit puis corrige avec un nouveau message). Rien
            # à traiter : ce n'est ni une bière ni une infraction.
            return Action.IGNORED_REVOKED

        if self.bot_jid and msg.jid == self.bot_jid:
            return Action.IGNORED_BOT

        if msg.message_id and msg.message_id in self._consumed_followups:
            return Action.IGNORED_DUPLICATE

        self._ensure_member(msg)
        now = self.clock.now()
        is_admin = msg.jid in self.admin_jids

        if not msg.has_image and msg.caption is None:
            accepted_photo_at = self._recent_accepted_photos.get(msg.jid)
            if (
                accepted_photo_at is not None
                and timedelta(0) <= now - accepted_photo_at <= DUPLICATE_ECHO_WINDOW
            ):
                log.info(
                    "événement sans photo ni légende ignoré comme doublon après une photo de %s",
                    msg.jid,
                )
                return Action.IGNORED_DUPLICATE

        deja_comptees = self.db.beers_for_message(msg.message_id)
        if deja_comptees:
            return self._try_correction(msg, deja_comptees, now)

        # Photo dont le numéro ne correspond pas (légende absente, tapée de
        # travers, corrigée après coup...) : si le message suivant est un
        # texte du même auteur, on tente de raccrocher avant de suivre le
        # flux normal.
        if not msg.has_image and msg.jid in self._pending:
            completed = self._try_complete_pending(msg, now)
            if completed is not None:
                return completed

        # imports tardifs : évitent un cycle au chargement
        from src.validator import parse_numbers, validate

        expected = self.db.next_expected_number()
        verdict = validate(msg, expected, self.max_gap)

        if verdict.ok:
            self._clear_pending_for(msg)
            self._pending_numbers.pop(msg.jid, None)
            self._record_beers(verdict.numbers, msg.jid, msg.message_id, now)
            if msg.has_image:
                self._recent_accepted_photos[msg.jid] = now
            return Action.ACCEPTED

        # Photo qui vient reboucher un trou : le numéro visé n'est tenu que
        # par un « - ». C'est le geste de réparation le plus naturel après un
        # saut — on l'accepte au lieu de le compter comme un faux numéro.
        filled = self._try_fill_placeholders(msg, verdict.numbers, msg.message_id, now)
        if filled is not None:
            self._clear_pending_for(msg)
            self._pending_numbers.pop(msg.jid, None)
            return filled

        if verdict.reason == "NUMBER_AHEAD":
            # Un numéro sauté ne casse pas la chaîne : on comble le trou par
            # un « - » et la bière est comptée. Personne n'est sanctionné, et
            # personne n'est prévenu — le bot n'écrit qu'au rang d'avertissement.
            self._clear_pending_for(msg)
            self._pending_numbers.pop(msg.jid, None)
            return self._accept_gap(msg, verdict.numbers, msg.message_id, expected, now)

        if self._is_collision(verdict, expected, now):
            return Action.IGNORED_COLLISION

        # Les numéros que ce message désigne, photo ou pas : `validate`
        # s'arrête à NOT_AN_IMAGE sans jamais lire la légende d'un texte.
        cites = verdict.numbers or parse_numbers(msg.caption or "") or ()
        if self._already_counted(cites):
            return Action.IGNORED_DUPLICATE

        # Un numéro trop en avance pour passer pour un saut. Ce n'est pas
        # une faute : soit l'auteur s'est trompé, soit — bien plus souvent —
        # le bot a décroché et c'est lui qui est en retard. On le note sans
        # détourner le message, qui garde sa chance d'être corrigé.
        trop_en_avance = bool(cites) and cites[0] > expected + self.max_gap
        if trop_en_avance:
            recale = self._note_ahead(msg, cites[0], expected, now)
            if recale is not None:
                return recale

        # Le numéro est parti avant la photo (vu en vrai : « 986 » en texte,
        # la photo sans légende juste derrière). Le texte tenait lieu de
        # légende : on rapproche les deux au lieu d'en faire deux fautes.
        if msg.has_image and msg.jid in self._pending_numbers:
            completed = self._try_complete_with_number(msg, now)
            if completed is not None:
                return completed

        if msg.has_image and msg.jid not in self._pending:
            # Légende absente ou incorrecte : on laisse une chance d'envoyer
            # le bon numéro dans un message séparé avant de compter une faute.
            self._pending[msg.jid] = _PendingPhoto(
                message_id=msg.message_id, posted_at=now, raw_caption=msg.caption, reason=verdict.reason
            )
            return Action.AWAITING_CAPTION

        if not msg.has_image and msg.jid not in self._pending_numbers:
            announced = self._try_announce_number(msg, expected, now)
            if announced is not None:
                return announced

        if is_admin:
            # Les admins ont le droit de parler librement : un message non
            # conforme de leur part n'est même pas une infraction. Mais
            # l'exemption se place **après** les rattrapages, pas avant :
            # tant qu'elle coupait la route en amont, la photo d'un admin et
            # son numéro envoyés en deux messages ne se retrouvaient jamais,
            # et sa bière n'était jamais comptée. Les balayages, eux,
            # continuent de l'épargner.
            return Action.ADMIN_EXEMPT

        if trop_en_avance:
            # Mis de côté en attendant d'autres voix : tant qu'on ne sait
            # pas qui du bot ou de l'auteur a tort, on ne reproche rien.
            return Action.AWAITING_RESYNC

        self._record_infraction(msg, verdict.reason, msg.caption, now)
        # Déjà comptée pour ce tour : évite qu'une photo en attente plus
        # ancienne n'ajoute une seconde infraction au prochain balayage.
        self._pending.pop(msg.jid, None)
        return Action.INFRACTION

    # --- balayages périodiques -----------------------------------------

    def sweep_pending_captions(self, now: datetime) -> list[str]:
        with self.db.lock:
            return self._sweep_pending_captions(now)

    def _sweep_pending_captions(self, now: datetime) -> list[str]:
        """À appeler périodiquement (job planifié) : compte une infraction
        pour les photos dont la fenêtre de rattrapage a expiré sans
        correction valide. Retourne les jid concernés."""

        expired_jids = [
            jid for jid, pending in self._pending.items()
            if now - pending.posted_at > self.caption_grace_period
        ]

        for jid in expired_jids:
            pending = self._pending.pop(jid)
            if jid in self.admin_jids:
                continue
            if self._is_ahead(pending.raw_caption):
                # Sa légende annonçait un numéro bien au-dessus du compteur :
                # c'est le bot qui est en retard, pas lui. On attend le
                # recalage plutôt que de lui compter une faute.
                log.info(
                    "photo de %s laissée de côté : %r est trop en avance sur le compteur",
                    jid, pending.raw_caption,
                )
                continue
            log.info(
                "photo sans légende de %s expirée après %s : %s",
                jid, self.caption_grace_period, pending.reason,
            )
            self._moderate(jid, pending.reason, pending.raw_caption, now)

        return expired_jids

    def sweep_pending_numbers(self, now: datetime) -> list[str]:
        with self.db.lock:
            return self._sweep_pending_numbers(now)

    def _sweep_pending_numbers(self, now: datetime) -> list[str]:
        """Pendant du précédent : un numéro annoncé en texte dont la photo
        n'est jamais venue redevient un message sans photo.

        Le texte n'est pas effacé pour autant — il porte un numéro, et à ce
        titre il a sa place dans le fil. Retourne les jid concernés.
        """
        expired_jids = [
            jid for jid, pending in self._pending_numbers.items()
            if now - pending.posted_at > self.caption_grace_period
        ]

        for jid in expired_jids:
            pending = self._pending_numbers.pop(jid)
            if jid in self.admin_jids:
                continue
            if self._is_ahead(pending.caption):
                log.info(
                    "numéro annoncé par %s laissé de côté : %r est trop en avance",
                    jid, pending.caption,
                )
                continue
            log.info(
                "numéro annoncé par %s resté sans photo après %s : %r",
                jid, self.caption_grace_period, pending.caption,
            )
            self._moderate(jid, "NOT_AN_IMAGE", pending.caption, now)

        return expired_jids

    def sweep_pending_gaps(self, now: datetime) -> list[str]:
        with self.db.lock:
            return self._sweep_pending_gaps(now)

    def _sweep_pending_gaps(self, now: datetime) -> list[str]:
        """Consigne les numéros sautés dont le délai de correction est passé.

        Rien n'est envoyé à personne — le bot n'écrit qu'au `warning_rank`-ième
        écart réel, et un trou n'en est pas un. Le délai sert toujours : celui
        qui a corrigé sa légende entre-temps a déjà quitté la file et ne
        laisse aucune trace. Retourne les message_id consignés.
        """
        dus = [
            mid
            for mid, gap in self._pending_gaps.items()
            if now - gap.posted_at >= self.gap_warning_delay
        ]
        for mid in dus:
            gap = self._pending_gaps.pop(mid)
            moderation.record_skipped_numbers(
                self.db, gap.jid, gap.missing, gap.caption, now, self.dry_run,
            )
        return dus

    # --- rattrapages ---------------------------------------------------

    def _try_complete_pending(self, msg: IncomingMessage, now: datetime) -> Action | None:
        pending = self._pending[msg.jid]

        if now - pending.posted_at > self.caption_grace_period:
            del self._pending[msg.jid]
            return None  # expiré : le sweep périodique s'en charge, ce message suit le flux normal

        from src.validator import validate

        expected = self.db.next_expected_number()
        # On valide ce texte comme s'il était la légende de la photo en
        # attente, sans toucher au message d'origine.
        as_caption = replace(msg, has_image=True)
        verdict = validate(as_caption, expected, self.max_gap)

        if not verdict.ok and verdict.reason != "NUMBER_AHEAD":
            # Dernière chance : le numéro tapé après coup vise peut-être un
            # « - » laissé par un saut, auquel cas la photo le remplace.
            filled = self._try_fill_placeholders(
                replace(msg, has_image=True), verdict.numbers, pending.message_id, now
            )
            if filled is None:
                return None  # ne correspond pas (encore) : la photo reste en attente
            del self._pending[msg.jid]
            self._consume(msg)
            return filled

        del self._pending[msg.jid]
        self._consume(msg)

        if verdict.reason == "NUMBER_AHEAD":
            # Même règle que pour une légende directe : le numéro envoyé
            # après coup a beau sauter un cran, il complète bien la photo.
            return self._accept_gap(msg, verdict.numbers, pending.message_id, expected, now)

        self._record_beers(verdict.numbers, msg.jid, pending.message_id, now)
        return Action.ACCEPTED

    def _try_announce_number(
        self, msg: IncomingMessage, expected: int, now: datetime
    ) -> Action | None:
        """Met de côté un numéro envoyé sans photo, quand il tient debout.

        Beaucoup tapent le numéro d'abord et joignent la photo dans la
        foulée. Tant que ce numéro est celui qu'on attend — ou qu'il vise un
        trou —, ce n'est pas un message hors sujet mais une bière en deux
        temps : on attend la photo avant de juger.
        """
        from src.validator import validate

        verdict = validate(replace(msg, has_image=True), expected, self.max_gap)
        plausible = (
            verdict.ok
            or verdict.reason == "NUMBER_AHEAD"
            or self._are_placeholders(verdict.numbers)
        )
        if not plausible:
            return None

        self._pending_numbers[msg.jid] = _PendingNumber(
            message_id=msg.message_id, posted_at=now, caption=msg.caption
        )
        return Action.AWAITING_PHOTO

    def _try_complete_with_number(self, msg: IncomingMessage, now: datetime) -> Action | None:
        """Rattache la photo qui arrive au numéro annoncé juste avant."""
        pending = self._pending_numbers.pop(msg.jid)

        if now - pending.posted_at > self.caption_grace_period:
            return None  # trop tard : le balayage s'en est déjà chargé

        from src.validator import validate

        expected = self.db.next_expected_number()
        # Le texte tenait lieu de légende : c'est lui qu'on juge, porté par
        # cette photo-ci.
        as_caption = replace(msg, caption=pending.caption)
        verdict = validate(as_caption, expected, self.max_gap)

        if verdict.ok:
            self._record_beers(verdict.numbers, msg.jid, msg.message_id, now)
            return Action.ACCEPTED

        if verdict.reason == "NUMBER_AHEAD":
            return self._accept_gap(as_caption, verdict.numbers, msg.message_id, expected, now)

        # Quelqu'un a posté entre l'annonce et la photo : à moins que le
        # numéro annoncé ne vise un « - », il ne vaut plus rien et la photo
        # repart dans le flux normal.
        return self._try_fill_placeholders(msg, verdict.numbers, msg.message_id, now)

    def _is_ahead(self, caption: str | None) -> bool:
        """Vrai si cette légende annonce un numéro hors de portée du saut."""
        from src.validator import parse_numbers

        numbers = parse_numbers(caption or "")
        if not numbers:
            return False
        return numbers[0] > self.db.next_expected_number() + self.max_gap

    def _note_ahead(
        self, msg: IncomingMessage, number: int, expected: int, now: datetime
    ) -> Action | None:
        """Retient un numéro trop en avance, et recale si assez de monde
        dit la même chose. Ne détourne pas le message : il poursuit son
        chemin, et garde donc sa chance d'être corrigé."""
        self._ahead = {
            n: p for n, p in self._ahead.items() if now - p.posted_at <= self.resync_window
        }
        self._ahead[number] = _AheadProposal(
            number=number, jid=msg.jid, message_id=msg.message_id,
            caption=msg.caption, posted_at=now,
        )
        log.info(
            "numéro %s trop en avance sur le compteur (%s attendu), mis de côté",
            number, expected,
        )
        return self._try_resync(expected, now)

    def _try_resync(self, expected: int, now: datetime) -> Action | None:
        """Rattrape le compteur quand assez de monde le contredit.

        Trois personnes différentes qui annoncent coup sur coup des numéros
        au-dessus du compteur ne se trompent pas toutes les trois : c'est le
        bot qui a décroché. Vu trois fois en un mois — un réimport qui lui
        a pris ses numéros, une notation qu'il ne savait pas lire, une
        coupure de douze heures — et chaque fois il a passé des heures à
        reprocher aux gens sa propre erreur, sans aucun moyen de revenir.

        On se recale sur le **plus petit** numéro proposé : c'est le choix
        qui invente le moins de bières. S'il reste du retard, les messages
        suivants le combleront par le mécanisme ordinaire du saut.
        """
        recents = sorted(
            (p for p in self._ahead.values() if now - p.posted_at <= self.resync_window),
            key=lambda p: p.number,
        )
        if len({p.jid for p in recents}) < self.resync_quorum:
            return None

        log.warning(
            "compteur recalé : %s attendu, mais %s personnes annoncent %s à %s — "
            "le bot avait décroché",
            expected, len({p.jid for p in recents}), recents[0].number, recents[-1].number,
        )
        for proposal in recents:
            if self.db.get_beer(proposal.number) is None:
                self._record_beers(
                    (proposal.number,), proposal.jid, proposal.message_id, proposal.posted_at
                )
            # Sa photo attendait une légende qui ne viendra pas : elle vient
            # d'être comptée. Sans ça le balayage lui compterait une faute
            # pour le message même qui a servi à recaler le compteur.
            self._pending.pop(proposal.jid, None)
            self._pending_numbers.pop(proposal.jid, None)
        # Les numéros que personne n'a revendiqués deviennent des « - » :
        # ces bières ont bien été bues, on ignore juste par qui.
        self.db.restore_sequence(now)
        self._ahead.clear()
        return Action.RESYNCED

    def _already_counted(self, numbers: tuple[int, ...]) -> bool:
        """Vrai si ce numéro est déjà tenu par une vraie bière.

        Le message ne peut alors rien apporter à la séquence : il désigne
        quelque chose de déjà compté. Le punir revient à reprocher à
        quelqu'un une bière qu'il a bel et bien postée — vu en vrai le
        09/09, quand un réimport a enregistré 1097-1098 quelques minutes
        avant que le bot ne voie passer la photo qui les portait.

        Rien n'est perdu pour le groupe : la bière est en base, et son
        auteur n'est pas inquiété pour l'avoir annoncée deux fois.
        """
        if not numbers:
            return False
        occupant = self.db.get_beer(numbers[0])
        return occupant is not None and occupant.jid != PLACEHOLDER_JID

    def _are_placeholders(self, numbers: tuple[int, ...]) -> bool:
        """Vrai si chacun de ces numéros n'est tenu que par un « - »."""
        if not numbers:
            return False
        for number in numbers:
            occupant = self.db.get_beer(number)
            if occupant is None or occupant.jid != PLACEHOLDER_JID:
                return False
        return True

    def _try_fill_placeholders(
        self,
        msg: IncomingMessage,
        numbers: tuple[int, ...],
        message_id: str | None,
        now: datetime,
    ) -> Action | None:
        """Remplace des « - » par de vraies bières, ou None si impossible.

        Vu en vrai : quelqu'un poste 903 alors qu'on attendait 902, le bot
        bouche le 902 par un « - », et l'intéressé reposte aussitôt la photo
        du 902. Sans ça, sa réparation lui vaudrait une infraction pour
        « mauvais numéro ».
        """
        if not msg.has_image or not self._are_placeholders(numbers):
            return None

        self.db.delete_beers(list(numbers))
        self._record_beers(numbers, msg.jid, message_id, now)
        log.info("bière(s) %s : le « - » cède la place à %s", list(numbers), msg.jid)
        return Action.FILLED_PLACEHOLDER

    # --- écritures ------------------------------------------------------

    def _record_beers(
        self, numbers: tuple[int, ...], jid: str, message_id: str | None, now: datetime
    ) -> None:
        """Enregistre une ou plusieurs bières nées du même message.

        Une légende peut lister plusieurs numéros consécutifs ("658 659 660")
        quand plusieurs bières sont rattrapées d'un coup dans une photo : une
        ligne par numéro, et un palier vérifié à chaque fois.
        """
        for number in numbers:
            self.db.insert_beer(
                Beer(
                    number=number,
                    jid=jid,
                    message_id=message_id,
                    posted_at=now,
                    source="live",
                )
            )
            milestones.check_and_celebrate(
                number, jid, self.db, self.gateway, self.group, now, self.dry_run
            )

    def _moderate(self, jid: str, reason: str, raw_content: str | None, now: datetime) -> None:
        moderation.moderate(
            self.db, self.gateway, jid, reason, raw_content, now, self.dry_run,
            prescription=self.prescription, warning_rank=self.warning_rank,
            send_warnings=self.send_warnings,
        )

    def _record_infraction(
        self, msg: IncomingMessage, reason: str, raw_content: str | None, now: datetime
    ) -> None:
        """Compte l'écart, et retire du groupe le bavardage qui l'a causé."""
        self._moderate(msg.jid, reason, raw_content, now)
        self._delete_chatter(msg)

    def _delete_chatter(self, msg: IncomingMessage) -> None:
        """Efface pour tout le monde un texte qui ne porte aucun numéro.

        Le groupe ne doit contenir que des photos et leurs numéros. Un texte
        qui annonce une bière — « 986 », « 1222 enfin !! », « 3211 (je
        m'étais trompé) » — reste en place : il fait partie du fil. Le reste
        s'en va, sans que son auteur ne soit inquiété autrement : la
        suppression remplace l'expulsion, elle ne s'y ajoute pas.
        """
        from src.validator import parse_numbers

        if msg.has_image or not msg.message_id:
            return
        if parse_numbers(msg.caption or "") is not None:
            return

        if self.dry_run:
            log.info(
                "DRY_RUN : texte de %s NON supprimé du groupe, contenu : %r",
                msg.jid, msg.caption,
            )
            return

        self.gateway.delete_message(
            self.group, msg.sender_key_jid or msg.jid, msg.message_id
        )
        log.info("texte de %s supprimé du groupe : %r", msg.jid, msg.caption)

    def _accept_gap(
        self,
        msg: IncomingMessage,
        numbers: tuple[int, ...],
        message_id: str | None,
        expected: int,
        now: datetime,
    ) -> Action:
        """Compte la bière et comble ce qui manque, sans rien dire à personne.

        Le relevé ne retient que le saut commis ici : `restore_sequence` peut
        par ailleurs reboucher de vieux trous, qui ne regardent pas l'auteur
        du jour.
        """
        sautes = list(range(expected, numbers[0]))
        self._record_beers(numbers, msg.jid, message_id, now)
        self.db.restore_sequence(now)
        # Le relevé attend : beaucoup se rendent compte de leur saut tout
        # seuls et corrigent leur légende dans la foulée. Consigner aussitôt
        # remplirait la table de trous qui n'ont jamais existé.
        self._pending_gaps[message_id or f"sans-id-{numbers[0]}"] = _PendingGap(
            jid=msg.jid, missing=sautes, caption=msg.caption, posted_at=now
        )
        return Action.ACCEPTED_WITH_GAP

    def _consume(self, msg: IncomingMessage) -> None:
        """Marque un message comme déjà absorbé par une autre décision."""
        if msg.message_id:
            self._consumed_followups.add(msg.message_id)

    def _clear_pending_for(self, msg: IncomingMessage) -> None:
        """Une légende corrigée arrive sous l'identité du message d'origine :
        la photo mise en attente n'est plus en faute, et le balayage
        périodique ne doit pas la sanctionner après coup."""
        pending = self._pending.get(msg.jid)
        if pending is not None and pending.message_id == msg.message_id:
            del self._pending[msg.jid]

    def _try_correction(self, msg: IncomingMessage, deja: list[Beer], now: datetime) -> Action:
        """Renumérote une bière déjà comptée dont la légende a été corrigée.

        C'est le droit à l'erreur promis dans l'avertissement « numéro
        sauté » : tant que la place visée est libre — ou seulement tenue par
        un « - » —, la bière s'y déplace, puis `restore_sequence` recolle la
        chaîne. Le tiret se décale donc tout seul vers le trou laissé
        derrière, et personne d'autre n'est prévenu : ceux qui ont posté
        après n'y sont pour rien.
        """
        from src.validator import parse_numbers  # import tardif : évite un cycle

        anciens = [beer.number for beer in deja]
        nouveaux = parse_numbers(msg.caption) if msg.caption else None
        if not nouveaux or list(nouveaux) == anciens:
            return Action.IGNORED_DUPLICATE

        if any(n != nouveaux[0] + i for i, n in enumerate(nouveaux)):
            return Action.IGNORED_DUPLICATE  # correction illisible : on garde l'existant

        a_liberer = []
        for number in nouveaux:
            occupant = self.db.get_beer(number)
            if occupant is None or number in anciens:
                continue
            if occupant.jid != PLACEHOLDER_JID:
                # La place est prise par la bière de quelqu'un d'autre :
                # corriger ici écraserait son travail.
                log.info(
                    "correction de %s refusée : le numéro %s est déjà pris par %s",
                    msg.message_id, number, occupant.jid,
                )
                return Action.IGNORED_DUPLICATE
            a_liberer.append(number)

        modele = deja[0]
        self.db.delete_beers(anciens + a_liberer)
        for number in nouveaux:
            self.db.insert_beer(
                Beer(
                    number=number,
                    jid=modele.jid,
                    message_id=msg.message_id,
                    posted_at=modele.posted_at,
                    source=modele.source,
                )
            )
        self.db.restore_sequence(now)
        # Corrigé avant le relevé : le trou n'a plus lieu d'être consigné.
        self._pending_gaps.pop(msg.message_id, None)
        log.info("bière(s) %s corrigée(s) en %s", anciens, list(nouveaux))
        return Action.CORRECTED

    def _is_collision(self, verdict, expected: int, now: datetime) -> bool:
        """Deux personnes postent le même numéro à quelques secondes
        d'écart : la seconde ne doit pas être sanctionnée pour ça."""

        if verdict.reason != "WRONG_NUMBER" or verdict.number != expected - 1:
            return False
        last = self.db.last_beer()
        return bool(last and (now - last.posted_at) < self.grace_period)

    def _ensure_member(self, msg: IncomingMessage) -> Member:
        member = self.db.get_member(msg.jid)
        if member is None:
            # Première apparition de ce JID : peut-être la même personne que
            # celle que l'import ne connaît que par son nom d'export. Si le
            # rapprochement est sans ambiguïté, elle récupère son historique
            # au lieu de repartir de zéro (§6.3).
            identity.adopt_history(self.db, msg.jid, msg.push_name)
            member = self.db.get_member(msg.jid)

        if member is None:
            member = Member(jid=msg.jid, push_name=msg.push_name, joined_at=self.clock.now())
            self.db.save_member(member)
        elif msg.push_name and member.push_name != msg.push_name:
            member.push_name = msg.push_name
            self.db.save_member(member)
        return member
