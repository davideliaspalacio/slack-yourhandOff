"""La historia de DMs con cada persona, en la lista de un evento (0048): solo el rastro
(con quién, cuándo, quién escribió último) y solo para los correos de la lista blanca."""

import json

import pytest

from handoff_agent import db
from tests.test_panel_rls import ALLOWED, STRANGER, as_user

DUENO = "anthony@example.com"


def permitir(*correos):
    db.execute(
        "update config set value = %s::jsonb where key = 'dm_historial_emails'",
        (json.dumps(list(correos)),),
    )


@pytest.fixture
def lista(conn, restore_config):
    """Ada contestó y espera respuesta; a Ben le escribió él. Con UFUERA hay DM pero no
    está en la lista, UBOT es un bot y UIDA ya salió del canal."""
    lista_id = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Cap Cana', 'C0RETIRO') "
        "returning id"
    )["id"]
    for uid, excluido, en_canal in (
        ("UADA", False, True),
        ("UBEN", None, True),
        ("USIN", False, True),
        ("UBOT", True, True),
        ("UIDA", False, False),
    ):
        db.execute(
            "insert into lista_asistentes (lista_id, slack_user_id, excluido, en_canal) "
            "values (%s, %s, %s, %s)",
            (lista_id, uid, excluido, en_canal),
        )
    for dm_id, uid, ts, de in (
        ("D0ADA", "UADA", "1700000500.000100", "otro"),
        ("D0BEN", "UBEN", "1700000100.000100", "dueno"),
        ("D0FUERA", "UFUERA", "1700000900.000100", "otro"),
        ("D0BOT", "UBOT", "1700000900.000100", "otro"),
        ("D0IDA", "UIDA", "1700000900.000100", "otro"),
    ):
        db.execute(
            "insert into dm_rastro (dm_id, slack_user_id, ultimo_ts, ultimo_de) "
            "values (%s, %s, %s, %s)",
            (dm_id, uid, ts, de),
        )
    db.execute("insert into panel_users (email) values (%s), (%s)", (ALLOWED, DUENO))
    permitir(DUENO)
    return lista_id


def historia(email, lista_id):
    filas = as_user(email, "select * from panel_lista_dms(%s) order by slack_user_id", (lista_id,))
    return [(f["slack_user_id"], f["ultimo_ts"], f["ultimo_de"]) for f in filas]


def ve(email):
    return as_user(email, "select panel_ve_dms() as ve")[0]["ve"]


def test_nobody_is_listed_until_someone_is_added_by_hand(conn):
    fila = db.fetch_one("select value from config where key = 'dm_historial_emails'")
    assert fila["value"] == []


def test_the_owner_sees_who_owes_the_reply_for_the_people_on_the_list(lista):
    assert historia(DUENO, lista) == [
        ("UADA", "1700000500.000100", "otro"),
        ("UBEN", "1700000100.000100", "dueno"),
    ]
    assert ve(DUENO) is True


def test_the_email_check_ignores_case_on_both_sides(lista):
    permitir(" Anthony@Example.com ")
    assert len(historia(DUENO.upper(), lista)) == 2


def test_an_emoji_reaction_counts_as_answered(lista):
    db.execute("update dm_rastro set respondido_con_emoji = true where dm_id = 'D0ADA'")
    filas = as_user(DUENO, "select * from panel_lista_dms(%s)", (lista,))
    assert {f["slack_user_id"]: f["respondido"] for f in filas} == {"UADA": True, "UBEN": False}


def test_anon_cannot_even_call_it():
    fila = db.fetch_one(
        "select has_function_privilege('anon', 'public.panel_lista_dms(uuid)', 'execute') as a, "
        "has_function_privilege('anon', 'public.panel_ve_dms()', 'execute') as b"
    )
    assert (fila["a"], fila["b"]) == (False, False)


def test_only_the_trail_comes_back_never_the_text(lista):
    db.execute(
        "insert into dm_mensajes (dm_id, ts, de, texto) "
        "values ('D0ADA', '1700000500.000100', 'otro', 'secreto')"
    )
    filas = as_user(DUENO, "select * from panel_lista_dms(%s)", (lista,))
    assert set(filas[0]) == {"slack_user_id", "ultimo_ts", "ultimo_de", "respondido"}
    assert "secreto" not in json.dumps(filas)


def test_a_panel_user_who_is_not_listed_gets_nothing(lista):
    assert historia(ALLOWED, lista) == []
    assert ve(ALLOWED) is False


def test_being_listed_is_not_enough_without_being_in_the_panel(lista):
    permitir(DUENO, STRANGER)
    assert historia(STRANGER, lista) == []
    assert ve(STRANGER) is False


def test_a_request_without_a_token_gets_nothing(lista):
    assert historia(None, lista) == []
    assert ve(None) is False


def test_the_history_of_one_list_does_not_come_out_in_another(lista):
    otra = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Otra', 'C0OTRA1') "
        "returning id"
    )["id"]
    assert historia(DUENO, otra) == []


def test_the_latest_conversation_wins_when_there_are_two(lista):
    db.execute(
        "insert into dm_rastro (dm_id, slack_user_id, ultimo_ts, ultimo_de) "
        "values ('D0ADA2', 'UADA', '1700000700.000100', 'dueno')"
    )
    assert historia(DUENO, lista)[0] == ("UADA", "1700000700.000100", "dueno")


@pytest.mark.parametrize("valor", ['"anthony@example.com"', "{}", "[1, null, {}]", "true", "[]"])
def test_a_malformed_or_empty_list_lets_nobody_in(lista, valor):
    db.execute("update config set value = %s::jsonb where key = 'dm_historial_emails'", (valor,))
    assert historia(DUENO, lista) == []
    assert ve(DUENO) is False


def test_a_panel_user_cannot_add_themselves_to_the_list(lista):
    cambiadas = as_user(
        ALLOWED,
        "update config set value = %s::jsonb where key = 'dm_historial_emails'",
        (json.dumps([ALLOWED]),),
    )
    assert cambiadas == 0
    assert historia(ALLOWED, lista) == []
