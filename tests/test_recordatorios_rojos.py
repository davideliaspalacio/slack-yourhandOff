"""Los recordatorios de un aviso rojo sin tocar (0055, `delivery/recordatorios_rojos.py`).

Lo que cuidan estos tests:

1. El calendario: 30 minutos, 2 horas y la mañana siguiente, y luego silencio.
2. El horario: nada fuera de horas; lo de la noche sale por la mañana.
3. "Remind me later": pospone sin cerrar, y siempre acaba en un recordatorio.
4. El escalado: una segunda persona en el hilo y, aparte, un SMS; una vez cada uno.
5. Nunca fuera del hilo del aviso, nunca dos veces, y lo de los mensajes directos solo
   en su canal privado.
6. Los fallos: Slack caído, la base caída, el kill switch, todo apagado.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from handoff_agent import db
from handoff_agent.delivery import (
    acciones_linea,
    prioridad,
    recordatorios_rojos,
    resumen_prioridad,
    rojos,
    seguimiento,
    sms,
)
from handoff_agent.ingest import loop
from handoff_agent.web import app as web_app
from tests.test_rojos import AG, DMS, NY, PRINCIPAL, ajuste, bot, fila, persona  # noqa: F401
from tests.test_web_buttons import _post

SEGUNDA = "U0SECOND12"
TS = "1700000000.000001"


def ny(hora, minuto=0, dia=9):
    """Un momento de septiembre de 2026 en Nueva York. El 9 es miércoles."""
    return datetime(2026, 9, dia, hora, minuto, tzinfo=NY)


@pytest.fixture
def activo(bot):  # noqa: F811
    ajuste("rojos_recordatorios_activos", True)
    ajuste("avisar_a", AG)
    return bot


def rojo(pid, cuando, ts=TS, canal=PRINCIPAL, tipo=prioridad.RESEARCH, de_dms=False):
    return rojos.registrar(canal, ts, tipo, pid, de_dms=de_dms, ahora=cuando)


def pasada(cuando):
    return recordatorios_rojos.pasada(cuando)


def textos(fake):
    return [m["blocks"][0]["text"]["text"] for m in fake.posted]


def acciones(nombre):
    return db.fetch_all("select payload from agent_actions where action = %s", (nombre,))


# ---------------------------------------------------------------------------------
# El calendario
# ---------------------------------------------------------------------------------


def test_nothing_goes_out_while_the_switch_is_off(bot):  # noqa: F811
    rojo(persona(), ny(10))
    assert pasada(ny(15)) == 0
    assert bot.posted == []


def test_the_schedule_is_thirty_minutes_two_hours_and_next_morning_then_silence(activo):
    aviso = rojo(persona(), ny(10))
    assert pasada(ny(10, 20)) == 0
    assert pasada(ny(10, 30)) == 1
    assert pasada(ny(11, 59)) == 0
    assert pasada(ny(12)) == 1
    assert pasada(ny(17, 59)) == 0
    assert pasada(ny(7, 59, dia=10)) == 0
    assert pasada(ny(8, dia=10)) == 1
    # Y ahí se para: ni ese día ni los siguientes.
    assert pasada(ny(12, dia=10)) == 0
    assert pasada(ny(9, dia=11)) == 0
    assert len(activo.posted) == 3
    guardada = fila(aviso)
    assert guardada["recordatorios"] == 3
    assert guardada["estado"] == "abierto"


def test_a_reminder_is_a_short_thread_reply_that_tags_him_and_says_who_and_how_long(activo):
    aviso = rojo(persona(), ny(10))
    pasada(ny(10, 30))
    (mensaje,) = activo.posted
    # En el hilo del aviso, en su canal, y sin difundirlo al canal.
    assert mensaje["channel"] == PRINCIPAL
    assert mensaje["thread_ts"] == TS
    assert "reply_broadcast" not in mensaje
    texto = mensaje["blocks"][0]["text"]["text"]
    assert (
        texto
        == f"⏰ <@{AG}> *Ada Ruiz* (Acme) is still waiting. This alert has been open for 30 minutes."
    )
    (boton,) = mensaje["blocks"][1]["elements"]
    assert boton["text"]["text"] == "Remind me later"
    assert boton["action_id"] == recordatorios_rojos.ACTION_ID == "rojo_posponer"
    assert boton["value"] == aviso
    # La notificación del móvil no nombra a nadie.
    assert "Ada" not in mensaje["text"]
    assert fila(aviso)["ultimo_recordatorio_ts"] == "1700000000.000001"


def test_the_last_reminder_says_it_is_the_last(activo):
    rojo(persona(), ny(10))
    pasada(ny(10, 30))
    pasada(ny(12))
    pasada(ny(8, dia=10))
    primero, segundo, tercero = textos(activo)
    assert "Last reminder" not in primero + segundo
    assert "Last reminder" in tercero and "red, still open" in tercero
    assert "open for 22 hours" in tercero


def test_the_same_pass_run_twice_posts_once(activo):
    rojo(persona(), ny(10))
    assert pasada(ny(10, 30)) == 1
    assert pasada(ny(10, 30)) == 0
    assert pasada(ny(10, 31)) == 0
    assert len(activo.posted) == 1


def test_a_worker_that_was_down_does_not_fire_the_whole_schedule_at_once(activo):
    """Lo que se acumuló sale separado, no uno detrás de otro."""
    rojo(persona(), ny(10))
    assert pasada(ny(15)) == 1
    assert pasada(ny(15, 15)) == 0
    assert pasada(ny(16, 30)) == 1


def test_without_the_morning_reminder_the_schedule_ends_with_the_list(activo):
    ajuste("rojos_recordatorio_manana", False)
    ajuste("rojos_recordatorios_minutos", [15])
    aviso = rojo(persona(), ny(10))
    assert pasada(ny(10, 15)) == 1
    assert pasada(ny(9, dia=10)) == 0
    assert recordatorios_rojos.agotado(rojos.obtener(aviso))
    assert "Last reminder" in textos(activo)[0]


def test_a_closed_alert_gets_no_more_reminders(activo):
    pid = persona()
    rojo(pid, ny(10))
    pasada(ny(10, 30))
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG)
    assert pasada(ny(12)) == 0
    assert pasada(ny(8, dia=10)) == 0
    assert len(activo.posted) == 1


def test_several_people_on_one_card_get_one_reminder(activo):
    ada = rojo(persona(), ny(10), tipo=prioridad.PIDIERON)
    bo = rojo(persona("UBO", "Bo Chen"), ny(10), tipo=prioridad.PIDIERON)
    assert pasada(ny(10, 30)) == 1
    (texto,) = textos(activo)
    assert "*Ada Ruiz* (Acme) and *Bo Chen* (Acme) are still waiting" in texto
    assert fila(ada)["recordatorios"] == fila(bo)["recordatorios"] == 1
    # Atendida una, el siguiente solo nombra a la otra.
    rojos.cerrar_de_mensaje(PRINCIPAL, TS, rojos.CONTACTADO, AG, fila(ada)["prospect_id"])
    assert pasada(ny(12)) == 1
    assert (
        "Ada" not in textos(activo)[1] and "*Bo Chen* (Acme) is still waiting" in textos(activo)[1]
    )


def test_an_alert_without_a_file_is_never_reminded(activo):
    """Sin ficha no hay botón que lo cierre: no se apunta, y nadie insiste sobre él."""
    assert rojo(None, ny(10), tipo=prioridad.PIDIERON) is None
    assert pasada(ny(10, 30)) == 0
    assert activo.posted == []


def test_a_profile_name_cannot_break_the_message(activo):
    rojo(persona(nombre="<!channel> *Eve*"), ny(10))
    pasada(ny(10, 30))
    assert "<!channel>" not in textos(activo)[0]


def test_without_someone_to_tag_the_reminder_goes_out_untagged(activo):
    ajuste("avisar_a", "")
    rojo(persona(), ny(10))
    pasada(ny(10, 30))
    assert textos(activo)[0].startswith("⏰ *Ada Ruiz*")


# ---------------------------------------------------------------------------------
# El horario
# ---------------------------------------------------------------------------------


def test_a_night_alert_gets_its_first_reminder_in_the_morning(activo):
    rojo(persona(), ny(23, dia=8))
    assert pasada(ny(23, 40, dia=8)) == 0
    assert pasada(ny(3)) == 0
    assert pasada(ny(7, 59)) == 0
    assert pasada(ny(8)) == 1
    # El de las dos horas no sale pegado al primero.
    assert pasada(ny(8, 15)) == 0
    assert pasada(ny(9, 30)) == 1
    # Y su "mañana siguiente" es la de después de la primera mañana en que lo vio.
    assert pasada(ny(17)) == 0
    assert pasada(ny(8, dia=10)) == 1
    assert pasada(ny(8, dia=11)) == 0
    assert len(activo.posted) == 3


def test_what_falls_after_hours_merges_into_the_morning_reminder(activo):
    aviso = rojo(persona(), ny(17))
    assert pasada(ny(17, 30)) == 1
    assert pasada(ny(19)) == 0
    assert pasada(ny(8, dia=10)) == 1
    assert "Last reminder" in textos(activo)[1]
    assert pasada(ny(10, dia=10)) == 0
    assert pasada(ny(8, dia=11)) == 0
    assert recordatorios_rojos.agotado(rojos.obtener(aviso))


def test_the_working_hours_come_from_settings(activo):
    ajuste("rojos_hora_inicio", 9)
    ajuste("rojos_hora_fin", 12)
    rojo(persona(), ny(11, 45))
    assert pasada(ny(12, 15)) == 0
    assert pasada(ny(8, 30, dia=10)) == 0
    assert pasada(ny(9, dia=10)) == 1


def test_the_hours_follow_the_configured_time_zone(activo):
    ajuste("zona_horaria", "Europe/Madrid")
    rojo(persona(), ny(10))
    # Las 13:00 de Nueva York son las 19:00 de Madrid: fuera de horas.
    assert pasada(ny(13)) == 0
    assert pasada(ny(11)) == 1


# ---------------------------------------------------------------------------------
# "Remind me later"
# ---------------------------------------------------------------------------------


def clic(aviso_id, cuando, canal=PRINCIPAL, hilo=TS, user=AG):
    payload = {
        "user": {"id": user, "username": "anthony"},
        "channel": {"id": canal},
        "message": {
            "ts": "1700000000.000009",
            "thread_ts": hilo,
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "⏰ still waiting"}},
                {"type": "actions", "elements": [{"type": "button", "action_id": "rojo_posponer"}]},
            ],
        },
    }
    accion = {"action_id": "rojo_posponer", "value": aviso_id}
    return recordatorios_rojos.atender_boton(payload, accion, canal, ahora=cuando)


def test_remind_me_later_postpones_without_closing(activo):
    aviso = rojo(persona(), ny(10))
    pasada(ny(10, 30))
    assert clic(aviso, ny(10, 40)) is True
    guardada = fila(aviso)
    assert guardada["estado"] == "abierto"
    assert guardada["pospuesto_hasta"] == ny(12, 40)
    # El de las dos horas espera a que acabe la pausa.
    assert pasada(ny(12)) == 0
    assert pasada(ny(12, 39)) == 0
    assert pasada(ny(12, 40)) == 1
    # Y el de la mañana siguiente sigue en pie.
    assert pasada(ny(8, dia=10)) == 1
    assert len(activo.posted) == 3


def test_the_button_becomes_a_note_with_the_time(activo):
    aviso = rojo(persona(), ny(10))
    clic(aviso, ny(10, 40))
    (repintado,) = activo.updated
    assert repintado["channel"] == PRINCIPAL and repintado["ts"] == "1700000000.000009"
    assert [b["type"] for b in repintado["blocks"]] == ["section", "context"]
    assert repintado["blocks"][1]["elements"][0]["text"] == (
        f"⏰ Snoozed until Wed 12:40 PM · by <@{AG}>"
    )
    (apunte,) = acciones(recordatorios_rojos.ACCION_POSPUESTO)
    assert apunte["payload"]["avisos"] == 1 and apunte["payload"]["usuario_id"] == AG


def test_late_in_the_day_it_postpones_to_the_next_morning(activo):
    aviso = rojo(persona(), ny(15))
    assert clic(aviso, ny(17)) is True
    assert fila(aviso)["pospuesto_hasta"] == ny(8, dia=10)
    assert "Snoozed until Thu 8:00 AM" in activo.updated[0]["blocks"][-1]["elements"][0]["text"]
    assert pasada(ny(17, 30)) == 0
    assert pasada(ny(8, dia=10)) == 1


def test_after_the_schedule_ran_out_it_still_earns_one_more_reminder(activo):
    ajuste("rojos_recordatorio_manana", False)
    ajuste("rojos_recordatorios_minutos", [30])
    aviso = rojo(persona(), ny(10))
    pasada(ny(10, 30))
    assert recordatorios_rojos.agotado(rojos.obtener(aviso))
    assert clic(aviso, ny(11)) is True
    assert not recordatorios_rojos.agotado(rojos.obtener(aviso))
    assert pasada(ny(12, 59)) == 0
    assert pasada(ny(13)) == 1
    assert pasada(ny(15)) == 0
    assert recordatorios_rojos.agotado(rojos.obtener(aviso))


def test_it_postpones_every_open_person_of_that_card(activo):
    ada = rojo(persona(), ny(10), tipo=prioridad.PIDIERON)
    bo = rojo(persona("UBO", "Bo Chen"), ny(10), tipo=prioridad.PIDIERON)
    clic(ada, ny(10, 10))
    assert fila(ada)["pospuesto_hasta"] == fila(bo)["pospuesto_hasta"] == ny(12, 10)


def test_on_an_alert_already_handled_it_changes_nothing_and_says_so(activo):
    pid = persona()
    aviso = rojo(pid, ny(10))
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG)
    assert clic(aviso, ny(10, 40)) is False
    assert fila(aviso)["pospuesto_hasta"] is None
    assert "Already handled" in activo.updated[0]["blocks"][-1]["elements"][0]["text"]


@pytest.mark.parametrize(
    "valor", ["", "no-es-un-uuid", "00000000-0000-0000-0000-000000000000", None, 7, {"a": 1}]
)
def test_a_button_value_that_is_not_an_open_alert_does_nothing(activo, valor):
    aviso = rojo(persona(), ny(10))
    assert clic(valor, ny(10, 40)) is False
    assert fila(aviso)["pospuesto_hasta"] is None
    assert activo.updated == []


def test_a_click_from_another_channel_or_another_thread_does_nothing(activo):
    ajuste("canal_dms", DMS)
    aviso = rojo(persona(), ny(10))
    assert clic(aviso, ny(10, 40), canal=DMS) is False
    assert clic(aviso, ny(10, 40), hilo="1700000000.999999") is False
    assert fila(aviso)["pospuesto_hasta"] is None


def test_the_button_never_raises(activo, monkeypatch):
    aviso = rojo(persona(), ny(10))
    monkeypatch.setattr(recordatorios_rojos.rojos, "obtener", lambda v: 1 / 0)
    assert clic(aviso, ny(10, 40)) is False
    assert recordatorios_rojos.atender_boton({}, {}, None) is False


def test_a_failed_repaint_does_not_undo_the_snooze(activo, monkeypatch):
    aviso = rojo(persona(), ny(10))

    def boom(*a, **k):
        raise RuntimeError("slack caído")

    monkeypatch.setattr(recordatorios_rojos.slack_writer, "update_card", boom)
    assert clic(aviso, ny(10, 40)) is True
    assert fila(aviso)["pospuesto_hasta"] == ny(12, 40)


def test_the_click_arrives_through_the_signed_door(activo):
    """El botón de verdad: por `/slack/acciones`, con su firma, y sin tocar a la persona."""
    pid = persona()
    aviso = rojo(pid, ny(10))
    payload = {
        "type": "block_actions",
        "user": {"id": AG, "username": "anthony"},
        "channel": {"id": PRINCIPAL},
        "actions": [{"action_id": "rojo_posponer", "value": aviso}],
        "message": {"ts": "1700000000.000009", "thread_ts": TS, "blocks": []},
    }
    respuesta = _post(TestClient(web_app.app), ("payload=" + json.dumps(payload)).encode())
    assert respuesta.status_code == 200
    guardada = fila(aviso)
    assert guardada["pospuesto_hasta"] is not None and guardada["estado"] == "abierto"
    assert (
        db.fetch_one("select state from prospects where id = %s", (pid,))["state"] == "investigado"
    )
    assert len(activo.updated) == 1


def test_a_click_from_a_channel_that_is_not_ours_is_dropped_at_the_door(activo):
    aviso = rojo(persona(), ny(10), canal="C0FOUNDERS")
    payload = {
        "type": "block_actions",
        "user": {"id": AG},
        "channel": {"id": "C0FOUNDERS"},
        "actions": [{"action_id": "rojo_posponer", "value": aviso}],
        "message": {"ts": "1700000000.000009", "thread_ts": TS, "blocks": []},
    }
    respuesta = _post(TestClient(web_app.app), ("payload=" + json.dumps(payload)).encode())
    assert respuesta.status_code == 200
    assert fila(aviso)["pospuesto_hasta"] is None
    assert activo.updated == []


# ---------------------------------------------------------------------------------
# El escalado
# ---------------------------------------------------------------------------------


def escalados(fake):
    return [t for t in textos(fake) if f"<@{SEGUNDA}>" in t]


def ya_recordado(aviso, cuando):
    """Como si su primer recordatorio hubiera salido en `cuando`: sin uno, no se escala."""
    db.execute(
        "update avisos_rojos set recordatorios = 1, ultimo_recordatorio_at = %s where id = %s",
        (cuando, aviso),
    )
    return aviso


def test_after_the_configured_hours_a_second_person_is_tagged_in_the_thread_once(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = rojo(persona(), ny(9))
    pasada(ny(9, 30))
    pasada(ny(11))
    assert pasada(ny(12, 59)) == 0
    assert escalados(activo) == []
    assert pasada(ny(13)) == 1
    (texto,) = escalados(activo)
    assert texto == (
        f"🚨 <@{SEGUNDA}> heads-up: this ACT NOW alert about *Ada Ruiz* (Acme) has been open "
        "for 4 hours with no action. Can you step in?"
    )
    ultimo = activo.posted[-1]
    assert ultimo["channel"] == PRINCIPAL and ultimo["thread_ts"] == TS
    assert len(ultimo["blocks"]) == 1
    assert fila(aviso)["escalado_at"] == ny(13)
    assert pasada(ny(14)) == 0
    assert pasada(ny(16)) == 0
    assert len(escalados(activo)) == 1


def test_the_hours_before_escalating_come_from_settings(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_horas", 1)
    rojo(persona(), ny(9))
    pasada(ny(9, 30))
    pasada(ny(10))
    assert len(escalados(activo)) == 1


def test_with_nobody_configured_nobody_is_tagged(activo):
    aviso = rojo(persona(), ny(9))
    pasada(ny(16))
    assert all("heads-up" not in t for t in textos(activo))
    assert fila(aviso)["escalado_at"] is None


@pytest.mark.parametrize("valor", ["anthony", "<!channel>", "C0CANAL123", 7])
def test_something_that_is_not_a_user_id_is_never_tagged(activo, valor):
    ajuste("rojos_escalar_a", valor)
    rojo(persona(), ny(9))
    pasada(ny(16))
    assert all("heads-up" not in t for t in textos(activo))


def test_an_alert_handled_in_time_is_never_escalated(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    pid = persona()
    rojo(pid, ny(9))
    rojos.cerrar_de_persona(pid, rojos.RESPONDIDO, AG)
    assert pasada(ny(15)) == 0
    assert activo.posted == []


def test_a_snoozed_alert_is_not_escalated_until_the_snooze_ends(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = rojo(persona(), ny(9))
    pasada(ny(9, 30))
    clic(aviso, ny(12, 30))
    pasada(ny(13, 30))
    assert escalados(activo) == []
    pasada(ny(14, 30))
    assert len(escalados(activo)) == 1


def test_an_escalation_that_slack_rejects_is_lost_not_repeated(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_recordatorios_minutos", [600])
    aviso = ya_recordado(rojo(persona(), ny(9)), ny(9, 30))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert pasada(ny(13)) == 0
    assert fila(aviso)["escalado_at"] is not None
    activo.errores.clear()
    assert pasada(ny(14)) == 0
    assert activo.posted == []


@pytest.fixture
def twilio(monkeypatch):
    for nombre, valor in (
        ("TWILIO_ACCOUNT_SID", "ACtest"),
        ("TWILIO_AUTH_TOKEN", "not-a-real-token"),
        ("TWILIO_FROM", "+15550000000"),
        ("TWILIO_TO", "+15551111111"),
    ):
        monkeypatch.setenv(nombre, valor)
    enviados = []
    monkeypatch.setattr(sms, "_send", lambda to, body: enviados.append((to, body)) or "SM1")
    monkeypatch.setattr(sms.slack_writer, "card_permalink", lambda c, t: f"https://h.slack.com/{t}")
    return enviados


def test_the_sms_is_off_by_default(activo, twilio):
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = rojo(persona(), ny(9))
    pasada(ny(13))
    assert twilio == []
    assert fila(aviso)["sms_at"] is None


def test_with_its_flag_on_he_gets_one_sms_per_alert(activo, twilio):
    ajuste("rojos_escalar_sms", True)
    ajuste("rojos_recordatorios_minutos", [600])
    aviso = ya_recordado(rojo(persona(), ny(9)), ny(9, 30))
    assert pasada(ny(12, 59)) == 0
    assert pasada(ny(13)) == 1
    assert twilio == [
        ("+15551111111", f"Still open after 4 hours: Ada Ruiz (Acme) https://h.slack.com/{TS}")
    ]
    assert fila(aviso)["sms_at"] == ny(13)
    assert pasada(ny(14)) == 0
    assert len(twilio) == 1
    # Cuenta en el tope diario de SMS y en el gasto, como cualquier otro.
    entrega = db.fetch_one("select kind, external_id, detail from deliveries")
    assert (entrega["kind"], entrega["external_id"]) == ("sms", "SM1")
    assert entrega["detail"] == {"origen": "rojo_escalado"}
    assert (
        db.fetch_one("select count(*) as n from cost_events where source = 'twilio_sms'")["n"] == 1
    )
    # Sin segunda persona configurada, en el hilo no se etiqueta a nadie.
    assert activo.posted == []


def test_the_sms_respects_the_daily_cap_without_spending_the_escalation(activo, twilio):
    ajuste("rojos_escalar_sms", True)
    ajuste("rojos_recordatorios_minutos", [600])
    ajuste("sms_por_dia", 1)
    ada = ya_recordado(rojo(persona(), ny(9)), ny(9, 30))
    bo = ya_recordado(rojo(persona("UBO", "Bo Chen"), ny(9), ts="1700000000.000002"), ny(9, 30))
    assert pasada(ny(13)) == 1
    assert len(twilio) == 1
    # El segundo no cabía hoy: no se gasta, y sale mañana si sigue abierto.
    assert sorted(fila(a)["sms_at"] is None for a in (ada, bo)) == [False, True]
    ajuste("sms_por_dia", 2)
    assert pasada(ny(13, 15)) == 1
    assert len(twilio) == 2


def test_the_sms_respects_its_own_hours(activo, twilio):
    ajuste("rojos_escalar_sms", True)
    ajuste("rojos_recordatorios_minutos", [600])
    ajuste("sms_hora_inicio", 14)
    aviso = ya_recordado(rojo(persona(), ny(9)), ny(9, 30))
    assert pasada(ny(13)) == 0
    assert twilio == [] and fila(aviso)["sms_at"] is None
    assert pasada(ny(14)) == 1


def test_the_sms_respects_the_kill_switch(activo, twilio):
    aviso = {**rojos.obtener(rojo(persona(), ny(9)))}
    ajuste("kill_switch", True)
    assert sms.enviar_escalado(aviso, "4 hours", now=ny(13)) is False
    assert twilio == []


def test_a_failed_sms_is_lost_not_repeated(activo, twilio, monkeypatch):
    ajuste("rojos_escalar_sms", True)
    ajuste("rojos_recordatorios_minutos", [600])
    aviso = ya_recordado(rojo(persona(), ny(9)), ny(9, 30))

    def boom(to, body):
        raise RuntimeError("twilio caído con el número +15551111111 dentro")

    monkeypatch.setattr(sms, "_send", boom)
    assert pasada(ny(13)) == 0
    assert fila(aviso)["sms_at"] is not None
    fallo = db.fetch_one("select payload from agent_actions where action = 'sms_fallido'")
    assert fallo["payload"] == {"motivo": "RuntimeError", "origen": "rojo_escalado"}
    monkeypatch.setattr(sms, "_send", lambda to, body: twilio.append((to, body)) or "SM1")
    assert pasada(ny(14)) == 0
    assert twilio == []


def test_without_twilio_the_sms_does_not_exist_and_nothing_is_spent(activo):
    ajuste("rojos_escalar_sms", True)
    aviso = rojo(persona(), ny(9))
    pasada(ny(13))
    assert fila(aviso)["sms_at"] is None


# ---------------------------------------------------------------------------------
# Lo que sale de los mensajes directos es privado
# ---------------------------------------------------------------------------------


def test_a_dm_alert_is_reminded_only_in_the_thread_of_its_card_in_the_private_channel(activo):
    ajuste("canal_dms", DMS)
    ajuste("rojos_escalar_a", SEGUNDA)
    rojo(persona(), ny(9), canal=DMS, tipo=prioridad.RESPONDER)
    pasada(ny(9, 30))
    pasada(ny(13))
    assert len(activo.posted) == 3
    assert {(m["channel"], m["thread_ts"]) for m in activo.posted} == {(DMS, TS)}


@pytest.mark.parametrize("canal_dms", ["", "G0OTHER999", PRINCIPAL])
def test_a_dm_alert_whose_card_is_not_in_the_private_channel_gets_nothing_anywhere(
    activo, twilio, canal_dms
):
    """El aviso salió en el canal principal (no había canal privado) o el canal cambió."""
    ajuste("canal_dms", canal_dms)
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_sms", True)
    aviso = rojo(persona(), ny(9), canal=PRINCIPAL, tipo=prioridad.RESPONDER)
    en_privado = rojo(persona("UBO", "Bo Chen"), ny(9), canal=DMS, ts="1700000000.000002")
    db.execute("update avisos_rojos set de_dms = true where id = %s", (en_privado,))
    for cuando in (ny(9, 30), ny(11), ny(13), ny(8, dia=10)):
        assert pasada(cuando) == 0
    assert activo.posted == [] and twilio == []
    guardada = fila(aviso)
    assert guardada["recordatorios"] == 0
    assert guardada["escalado_at"] is None and guardada["sms_at"] is None
    assert recordatorios_rojos.sin_atender() == (set(), set())


def test_a_dm_alert_never_gets_an_sms_even_in_its_private_channel(activo, twilio):
    ajuste("canal_dms", DMS)
    ajuste("rojos_escalar_sms", True)
    aviso = rojo(persona(), ny(9), canal=DMS, tipo=prioridad.NO_LEIDO)
    pasada(ny(13))
    assert twilio == []
    assert fila(aviso)["sms_at"] is None
    assert sms.enviar_escalado(rojos.obtener(aviso), "4 hours", now=ny(13)) is False
    assert twilio == []


def test_on_a_mixed_card_only_the_people_who_are_not_from_dms_are_named(activo):
    """Sin canal privado, el aviso de conversaciones junta DMs y canales en un mensaje."""
    rojo(persona(), ny(10), tipo=prioridad.RESPONDER)
    rojo(persona("UBO", "Bo Chen"), ny(10), tipo=prioridad.MENCION)
    pasada(ny(10, 30))
    (texto,) = textos(activo)
    assert "Bo Chen" in texto and "Ada" not in texto


def test_when_the_private_channel_rejects_the_reminder_nothing_goes_elsewhere(activo):
    ajuste("canal_dms", DMS)
    aviso = rojo(persona(), ny(9), canal=DMS, tipo=prioridad.RESPONDER)
    activo.errores[DMS] = "channel_not_found"
    assert pasada(ny(9, 30)) == 0
    assert activo.posted == []
    guardada = fila(aviso)
    assert guardada["recordatorios"] == 0 and guardada["recordatorio_reservado_at"] is None


# ---------------------------------------------------------------------------------
# Los fallos
# ---------------------------------------------------------------------------------


def test_a_slack_failure_is_retried_next_pass_and_given_up_after_three(activo):
    aviso = rojo(persona(), ny(10))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert pasada(ny(10, 30)) == 0
    guardada = fila(aviso)
    assert guardada["recordatorios"] == 0
    assert guardada["recordatorio_reservado_at"] is None
    assert guardada["recordatorio_intentos"] == 1
    assert len(acciones(recordatorios_rojos.ACCION_FALLIDO)) == 1
    assert pasada(ny(10, 45)) == 0
    assert pasada(ny(11)) == 0
    # Tres fallos seguidos: ese recordatorio se da por mandado y no se insiste.
    assert fila(aviso)["recordatorios"] == 1
    activo.errores.clear()
    assert pasada(ny(11, 15)) == 0
    assert pasada(ny(12)) == 1


def test_a_recovered_slack_gets_the_reminder_exactly_once(activo):
    rojo(persona(), ny(10))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    pasada(ny(10, 30))
    activo.errores.clear()
    assert pasada(ny(10, 45)) == 1
    assert pasada(ny(11)) == 0
    assert len(activo.posted) == 1


def test_a_snooze_does_not_keep_a_failing_reminder_alive_forever(activo):
    ajuste("rojos_recordatorio_manana", False)
    ajuste("rojos_recordatorios_minutos", [30])
    aviso = rojo(persona(), ny(10))
    pasada(ny(10, 30))
    clic(aviso, ny(10, 40))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    for minuto in (40, 45, 50, 55):
        assert pasada(ny(12, minuto)) == 0
    assert recordatorios_rojos.agotado(rojos.obtener(aviso))
    assert len(acciones(recordatorios_rojos.ACCION_FALLIDO)) == 3


def test_one_card_failing_does_not_take_the_others_with_it(activo, monkeypatch):
    rojo(persona(), ny(10))
    rojo(persona("UBO", "Bo Chen"), ny(10), ts="1700000000.000002")
    real = recordatorios_rojos._recordar

    def a_veces(grupo, ahora, *resto):
        if grupo[0]["message_ts"] == TS:
            raise RuntimeError("algo raro con este")
        return real(grupo, ahora, *resto)

    monkeypatch.setattr(recordatorios_rojos, "_recordar", a_veces)
    assert pasada(ny(10, 30)) == 1
    assert "Bo Chen" in textos(activo)[0]


def test_a_reminder_another_worker_is_posting_is_left_alone(activo):
    aviso = rojo(persona(), ny(10))
    db.execute(
        "update avisos_rojos set recordatorio_reservado_at = %s where id = %s", (ny(10, 29), aviso)
    )
    assert pasada(ny(10, 30)) == 0
    assert activo.posted == []


def test_a_row_another_worker_already_counted_is_not_posted_again(activo, monkeypatch):
    """Los dos leyeron la misma fila; el otro confirmó antes de que este reservara."""
    aviso = rojo(persona(), ny(10))
    viejas = rojos.abiertos()
    db.execute("update avisos_rojos set recordatorios = 1 where id = %s", (aviso,))
    monkeypatch.setattr(recordatorios_rojos.rojos, "abiertos", lambda **k: viejas)
    assert pasada(ny(10, 30)) == 0
    assert activo.posted == []


def test_the_kill_switch_stops_everything(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = rojo(persona(), ny(9))
    ajuste("kill_switch", True)
    assert pasada(ny(13)) == 0
    assert activo.posted == []
    assert fila(aviso)["escalado_at"] is None


def test_the_monthly_budget_stops_everything(activo):
    rojo(persona(), ny(10))
    ajuste("monthly_budget_usd", 0)
    assert pasada(ny(10, 30)) == 0
    assert activo.posted == []


def test_without_the_bot_configured_nothing_is_attempted(activo, monkeypatch):
    aviso = rojo(persona(), ny(10))
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    assert pasada(ny(10, 30)) == 0
    assert fila(aviso)["recordatorio_intentos"] == 0


def test_with_the_registry_empty_the_pass_is_quiet(activo):
    assert pasada(ny(10, 30)) == 0


def test_the_pass_never_raises_when_the_database_is_down(activo, monkeypatch):
    rojo(persona(), ny(10))

    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(rojos, "db", SimpleNamespace(fetch_one=boom, fetch_all=boom, execute=boom))
    monkeypatch.setattr(rojos, "db_config", SimpleNamespace(value=boom))
    assert pasada(ny(10, 30)) == 0
    assert recordatorios_rojos.sin_atender() == (set(), set())
    assert activo.posted == []


def test_the_pass_never_raises_when_reading_the_alerts_fails(activo, monkeypatch):
    monkeypatch.setattr(recordatorios_rojos.rojos, "abiertos", lambda **k: 1 / 0)
    assert pasada(ny(10, 30)) == 0
    assert recordatorios_rojos.sin_atender() == (set(), set())


def test_a_pass_is_capped(activo, monkeypatch):
    monkeypatch.setattr(recordatorios_rojos, "MAX_HILOS_POR_PASADA", 2)
    for n in range(4):
        rojo(persona(f"U{n}", f"Persona {n}"), ny(10), ts=f"1700000000.00000{n}")
    assert pasada(ny(10, 30)) == 2
    assert pasada(ny(10, 31)) == 2
    assert len(activo.posted) == 4


def test_the_worker_loop_runs_both_passes_and_survives_either_failing(conn, monkeypatch):
    llamadas = []
    monkeypatch.setattr(
        loop.recordatorios_rojos, "pasada", lambda reader=None: llamadas.append("r") or 1
    )
    monkeypatch.setattr(loop.cierre_dia_rojos, "publicar", lambda: llamadas.append("c") or 1)
    loop._rojos_recordatorios()
    assert llamadas == ["r", "c"]

    monkeypatch.setattr(loop.recordatorios_rojos, "pasada", lambda reader=None: 1 / 0)
    loop._rojos_recordatorios()
    assert llamadas == ["r", "c", "c"]
    monkeypatch.setattr(loop.cierre_dia_rojos, "publicar", lambda: 1 / 0)
    loop._rojos_recordatorios()


# ---------------------------------------------------------------------------------
# "Red, still open" en el resumen del día
# ---------------------------------------------------------------------------------


def item(pid, dm=False):
    caso = (
        seguimiento.Caso(
            tipo=prioridad.RESPONDER, dias=1, nombre="Ada", prospect_id=pid, dm_id="D1"
        )
        if dm
        else None
    )
    return resumen_prioridad.Item(
        nivel=prioridad.AHORA,
        tipo=prioridad.RESPONDER if dm else prioridad.RESEARCH,
        desempate=0.0,
        pintar=lambda: "• *Ada Ruiz* — Acme · today",
        caso=caso,
        menu=None if dm else acciones_linea.menu(pid),
    )


def agotar(aviso):
    db.execute(
        "update avisos_rojos set recordatorios = 3, ultimo_recordatorio_at = %s where id = %s",
        (ny(8, dia=10), aviso),
    )


def test_an_alert_whose_reminders_ran_out_shows_as_red_still_open_in_the_brief(activo):
    pid, otra = persona(), persona("UBO", "Bo Chen")
    aviso = rojo(pid, ny(10))
    assert recordatorios_rojos.sin_atender(ny(10, 5)) == (set(), set())
    agotar(aviso)
    assert recordatorios_rojos.sin_atender(ny(9, dia=10)) == ({pid}, set())
    marcada, sin_marca = resumen_prioridad._marcar_rojos([item(pid), item(otra)], ny(9, dia=10))
    assert marcada.pintar() == "• 🔴 _red, still open_ · *Ada Ruiz* — Acme · today"
    assert sin_marca.pintar() == "• *Ada Ruiz* — Acme · today"
    assert (marcada.nivel, marcada.menu) == (prioridad.AHORA, item(pid).menu)
    # En cuanto se atiende, deja de salir marcada.
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG)
    assert recordatorios_rojos.sin_atender() == (set(), set())


def test_while_reminders_are_still_coming_the_brief_line_is_not_marked(activo):
    pid = persona()
    rojo(pid, ny(10))
    pasada(ny(10, 30))
    (linea,) = resumen_prioridad._marcar_rojos([item(pid)], ny(10, 45))
    assert "red, still open" not in linea.pintar()


def test_with_the_reminders_off_the_brief_is_untouched(bot):  # noqa: F811
    pid = persona()
    agotar(rojo(pid, ny(10)))
    items = [item(pid)]
    assert resumen_prioridad._marcar_rojos(items) is items


def test_a_dm_alert_only_marks_the_line_that_goes_to_the_private_channel(activo):
    ajuste("canal_dms", DMS)
    pid = persona()
    agotar(rojo(pid, ny(10), canal=DMS, tipo=prioridad.RESPONDER))
    assert recordatorios_rojos.sin_atender() == (set(), {pid})
    publica, privada = resumen_prioridad._marcar_rojos([item(pid), item(pid, dm=True)])
    assert "red, still open" not in publica.pintar()
    assert "red, still open" in privada.pintar()


def test_marking_the_brief_can_never_cost_the_brief(activo, monkeypatch):
    monkeypatch.setattr(
        resumen_prioridad.recordatorios_rojos, "filas_sin_atender", lambda ahora=None: 1 / 0
    )
    items = [item(persona())]
    assert resumen_prioridad._marcar_rojos(items) is items
    assert resumen_prioridad.pendientes(ny(10)) == []


def test_how_long_reads_at_a_glance():
    base = ny(10)
    lleva = recordatorios_rojos.lleva
    assert lleva(base, base + timedelta(seconds=59)) == "0 minutes"
    assert lleva(base, base + timedelta(minutes=1)) == "1 minute"
    assert lleva(base, base + timedelta(minutes=59)) == "59 minutes"
    assert lleva(base, base + timedelta(hours=1)) == "1 hour"
    assert lleva(base, base + timedelta(hours=47)) == "47 hours"
    assert lleva(base, base + timedelta(hours=49)) == "2 days"
