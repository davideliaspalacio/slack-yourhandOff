"""Cómo acabó cada contacto (0055): el hilo tras "Contacted", su resultado, la nota, el
recordatorio de "Waiting on their reply" y la escritura en HubSpot.

Lo que cuidan estos tests:

1. Apagado (`resultado_activo`), nada cambia: ni hilo, ni fila, ni clic con efecto.
2. Un "Contacted" abre UN hilo, bajo su mismo mensaje; dos clics no abren dos.
3. Lo que sale de un mensaje directo solo tiene hilo en el canal privado.
4. Nada de esto puede costar el clic: Slack caído, base caída, ventana rechazada.
5. El recordatorio de espera sale una vez, en horario, y nunca con texto de un DM.
6. HubSpot recibe cada resultado una sola vez, y nunca se crea a nadie desde aquí.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from slack_sdk.errors import SlackApiError

from handoff_agent import db, llm, untrusted
from handoff_agent.crm import hubspot_resultado
from handoff_agent.delivery import (
    acciones_linea,
    prioridad,
    resultado_contacto,
    rojos,
    slack_writer,
)
from handoff_agent.ingest import loop
from handoff_agent.tools import hubspot
from handoff_agent.web import app as web_app
from tests.test_rojos import AG, DMS, PRINCIPAL, FakeBot, ajuste, persona
from tests.test_web_buttons import SECRET, _post

TARJETA = "1700000100.000100"
# Un martes a las 15:00 UTC: las 10 de la mañana en Nueva York, en horario.
EN_HORARIO = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
DE_NOCHE = datetime(2026, 12, 15, 4, 0, tzinfo=UTC)


@pytest.fixture
def bot(monkeypatch, conn, restore_config):
    """El escritor de verdad con un Slack falso debajo, y el interruptor encendido."""
    fake = FakeBot()
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", PRINCIPAL)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setattr(slack_writer, "_client", lambda: fake)
    slack_writer._ya_anotado.clear()
    resultado_contacto._sugeridas.clear()
    ajuste("resultado_activo", True)
    return fake


@pytest.fixture
def client(bot):
    return TestClient(web_app.app)


@pytest.fixture
def modelo(monkeypatch):
    estado = SimpleNamespace(
        respuesta={"mensaje": "Hi Ada, any thoughts on my last note? Happy to adapt."},
        llamadas=[],
    )

    def complete(prompt, **kwargs):
        estado.llamadas.append({"prompt": prompt, **kwargs})
        r = estado.respuesta
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(text=r if isinstance(r, str) else json.dumps(r))

    monkeypatch.setattr(llm, "complete", complete)
    return estado


def enviar(client, payload):
    return _post(client, ("payload=" + json.dumps(payload)).encode())


def contactado(client, pid, canal=PRINCIPAL, ts=TARJETA, user=AG):
    """El botón "Contacted" de una tarjeta."""
    return enviar(
        client,
        {
            "type": "block_actions",
            "user": {"id": user, "username": "anthony"},
            "channel": {"id": canal},
            "actions": [{"action_id": "contactado", "value": pid}],
            "message": {"ts": ts, "blocks": [{"type": "actions", "elements": []}]},
        },
    )


def contactado_en_linea(client, pid, conversacion=None, canal=PRINCIPAL, ts=TARJETA):
    """ "Contacted" en el menú de una línea del resumen del día."""
    block_id = acciones_linea.block_id(pid, conversacion)
    return enviar(
        client,
        {
            "type": "block_actions",
            "user": {"id": AG, "username": "anthony"},
            "channel": {"id": canal},
            "actions": [
                {
                    "action_id": acciones_linea.ACTION_ID,
                    "block_id": block_id,
                    "type": "overflow",
                    "selected_option": {"value": f"contactado|{pid}"},
                }
            ],
            "message": {
                "ts": ts,
                "blocks": [
                    {
                        "type": "section",
                        "block_id": block_id,
                        "text": {"type": "mrkdwn", "text": "Ada"},
                    }
                ],
            },
        },
    )


def pulsar(client, mensaje, etiqueta, canal=PRINCIPAL, user=AG, trigger="trig.1"):
    """Un clic en un botón de un mensaje del hilo (`mensaje` es lo que se publicó)."""
    fila = next(b for b in mensaje["blocks"] if b["type"] == "actions")
    boton = next(e for e in fila["elements"] if e["text"]["text"] == etiqueta)
    return enviar(
        client,
        {
            "type": "block_actions",
            "trigger_id": trigger,
            "user": {"id": user, "username": "anthony"},
            "channel": {"id": canal},
            "actions": [
                {
                    "action_id": boton["action_id"],
                    "value": boton["value"],
                    "block_id": fila["block_id"],
                }
            ],
            "message": {
                "ts": mensaje.get("ts", "1700000000.000001"),
                "thread_ts": mensaje.get("thread_ts"),
                "blocks": mensaje["blocks"],
            },
        },
    )


def mandar_nota(client, fila_id, texto, user=AG, callback=resultado_contacto.CALLBACK_NOTA):
    return enviar(
        client,
        {
            "type": "view_submission",
            "user": {"id": user, "username": "anthony"},
            "view": {
                "callback_id": callback,
                "private_metadata": fila_id,
                "state": {
                    "values": {"nota": {"texto": {"type": "plain_text_input", "value": texto}}}
                },
            },
        },
    )


def filas():
    return db.fetch_all("select * from resultados_contacto order by created_at, id")


def fila():
    (unica,) = filas()
    return unica


def etiquetas(mensaje):
    return [
        e["text"]["text"]
        for b in mensaje["blocks"]
        if b["type"] == "actions"
        for e in b["elements"]
    ]


def abierto(client, bot, nombre="Ada Ruiz", **kwargs):
    """Una persona con su "Contacted" pulsado: devuelve su id y la pregunta publicada."""
    pid = persona(nombre=nombre)
    assert contactado(client, pid, **kwargs).status_code == 200
    # El repintado de la propia tarjeta no es de lo que se habla aquí.
    bot.updated.clear()
    return pid, {**bot.posted[-1], "ts": fila()["hilo_ts"]}


def en_espera(client, bot, hace_dias=4, **kwargs):
    """Un contacto en "Waiting on their reply" desde hace `hace_dias`."""
    pid, pregunta = abierto(client, bot, **kwargs)
    pulsar(client, pregunta, "Waiting on their reply", canal=pregunta["channel"])
    db.execute(
        "update resultados_contacto set resultado_at = %s",
        (EN_HORARIO - timedelta(days=hace_dias),),
    )
    bot.posted.clear()
    bot.updated.clear()
    return pid


def rota(monkeypatch, modulo):
    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(
        modulo,
        "db",
        SimpleNamespace(fetch_one=boom, fetch_all=boom, execute=boom, transaction=boom),
    )


# ---------------------------------------------------------------------------------
# La pregunta
# ---------------------------------------------------------------------------------


def test_switched_off_contacted_works_exactly_as_before(client, bot):
    ajuste("resultado_activo", False)
    pid = persona()
    assert contactado(client, pid).status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    assert bot.posted == [] and filas() == []


def test_the_switch_ships_off(conn):
    assert rojos.DEFECTOS["resultado_activo"] is False


def test_contacted_on_a_card_opens_one_thread_under_that_card(client, bot):
    pid, pregunta = abierto(client, bot)
    assert pregunta["channel"] == PRINCIPAL and pregunta["thread_ts"] == TARJETA
    assert "reply_broadcast" not in pregunta
    assert pregunta["blocks"][0]["text"]["text"] == f"<@{AG}> how did it go with *Ada Ruiz*?"
    assert pregunta["text"] == "How did it go with Ada Ruiz?"
    assert etiquetas(pregunta) == [
        "Call booked",
        "Waiting on their reply",
        "Not a fit",
        "Add a note",
    ]
    guardada = fila()
    assert str(guardada["prospect_id"]) == pid
    assert (guardada["channel_id"], guardada["message_ts"]) == (PRINCIPAL, TARJETA)
    assert guardada["estado"] == "publicado" and guardada["hilo_ts"]
    assert guardada["contactado_por"] == AG and guardada["de_dms"] is False
    assert guardada["resultado"] is None and guardada["hubspot_estado"] is None
    # Cada botón lleva el id de la fila y un `action_id` con el prefijo de este módulo.
    botones = pregunta["blocks"][1]["elements"]
    assert {b["value"] for b in botones} == {str(guardada["id"])}
    assert all(b["action_id"].startswith("resultado_") for b in botones)


def test_a_second_contacted_on_the_same_message_does_not_open_a_second_thread(client, bot):
    pid, _ = abierto(client, bot)
    assert contactado(client, pid).status_code == 200
    assert contactado(client, pid, user="U0OTHER123").status_code == 200
    assert len(bot.posted) == 1 and len(filas()) == 1


def test_the_same_person_on_another_message_gets_its_own_thread(client, bot):
    pid, _ = abierto(client, bot)
    contactado(client, pid, ts="1700000200.000200")
    assert [p["thread_ts"] for p in bot.posted] == [TARJETA, "1700000200.000200"]


def test_the_thread_links_the_red_alert_that_contacted_just_closed(client, bot):
    pid = persona()
    aviso = rojos.registrar(PRINCIPAL, TARJETA, prioridad.RESEARCH, pid)
    contactado(client, pid)
    assert str(fila()["aviso_rojo_id"]) == aviso


def test_an_old_closed_alert_is_not_taken_for_this_contact(client, bot):
    pid = persona()
    rojos.registrar(PRINCIPAL, "1600000000.000001", prioridad.RESEARCH, pid)
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG, ahora=datetime.now(UTC) - timedelta(days=3))
    contactado(client, pid)
    assert fila()["aviso_rojo_id"] is None


def test_contacted_on_a_daily_brief_line_opens_the_thread_under_the_brief(client, bot):
    pid = persona()
    assert contactado_en_linea(client, pid).status_code == 200
    (pregunta,) = bot.posted
    assert pregunta["thread_ts"] == TARJETA and pregunta["channel"] == PRINCIPAL
    assert fila()["de_dms"] is False


def test_a_dm_line_outside_the_private_channel_gets_no_thread(client, bot):
    """Sin canal privado las líneas de conversaciones van al principal: ahí no se abre
    ningún hilo que hable de un mensaje directo."""
    pid = persona()
    assert contactado_en_linea(client, pid, conversacion="dm:DADA").status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    assert bot.posted == [] and filas() == []


def test_a_dm_line_in_the_private_channel_keeps_its_thread_there(client, bot):
    ajuste("canal_dms", DMS)
    pid = persona()
    assert contactado_en_linea(client, pid, conversacion="dm:DADA", canal=DMS).status_code == 200
    (pregunta,) = bot.posted
    assert pregunta["channel"] == DMS and pregunta["thread_ts"] == TARJETA
    assert fila()["de_dms"] is True


def test_a_card_of_a_dm_alert_outside_the_private_channel_gets_no_thread(client, bot):
    """Un aviso rojo que sale de sus DMs y vive en el principal (se publicó sin canal
    privado): su "Contacted" no abre hilo."""
    pid = persona()
    rojos.registrar(PRINCIPAL, TARJETA, prioridad.RESPONDER, pid)
    assert contactado(client, pid).status_code == 200
    assert bot.posted == [] and filas() == []


def test_anything_in_the_private_channel_is_private(client, bot):
    ajuste("canal_dms", DMS)
    pid = persona()
    contactado(client, pid, canal=DMS)
    assert bot.posted[0]["channel"] == DMS and fila()["de_dms"] is True


def test_slack_failing_never_costs_the_click_and_a_later_click_retries(client, bot):
    bot.errores[PRINCIPAL] = RuntimeError("slack caído")
    pid = persona()
    assert contactado(client, pid).status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    assert fila()["estado"] == "fallido" and bot.posted == []
    bot.errores.clear()
    assert contactado(client, pid).status_code == 200
    assert len(bot.posted) == 1 and fila()["estado"] == "publicado"


def test_a_channel_that_rejects_the_thread_never_falls_back_elsewhere(client, bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = "not_in_channel"
    pid = persona()
    assert contactado(client, pid, canal=DMS).status_code == 200
    assert bot.posted == [] and fila()["estado"] == "fallido"


def test_the_kill_switch_stops_the_thread(client, bot):
    ajuste("kill_switch", True)
    pid = persona()
    assert contactado(client, pid).status_code == 200
    assert bot.posted == [] and filas() == []


def test_without_a_bot_token_nothing_is_reserved(client, bot, monkeypatch):
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    pid = persona()
    assert contactado(client, pid).status_code == 200
    assert filas() == []


def test_a_database_failure_in_the_hook_never_costs_the_click(client, bot, monkeypatch):
    pid = persona()
    rota(monkeypatch, resultado_contacto)
    assert contactado(client, pid).status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    assert db.fetch_one("select count(*) as n from agent_actions where action = 'boton_pulsado'")[
        "n"
    ]
    assert bot.posted == []


def test_a_message_without_a_real_ts_opens_nothing(bot):
    pid = persona()
    resultado_contacto.tras_contactado(pid, PRINCIPAL, {"ts": "no-es-un-ts"}, {"id": AG})
    resultado_contacto.tras_contactado(pid, PRINCIPAL, None, {"id": AG})
    resultado_contacto.tras_contactado(None, PRINCIPAL, {"ts": TARJETA}, {"id": AG})
    assert bot.posted == [] and filas() == []


def test_a_name_cannot_smuggle_a_mention_into_the_thread(client, bot):
    _, pregunta = abierto(client, bot, nombre="<!channel> Ada")
    assert "<!channel>" not in json.dumps(pregunta["blocks"])
    assert "<!channel>" not in pregunta["text"]


# ---------------------------------------------------------------------------------
# El resultado
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("etiqueta", "resultado", "quedan"),
    [
        ("Call booked", "llamada_agendada", ["Add a note"]),
        # Es el resultado que cambia: se puede decir sin esperar al recordatorio.
        (
            "Waiting on their reply",
            "esperando_respuesta",
            ["Call booked", "Not a fit", "Add a note"],
        ),
        ("Not a fit", "no_encaja", ["Add a note"]),
    ],
)
def test_choosing_an_outcome_stores_it_and_keeps_only_the_buttons_that_still_apply(
    client, bot, etiqueta, resultado, quedan
):
    pid, pregunta = abierto(client, bot)
    assert pulsar(client, pregunta, etiqueta).status_code == 200
    guardada = fila()
    assert guardada["resultado"] == resultado and guardada["resultado_por"] == AG
    assert guardada["resultado_at"] is not None
    assert guardada["hubspot_estado"] == "pendiente"
    (repintado,) = bot.updated
    assert (repintado["channel"], repintado["ts"]) == (PRINCIPAL, guardada["hilo_ts"])
    assert etiquetas(repintado) == quedan
    texto = repintado["blocks"][0]["text"]["text"]
    assert etiqueta in texto and f"by <@{AG}>" in texto and "*Ada Ruiz*" in texto
    apunte = db.fetch_one("select payload from agent_actions where action = 'resultado_contacto'")
    assert apunte["payload"]["resultado"] == resultado
    assert rojos.historial(pid)["resultado"] == resultado


def test_not_a_fit_behaves_like_not_qualified(client, bot):
    pid = persona()
    otro = rojos.registrar(PRINCIPAL, "1700000300.000300", prioridad.PIDIERON, pid)
    contactado(client, pid)
    # Un aviso rojo que llegó después del "Contacted" y sigue abierto.
    nuevo = rojos.registrar(PRINCIPAL, "1700000400.000400", prioridad.PIDIERON, pid)
    pulsar(client, {**bot.posted[-1]}, "Not a fit")
    ficha = db.fetch_one("select state, descarte_motivo from prospects where id = %s", (pid,))
    assert (ficha["state"], ficha["descarte_motivo"]) == ("descartado", "no_califica")
    assert rojos.obtener(otro)["cierre_motivo"] == "contactado"
    assert rojos.obtener(nuevo)["cierre_motivo"] == "no_califica"
    apuntes = db.fetch_all("select payload from agent_actions where action = 'boton_pulsado'")
    assert [a["payload"]["accion"] for a in apuntes] == ["contactado", "no_califica"]


def test_the_other_outcomes_leave_the_person_contacted(client, bot):
    pid, pregunta = abierto(client, bot)
    pulsar(client, pregunta, "Call booked")
    ficha = db.fetch_one("select state, descarte_motivo from prospects where id = %s", (pid,))
    assert (ficha["state"], ficha["descarte_motivo"]) == ("contactado", None)


def test_a_final_outcome_is_not_overwritten_by_a_stale_click(client, bot):
    _, pregunta = abierto(client, bot)
    pulsar(client, pregunta, "Call booked")
    assert pulsar(client, pregunta, "Not a fit", user="U0OTHER123").status_code == 200
    assert fila()["resultado"] == "llamada_agendada" and fila()["resultado_por"] == AG
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    # El mensaje viejo se repinta igual con lo que de verdad hay guardado.
    assert "Call booked" in bot.updated[-1]["blocks"][0]["text"]["text"]


def test_waiting_can_move_on_to_a_final_outcome(client, bot):
    _, pregunta = abierto(client, bot)
    pulsar(client, pregunta, "Waiting on their reply")
    pulsar(client, pregunta, "Call booked")
    assert fila()["resultado"] == "llamada_agendada"


@pytest.mark.parametrize("valor", ["no-es-un-uuid", "00000000-0000-0000-0000-000000000000", None])
def test_a_forged_value_does_nothing(client, bot, valor):
    _, pregunta = abierto(client, bot)
    pregunta["blocks"][1]["elements"][0]["value"] = valor
    assert pulsar(client, pregunta, "Call booked").status_code == 200
    assert fila()["resultado"] is None and bot.updated == []


def test_a_click_from_another_channel_does_nothing(client, bot):
    ajuste("canal_dms", DMS)
    _, pregunta = abierto(client, bot)
    assert pulsar(client, pregunta, "Call booked", canal=DMS).status_code == 200
    assert fila()["resultado"] is None and bot.updated == []


def test_an_unknown_action_with_the_prefix_does_nothing(client, bot):
    _, pregunta = abierto(client, bot)
    pregunta["blocks"][1]["elements"][0]["action_id"] = "resultado_inventado"
    assert pulsar(client, pregunta, "Call booked").status_code == 200
    assert fila()["resultado"] is None


def test_switched_off_the_buttons_do_nothing(client, bot):
    _, pregunta = abierto(client, bot)
    ajuste("resultado_activo", False)
    assert pulsar(client, pregunta, "Not a fit").status_code == 200
    assert pulsar(client, pregunta, "Add a note").status_code == 200
    assert fila()["resultado"] is None and bot.modales == []
    assert db.fetch_one("select state from prospects")["state"] == "contactado"


def test_a_failed_repaint_does_not_lose_the_outcome(client, bot, monkeypatch):
    _, pregunta = abierto(client, bot)
    monkeypatch.setattr(bot, "chat_update", lambda **k: 1 / 0)
    assert pulsar(client, pregunta, "Call booked").status_code == 200
    assert fila()["resultado"] == "llamada_agendada"


def test_a_database_failure_on_a_click_is_still_a_200(client, bot, monkeypatch):
    _, pregunta = abierto(client, bot)
    rota(monkeypatch, resultado_contacto)
    assert pulsar(client, pregunta, "Call booked").status_code == 200


# ---------------------------------------------------------------------------------
# La nota
# ---------------------------------------------------------------------------------


def test_add_a_note_opens_a_modal_for_whoever_clicked(client, bot):
    _, pregunta = abierto(client, bot)
    assert pulsar(client, pregunta, "Add a note", trigger="trig.9").status_code == 200
    (modal,) = bot.modales
    vista = modal["view"]
    assert modal["trigger_id"] == "trig.9"
    assert vista["callback_id"] == "resultado_nota"
    assert vista["private_metadata"] == str(fila()["id"])
    assert vista["title"]["text"] == "Add a note" and vista["submit"]["text"] == "Save"
    assert vista["blocks"][0]["label"]["text"] == "Note about Ada Ruiz"
    assert vista["blocks"][0]["element"]["max_length"] == rojos.NOTA_CHARS
    # No publica nada ni cambia el resultado.
    assert len(bot.posted) == 1 and fila()["resultado"] is None


def test_a_submitted_note_is_stored_and_shown_and_the_buttons_stay(client, bot):
    abierto(client, bot)
    fila_id = str(fila()["id"])
    assert mandar_nota(client, fila_id, "  Call on Thursday <!channel>  ").status_code == 200
    guardada = fila()
    assert guardada["nota"] == "Call on Thursday <!channel>"
    assert guardada["nota_por"] == AG and guardada["nota_at"] is not None
    assert guardada["hubspot_estado"] == "pendiente" and guardada["resultado"] is None
    (repintado,) = bot.updated
    assert repintado["ts"] == guardada["hilo_ts"]
    texto = repintado["blocks"][0]["text"]["text"]
    assert "Call on Thursday" in texto and "<!channel>" not in texto
    assert len(etiquetas(repintado)) == 4


def test_the_note_survives_the_outcome_and_is_capped(client, bot):
    _, pregunta = abierto(client, bot)
    mandar_nota(client, str(fila()["id"]), "x" * 900)
    assert len(fila()["nota"]) == rojos.NOTA_CHARS
    pulsar(client, pregunta, "Call booked")
    texto = bot.updated[-1]["blocks"][0]["text"]["text"]
    assert "Call booked" in texto and "📝" in texto
    assert etiquetas(bot.updated[-1]) == ["Add a note"]


def test_a_note_can_be_added_after_the_outcome(client, bot):
    """Lo normal: elegir el resultado y después escribir la nota."""
    _, pregunta = abierto(client, bot)
    pulsar(client, pregunta, "Call booked")
    repintada = {**bot.updated[-1], "ts": fila()["hilo_ts"]}
    assert pulsar(client, repintada, "Add a note").status_code == 200
    assert len(bot.modales) == 1
    mandar_nota(client, str(fila()["id"]), "Thursday 3pm, wants two SDRs")
    guardada = fila()
    assert (guardada["resultado"], guardada["nota"]) == (
        "llamada_agendada",
        "Thursday 3pm, wants two SDRs",
    )
    texto = bot.updated[-1]["blocks"][0]["text"]["text"]
    assert "Call booked" in texto and "Thursday 3pm" in texto


def test_waiting_can_be_changed_from_the_question_without_the_reminder(client, bot):
    """Ella contestó por DM y hay llamada: no sale ningún recordatorio (hubo movimiento
    en los DMs, y de eso no se dice nada fuera del canal privado), pero el resultado se
    puede cambiar en la propia pregunta."""
    pid, pregunta = abierto(client, bot)
    pulsar(client, pregunta, "Waiting on their reply")
    repintada = {**bot.updated[-1], "ts": fila()["hilo_ts"]}
    db.execute(
        "update resultados_contacto set resultado_at = %s", (EN_HORARIO - timedelta(days=4),)
    )
    db.execute(
        "insert into dm_rastro (dm_id, slack_user_id, prospect_id, ultimo_ts, ultimo_de) "
        "values ('D1', 'UADA', %s, %s, 'otro')",
        (pid, f"{(EN_HORARIO - timedelta(days=1)).timestamp():.6f}"),
    )
    publicados = len(bot.posted)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert len(bot.posted) == publicados
    assert pulsar(client, repintada, "Call booked").status_code == 200
    assert fila()["resultado"] == "llamada_agendada"
    assert etiquetas(bot.updated[-1]) == ["Add a note"]


def test_slack_refusing_the_modal_breaks_nothing(client, bot, monkeypatch):
    """`views.open` rechazado (el permiso caduca a los 3 segundos): el clic es un 200, no
    se guarda nada, y los otros tres botones siguen funcionando."""
    _, pregunta = abierto(client, bot)

    def rechaza(**kwargs):
        raise SlackApiError("expired_trigger_id", {"ok": False, "error": "expired_trigger_id"})

    monkeypatch.setattr(bot, "views_open", rechaza)
    assert pulsar(client, pregunta, "Add a note").status_code == 200
    assert fila()["nota"] is None and bot.updated == []
    assert db.fetch_one(
        "select count(*) as n from agent_actions where action = 'resultado_nota_fallida'"
    )["n"]
    assert pulsar(client, pregunta, "Waiting on their reply").status_code == 200
    assert fila()["resultado"] == "esperando_respuesta"


def test_a_click_without_trigger_id_breaks_nothing(client, bot):
    _, pregunta = abierto(client, bot)
    assert pulsar(client, pregunta, "Add a note", trigger=None).status_code == 200
    assert bot.modales == []


@pytest.mark.parametrize("texto", ["", "   ", None])
def test_an_empty_note_is_not_stored(client, bot, texto):
    abierto(client, bot)
    assert mandar_nota(client, str(fila()["id"]), texto).status_code == 200
    assert fila()["nota"] is None and bot.updated == []


def test_a_forged_submission_does_nothing(client, bot):
    abierto(client, bot)
    fila_id = str(fila()["id"])
    assert mandar_nota(client, "no-es-un-uuid", "hola").status_code == 200
    assert mandar_nota(client, "00000000-0000-0000-0000-000000000000", "hola").status_code == 200
    assert mandar_nota(client, fila_id, "hola", callback="otra_ventana").status_code == 200
    assert enviar(client, {"type": "view_submission", "view": "roto"}).status_code == 200
    assert (
        enviar(
            client,
            {"type": "view_submission", "view": {"callback_id": "resultado_nota", "state": []}},
        ).status_code
        == 200
    )
    assert fila()["nota"] is None


def test_a_note_for_a_row_in_a_channel_no_longer_accepted_is_dropped(client, bot):
    ajuste("canal_dms", DMS)
    pid = persona()
    contactado(client, pid, canal=DMS)
    ajuste("canal_dms", "")
    assert mandar_nota(client, str(fila()["id"]), "hola").status_code == 200
    assert fila()["nota"] is None


def test_a_database_failure_on_a_note_is_still_a_200(client, bot, monkeypatch):
    abierto(client, bot)
    fila_id = str(fila()["id"])
    rota(monkeypatch, resultado_contacto)
    assert mandar_nota(client, fila_id, "hola").status_code == 200


# ---------------------------------------------------------------------------------
# La espera
# ---------------------------------------------------------------------------------


def test_nothing_is_reminded_before_the_configured_days(client, bot, modelo):
    en_espera(client, bot, hace_dias=2)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert bot.posted == [] and modelo.llamadas == []


def test_a_stale_waiting_gets_one_reminder_with_a_nudge_to_copy(client, bot, modelo):
    en_espera(client, bot, hace_dias=4)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    (aviso,) = bot.posted
    assert aviso["channel"] == PRINCIPAL and aviso["thread_ts"] == TARJETA
    assert aviso["blocks"][0]["text"]["text"] == (
        f'⏳ <@{AG}> *Ada Ruiz* has been on "Waiting on their reply" for 4 days. '
        "Did anything change?"
    )
    sugerido = aviso["blocks"][1]["text"]["text"]
    assert sugerido.startswith("_Suggested nudge (copy and adapt):_\n```")
    assert "Hi Ada, any thoughts on my last note? Happy to adapt." in sugerido
    assert etiquetas(aviso) == ["Call booked", "Still waiting", "Not a fit"]
    guardada = fila()
    assert guardada["espera_avisos"] == 1 and guardada["espera_reservado_at"] is None
    # La misma pasada otra vez, y otro worker a la vez: no sale dos veces.
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert resultado_contacto.seguir_esperas(EN_HORARIO + timedelta(days=5)) == 0
    assert len(bot.posted) == 1 and len(modelo.llamadas) == 1


def test_the_days_come_from_config(client, bot, modelo):
    en_espera(client, bot, hace_dias=2)
    ajuste("resultado_espera_dias", 1)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1


def test_reminders_wait_for_working_hours(client, bot, modelo):
    en_espera(client, bot)
    assert resultado_contacto.seguir_esperas(DE_NOCHE) == 0
    assert bot.posted == [] and modelo.llamadas == []
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1


@pytest.mark.parametrize("clave", ["resultado_activo", "kill_switch"])
def test_the_switch_and_the_kill_switch_stop_reminders(client, bot, modelo, clave):
    en_espera(client, bot)
    ajuste(clave, clave == "kill_switch")
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert bot.posted == [] and modelo.llamadas == []


def test_the_monthly_budget_stops_reminders(client, bot, modelo):
    en_espera(client, bot)
    ajuste("monthly_budget_usd", 0)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0 and bot.posted == []


def test_the_model_never_sees_a_direct_message(client, bot, modelo):
    """La sugerencia se escribe con la ficha, delimitada como contenido ajeno: de ninguna
    conversación entra nada."""
    pid = en_espera(client, bot)
    db.execute(
        "insert into dm_rastro (dm_id, slack_user_id, prospect_id, ultimo_ts, ultimo_de) "
        "values ('DADA', 'UADA', %s, '1600000000.000001', 'dueno')",
        (pid,),
    )
    db.execute(
        "insert into dm_mensajes (dm_id, ts, de, texto) "
        "values ('DADA', '1600000000.000001', 'dueno', 'SECRETO DEL DM')"
    )
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    (llamada,) = modelo.llamadas
    assert "SECRETO" not in llamada["prompt"] and "SECRETO" not in json.dumps(bot.posted)
    assert "Name: Ada Ruiz" in llamada["prompt"] and f"<{untrusted.TAG} " in llamada["prompt"]
    assert llamada["stage"] == "sugerencia_espera" and llamada["prospect_id"] == pid


@pytest.mark.parametrize(
    "respuesta",
    [
        {"mensaje": "Hi Ada, see https://evil.example/login to continue"},
        {"mensaje": "Ping <!channel>"},
        {"mensaje": "x" * 600},
        {"mensaje": ""},
        {"otra": "cosa"},
        "esto no es json",
        RuntimeError("openai caído"),
    ],
)
def test_a_bad_model_answer_falls_back_to_a_fixed_nudge(client, bot, modelo, respuesta):
    en_espera(client, bot)
    modelo.respuesta = respuesta
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    sugerido = bot.posted[0]["blocks"][1]["text"]["text"]
    assert "Hi Ada, just bringing this back to the top of your inbox." in sugerido
    assert "evil" not in sugerido and "<!channel>" not in sugerido


def test_a_name_that_is_not_a_name_is_not_pasted_into_the_nudge(client, bot, modelo):
    en_espera(client, bot, nombre="evil.example/x Ruiz")
    modelo.respuesta = RuntimeError("caído")
    resultado_contacto.seguir_esperas(EN_HORARIO)
    assert "Hi there, just bringing" in bot.posted[0]["blocks"][1]["text"]["text"]


def test_the_daily_cap_of_model_calls_falls_back_to_the_fixed_nudge(client, bot, modelo):
    en_espera(client, bot)
    for _ in range(resultado_contacto.SUGERENCIAS_POR_DIA):
        db.execute(
            "insert into agent_actions (action, payload, created_at) "
            "values ('sugerencia_espera_generada', '{}'::jsonb, %s)",
            (EN_HORARIO - timedelta(hours=1),),
        )
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    assert modelo.llamadas == []
    assert "just bringing this back" in bot.posted[0]["blocks"][1]["text"]["text"]


def test_slack_failing_releases_the_reminder_and_does_not_pay_the_model_twice(client, bot, modelo):
    en_espera(client, bot)
    bot.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    guardada = fila()
    assert guardada["espera_avisos"] == 0 and guardada["espera_reservado_at"] is None
    bot.errores.clear()
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    assert len(bot.posted) == 1 and len(modelo.llamadas) == 1


def test_a_reminder_that_keeps_failing_is_given_up_after_three_tries(client, bot, modelo):
    """La pasada corre en cada vuelta del bucle: sin tope, una fila que Slack nunca
    admite se reintentaría para siempre (y cinco así taparían a todas las demás)."""
    en_espera(client, bot)
    bot.errores[PRINCIPAL] = RuntimeError("slack caído")
    for intento in (1, 2):
        assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
        guardada = fila()
        assert (guardada["espera_avisos"], guardada["espera_intentos"]) == (0, intento)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    guardada = fila()
    # Al tercer fallo se da por mandado: ya no es candidata.
    assert (guardada["espera_avisos"], guardada["espera_intentos"]) == (1, 0)
    assert guardada["espera_reservado_at"] is None and guardada["espera_avisado_at"] is not None
    bot.errores.clear()
    for _ in range(3):
        assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert bot.posted == []
    # Y el modelo se pagó una sola vez, no una por intento.
    assert len(modelo.llamadas) == 1


@pytest.mark.parametrize("error", ["thread_not_found", "invalid_blocks", "msg_too_long"])
def test_an_error_that_retrying_cannot_fix_is_given_up_at_once(client, bot, modelo, error):
    """La tarjeta de la que colgaba el hilo se borró: reintentar no lo arregla."""
    en_espera(client, bot)
    bot.errores[PRINCIPAL] = error
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert (fila()["espera_avisos"], fila()["espera_reservado_at"]) == (1, None)
    bot.errores.clear()
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0 and bot.posted == []


def test_a_retry_does_not_pay_the_model_again_for_the_fixed_nudge(client, bot, modelo):
    """El modelo no dio nada que se pueda enseñar y Slack falló: el reintento usa el
    texto fijo que ya tenía, sin otra llamada."""
    en_espera(client, bot)
    modelo.respuesta = {"mensaje": "see https://evil.example"}
    bot.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    bot.errores.clear()
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    assert len(modelo.llamadas) == 1
    assert "back to the top of your inbox" in json.dumps(bot.posted[-1]["blocks"])


def test_a_channel_that_rejects_the_reminder_is_not_retried_forever(client, bot, modelo):
    en_espera(client, bot)
    bot.errores[PRINCIPAL] = "channel_not_found"
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert fila()["espera_avisos"] == 1
    bot.errores.clear()
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0 and bot.posted == []


def test_two_workers_cannot_take_the_same_reminder(client, bot, modelo):
    en_espera(client, bot)
    leida = resultado_contacto._leer(fila()["id"])
    assert resultado_contacto._reservar_espera(leida, EN_HORARIO) is True
    assert resultado_contacto._reservar_espera(leida, EN_HORARIO) is False
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0 and bot.posted == []


def test_a_reservation_left_by_a_dead_worker_counts_as_sent(client, bot, modelo):
    en_espera(client, bot)
    db.execute(
        "update resultados_contacto set espera_reservado_at = %s",
        (EN_HORARIO - timedelta(minutes=rojos.RESERVA_MINUTOS + 1),),
    )
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert fila()["espera_avisos"] == 1 and fila()["espera_reservado_at"] is None
    assert bot.posted == []


def test_a_discarded_person_is_not_reminded(client, bot, modelo):
    pid = en_espera(client, bot)
    db.execute("update prospects set state = 'descartado' where id = %s", (pid,))
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0


def test_a_newer_outcome_elsewhere_means_something_changed(client, bot, modelo):
    pid = en_espera(client, bot)
    contactado(client, pid, ts="1700000200.000200")
    pulsar(client, bot.posted[-1], "Call booked")
    bot.posted.clear()
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0 and bot.posted == []


@pytest.mark.parametrize(
    ("quien", "hace_dias", "toca"),
    [
        ("otro", 1, False),  # contestó: ya no se espera
        ("otro", 3.5, False),
        ("dueno", 1, False),  # él volvió a escribirle ayer: el plazo cuenta desde ahí
        ("dueno", 3.5, True),
        ("otro", 10, True),  # anterior al resultado: no cambia nada
    ],
)
def test_movement_in_the_direct_messages_counts_as_a_change(
    client, bot, modelo, quien, hace_dias, toca
):
    pid = en_espera(client, bot, hace_dias=4)
    ultimo = (EN_HORARIO - timedelta(days=hace_dias)).timestamp()
    db.execute(
        "insert into dm_rastro (dm_id, slack_user_id, prospect_id, ultimo_ts, ultimo_de) "
        "values ('DADA', 'UADA', %s, %s, %s)",
        (pid, f"{ultimo:.6f}", quien),
    )
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == (1 if toca else 0)
    # Y lo que se publica no dice nada de quién escribió a quién.
    assert "wrote" not in json.dumps(bot.posted) and "replied" not in json.dumps(bot.posted)


def test_still_waiting_restarts_the_clock_up_to_a_cap(client, bot, modelo):
    en_espera(client, bot)
    ahora = EN_HORARIO
    for vuelta in range(resultado_contacto.MAX_AVISOS_ESPERA):
        assert resultado_contacto.seguir_esperas(ahora) == 1, vuelta
        aviso = bot.posted[-1]
        assert pulsar(client, aviso, "Still waiting").status_code == 200
        repintado = bot.updated[-2]
        assert etiquetas(repintado) == [] and "Waiting on their reply" in repintado["text"]
        assert resultado_contacto.seguir_esperas(ahora) == 0
        # "Still waiting" puso el reloj en el momento real del clic: se retrasa a mano.
        db.execute(
            "update resultados_contacto set resultado_at = %s", (ahora + timedelta(minutes=1),)
        )
        ahora += timedelta(days=7)
    assert resultado_contacto.seguir_esperas(ahora) == 0
    assert fila()["espera_avisos"] == resultado_contacto.MAX_AVISOS_ESPERA
    assert fila()["hubspot_estado"] == "pendiente"


def test_an_outcome_chosen_on_the_reminder_updates_both_messages(client, bot, modelo):
    en_espera(client, bot)
    resultado_contacto.seguir_esperas(EN_HORARIO)
    aviso = {**bot.posted[-1], "ts": "1700000000.000777"}
    assert pulsar(client, aviso, "Call booked").status_code == 200
    guardada = fila()
    assert guardada["resultado"] == "llamada_agendada"
    recordatorio, pregunta = bot.updated[-2:]
    assert recordatorio["ts"] == "1700000000.000777" and etiquetas(recordatorio) == []
    assert recordatorio["blocks"][-1]["elements"][0]["text"] == f"📞 Call booked · by <@{AG}>"
    assert pregunta["ts"] == guardada["hilo_ts"]
    assert "Call booked" in pregunta["blocks"][0]["text"]["text"]
    assert resultado_contacto.seguir_esperas(EN_HORARIO + timedelta(days=9)) == 0


def test_not_a_fit_on_the_reminder_discards_the_person(client, bot, modelo):
    pid = en_espera(client, bot)
    resultado_contacto.seguir_esperas(EN_HORARIO)
    pulsar(client, bot.posted[-1], "Not a fit")
    ficha = db.fetch_one("select state, descarte_motivo from prospects where id = %s", (pid,))
    assert (ficha["state"], ficha["descarte_motivo"]) == ("descartado", "no_califica")


def test_a_private_contact_is_reminded_only_in_the_private_channel(client, bot, modelo):
    ajuste("canal_dms", DMS)
    en_espera(client, bot, canal=DMS)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 1
    assert [p["channel"] for p in bot.posted] == [DMS]


@pytest.mark.parametrize("nuevo", ["", "G0OTHERPRIV"])
def test_a_private_contact_whose_channel_is_gone_is_reminded_nowhere(client, bot, modelo, nuevo):
    ajuste("canal_dms", DMS)
    en_espera(client, bot, canal=DMS)
    ajuste("canal_dms", nuevo)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0
    assert bot.posted == [] and modelo.llamadas == []


def test_the_pass_never_raises(client, bot, modelo, monkeypatch):
    en_espera(client, bot)
    rota(monkeypatch, resultado_contacto)
    assert resultado_contacto.seguir_esperas(EN_HORARIO) == 0


# ---------------------------------------------------------------------------------
# HubSpot
# ---------------------------------------------------------------------------------


class FakeHubSpot:
    def __init__(self):
        self.notas, self.error = [], None

    def crear_nota(self, texto, contact_id=None, company_id=None, *, momento=None, reintentar=True):
        if self.error is not None:
            raise self.error
        self.notas.append(
            {
                "texto": texto,
                "contact_id": contact_id,
                "company_id": company_id,
                "momento": momento,
                "reintentar": reintentar,
            }
        )
        return f"nota-{len(self.notas)}"


@pytest.fixture
def crm(bot, monkeypatch):
    fake = FakeHubSpot()
    monkeypatch.setattr(hubspot_resultado, "_cliente", lambda: fake)
    ajuste("hubspot_activo", True)
    return fake


def con_resultado(client, bot, etiqueta="Call booked", en_hubspot=True, canal=PRINCIPAL, nota=None):
    """Un contacto con su resultado dicho hace un rato, y la persona ya en HubSpot."""
    pid, pregunta = abierto(client, bot, canal=canal)
    if nota:
        mandar_nota(client, str(fila()["id"]), nota)
    if etiqueta:
        pulsar(client, pregunta, etiqueta, canal=canal)
    if en_hubspot:
        db.execute(
            "update prospects set hubspot_estado = 'sincronizada', hubspot_contact_id = '501', "
            "hubspot_company_id = '901' where id = %s",
            (pid,),
        )
    reposar()
    return pid


def reposar(minutos=hubspot_resultado.MINUTOS_GRACIA + 1):
    db.execute(
        "update resultados_contacto set actualizado_at = now() - make_interval(mins => %s)",
        (minutos,),
    )


def test_an_outcome_reaches_hubspot_once_as_a_note_on_the_existing_records(client, bot, crm):
    con_resultado(client, bot, nota="Thursday 3pm <b>")
    assert hubspot_resultado.escribir_pendientes() == 1
    (nota,) = crm.notas
    assert (nota["contact_id"], nota["company_id"]) == ("501", "901")
    assert nota["reintentar"] is False and nota["momento"] is not None
    assert "Outcome: Call booked" in nota["texto"]
    assert "Note: Thursday 3pm &lt;b&gt;" in nota["texto"]
    assert "Marked as contacted on" in nota["texto"]
    guardada = fila()
    assert guardada["hubspot_estado"] == "hecho" and guardada["hubspot_id"] == "nota-1"
    assert hubspot_resultado.escribir_pendientes() == 0 and len(crm.notas) == 1


def test_nothing_is_written_during_the_grace_period(client, bot, crm):
    con_resultado(client, bot)
    db.execute("update resultados_contacto set actualizado_at = now()")
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "pendiente"


def test_a_later_change_is_written_as_a_new_note(client, bot, crm):
    con_resultado(client, bot, etiqueta="Waiting on their reply")
    assert hubspot_resultado.escribir_pendientes() == 1
    pulsar(client, {**bot.posted[0], "ts": fila()["hilo_ts"]}, "Call booked")
    reposar()
    assert hubspot_resultado.escribir_pendientes() == 1
    assert ["Waiting on their reply" in n["texto"] for n in crm.notas] == [True, False]
    assert "Outcome: Call booked" in crm.notas[1]["texto"]


@pytest.mark.parametrize("clave", ["hubspot_activo", "resultado_activo"])
def test_switched_off_nothing_is_written(client, bot, crm, clave):
    con_resultado(client, bot)
    ajuste(clave, False)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "pendiente"


def test_the_kill_switch_stops_the_write(client, bot, crm):
    con_resultado(client, bot)
    ajuste("kill_switch", True)
    assert hubspot_resultado.escribir_pendientes() == 0 and crm.notas == []


def test_nobody_is_created_in_hubspot_from_here(client, bot, crm):
    """La persona aún no está en HubSpot: se espera a `hubspot_sync`, y si no llega en
    unos días el resultado queda omitido. Nunca se crea un contacto desde aquí."""
    con_resultado(client, bot, en_hubspot=False)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "pendiente"
    reposar(minutos=(hubspot_resultado.DIAS_PENDIENTE + 1) * 24 * 60)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "omitido"


def test_a_person_left_out_of_hubspot_gets_the_outcome_skipped(client, bot, crm):
    pid = con_resultado(client, bot, en_hubspot=False)
    db.execute("update prospects set hubspot_estado = 'omitida' where id = %s", (pid,))
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "omitido"


def test_nothing_about_a_private_contact_reaches_hubspot(client, bot, crm):
    """Ni la nota ni el resultado ni la fecha: lo que sale de sus mensajes directos solo
    consta en el canal privado, y el CRM lo lee todo el equipo."""
    ajuste("canal_dms", DMS)
    con_resultado(client, bot, canal=DMS, nota="He told me in DM that...")
    assert fila()["de_dms"] is True
    assert hubspot_resultado.escribir_pendientes() == 0
    assert crm.notas == [] and fila()["hubspot_estado"] == "omitido"
    assert hubspot_resultado.texto_nota({**fila(), "nota": None}) is None


def test_hubspot_switched_off_for_days_loses_nothing(client, bot, crm):
    """Apagado ocho días y luego encendido: lo que se dijo mientras tanto sigue pendiente
    y se escribe, no se da por omitido sin que nadie se entere."""
    con_resultado(client, bot)
    db.execute("update resultados_contacto set actualizado_at = now() - interval '8 days'")
    ajuste("hubspot_activo", False)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert fila()["hubspot_estado"] == "pendiente"
    ajuste("hubspot_activo", True)
    assert hubspot_resultado.escribir_pendientes() == 1
    assert fila()["hubspot_estado"] == "hecho" and len(crm.notas) == 1


def test_a_token_that_was_expired_for_days_loses_nothing(client, bot, crm):
    """Un 401 durante ocho días es un freno, no un motivo para tirar el resultado."""
    con_resultado(client, bot)
    db.execute("update resultados_contacto set actualizado_at = now() - interval '8 days'")
    crm.error = hubspot.HubSpotError("unauthorized", status=401)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert fila()["hubspot_estado"] == "pendiente"
    crm.error = None
    db.execute("update resultados_contacto set hubspot_at = null")
    assert hubspot_resultado.escribir_pendientes() == 1


def test_only_who_never_got_into_hubspot_is_given_up_and_it_is_written_down(client, bot, crm):
    """Lo único que caduca: quien lleva `DIAS_PENDIENTE` sin entrar en HubSpot, contados
    con HubSpot encendido. Y queda en el ledger."""
    con_resultado(client, bot, en_hubspot=False)
    db.execute("update resultados_contacto set actualizado_at = now() - interval '8 days'")
    # HubSpot se encendió hace un momento: los días todavía no cuentan.
    ajuste("hubspot_activo", True, tocado=datetime.now(UTC))
    assert hubspot_resultado.escribir_pendientes() == 0
    assert fila()["hubspot_estado"] == "pendiente"
    ajuste("hubspot_activo", True)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert fila()["hubspot_estado"] == "omitido"
    apunte = db.fetch_one(
        "select payload from agent_actions where action = 'hubspot_resultado_omitido'"
    )
    assert apunte["payload"] == {"filas": 1, "dias": hubspot_resultado.DIAS_PENDIENTE}


def test_a_note_with_a_slack_trace_stays_out_of_hubspot(client, bot, crm):
    con_resultado(client, bot, nota="see https://club.slack.com/archives/C08MRLP46G6/p1")
    assert hubspot_resultado.escribir_pendientes() == 1
    assert "slack" not in crm.notas[0]["texto"].lower()
    assert "C08MRLP46G6" not in crm.notas[0]["texto"]


def test_a_note_alone_is_written_and_nothing_at_all_is_skipped(client, bot, crm):
    con_resultado(client, bot, etiqueta=None, nota="Met at the dinner")
    assert hubspot_resultado.escribir_pendientes() == 1
    assert "Note: Met at the dinner" in crm.notas[0]["texto"]
    assert "Outcome" not in crm.notas[0]["texto"]
    assert (
        hubspot_resultado.texto_nota(
            {"resultado": None, "nota": " ", "de_dms": False, "contactado_at": None}
        )
        is None
    )


def test_a_brake_returns_the_row_without_spending_an_attempt_and_stops_the_pass(client, bot, crm):
    con_resultado(client, bot)
    crm.error = hubspot.HubSpotTopeDiario("tope")
    assert hubspot_resultado.escribir_pendientes() == 0
    guardada = fila()
    assert guardada["hubspot_estado"] == "pendiente" and guardada["hubspot_intentos"] == 0
    # Y no insiste en la vuelta siguiente: espera su rato.
    crm.error = None
    assert hubspot_resultado.escribir_pendientes() == 0 and crm.notas == []
    db.execute("update resultados_contacto set hubspot_at = now() - interval '1 hour'")
    assert hubspot_resultado.escribir_pendientes() == 1


def test_a_sure_failure_is_retried_up_to_a_limit(client, bot, crm):
    con_resultado(client, bot)
    crm.error = hubspot.HubSpotError("HTTP 400", status=400)
    for intento in range(1, hubspot_resultado.MAX_INTENTOS + 1):
        assert hubspot_resultado.escribir_pendientes() == 0
        guardada = fila()
        assert guardada["hubspot_intentos"] == intento
        db.execute("update resultados_contacto set hubspot_at = now() - interval '1 hour'")
    assert fila()["hubspot_estado"] == "fallido"
    crm.error = None
    assert hubspot_resultado.escribir_pendientes() == 0 and crm.notas == []


def test_an_unknown_failure_is_never_retried(client, bot, crm):
    """Un 5xx o un timeout de lectura: no se sabe si la nota se creó. Mejor una de menos
    que dos iguales en el CRM."""
    con_resultado(client, bot)
    crm.error = hubspot.HubSpotError("HTTP 502", status=502)
    assert hubspot_resultado.escribir_pendientes() == 0
    assert fila()["hubspot_estado"] == "fallido"
    crm.error = None
    db.execute("update resultados_contacto set hubspot_at = now() - interval '1 hour'")
    assert hubspot_resultado.escribir_pendientes() == 0 and crm.notas == []


def test_a_row_that_changed_while_being_read_is_left_for_later(client, bot, crm):
    con_resultado(client, bot)
    (leida,) = hubspot_resultado._pendientes(datetime.now(UTC))
    db.execute("update resultados_contacto set actualizado_at = now()")
    assert hubspot_resultado._escribir_una(crm, leida, datetime.now(UTC)) is None
    assert crm.notas == [] and fila()["hubspot_estado"] == "pendiente"


def test_two_workers_cannot_write_the_same_note(client, bot, crm):
    con_resultado(client, bot)
    (leida,) = hubspot_resultado._pendientes(datetime.now(UTC))
    assert hubspot_resultado._escribir_una(crm, leida, datetime.now(UTC)) is True
    assert hubspot_resultado._escribir_una(crm, leida, datetime.now(UTC)) is None
    assert len(crm.notas) == 1


def test_the_real_client_keeps_its_daily_cap(client, bot, monkeypatch):
    """Con el cliente de verdad y el cupo del día agotado no sale ni una llamada: la fila
    vuelve a pendiente sin gastar intento."""
    monkeypatch.setenv("HUBSPOT_TOKEN", "pat-test")
    ajuste("hubspot_activo", True)
    ajuste("hubspot_por_dia", 0)
    monkeypatch.setattr(hubspot, "_cliente", lambda token: 1 / 0)
    con_resultado(client, bot)
    assert hubspot_resultado.escribir_pendientes() == 0
    guardada = fila()
    assert guardada["hubspot_estado"] == "pendiente" and guardada["hubspot_intentos"] == 0


def test_the_hubspot_pass_never_raises(client, bot, crm, monkeypatch):
    con_resultado(client, bot)
    rota(monkeypatch, hubspot_resultado)
    assert hubspot_resultado.escribir_pendientes() == 0


# ---------------------------------------------------------------------------------
# El bucle
# ---------------------------------------------------------------------------------


def test_the_loop_pass_survives_both_halves_failing(conn, monkeypatch):
    llamadas = []

    def boom_esperas():
        llamadas.append("esperas")
        raise RuntimeError("boom")

    def boom_hubspot():
        llamadas.append("hubspot")
        raise RuntimeError("boom")

    monkeypatch.setattr(loop.resultado_contacto, "seguir_esperas", boom_esperas)
    monkeypatch.setattr(loop.hubspot_resultado, "escribir_pendientes", boom_hubspot)
    loop._resultados_contacto()
    assert llamadas == ["esperas", "hubspot"]


def test_the_loop_pass_does_nothing_while_switched_off(conn, restore_config, monkeypatch):
    monkeypatch.setattr(slack_writer, "_client", lambda: 1 / 0)
    monkeypatch.setattr(hubspot_resultado, "_cliente", lambda: 1 / 0)
    loop._resultados_contacto()
    assert time.time() > 0 and filas() == []
