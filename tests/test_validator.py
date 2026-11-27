from datetime import datetime

import pytest

from src.gateway import IncomingMessage
from src.validator import parse_numbers, validate


def img_msg(caption, has_image=True):
    return IncomingMessage(
        message_id="m1",
        jid="a@s.whatsapp.net",
        push_name="Arthur",
        has_image=has_image,
        caption=caption,
        timestamp=datetime.now(),
    )


@pytest.mark.parametrize(
    "caption,expected,ok",
    [
        ("651", 651, True),
        (" 651 ", 651, True),
        ("0651", 651, True),
        ("#651", 651, True),
        ("651 ", 651, True),
        ("651 🍻", 651, True),  # emoji après le numéro : autorisé
        ("🍺 651", 651, True),  # emoji avant le numéro : autorisé
        ("la 651e", 651, True),  # quelques mots autour : autorisé
        ("650", 651, False),
        ("", 651, False),
    ],
)
def test_validate_caption(caption, expected, ok):
    assert validate(img_msg(caption), expected).ok is ok


def test_no_image_rejected_even_with_valid_caption():
    verdict = validate(img_msg("651", has_image=False), 651)
    assert verdict.ok is False
    assert verdict.reason == "NOT_AN_IMAGE"


def test_no_caption_rejected():
    verdict = validate(img_msg(None), 651)
    assert verdict.ok is False
    assert verdict.reason == "NO_CAPTION"


def test_caption_with_no_number_at_all_is_rejected():
    verdict = validate(img_msg("Bienvenue dans le groupe"), 651)
    assert verdict.ok is False
    assert verdict.reason == "CAPTION_NOT_NUMERIC"


def test_wrong_number_carries_the_parsed_number():
    verdict = validate(img_msg("650"), 651)
    assert verdict.reason == "WRONG_NUMBER"
    assert verdict.number == 650


def test_correct_number_returns_ok_verdict():
    verdict = validate(img_msg("651"), 651)
    assert verdict.ok is True
    assert verdict.number == 651


@pytest.mark.parametrize(
    "caption",
    ["658 659 660", "658, 659, 660", "658-659-660", "658,659,660"],
)
def test_multiple_consecutive_numbers_starting_at_expected_are_accepted(caption):
    # Vu sur les vraies données : quelqu'un rattrape plusieurs bières d'un
    # coup dans une seule photo. C'est autorisé.
    verdict = validate(img_msg(caption), 658)
    assert verdict.ok is True
    assert verdict.numbers == (658, 659, 660)


def test_multiple_numbers_ahead_of_the_counter_are_flagged_as_a_gap():
    # Séquence bien formée mais démarrée trop loin : ce n'est pas une faute
    # de numéro, c'est un trou — le moteur comble et prévient (§8.5).
    verdict = validate(img_msg("659 660 661"), 658)
    assert verdict.ok is False
    assert verdict.reason == "NUMBER_AHEAD"
    assert verdict.number == 659


def test_a_number_behind_the_counter_stays_a_wrong_number():
    verdict = validate(img_msg("657"), 658)
    assert verdict.ok is False
    assert verdict.reason == "WRONG_NUMBER"


def test_multiple_numbers_with_a_gap_are_rejected():
    # "181, 183" (182 manquant) n'est pas une séquence valide.
    verdict = validate(img_msg("181, 183"), 181)
    assert verdict.ok is False
    assert verdict.reason == "WRONG_NUMBER"


def test_multiple_numbers_with_a_bit_of_text_are_still_wrong_number():
    # Le texte autour reste dans la limite tolérée, mais 177 et 183 ne se
    # suivent pas : le rejet vient de la séquence, pas du texte.
    verdict = validate(img_msg("177, 183 la prochaine"), 177)
    assert verdict.ok is False
    assert verdict.reason == "WRONG_NUMBER"


def test_un_tiret_entre_deux_numeros_se_lit_comme_une_plage():
    # « 177 - 180 » désigne quatre bières, même avec un commentaire derrière.
    # C'est la notation qui a bloqué le compteur le 17/09 (« 1406-1417 »).
    verdict = validate(img_msg("177 - 180 la prochaine"), 177)
    assert verdict.ok is True
    assert verdict.numbers == (177, 178, 179, 180)


def test_short_comment_around_number_is_accepted_real_example():
    # Exemple vu tel quel sur les vraies données.
    verdict = validate(img_msg("17 rouge et vert ça fait jaune"), 17)
    assert verdict.ok is True
    assert verdict.numbers == (17,)


def test_too_much_text_around_number_is_rejected():
    caption = "651 je pense que c'est vraiment une super bonne bière du jour franchement"
    verdict = validate(img_msg(caption), 651)
    assert verdict.ok is False
    assert verdict.reason == "CAPTION_NOT_NUMERIC"


def test_single_number_verdict_still_carries_numbers_tuple():
    verdict = validate(img_msg("651"), 651)
    assert verdict.numbers == (651,)


@pytest.mark.parametrize("caption", ["829 (x4)", "829(x4)", "829 x4", "829 x 4", "829 [x4]"])
def test_batch_multiplier_expands_to_consecutive_run_ending_at_the_number(caption):
    # "829 (x4)" = les 4 dernières bières d'un coup : 826,827,828,829.
    verdict = validate(img_msg(caption), 826)
    assert verdict.ok is True
    assert verdict.numbers == (826, 827, 828, 829)


def test_batch_multiplier_rejected_when_run_does_not_start_at_expected():
    verdict = validate(img_msg("829 (x4)"), 827)
    assert verdict.ok is False
    assert verdict.reason == "WRONG_NUMBER"


@pytest.mark.parametrize("caption", ["6x9", "2x50cl", "50x20", "829 x40"])
def test_dimension_or_volume_is_not_read_as_a_batch_multiplier(caption):
    # « 6x9 », « 2x50cl »… ne doivent pas rattraper des dizaines de bières.
    verdict = validate(img_msg(caption), 6)
    assert verdict.ok is False


def test_un_trou_plausible_est_un_numero_saute():
    assert validate(img_msg("661"), 658).reason == "NUMBER_AHEAD"


def test_un_bond_invraisemblable_reste_une_faute():
    # « 700 » pour « 658 » : combler effacerait 42 bières derrière des « - ».
    assert validate(img_msg("700"), 658).reason == "WRONG_NUMBER"


def test_le_plafond_de_comblement_est_reglable():
    assert validate(img_msg("700"), 658, max_gap=50).reason == "NUMBER_AHEAD"
    assert validate(img_msg("660"), 658, max_gap=1).reason == "WRONG_NUMBER"


def test_un_numero_abrege_complete_le_precedent():
    """Cas réel du 10/09 : « 1106-07 » veut dire 1106 et 1107. Passé le
    millier, personne ne réécrit le numéro en entier."""
    assert parse_numbers("1106-07") == (1106, 1107)
    assert parse_numbers("1106-7") == (1106, 1107)
    assert parse_numbers("1106-07-08") == (1106, 1107, 1108)
    assert parse_numbers("1199-200") == (1199, 1200)


def test_un_numero_abrege_ne_se_complete_que_sur_le_suivant():
    """Le garde-fou : sans lui, « 1106 (2 bières) » deviendrait 1106, 1102."""
    assert parse_numbers("1106 (2 bières)") == (1106, 2)
    assert parse_numbers("1106 et 3 copains") == (1106, 3)


def test_les_suites_ecrites_en_entier_sont_inchangees():
    assert parse_numbers("1091-1092") == (1091, 1092)
    assert parse_numbers("999-1000") == (999, 1000)
    assert parse_numbers("563,564") == (563, 564)
    assert parse_numbers("2-3") == (2, 3)


def test_une_plage_rattrape_toutes_ses_bieres():
    """Cas réel du 17/09 : « 1406-1417 » veut dire 1406 à 1417, douze bières.
    Lu comme deux nombres non consécutifs, il a bloqué le compteur vingt
    bières durant."""
    assert parse_numbers("1406-1417") == tuple(range(1406, 1418))
    assert parse_numbers("1406 à 1417") == tuple(range(1406, 1418))
    assert parse_numbers("1406 - 1417") == tuple(range(1406, 1418))


def test_une_plage_invraisemblable_nest_pas_developpee():
    """Sans plafond, « 10, 500 » vaudrait 491 bières d'un coup."""
    assert parse_numbers("10, 500") == (10, 500)
    assert parse_numbers("1406-1500") == (1406, 1500)


def test_la_plage_ne_mange_pas_les_autres_notations():
    assert parse_numbers("1418-19") == (1418, 1419)        # abréviation
    assert parse_numbers("1106-07") == (1106, 1107)        # abréviation
    assert parse_numbers("1662, 1663, 1664") == (1662, 1663, 1664)
    assert parse_numbers("829 (x4)") == (826, 827, 828, 829)
