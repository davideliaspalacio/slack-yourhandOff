"""A quién falta saludar: el resumen diario de presentaciones sin respuesta (0051).

Antes era una sección del resumen del día; los tests de qué cuenta como "saludado"
vienen de `test_resumen_prioridad.py` y siguen diciendo lo mismo. Lo que cuidan:

1. Que solo traiga a quien de verdad no tiene saludo, comprobado en vivo contra Slack.
2. Que sea UN mensaje al día, reservado antes de publicar, y ninguno si no hay nadie.
3. Que vaya al canal de las introducciones, y que sin ese canal no publique nada (la
   sección sigue entonces en el resumen del día, como antes).
4. Los frenos de siempre, y que nada de esto lance.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from handoff_agent import db
from handoff_agent.delivery import resumen_saludos, slack_writer
from tests.slack_fakes import FakeReader
from tests.test_panel_rls import ALLOWED, STRANGER, as_user

OWNER = "UOWNER"
INTROS = "C0INTROS"
DESTINO = "C0HELLOS99"
NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """Bot configurado y `post_card` sustituido: lo publicado queda en la lista, con el
    canal al que se pidió mandar (None = el principal)."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "CHANDOFF")
    posted = []

    def post_card(blocks, text, canal=None):
        posted.append(
            {
                "blocks": blocks,
                "text": text,
                "canal": canal,
                "json": json.dumps(blocks, ensure_ascii=False),
            }
        )
        return canal or "CHANDOFF", f"1700000000.{len(posted):06d}"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    return posted


def ajuste(clave, valor):
    db.execute("update config set value = %s::jsonb where key = %s", (json.dumps(valor), clave))


def ts(horas: float) -> str:
    return f"{time.time() - horas * 3600:.6f}"


@pytest.fixture
def reader(conn, restore_config):
    """A cualquier hora del día toca resumen: la hora tiene sus propios tests."""
    ajuste("resumen_prioridad_hora", 0)
    ajuste("canal_introducciones", DESTINO)
    # La pausa tras un fallo es por proceso: cada test empieza sin ella.
    resumen_saludos._no_antes_de = None
    lector = FakeReader(owner=OWNER)
    lector.add_profile("UDANA", "Dana Reyes")
    lector.add_profile("UMIKE", "Mike Black")
    return lector


def persona(user="UDANA", nombre="Dana Reyes", empresa="Northwind", estado="investigado"):
    return db.fetch_one(
        "insert into prospects (slack_user_id, full_name, company_name, state) "
        "values (%s, %s, %s, %s) returning id::text as id",
        (user, nombre, empresa, estado),
    )["id"]


def presentacion(reader, user="UDANA", horas=5.0, en_slack=True, **extra):
    """Alguien se presentó y `signals/eventos.py` ya avisó de ello."""
    marca = ts(horas)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, %s, 'Hi all')",
        (INTROS, marca, user),
    )
    db.execute(
        "insert into eventos_canal (channel_id, ts, tipo, slack_user_id, estado, aviso_ts) "
        "values (%s, %s, 'presentacion', %s, 'publicada', '1.1')",
        (INTROS, marca, user),
    )
    if en_slack:
        reader.post(INTROS, user, "Hi all", marca, **extra)
    return marca


def fila():
    filas = db.fetch_all("select * from resumenes_saludos order by dia")
    return filas[-1] if filas else None


def acciones(nombre):
    return db.fetch_all("select * from agent_actions where action = %s", (nombre,))


def textos(publicado):
    return [
        b["text"]["text"] if b["type"] == "section" else b["elements"][0]["text"]
        for b in publicado["blocks"]
    ]


def enlace(marca):
    return f"https://fake.slack.com/archives/{INTROS}/p{marca.replace('.', '')}"


# ---------------------------------------------------------------------------------
# Cómo se ve
# ---------------------------------------------------------------------------------


def test_one_compact_message_with_name_company_age_and_link(reader, slack):
    persona("UDANA", "Dana Reyes", "Northwind")
    vieja = presentacion(reader, "UDANA", horas=30)
    nueva = presentacion(reader, "UMIKE", horas=5)

    assert resumen_saludos.publicar(reader=reader) == 2
    (resumen,) = slack
    assert textos(resumen) == [
        (
            "👋 *INTRODUCTIONS · no hello from you yet* (2)\n"
            # Lo más reciente primero; sin ficha, el nombre lo da Slack y no hay empresa.
            f"• *Mike Black* · introduced themselves 5 hours ago · <{enlace(nueva)}|Say hi in Slack>\n"
            "• *Dana Reyes* — Northwind · introduced themselves 30 hours ago · "
            f"<{enlace(vieja)}|Say hi in Slack>"
        ),
        resumen_saludos.PIE,
    ]
    # La notificación del móvil dice cuántos, nunca quién.
    assert resumen["text"] == "Introductions: 2 people are still waiting for a hello"


def test_one_person_reads_in_the_singular(reader, slack):
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert slack[0]["text"] == "Introductions: 1 person is still waiting for a hello"


def test_a_link_slack_would_not_take_is_left_out_and_the_line_still_goes(
    reader, slack, monkeypatch
):
    presentacion(reader)
    monkeypatch.setattr(reader, "permalink", lambda canal, ts: "javascript:alert(1)")
    assert resumen_saludos.publicar(reader=reader) == 1
    assert "javascript" not in slack[0]["json"]
    assert "• *Dana Reyes* · introduced themselves 5 hours ago" in textos(slack[0])[0]


def test_a_name_from_slack_cannot_break_the_block(reader, slack):
    reader.add_profile("UEVIL", "<!channel> *Eve* <https://evil.example|x>")
    presentacion(reader, "UEVIL")
    assert resumen_saludos.publicar(reader=reader) == 1
    assert "<!channel>" not in slack[0]["json"] and "<https://evil" not in slack[0]["json"]


def test_more_people_than_fit_are_counted_not_listed(reader, slack, monkeypatch):
    monkeypatch.setattr(resumen_saludos, "MAX_LINEAS", 2)
    for i in range(4):
        reader.add_profile(f"UP{i}", f"Persona {i}")
        presentacion(reader, f"UP{i}", horas=1 + i)
    assert resumen_saludos.publicar(reader=reader) == 4
    cuerpo = textos(slack[0])[0]
    assert cuerpo.startswith("👋 *INTRODUCTIONS · no hello from you yet* (4)")
    assert cuerpo.count("• ") == 2 and cuerpo.endswith("_+2 more not shown_")


# ---------------------------------------------------------------------------------
# A dónde va
# ---------------------------------------------------------------------------------


def test_without_the_introductions_channel_it_posts_nothing_and_spends_nothing(
    reader, slack, monkeypatch
):
    """Con la clave vacía todo es como antes: la sección va en el resumen del día
    (`test_resumen_prioridad.py`) y aquí no se publica, ni se pregunta nada a Slack."""
    ajuste("canal_introducciones", "")
    monkeypatch.setattr(reader, "owner_id", lambda: 1 / 0)
    llamadas = []

    def post_card(blocks, text):
        llamadas.append(text)
        return "CHANDOFF", "1700000000.000001"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 0
    assert llamadas == [] and slack == [] and fila() is None


def test_with_the_introductions_channel_it_goes_there(reader, slack):
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert slack[0]["canal"] == DESTINO
    guardada = fila()
    assert (guardada["channel_id"], guardada["message_ts"]) == (DESTINO, "1700000000.000001")
    (apunte,) = acciones(resumen_saludos.ACCION_PUBLICADO)
    assert apunte["payload"]["canal"] == DESTINO and apunte["payload"]["personas"] == 1


# ---------------------------------------------------------------------------------
# Quién cuenta como saludado: lo mismo que decía el resumen del día
# ---------------------------------------------------------------------------------


def test_an_introduction_he_reacted_to_is_done(reader, slack):
    presentacion(reader, reactions=[{"name": "wave", "users": [OWNER]}])
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == []


def test_an_introduction_he_replied_to_is_done(reader, slack):
    presentacion(reader, reply_users=[OWNER], reply_users_count=1)
    assert resumen_saludos.publicar(reader=reader) == 0


def test_with_threads_on_a_reply_in_the_intro_thread_is_a_hello(reader, slack):
    ajuste("leer_hilos", True)
    marca = presentacion(reader)
    reader.reply(INTROS, marca, OWNER, "Welcome Dana!", ts(1))
    assert resumen_saludos.publicar(reader=reader) == 0


def test_when_slack_cannot_tell_the_introduction_is_not_brought_up(reader, slack):
    """Ante la duda, no se recuerda."""
    presentacion(reader)
    reader.unavailable_channels.add(INTROS)
    assert resumen_saludos.publicar(reader=reader) == 0


def test_an_old_introduction_or_one_without_a_name_stays_out(reader, slack):
    presentacion(reader, "UDANA", horas=50)
    presentacion(reader, "USINNOMBRE", horas=3)
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == []


@pytest.mark.parametrize("estado", ["contactado", "cliente", "descartado"])
def test_an_introduction_from_someone_already_handled_stays_out(reader, slack, estado):
    persona("UDANA", "Dana Reyes", estado=estado)
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 0


def test_an_introduction_that_was_never_announced_is_not_remembered(reader, slack):
    marca = presentacion(reader)
    db.execute(
        "update eventos_canal set estado = 'omitida', aviso_ts = null where ts = %s", (marca,)
    )
    assert resumen_saludos.publicar(reader=reader) == 0


def test_one_that_fails_to_check_does_not_take_the_others_with_it(reader, slack, monkeypatch):
    presentacion(reader, "UDANA", horas=5)
    presentacion(reader, "UMIKE", horas=3)
    de_verdad = resumen_saludos.seguimiento_canal.contestado

    def contestado(lector, owner_id, pendiente):
        if pendiente.slack_user_id == "UMIKE":
            raise RuntimeError("boom")
        return de_verdad(lector, owner_id, pendiente)

    monkeypatch.setattr(resumen_saludos.seguimiento_canal, "contestado", contestado)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert "Dana Reyes" in slack[0]["json"] and "Mike" not in slack[0]["json"]


# ---------------------------------------------------------------------------------
# Una vez al día, reservando antes
# ---------------------------------------------------------------------------------


def test_only_one_a_day_and_another_the_next(reader, slack):
    presentacion(reader)
    ahora = datetime.now(UTC)
    assert resumen_saludos.publicar(ahora, reader) == 1
    assert resumen_saludos.publicar(ahora + timedelta(minutes=5), reader) == 0
    assert len(slack) == 1
    # Mañana sigue sin saludo (y dentro de las 48 horas): vuelve a salir.
    assert resumen_saludos.publicar(ahora + timedelta(days=1), reader) == 1
    assert len(slack) == 2


def test_with_nobody_waiting_nothing_is_posted_and_the_day_is_closed(reader, slack):
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == [] and fila()["estado"] == "vacio"
    # Alguien se presenta después: ya tuvo su aviso inmediato; hoy no hay resumen.
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == []


def test_the_day_is_reserved_before_publishing(reader, slack, monkeypatch):
    presentacion(reader)
    estados = []

    def post_card(blocks, text, canal=None):
        estados.append(fila()["estado"])
        return "CHANDOFF", "1700000000.000009"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert estados == ["reservado"]
    assert fila()["estado"] == "publicado" and fila()["personas"] == 1


def test_it_is_not_a_private_destination_so_it_may_fall_back(reader, slack, monkeypatch):
    """El canal de introducciones no es obligatorio: si falla, el escritor cae al
    principal. Aquí solo se comprueba que no se le pide lo contrario."""
    llamadas = []

    def post_card(blocks, text, **kwargs):
        llamadas.append(kwargs)
        return "CHANDOFF", "1700000000.000009"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert llamadas == [{"canal": DESTINO}]
    assert fila()["channel_id"] == "CHANDOFF"


def test_a_day_another_worker_already_holds_is_not_published_again(reader, slack):
    presentacion(reader)
    hoy = datetime.now(UTC).astimezone(NY).date()
    db.execute("insert into resumenes_saludos (dia, estado) values (%s, 'reservado')", (hoy,))
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == []


def test_a_slack_failure_is_retried_a_few_times_and_then_gives_up(reader, slack, monkeypatch):
    presentacion(reader)

    def boom(blocks, text, canal=None):
        raise RuntimeError("slack caído")

    monkeypatch.setattr(slack_writer, "post_card", boom)
    for _ in range(resumen_saludos.MAX_INTENTOS + 2):
        assert resumen_saludos.publicar(reader=reader) == 0
    guardada = fila()
    assert (guardada["estado"], guardada["intentos"]) == ("fallido", resumen_saludos.MAX_INTENTOS)
    assert len(acciones(resumen_saludos.ACCION_FALLIDO)) == resumen_saludos.MAX_INTENTOS


def test_after_a_slack_failure_the_next_pass_publishes(reader, slack, monkeypatch):
    presentacion(reader)
    de_verdad = slack_writer.post_card
    monkeypatch.setattr(slack_writer, "post_card", lambda *a, **k: 1 / 0)
    assert resumen_saludos.publicar(reader=reader) == 0
    monkeypatch.setattr(slack_writer, "post_card", de_verdad)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert fila()["estado"] == "publicado" and len(slack) == 1


# ---------------------------------------------------------------------------------
# La hora y los frenos: los mismos que el resumen del día
# ---------------------------------------------------------------------------------


def test_it_waits_for_the_hour_of_the_daily_brief_in_the_configured_time_zone(reader, slack):
    ajuste("resumen_prioridad_hora", 8)
    presentacion(reader)
    hoy = datetime.now(NY).replace(minute=0, second=0, microsecond=0)
    assert resumen_saludos.publicar(hoy.replace(hour=7).astimezone(UTC), reader) == 0
    assert fila() is None
    assert resumen_saludos.publicar(hoy.replace(hour=8).astimezone(UTC), reader) == 1


def test_with_the_daily_brief_switched_off_it_does_nothing(reader, slack):
    ajuste("resumen_prioridad_activo", False)
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == [] and fila() is None


def test_the_kill_switch_stops_it_and_leaves_one_trace_a_day(reader, slack):
    presentacion(reader)
    ajuste("kill_switch", True)
    assert resumen_saludos.publicar(reader=reader) == 0
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == [] and fila() is None
    assert len(acciones(resumen_saludos.ACCION_PARADA)) == 1


def test_without_a_reader_nothing_is_published_and_the_day_is_kept(reader, slack):
    presentacion(reader)
    assert resumen_saludos.publicar() == 0
    assert fila() is None
    assert resumen_saludos.publicar(reader=reader) == 1


def test_without_a_bot_token_nothing_is_published_and_the_day_is_kept(reader, slack, monkeypatch):
    presentacion(reader)
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    assert resumen_saludos.publicar(reader=reader) == 0
    assert slack == [] and fila() is None


def test_an_unexpected_failure_never_escapes(reader, monkeypatch):
    monkeypatch.setattr(resumen_saludos, "pendientes", lambda *a, **k: 1 / 0)
    assert resumen_saludos.publicar(reader=reader) == 0


def test_a_failure_before_the_reservation_is_not_retried_on_every_pass(reader, slack, monkeypatch):
    """Si Slack no dice quién es él, no se le pregunta en cada vuelta del bucle durante
    el resto del día: se espera media hora entre intentos."""
    presentacion(reader)
    preguntas = []

    def owner_id():
        preguntas.append(1)
        raise RuntimeError("slack caído")

    de_verdad = reader.owner_id
    monkeypatch.setattr(reader, "owner_id", owner_id)
    ahora = datetime.now(UTC)
    espera = resumen_saludos.MINUTOS_ENTRE_REINTENTOS
    for minutos in range(espera):
        assert resumen_saludos.publicar(ahora + timedelta(minutes=minutos), reader) == 0
    assert len(preguntas) == 1 and fila() is None
    assert resumen_saludos.publicar(ahora + timedelta(minutes=espera), reader) == 0
    assert len(preguntas) == 2
    # Slack vuelve: pasada la espera sale, y la pausa se levanta.
    monkeypatch.setattr(reader, "owner_id", de_verdad)
    assert resumen_saludos.publicar(ahora + timedelta(minutes=espera + 5), reader) == 0
    assert resumen_saludos.publicar(ahora + timedelta(minutes=2 * espera), reader) == 1
    assert resumen_saludos._no_antes_de is None


def test_it_never_asks_a_model(reader, slack, monkeypatch):
    from handoff_agent import llm

    monkeypatch.setattr(llm, "complete", lambda *a, **k: 1 / 0)
    presentacion(reader)
    assert resumen_saludos.publicar(reader=reader) == 1
    assert db.fetch_one("select count(*) as n from llm_calls")["n"] == 0


# ---------------------------------------------------------------------------------
# La tabla de la reserva
# ---------------------------------------------------------------------------------


def test_the_table_is_internal_bookkeeping_nobody_reads_from_the_panel(conn):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    db.execute("insert into resumenes_saludos (dia, estado) values (current_date, 'vacio')")
    for quien in (ALLOWED, STRANGER, None):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(quien, "select * from resumenes_saludos")
    assert db.fetch_one("select relrowsecurity from pg_class where relname = 'resumenes_saludos'")[
        "relrowsecurity"
    ]
