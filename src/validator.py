"""Regles de conformite d'un message : image + legende = numero(s) attendu(s).

Une legende peut lister plusieurs numeros a la suite ("658 659 660",
"181, 182, 183") : c'est autorise quand quelqu'un rattrape plusieurs bieres
d'un coup dans une seule photo. Pour etre valide, ces numeros doivent former
une sequence strictement consecutive qui demarre exactement au compteur
attendu.

Du texte ou des emojis peuvent entourer le(s) numero(s) ("651 🍻",
"la 651e", "17 rouge et vert ca fait jaune" -- vu sur les vraies donnees),
tant que ca reste court : au-dela de MAX_EXTRA_WORDS mots hors numeros,
la legende est consideree trop chargee et rejetee.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.gateway import IncomingMessage

# Caracteres retires avant de chercher les numeros : espace insecable
# (U+00A0), espace fine insecable (U+202F) et un '#' devant le numero
# (courant sur les exports WhatsApp reels : "#651").
_NOISE_CHARS = (" ", " ", "#")

_DIGITS_RE = re.compile(r"\d+")

# Rattrapage en lot : « 829 (x4) » = 4 bières consécutives dont la dernière
# porte le numéro 829, donc 826,827,828,829. Tolère « 829x4 », « 829 x 4 »,
# « 829 [x4] ». Le lookahead évite de confondre avec une dimension ou un
# volume (« 6x9 », « 2x50cl ») ; le nombre de bières est borné plus bas.
_MULTIPLIER_RE = re.compile(
    r"(?P<end>\d+)\s*[(\[]?\s*x\s*(?P<count>\d{1,2})(?![A-Za-z\d])\s*[)\]]?",
    re.IGNORECASE,
)
# Une seule photo ne rattrape pas des dizaines de bières : au-delà, c'est
# sûrement autre chose qu'un multiplicateur.
_MULTIPLIER_MAX_COUNT = 12

# "quelques mots" de texte/emoji tolérés autour du/des numéro(s). Calibré sur
# les vraies légendes observées (1 à 6 mots, ex. "rouge et vert ça fait jaune").
MAX_EXTRA_WORDS = 6

# Au-delà, un numéro en avance n'est plus un trou plausible mais une faute de
# frappe (« 47 » pour « 13 ») : le comblement effacerait des dizaines de
# bières derrière des lignes « - ». Volontairement serré — le retard du bot
# sur le groupe se rattrape par un réimport, pas par ce mécanisme, qui ne
# vise que le numéro réellement sauté par quelqu'un.
MAX_GAP = 5


@dataclass
class Verdict:
    ok: bool
    reason: str | None = None
    number: int | None = None  # premier numero de la legende (compat / collision)
    numbers: tuple[int, ...] = field(default_factory=tuple)  # tous les numeros, dans l'ordre


# Rattrapage ecrit en plage : « 1406-1417 » = 1406 a 1417. Le separateur
# peut etre un tiret (droit, demi-cadratin, cadratin) ou un « a ».
_RANGE_RE = re.compile(r"(?P<debut>\d+)\s*(?:[-–—]|[àa])\s*(?P<fin>\d+)")


def _as_range(cleaned: str, tokens: list[str]) -> tuple[int, ...] | None:
    """Developpe « 1406-1417 » en ses douze numeros, ou None.

    Le meme tiret sert a deux notations : une paire consecutive
    (« 1091-1092 ») et une plage (« 1406-1417 »). Les deux se lisent pareil
    des qu'on developpe la plage, du moment qu'elle reste plausible — sans
    le plafond, « 10, 500 » vaudrait 491 bieres d'un coup.

    Deux nombres et rien d'autre : « 1662, 1663, 1664 » enumere deja tout,
    et « 1106-07 » abrege le second au lieu de borner une plage (fin plus
    petit que debut, donc largeur negative : ce n'est pas une plage).
    """
    if len(tokens) != 2:
        return None
    match = _RANGE_RE.search(cleaned)
    if match is None:
        return None
    debut, fin = int(match["debut"]), int(match["fin"])
    largeur = fin - debut + 1
    if not 2 <= largeur <= _MULTIPLIER_MAX_COUNT:
        return None
    return tuple(range(debut, fin + 1))


def _expand_shorthand(tokens: list[str]) -> tuple[int, ...]:
    """Complete les numeros abreges d'une suite : « 1106-07 » = 1106, 1107.

    Ecrire la suite en entier est fastidieux passe le millier, et beaucoup
    n'ecrivent que les derniers chiffres du second numero (« 1106-07 »,
    « 1199-200 »). On ne complete que si le resultat tombe exactement sur le
    numero suivant : sans ce garde-fou, « 1106 (2 bieres) » deviendrait
    1106, 1102.
    """
    numbers = [int(tokens[0])]
    for token in tokens[1:]:
        precedent = numbers[-1]
        socle = str(precedent)
        valeur = int(token)
        if len(token) < len(socle):
            complet = int(socle[: len(socle) - len(token)] + token)
            if complet == precedent + 1:
                valeur = complet
        numbers.append(valeur)
    return tuple(numbers)


def parse_numbers(caption: str) -> tuple[int, ...] | None:
    """Extrait le ou les numéros d'une légende, en tolérant du texte/emoji
    autour tant qu'il en reste peu. Retourne None si aucun numéro n'est
    trouvé, ou si trop de texte l'entoure."""

    cleaned = caption.strip()
    for ch in _NOISE_CHARS:
        cleaned = cleaned.replace(ch, "")

    mult = _MULTIPLIER_RE.search(cleaned)
    if mult:
        end, count = int(mult["end"]), int(mult["count"])
        remainder = cleaned[: mult.start()] + cleaned[mult.end() :]
        looks_like_batch = (
            2 <= count <= min(_MULTIPLIER_MAX_COUNT, end)
            and len([w for w in remainder.split() if w.strip(",.-")]) <= MAX_EXTRA_WORDS
        )
        if looks_like_batch:
            return tuple(range(end - count + 1, end + 1))
        # multiplicateur douteux (« 6x9 », « 2x50cl »…) : on retombe sur
        # l'extraction classique des chiffres ci-dessous.

    tokens = _DIGITS_RE.findall(cleaned)
    if not tokens:
        return None

    plage = _as_range(cleaned, tokens)
    numbers = plage if plage is not None else _expand_shorthand(tokens)

    remainder = _DIGITS_RE.sub(" ", cleaned)
    extra_words = [w for w in remainder.split() if w.strip(",.-")]
    if len(extra_words) > MAX_EXTRA_WORDS:
        return None

    return numbers


def validate(msg: IncomingMessage, expected: int, max_gap: int = MAX_GAP) -> Verdict:
    if not msg.has_image:
        return Verdict(False, "NOT_AN_IMAGE")

    caption = (msg.caption or "").strip()
    if not caption:
        return Verdict(False, "NO_CAPTION")

    numbers = parse_numbers(caption)
    if numbers is None:
        return Verdict(False, "CAPTION_NOT_NUMERIC")

    first = numbers[0]
    is_consecutive = all(n == first + i for i, n in enumerate(numbers))

    if not is_consecutive:
        return Verdict(False, "WRONG_NUMBER", number=first, numbers=numbers)

    if expected < first <= expected + max_gap:
        # Numéro sauté : la légende est bien formée, elle démarre juste trop
        # loin. Ce n'est pas une faute de la même nature qu'un numéro faux —
        # le moteur comble le trou et prévient, il ne sanctionne pas.
        return Verdict(False, "NUMBER_AHEAD", number=first, numbers=numbers)

    if first != expected:
        return Verdict(False, "WRONG_NUMBER", number=first, numbers=numbers)

    return Verdict(True, number=first, numbers=numbers)
