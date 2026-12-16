"""El cierre del día de lo rojo (0055, `delivery/cierre_dia_rojos.py`).

Lo que cuidan estos tests:

1. Un mensaje al día, a partir de su hora, con lo rojo que sigue sin resultado; sin nada
   que listar, ninguno.
2. Lo de los mensajes directos va solo al canal privado; en el principal, un número.
3. Reservar antes de publicar: ni dos workers ni un reintento lo mandan dos veces.
4. Los fallos: Slack caído, la base caída, el kill switch, todo apagado.
"""

import json
from datetime import date, datetime
from types import SimpleNamespace

import psycopg
import pytest

from handoff_agent import db
from handoff_agent.delivery import acciones_linea, cierre_dia_rojos, prioridad, rojos
from tests.test_rojos import AG, DMS, NY, PRINCIPAL, ajuste, bot, fila, persona  # noqa: F401

TS = "1700000000.000001"
OTRO_TS = "1700000000.000002"
DIA = date(2026, 9, 9)


def ny(hora, minuto=0, dia=9):
    return datetime(2026, 9, dia, hora, minuto, tzinfo=NY)


@pytest.fixture
def activo(bot, monkeypatch):  # noqa: F811
    ajuste("rojos_cierre_dia_activo", True)
    ajuste("avisar_a", AG)
    monkeypatch.setattr(
        cierre_dia_rojos.slack_writer, "card_permalink", lambda c, t: f"https://h.slack.com/{c}/{t}"
    )
    return bot


def rojo(pid, cuando, ts=TS, canal=PRINCIPAL, tipo=prioridad.RESEARCH):
    return rojos.registrar(canal, ts, tipo, pid, ahora=cuando)


def contactado(
    pid, aviso, cuando, resultado=None, estado="publicado", de_dms=False, canal=PRINCIPAL
):
    """Alguien pulsó "Contacted" y se abrió el hilo que pregunta cómo fue."""
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG, ahora=cuando)
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, hilo_ts, estado, "
        "de_dms, aviso_rojo_id, contactado_at, resultado, resultado_at) "
        "values (%s, %s, %s, '1700000000.000077', %s, %s, %s, %s, %s, %s)",
        (pid, canal, TS, estado, de_dms, aviso, cuando, resultado, cuando if resultado else None),
    )


def publicar(cuando=None):
    return cierre_dia_rojos.publicar(cuando or ny(17))


def dia_guardado(dia=DIA):
    return db.fetch_one("select * from cierres_dia_rojos where dia = %s", (dia,))


def todo(mensaje):
    return json.dumps(mensaje["blocks"], ensure_ascii=False)


def lineas(mensaje):
    return [
        parte
        for bloque in mensaje["blocks"]
        if bloque["type"] == "section"
        for parte in bloque["text"]["text"].split("\n")
        if parte.startswith("• ")
    ]


# ---------------------------------------------------------------------------------
# Qué sale y cuándo
# ---------------------------------------------------------------------------------


def test_nothing_goes_out_while_the_switch_is_off(bot):  # noqa: F811
    rojo(persona(), ny(10))
    assert publicar() == 0
    assert bot.posted == []
    assert dia_guardado() is None


def test_one_message_lists_every_red_alert_still_open(activo):
    ada = persona()
    aviso = rojo(ada, ny(10), tipo=prioridad.PIDIERON)
    db.execute("update avisos_rojos set recordatorios = 2 where id = %s", (aviso,))
    rojo(persona("UBO", "Bo Chen"), ny(15, 30), ts=OTRO_TS)
    assert publicar() == 2
    (mensaje,) = activo.posted
    # Un mensaje nuevo en el canal principal: no es un hilo.
    assert mensaje["channel"] == PRINCIPAL and "thread_ts" not in mensaje
    assert mensaje["text"] == "End of day: 2 red alerts with no outcome"
    cabecera = mensaje["blocks"][0]["text"]["text"]
    assert cabecera == f"🌙 *END OF DAY · red alerts with no outcome* (2) · <@{AG}>"
    assert "*No action yet* (2)" in todo(mensaje)
    assert lineas(mensaje) == [
        (
            "• *Ada Ruiz* — Acme · they asked · open for 7 hours · 2 reminders · "
            f"<https://h.slack.com/{PRINCIPAL}/{TS}|Open alert>"
        ),
        (
            "• *Bo Chen* — Acme · high signal · open for 1 hour · "
            f"<https://h.slack.com/{PRINCIPAL}/{OTRO_TS}|Open alert>"
        ),
    ]
    guardado = dia_guardado()
    assert (guardado["estado"], guardado["lineas"], guardado["lineas_dms"]) == ("publicado", 2, 0)
    assert (guardado["channel_id"], guardado["message_ts"]) == (PRINCIPAL, "1700000000.000001")
    assert fila(aviso)["fin_de_dia"] == DIA


def test_each_open_line_has_the_menu_that_closes_it(activo):
    pid = persona()
    rojo(pid, ny(10))
    publicar()
    (bloque,) = [b for b in activo.posted[0]["blocks"] if b.get("accessory")]
    assert bloque["block_id"] == acciones_linea.block_id(pid, None)
    etiquetas = [o["text"]["text"] for o in bloque["accessory"]["options"]]
    assert etiquetas == ["Contacted", "Not qualified", "Discard"]
    assert bloque["accessory"]["action_id"] == acciones_linea.ACTION_ID


def test_it_waits_for_its_hour_and_goes_out_once_a_day(activo):
    rojo(persona(), ny(10))
    assert publicar(ny(16, 59)) == 0
    assert publicar(ny(17)) == 1
    assert publicar(ny(17, 15)) == 0
    assert publicar(ny(23)) == 0
    assert len(activo.posted) == 1
    # Mañana, si sigue abierto, otra vez.
    assert publicar(ny(16, dia=10)) == 0
    assert publicar(ny(17, dia=10)) == 1


def test_the_hour_comes_from_settings_and_the_time_zone(activo):
    ajuste("rojos_cierre_dia_hora", 15)
    rojo(persona(), ny(10))
    assert publicar(ny(14, 59)) == 0
    assert publicar(ny(15)) == 1


def test_with_nothing_open_there_is_no_message_and_the_day_is_closed(activo):
    pid = persona()
    rojo(pid, ny(10))
    rojos.cerrar_de_persona(pid, rojos.RESPONDIDO, AG)
    assert publicar() == 0
    assert activo.posted == []
    assert dia_guardado()["estado"] == "vacio"
    # Lo que llegue después ya tuvo su aviso; el cierre de hoy no se reabre.
    rojo(persona("UBO", "Bo Chen"), ny(17, 5), ts=OTRO_TS)
    assert publicar(ny(17, 15)) == 0


def test_contacted_without_an_outcome_is_listed_apart(activo):
    ada, bo = persona(), persona("UBO", "Bo Chen")
    contactado(ada, rojo(ada, ny(9)), ny(14))
    rojo(bo, ny(10), ts=OTRO_TS)
    assert publicar() == 2
    (mensaje,) = activo.posted
    texto = todo(mensaje)
    assert "*No action yet* (1)" in texto and "*Contacted, outcome not logged* (1)" in texto
    assert lineas(mensaje)[1] == (
        "• *Ada Ruiz* — Acme · high signal · contacted 3 hours ago · "
        f"<https://h.slack.com/{PRINCIPAL}/1700000000.000077|Log the outcome>"
    )
    # Lo ya contactado no lleva menú: lo que falta se dice en su hilo.
    assert len([b for b in mensaje["blocks"] if b.get("accessory")]) == 1


@pytest.mark.parametrize(
    "resultado, estado", [("llamada_agendada", "publicado"), (None, "reservado"), (None, "fallido")]
)
def test_a_contact_with_an_outcome_or_whose_question_never_went_out_is_not_listed(
    activo, resultado, estado
):
    pid = persona()
    contactado(pid, rojo(pid, ny(9)), ny(14), resultado=resultado, estado=estado)
    assert publicar() == 0
    assert activo.posted == []


def test_an_old_contact_and_a_discarded_person_drop_off(activo):
    ada, bo = persona(), persona("UBO", "Bo Chen")
    contactado(ada, rojo(ada, ny(9, dia=1)), ny(10, dia=1))
    contactado(bo, rojo(bo, ny(9), ts=OTRO_TS), ny(14))
    db.execute("update prospects set state = 'descartado' where id = %s", (bo,))
    assert publicar() == 0


def test_a_profile_name_cannot_break_the_message(activo):
    rojo(persona(nombre="<!channel> *Eve*"), ny(10))
    publicar()
    assert "<!channel>" not in todo(activo.posted[0])


def test_an_alert_without_a_file_is_listed_without_a_name_or_a_menu(activo):
    rojo(None, ny(10), tipo=prioridad.PIDIERON)
    assert publicar() == 1
    assert lineas(activo.posted[0])[0].startswith("• *Someone without a profile* · they asked")
    assert not [b for b in activo.posted[0]["blocks"] if b.get("accessory")]


def test_a_long_list_is_cut_and_counted(activo, monkeypatch):
    monkeypatch.setattr(cierre_dia_rojos, "MAX_LINEAS", 2)
    for n in range(4):
        rojo(persona(f"U{n}", f"Persona {n}"), ny(10, n), ts=f"1700000000.00000{n}")
    assert publicar() == 2
    (mensaje,) = activo.posted
    assert len(lineas(mensaje)) == 2
    assert "_+2 more not shown_" in todo(mensaje)
    assert "(4)" in mensaje["blocks"][0]["text"]["text"]
    assert len(mensaje["blocks"]) <= 50


def test_without_a_permalink_the_line_goes_out_without_a_link(activo, monkeypatch):
    monkeypatch.setattr(cierre_dia_rojos.slack_writer, "card_permalink", lambda c, t: 1 / 0)
    rojo(persona(), ny(10))
    assert publicar() == 1
    assert lineas(activo.posted[0]) == ["• *Ada Ruiz* — Acme · high signal · open for 7 hours"]


# ---------------------------------------------------------------------------------
# Lo que sale de los mensajes directos es privado
# ---------------------------------------------------------------------------------


def test_dm_alerts_are_listed_only_in_the_private_channel_and_counted_in_the_main_one(activo):
    ajuste("canal_dms", DMS)
    ada, bo = persona(), persona("UBO", "Bo Chen")
    privado = rojo(ada, ny(10), canal=DMS, tipo=prioridad.RESPONDER)
    rojo(bo, ny(11), ts=OTRO_TS)
    assert publicar() == 2
    del_privado, del_principal = activo.posted
    assert del_privado["channel"] == DMS and del_principal["channel"] == PRINCIPAL
    assert "Ada Ruiz" in todo(del_privado) and "Bo Chen" not in todo(del_privado)
    assert "red alerts from your direct messages* (1)" in todo(del_privado)
    assert "direct message waiting on your reply" in lineas(del_privado)[0]
    assert "Only in this private channel." in todo(del_privado)
    # En el principal, de lo privado solo un número.
    assert "Ada" not in todo(del_principal) and "Ada" not in del_principal["text"]
    assert "+1 more from your direct messages, listed in the private channel." in todo(
        del_principal
    )
    assert "(1)" in del_principal["blocks"][0]["text"]["text"]
    guardado = dia_guardado()
    assert (guardado["lineas"], guardado["lineas_dms"]) == (2, 1)
    assert guardado["dms_channel_id"] == DMS and guardado["channel_id"] == PRINCIPAL
    assert fila(privado)["fin_de_dia"] == DIA


def test_a_day_with_only_dm_alerts_posts_only_in_the_private_channel(activo):
    ajuste("canal_dms", DMS)
    rojo(persona(), ny(10), canal=DMS, tipo=prioridad.NO_LEIDO)
    assert publicar() == 1
    assert [m["channel"] for m in activo.posted] == [DMS]
    assert dia_guardado()["estado"] == "publicado"
    assert publicar(ny(18)) == 0


@pytest.mark.parametrize("canal_dms", ["", "G0OTHER999", PRINCIPAL])
def test_a_dm_alert_whose_card_is_not_in_the_private_channel_is_listed_nowhere(activo, canal_dms):
    ajuste("canal_dms", canal_dms)
    rojo(persona(), ny(10), tipo=prioridad.RESPONDER)
    en_otro = rojo(persona("UBO", "Bo Chen"), ny(10), canal=DMS, ts=OTRO_TS)
    db.execute("update avisos_rojos set de_dms = true where id = %s", (en_otro,))
    assert publicar() == 0
    assert activo.posted == []
    assert dia_guardado()["estado"] == "vacio"


def test_when_the_private_channel_rejects_it_the_dm_lines_go_nowhere(activo):
    ajuste("canal_dms", DMS)
    rojo(persona(), ny(10), canal=DMS, tipo=prioridad.RESPONDER)
    rojo(persona("UBO", "Bo Chen"), ny(11), ts=OTRO_TS)
    activo.errores[DMS] = "channel_not_found"
    assert publicar() == 1
    (mensaje,) = activo.posted
    assert mensaje["channel"] == PRINCIPAL
    assert "Ada" not in todo(mensaje) and "direct messages" not in todo(mensaje)
    assert dia_guardado()["lineas_dms"] == 0


def test_a_contact_made_in_the_private_channel_is_private_too(activo):
    """El aviso no era de DMs, pero "Contacted" se pulsó en un mensaje del canal privado."""
    ajuste("canal_dms", DMS)
    pid = persona()
    contactado(pid, rojo(pid, ny(9)), ny(14), de_dms=True, canal=DMS)
    assert publicar() == 1
    assert [m["channel"] for m in activo.posted] == [DMS]
    ajuste("canal_dms", "")
    assert publicar(ny(17, dia=10)) == 0
    assert len(activo.posted) == 1


# ---------------------------------------------------------------------------------
# Reservar antes de publicar, y los fallos
# ---------------------------------------------------------------------------------


def test_a_day_another_worker_holds_is_left_alone(activo):
    rojo(persona(), ny(10))
    db.execute("insert into cierres_dia_rojos (dia, estado) values (%s, 'reservado')", (DIA,))
    assert publicar() == 0
    assert activo.posted == []


def test_two_workers_at_once_post_one_message(activo, monkeypatch):
    """El segundo llega a reservar cuando el primero ya tiene el día."""
    rojo(persona(), ny(10))
    monkeypatch.setattr(cierre_dia_rojos, "_decidido", lambda dia: False)
    assert publicar() == 1
    assert publicar() == 0
    assert len(activo.posted) == 1


def test_a_slack_failure_is_retried_up_to_three_times(activo):
    rojo(persona(), ny(10))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert publicar(ny(17)) == 0
    guardado = dia_guardado()
    assert (guardado["estado"], guardado["intentos"]) == ("fallido", 1)
    assert publicar(ny(17, 15)) == 0
    assert publicar(ny(17, 30)) == 0
    assert dia_guardado()["intentos"] == 3
    activo.errores.clear()
    # Agotados los intentos, hoy ya no sale.
    assert publicar(ny(17, 45)) == 0
    assert activo.posted == []
    fallos = db.fetch_all(
        "select 1 from agent_actions where action = %s", (cierre_dia_rojos.ACCION_FALLIDO,)
    )
    assert len(fallos) == 3


def test_a_retry_after_slack_recovers_posts_exactly_once(activo):
    rojo(persona(), ny(10))
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    publicar(ny(17))
    activo.errores.clear()
    assert publicar(ny(17, 15)) == 1
    assert publicar(ny(17, 30)) == 0
    assert len(activo.posted) == 1
    assert dia_guardado()["estado"] == "publicado"


def test_a_retry_does_not_repeat_the_private_part_that_already_went_out(activo):
    ajuste("canal_dms", DMS)
    rojo(persona(), ny(10), canal=DMS, tipo=prioridad.RESPONDER)
    rojo(persona("UBO", "Bo Chen"), ny(11), ts=OTRO_TS)
    activo.errores[PRINCIPAL] = RuntimeError("slack caído")
    assert publicar(ny(17)) == 1
    assert [m["channel"] for m in activo.posted] == [DMS]
    activo.errores.clear()
    assert publicar(ny(17, 15)) == 2
    assert [m["channel"] for m in activo.posted] == [DMS, PRINCIPAL]
    assert "+1 more from your direct messages" in todo(activo.posted[1])


def test_if_the_day_cannot_be_marked_after_posting_it_still_never_posts_twice(activo, monkeypatch):
    rojo(persona(), ny(10))
    monkeypatch.setattr(cierre_dia_rojos, "_anotar", lambda *a, **k: None)
    assert publicar(ny(17)) == 1
    assert dia_guardado()["estado"] == "reservado"
    assert publicar(ny(17, 15)) == 0
    assert len(activo.posted) == 1


def test_the_kill_switch_and_the_budget_stop_it_without_spending_the_day(activo):
    rojo(persona(), ny(10))
    ajuste("kill_switch", True)
    assert publicar() == 0
    ajuste("kill_switch", False)
    ajuste("monthly_budget_usd", 0)
    assert publicar() == 0
    assert activo.posted == [] and dia_guardado() is None
    ajuste("monthly_budget_usd", 150)
    assert publicar() == 1


def test_without_the_bot_configured_nothing_is_attempted(activo, monkeypatch):
    rojo(persona(), ny(10))
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    assert publicar() == 0
    assert dia_guardado() is None


def test_it_never_raises_when_the_database_is_down(activo, monkeypatch):
    rojo(persona(), ny(10))

    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(
        cierre_dia_rojos, "db", SimpleNamespace(fetch_one=boom, fetch_all=boom, execute=boom)
    )
    assert publicar() == 0
    assert activo.posted == []


def test_the_menu_click_on_a_line_closes_the_alert(activo):
    """La línea es una de las de `acciones_linea`: el clic entra por la puerta de siempre."""
    from fastapi.testclient import TestClient

    from handoff_agent.web import app as web_app
    from tests.test_web_buttons import _post

    pid = persona()
    aviso = rojo(pid, ny(10))
    publicar()
    mensaje = activo.posted[0]
    (bloque,) = [b for b in mensaje["blocks"] if b.get("accessory")]
    opcion = bloque["accessory"]["options"][0]
    payload = {
        "type": "block_actions",
        "user": {"id": AG, "username": "anthony"},
        "channel": {"id": PRINCIPAL},
        "actions": [
            {
                "action_id": acciones_linea.ACTION_ID,
                "block_id": bloque["block_id"],
                "selected_option": opcion,
            }
        ],
        "message": {"ts": "1700000000.000001", "blocks": mensaje["blocks"]},
    }
    respuesta = _post(TestClient(web_app.app), ("payload=" + json.dumps(payload)).encode())
    assert respuesta.status_code == 200
    cerrada = fila(aviso)
    assert (cerrada["estado"], cerrada["cierre_motivo"]) == ("atendido", "contactado")
