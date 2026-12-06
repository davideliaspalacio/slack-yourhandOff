"""Lo que cada persona de una lista de evento ha escrito en el club (0047)."""

import json

import psycopg
import pytest

from handoff_agent import db
from tests.test_panel_rls import ALLOWED, STRANGER, as_user

CANAL = "C0RETIRO"
INTROS = "C0INTROS"
GENERAL = "C0GENERAL"


@pytest.fixture
def lista(restore_config):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    db.execute(
        "update config set value = %s::jsonb where key = 'canal_presentaciones'",
        (json.dumps(INTROS),),
    )
    db.execute(
        "insert into canales (channel_id, nombre) values (%s, 'welcome-introductions')", (INTROS,)
    )
    lista_id = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Cap Cana', %s) returning id",
        (CANAL,),
    )["id"]
    for uid, excluido in (("UADA", False), ("UBEN", False), ("UBOT", True)):
        db.execute(
            "insert into lista_asistentes (lista_id, slack_user_id, excluido) values (%s, %s, %s)",
            (lista_id, uid, excluido),
        )
    return lista_id


def mensaje(uid, canal, ts, texto, hilo=None, status="archivado"):
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
        "values (%s, %s, %s, %s, %s, %s)",
        (canal, ts, uid, texto, hilo, status),
    )


def publicaciones(lista_id, email=ALLOWED):
    return as_user(email, "select * from panel_lista_publicaciones(%s)", (lista_id,))


def de(filas, uid):
    return [(f["es_intro"], f["texto"]) for f in filas if f["slack_user_id"] == uid]


def test_the_intro_comes_first_and_then_the_three_latest_messages(lista):
    mensaje("UADA", INTROS, "1700000100.000000", "Hi all, I'm Ada, I run Acme")
    for n in range(1, 6):
        mensaje("UADA", GENERAL, f"17000002{n}0.000000", f"post {n}")
    filas = publicaciones(lista)
    assert de(filas, "UADA") == [
        (True, "Hi all, I'm Ada, I run Acme"),
        (False, "post 5"),
        (False, "post 4"),
        (False, "post 3"),
    ]
    intro = filas[0]
    assert (intro["channel_id"], intro["canal"]) == (INTROS, "welcome-introductions")
    assert intro["ts"] == "1700000100.000000"
    # Un canal sin nombre guardado: viene el código y el panel enseña eso.
    assert (filas[1]["channel_id"], filas[1]["canal"]) == (GENERAL, None)


def test_a_reply_in_the_intros_channel_is_a_message_not_an_intro(lista):
    mensaje("UBEN", INTROS, "1700000300.000000", "Welcome Ada!", hilo="1700000100.000000")
    assert de(publicaciones(lista), "UBEN") == [(False, "Welcome Ada!")]


def test_their_own_posts_come_before_newer_thread_replies(lista):
    mensaje("UBEN", GENERAL, "1700000100.000000", "We are hiring a designer")
    mensaje("UBEN", GENERAL, "1700000200.000000", "Looking for a med spa CRM")
    for n in range(1, 4):
        mensaje("UBEN", INTROS, f"170000050{n}.000000", f"Welcome {n}!", hilo="1700000400.000000")
    assert de(publicaciones(lista), "UBEN") == [
        (False, "Welcome 3!"),
        (False, "Looking for a med spa CRM"),
        (False, "We are hiring a designer"),
    ]


def test_a_message_with_a_broken_ts_is_skipped_not_fatal(lista):
    mensaje("UADA", GENERAL, "not-a-ts", "broken")
    mensaje("UADA", GENERAL, "1700000100.000000", "fine")
    assert de(publicaciones(lista), "UADA") == [(False, "fine")]


def test_the_first_post_in_the_intros_channel_is_the_intro(lista):
    mensaje("UADA", INTROS, "1700000100.000000", "I'm Ada")
    mensaje("UADA", INTROS, "1700000900.000000", "PS: we are hiring")
    assert de(publicaciones(lista), "UADA") == [(True, "I'm Ada"), (False, "PS: we are hiring")]


def test_without_an_intros_channel_there_are_only_messages(lista):
    db.execute("update config set value = '\"\"'::jsonb where key = 'canal_presentaciones'")
    mensaje("UADA", INTROS, "1700000100.000000", "I'm Ada")
    assert de(publicaciones(lista), "UADA") == [(False, "I'm Ada")]


def test_system_notices_empty_posts_and_people_off_the_list_are_left_out(lista):
    mensaje("UADA", GENERAL, "1700000100.000000", "<@UADA> has joined", status="ignorado")
    mensaje("UADA", GENERAL, "1700000200.000000", "   ")
    mensaje("UADA", GENERAL, "1700000300.000000", None)
    mensaje("UBOT", GENERAL, "1700000400.000000", "beep")
    mensaje("UOTRA", GENERAL, "1700000500.000000", "not at the event")
    db.execute("update lista_asistentes set en_canal = false where slack_user_id = 'UBEN'")
    mensaje("UBEN", GENERAL, "1700000600.000000", "left the channel")
    # Nadie tiene nada que enseñar: la lista viene vacía, no inventada.
    assert publicaciones(lista) == []


def test_another_list_does_not_bring_these_people(lista):
    mensaje("UADA", GENERAL, "1700000100.000000", "hello")
    otra = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Otra', 'C0OTRA1') "
        "returning id"
    )["id"]
    assert publicaciones(otra) == []


def test_a_huge_message_is_cut(lista):
    mensaje("UADA", GENERAL, "1700000100.000000", "x" * 9000)
    assert len(publicaciones(lista)[0]["texto"]) == 4000


def test_a_stranger_cannot_read_what_people_posted(lista):
    mensaje("UADA", GENERAL, "1700000100.000000", "hello")
    for email in (STRANGER, None):
        with pytest.raises(psycopg.errors.RaiseException):
            publicaciones(lista, email)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction() as cur:
        cur.execute("set local role anon")
        cur.execute("select * from panel_lista_publicaciones(%s)", (lista,))
