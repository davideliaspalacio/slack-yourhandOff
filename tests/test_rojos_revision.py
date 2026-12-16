"""Lo que la revisión del seguimiento de lo rojo encontró, cada cosa con su test (0059).

Lo que cuidan estos tests:

1. Privado: lo que salió de un contacto por mensaje directo no aparece en la tarjeta de
   un reaviso (canal principal), ni en el prompt de su sugerencia, ni en HubSpot.
2. Menos ruido: un aviso se cierra solo cuando él ya contestó en el club o alguien marcó
   a la persona por otro camino; encender los recordatorios no hace sonar lo viejo; no se
   escala antes de que él haya tenido un recordatorio; nada en fin de semana; lo que no
   tiene ficha no se apunta.
3. Una espera, una fila: volver a avisar de lo mismo no abre otro aviso rojo.
4. El marcador y el cierre del día cuentan el resultado de un contacto para todos los
   avisos que ese contacto atendió.
5. "Red, still open" trae al resumen del día lo que el resumen no traía.
"""

import json
import time
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from handoff_agent import db
from handoff_agent.delivery import (
    cierre_dia_rojos,
    marcador_rojos,
    prioridad,
    reaviso,
    recordatorios_rojos,
    resumen_prioridad,
    rojos,
    seguimiento,
    sugerencia_rojo,
)
from handoff_agent.signals import alertas
from handoff_agent.web import app as web_app
from tests.slack_fakes import FakeReader
from tests.test_alertas import senal
from tests.test_panel_rls import ALLOWED, as_user
from tests.test_recordatorios_rojos import (
    SEGUNDA,
    TS,
    clic,
    escalados,
    ny,
    pasada,
    rojo,
    textos,
    ya_recordado,
)
from tests.test_resultado_contacto import contactado, contactado_en_linea, pulsar
from tests.test_rojos import AG, DMS, PRINCIPAL, ajuste, bot, fila, filas, persona  # noqa: F401

CLUB = "C0GENERAL1"
DUENO = "UOWNER"
VACIA = {"contactado_at": None, "resultado": None, "resultado_at": None}


@pytest.fixture
def client(bot):  # noqa: F811
    return TestClient(web_app.app)


@pytest.fixture
def activo(bot):  # noqa: F811
    """Los recordatorios encendidos desde antes de cualquier aviso de estos tests."""
    ajuste("rojos_recordatorios_activos", True)
    ajuste("avisar_a", AG)
    return bot


def contactos():
    return db.fetch_all("select * from resultados_contacto order by created_at, id")


def pregunta_de(bot, canal=PRINCIPAL):  # noqa: F811
    """La pregunta "how did it go?" recién publicada, con su `ts` para poder pulsarla."""
    return {**bot.posted[-1], "ts": contactos()[-1]["hilo_ts"], "channel": canal}


def marca_ts(cuando: datetime) -> str:
    return f"{cuando.timestamp():.6f}"


def club(ts: str, user: str, hilo: str | None = None, canal=CLUB) -> str:
    """Un mensaje del club ya guardado por el watcher. Sin texto que importe."""
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
        "values (%s, %s, %s, 'x', %s, 'nuevo')",
        (canal, ts, user, hilo),
    )
    return ts


# ---------------------------------------------------------------------------------
# 1. Privado: un contacto por DM no es historia para el canal principal
# ---------------------------------------------------------------------------------


def contacto_privado(client, bot, etiqueta="Waiting on their reply"):  # noqa: F811
    """Ada escribe por DM; él pulsa "Contacted" en su línea del resumen privado y dice
    cómo quedó en el hilo, todo dentro del canal privado."""
    ajuste("canal_dms", DMS)
    ajuste("resultado_activo", True)
    pid = persona()
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, prospect_id, ultimo_ts, ultimo_de) "
        "values ('DADA', 'T0OWNER', 'UADA', %s, %s, 'otro')",
        (pid, f"{time.time() - 7200:.6f}"),
    )
    assert contactado_en_linea(client, pid, conversacion="dm:DADA", canal=DMS).status_code == 200
    pulsar(client, pregunta_de(bot, DMS), etiqueta, canal=DMS)
    (guardado,) = contactos()
    assert (guardado["de_dms"], guardado["channel_id"]) == (True, DMS)
    assert guardado["resultado"] is not None
    return pid


def test_a_private_contact_is_no_history_outside_the_private_channel(client, bot):  # noqa: F811
    pid = contacto_privado(client, bot)
    assert rojos.historial(pid) == VACIA
    pulsacion = db.fetch_one(
        "select payload from agent_actions where action = 'boton_pulsado' and prospect_id = %s",
        (pid,),
    )["payload"]
    assert pulsacion["privado"] is True


def test_a_comeback_card_never_shows_an_outcome_that_only_exists_in_private(
    client,
    bot,  # noqa: F811
    monkeypatch,
):
    """El caso entero: contacto por DM con "Waiting on their reply", y al día siguiente
    Ada pide algo en un canal del club. La alerta sale (es una necesidad nueva), en el
    canal principal, y NO dice ni que se la contactó ni cómo quedó."""
    pid = contacto_privado(client, bot)
    ajuste("rojos_reaviso_activo", True)
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)
    bot.posted.clear()
    senal(user="UADA", cita="now we need two SDRs", tipo="ventas")

    assert alertas.publicar_pendientes() == 1
    (tarjeta,) = bot.posted
    assert tarjeta["channel"] == PRINCIPAL
    todo = json.dumps(tarjeta["blocks"]) + tarjeta["text"]
    for privado in ("Contacted before", "contacted before", "Waiting on their reply", "outcome"):
        assert privado not in todo
    (apunte,) = filas()
    assert (apunte["reaviso"], apunte["de_dms"]) == (False, False)
    assert db.fetch_all("select 1 from agent_actions where action = %s", (reaviso.ACCION,)) == []
    # Y la sugerencia de ese aviso tampoco se lo cuenta al modelo.
    situacion = sugerencia_rojo._situacion(
        {"tipo": "pidieron", "reaviso": True, "prospect_id": pid}
    )
    assert "already contacted" not in situacion and "Waiting" not in situacion


def test_a_public_contact_stays_history_and_a_private_one_never_replaces_it(client, bot):  # noqa: F811
    """Con un contacto en una tarjeta del canal principal y otro, posterior, por DM: la
    historia es la del primero, y el resultado privado no la pisa."""
    pid = contacto_privado(client, bot, "Call booked")
    hace = datetime.now(UTC) - timedelta(days=3)
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, contactado_at, "
        "resultado, resultado_at) values (%s, %s, '1.1', %s, 'esperando_respuesta', %s)",
        (pid, PRINCIPAL, hace, hace + timedelta(hours=1)),
    )
    historia = rojos.historial(pid)
    assert historia["contactado_at"] == hace
    assert historia["resultado"] == "esperando_respuesta"
    assert historia["resultado_at"] == hace + timedelta(hours=1)


def test_contacted_on_a_card_inside_the_private_channel_is_private_too(client, bot):  # noqa: F811
    ajuste("canal_dms", DMS)
    pid = persona()
    assert contactado(client, pid, canal=DMS).status_code == 200
    assert db.fetch_one("select state::text as s from prospects where id = %s", (pid,))["s"] == (
        "contactado"
    )
    assert rojos.historial(pid) == VACIA
    # En el canal principal sigue contando, como siempre.
    otra = persona("UBOB", "Bob Lee")
    contactado(client, otra)
    assert rojos.historial(otra)["contactado_at"] is not None


# ---------------------------------------------------------------------------------
# 2a. Ya contestó en el club: el aviso se cierra solo
# ---------------------------------------------------------------------------------


def mencion_roja(pid, user, cuando, hilo=None, aviso_ts=TS):
    """Una mención de un lead caliente en el club, con su aviso rojo ya publicado."""
    ts = club(marca_ts(cuando), user, hilo)
    db.execute(
        "insert into eventos_canal (channel_id, ts, tipo, slack_user_id, prospect_id, estado, "
        "aviso_ts, aviso_channel_id) values (%s, %s, 'mencion', %s, %s, 'publicada', %s, %s)",
        (CLUB, ts, user, pid, aviso_ts, PRINCIPAL),
    )
    return rojos.registrar(PRINCIPAL, aviso_ts, prioridad.MENCION, pid, ahora=cuando), ts


def pidio_rojo(pid, user, cuando, aviso_ts=TS):
    """Un "They asked" de confianza alta, con su alerta roja ya publicada."""
    ts = club(marca_ts(cuando), user)
    db.execute(
        "insert into message_signals (channel_id, ts, detectada, tipo, cita, confianza, "
        "alerta_estado, alerta_channel_id, alerta_ts, alerta_at) "
        "values (%s, %s, true, 'ventas', 'x', 'alta', 'publicada', %s, %s, %s)",
        (CLUB, ts, PRINCIPAL, aviso_ts, cuando),
    )
    return rojos.registrar(PRINCIPAL, aviso_ts, prioridad.PIDIERON, pid, ahora=cuando), ts


def test_a_reply_in_the_club_that_the_watcher_already_stored_closes_the_alert(activo):
    """El caso que se escapaba: Sunny lo menciona a las 10:00, él contesta a las 10:12 y
    el watcher lo guarda. Ya no es candidato para la comprobación en vivo, y nadie
    cerraba el aviso: recibía los tres recordatorios y el escalado."""
    ajuste("rojos_escalar_a", SEGUNDA)
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso, _ = mencion_roja(sunny, "USUNNY", ny(10))
    club(marca_ts(ny(10, 12)), DUENO)

    # Sin saber quién es él no se puede reconocer su respuesta: sigue abierto.
    assert rojos.barrer(ny(10, 15)) == 0
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 1
    cerrado = fila(aviso)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "respuesta_detectada")
    assert cerrado["cerrado_por"] is None
    # Y no hay ni recordatorios ni escalado.
    for cuando in (ny(10, 30), ny(12), ny(14), ny(8, dia=10)):
        assert pasada(cuando) == 0
    assert activo.posted == []
    assert rojos.barrer(ny(10, 20), dueno=DUENO) == 0


def test_only_his_own_later_message_counts_as_a_reply(activo):
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso, _ = mencion_roja(sunny, "USUNNY", ny(10))
    club(marca_ts(ny(9, 50)), DUENO)  # escribió ANTES de la mención
    club(marca_ts(ny(10, 5)), "UBOB")  # contestó otro
    club(marca_ts(ny(10, 6)), DUENO, canal="C0OTHER123")  # escribió en otro canal
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 0
    assert fila(aviso)["estado"] == "abierto"
    assert rojos.barrer(ny(10, 15), dueno="<!channel>") == 0


def test_a_mention_inside_a_thread_needs_a_reply_in_that_thread(activo):
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    raiz = club(marca_ts(ny(9)), "UBOB")
    aviso, _ = mencion_roja(sunny, "USUNNY", ny(10), hilo=raiz)
    club(marca_ts(ny(10, 5)), DUENO)  # suelto en el canal: no es una respuesta al hilo
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 0
    club(marca_ts(ny(10, 12)), DUENO, hilo=raiz)
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 1
    assert fila(aviso)["cierre_motivo"] == "respuesta_detectada"


def test_a_they_asked_alert_closes_when_he_replies_under_the_ask(activo):
    """Para un "They asked" antes no se miraba nunca si había contestado en el club.
    Vale su respuesta en el hilo de ese mensaje; que escriba otra cosa en el canal, no."""
    ada = persona()
    aviso, pedido = pidio_rojo(ada, "UADA", ny(10))
    club(marca_ts(ny(10, 5)), DUENO)
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 0
    club(marca_ts(ny(10, 12)), DUENO, hilo=pedido)
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 1
    assert fila(aviso)["cierre_motivo"] == "respuesta_detectada"


def test_a_follow_up_notice_closes_when_he_replies_after_it(activo):
    """El aviso de "replied in a thread" (`seguimiento.py`) no guarda dónde avisó: se
    llega por la persona. Solo cuenta lo que él escribió DESPUÉS de salir el aviso."""
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    raiz = club(marca_ts(ny(8)), DUENO)
    espera = club(marca_ts(ny(9)), "USUNNY", hilo=raiz)
    db.execute(
        "insert into seguimiento_canal (channel_id, clave_ts, tipo, pendiente_ts, avisado_at, "
        "avisos) values (%s, %s, 'hilo', %s, %s, 1)",
        (CLUB, raiz, espera, ny(10)),
    )
    aviso = rojo(sunny, ny(10), tipo=prioridad.HILO)
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 0
    club(marca_ts(ny(10, 12)), DUENO, hilo=raiz)
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 1
    assert fila(aviso)["cierre_motivo"] == "respuesta_detectada"


def test_the_reply_rule_failing_does_not_stop_the_rest_of_the_sweep(activo, monkeypatch):
    descartada = persona("UBOB", "Bob Lee")
    aviso = rojo(descartada, ny(10), ts="1700000000.000002")
    db.execute("update prospects set state = 'descartado' where id = %s", (descartada,))
    monkeypatch.setattr(rojos, "_SQL_ORIGEN", "select esto no es sql")
    assert rojos.barrer(ny(10, 15), dueno=DUENO) == 1
    assert fila(aviso)["cierre_motivo"] == "descartado"


def test_before_nudging_it_asks_slack_live_and_a_reaction_counts(activo):
    """Contestó con un 👍 (una reacción nunca llega a la base): justo antes de insistir se
    le pregunta a Slack, solo leyendo, y el aviso se cierra en vez de recordarse."""
    ajuste("rojos_escalar_a", SEGUNDA)
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso, ts = mencion_roja(sunny, "USUNNY", ny(10))
    reader = FakeReader(owner=DUENO)
    reader.post(CLUB, "USUNNY", "x", ts, reactions=[{"name": "+1", "users": [DUENO]}])

    assert recordatorios_rojos.pasada(ny(10, 30), reader=reader) == 0
    assert activo.posted == []
    cerrado = fila(aviso)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "respuesta_detectada")


def test_when_slack_cannot_say_the_reminder_still_goes_out(activo):
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso, ts = mencion_roja(sunny, "USUNNY", ny(10))
    reader = FakeReader(owner=DUENO)
    reader.post(CLUB, "USUNNY", "x", ts)
    # Sigue sin contestar: se recuerda.
    assert recordatorios_rojos.pasada(ny(10, 30), reader=reader) == 1
    # Slack no contesta: ante la duda, también.
    reader.unavailable_channels.add(CLUB)
    assert recordatorios_rojos.pasada(ny(12), reader=reader) == 1
    assert fila(aviso)["estado"] == "abierto"

    class Roto:
        def owner_id(self):
            raise RuntimeError("Slack caído")

    assert recordatorios_rojos.pasada(ny(8, dia=10), reader=Roto()) == 1
    assert len(activo.posted) == 3


def test_a_research_card_has_no_club_message_to_check(activo):
    rojo(persona(), ny(10))
    reader = FakeReader(owner=DUENO)
    assert recordatorios_rojos.pasada(ny(10, 30), reader=reader) == 1
    assert reader.mensaje_calls == [] and reader.replies_calls == []


# ---------------------------------------------------------------------------------
# 2b. Marcada contactada por otro camino (el panel, Claude)
# ---------------------------------------------------------------------------------


def test_marking_the_person_contacted_from_the_panel_closes_the_alert(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    ada = persona()
    aviso = rojo(ada, ny(10))
    assert fila(aviso)["persona_estado"] == "investigado"
    assert rojos.barrer(ny(10, 5)) == 0
    # "Open in panel" y allí "Contacted": sin botón de Slack, nadie llamaba a cerrar.
    db.execute(
        "update prospects set state = 'contactado', updated_at = now() where id = %s", (ada,)
    )
    assert rojos.barrer(ny(10, 10)) == 1
    cerrado = fila(aviso)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "contactado")
    assert pasada(ny(10, 30)) == 0 and pasada(ny(14)) == 0
    assert activo.posted == []


def test_a_hot_lead_is_already_contacted_when_their_alert_goes_out(activo):
    """Un lead caliente ya estaba `contactado` al salir su aviso: eso no lo cierra. Si
    después pasa a `cliente`, sí."""
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso = rojo(sunny, ny(10))
    db.execute("update prospects set updated_at = now() where id = %s", (sunny,))
    assert rojos.barrer(ny(10, 10)) == 0
    assert fila(aviso)["estado"] == "abierto"
    db.execute("update prospects set state = 'cliente' where id = %s", (sunny,))
    assert rojos.barrer(ny(10, 20)) == 1


# ---------------------------------------------------------------------------------
# 2c. Encender los recordatorios no hace sonar lo viejo
# ---------------------------------------------------------------------------------


def test_switching_reminders_on_does_not_fire_for_what_was_already_open(bot):  # noqa: F811
    """El registro nace encendido y los recordatorios apagados: al encenderlos había
    días de avisos abiertos, y todos sonaban (y se escalaban) en la primera pasada."""
    viejos = [
        rojo(persona(f"U{n}", f"Persona {n}"), ny(9 + n, dia=8), ts=f"1700000000.00000{n}")
        for n in range(1, 5)
    ]
    ajuste("avisar_a", AG)
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_sms", True)
    ajuste("rojos_recordatorios_activos", True, tocado=ny(9, dia=9))

    for cuando in (ny(9, 15, dia=9), ny(12, dia=9), ny(8, dia=10)):
        assert pasada(cuando) == 0
    assert bot.posted == []
    assert all(
        (fila(a)["recordatorios"], fila(a)["escalado_at"], fila(a)["sms_at"]) == (0, None, None)
        for a in viejos
    )
    # Pasan directos a "red, still open": siguen a la vista en el resumen del día.
    publicas, privadas = recordatorios_rojos.sin_atender(ny(9, 15, dia=9))
    assert len(publicas) == 4 and privadas == set()

    # Lo que sale DESPUÉS de encender sí se recuerda.
    nuevo = rojo(persona("UNEW", "Nora New"), ny(9, 30, dia=9), ts="1700000000.000009")
    assert pasada(ny(10, dia=9)) == 1
    assert fila(nuevo)["recordatorios"] == 1
    assert "Nora New" in textos(bot)[0]


def test_a_reminder_that_is_a_working_day_late_is_dropped(activo):
    """El worker (o el kill switch) estuvo parado: lo que tocaba ayer no suena hoy."""
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = rojo(persona(), ny(10, dia=8))
    assert pasada(ny(10, dia=9)) == 0
    assert activo.posted == []
    assert recordatorios_rojos.sin_atender(ny(10, dia=9))[0] != set()
    assert fila(aviso)["estado"] == "abierto"


def test_a_few_hours_late_still_goes_out(activo):
    rojo(persona(), ny(10))
    assert pasada(ny(16)) == 1


def test_a_night_or_a_weekend_is_not_lateness(activo):
    """Lo que tocaba el viernes a las 17:50 sale el lunes a las 8: no es un retraso."""
    rojo(persona(), ny(17, 20, dia=11))
    assert pasada(ny(8, dia=14)) == 1


def test_an_escalation_that_is_a_working_day_late_is_dropped(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    aviso = ya_recordado(rojo(persona(), ny(9, dia=8)), ny(9, 30, dia=8))
    assert pasada(ny(15, dia=9)) == 0
    assert fila(aviso)["escalado_at"] is None and activo.posted == []


# ---------------------------------------------------------------------------------
# 2d. No se escala antes de que él haya tenido un recordatorio
# ---------------------------------------------------------------------------------


def test_an_overnight_alert_is_not_escalated_with_his_first_reminder(activo):
    """Aviso a las 23:00, escalado a las 4 horas, horario de 8 a 18. Antes, a las 8:00
    salían juntos su primer recordatorio y el "no action" a la segunda persona."""
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_sms", True)
    aviso = rojo(persona(), ny(23, dia=8))
    assert pasada(ny(7, 45, dia=9)) == 0
    assert pasada(ny(8, dia=9)) == 1
    assert escalados(activo) == [] and fila(aviso)["sms_at"] is None
    assert pasada(ny(9, 30, dia=9)) == 1
    assert pasada(ny(11, 59, dia=9)) == 0
    assert escalados(activo) == []
    # Cuatro horas de trabajo desde que abrió el horario: a las 12.
    assert pasada(ny(12, dia=9)) == 1
    (texto,) = escalados(activo)
    assert f"<@{SEGUNDA}>" in texto
    assert fila(aviso)["escalado_at"] == ny(12, dia=9)


def test_a_late_afternoon_alert_counts_working_hours_into_the_next_day(activo):
    """Aviso a las 17:00: una hora de trabajo hoy y tres mañana. Se escala a las 11, no
    a las 8 con el segundo recordatorio."""
    ajuste("rojos_escalar_a", SEGUNDA)
    rojo(persona(), ny(17))
    assert pasada(ny(17, 30)) == 1
    assert pasada(ny(8, dia=10)) == 1
    assert escalados(activo) == []
    assert pasada(ny(10, 59, dia=10)) == 0
    assert pasada(ny(11, dia=10)) == 1
    assert len(escalados(activo)) == 1


def test_nobody_is_escalated_in_the_same_pass_as_the_first_reminder(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_horas", 1)
    rojo(persona(), ny(9))
    # El worker estuvo parado hasta las 11: el recordatorio y el plazo vencieron los dos.
    assert pasada(ny(11)) == 1
    assert escalados(activo) == []
    assert pasada(ny(11, 15)) == 1
    assert len(escalados(activo)) == 1


def test_working_hours_are_counted_across_nights_and_weekends(conn, restore_config):
    horas = rojos.tras_horas_de_trabajo
    assert horas(ny(9), 4) == ny(13)
    assert horas(ny(17), 4) == ny(11, dia=10)
    assert horas(ny(23, dia=8), 4) == ny(12, dia=9)
    # Viernes 11 a las 17:00: una hora el viernes y tres el lunes 14.
    assert horas(ny(17, dia=11), 4) == ny(11, dia=14)
    assert horas(ny(10, dia=12), 1) == ny(9, dia=14)
    assert horas(ny(9), 25) == ny(14, dia=11)
    assert horas(ny(9), 4).tzinfo == UTC


# ---------------------------------------------------------------------------------
# 2e. Nada en fin de semana
# ---------------------------------------------------------------------------------


def test_a_friday_night_alert_is_first_reminded_on_monday_morning(activo):
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_cierre_dia_activo", True)
    aviso = rojo(persona(), ny(22, dia=11))
    for cuando in (ny(8, dia=12), ny(9, 30, dia=12), ny(17, dia=12), ny(8, dia=13), ny(17, dia=13)):
        assert pasada(cuando) == 0
        assert cierre_dia_rojos.publicar(cuando) == 0
    assert activo.posted == []
    assert pasada(ny(8, dia=14)) == 1
    assert "is still waiting" in textos(activo)[0]
    assert escalados(activo) == []
    assert fila(aviso)["recordatorios"] == 1
    # Y su "mañana siguiente" es la del martes.
    assert recordatorios_rojos._final(rojos.obtener(aviso), True) == ny(8, dia=15)


def test_the_weekend_is_not_working_time(conn, restore_config):
    assert rojos.en_horario(ny(10, dia=11)) is True
    assert rojos.en_horario(ny(10, dia=12)) is False
    assert rojos.en_horario(ny(10, dia=13)) is False
    assert rojos.proxima_apertura(ny(19, dia=11)) == ny(8, dia=14)
    assert rojos.proxima_apertura(ny(7, dia=12)) == ny(8, dia=14)
    assert rojos.proxima_apertura(ny(7, dia=14)) == ny(8, dia=14)
    assert rojos.apertura_siguiente(ny(10, dia=11)) == ny(8, dia=14)
    assert rojos.apertura_siguiente(ny(10, dia=10)) == ny(8, dia=11)


def test_the_working_days_come_from_settings(activo):
    ajuste("rojos_dias_laborables", [1, 2, 3, 4, 5, 6, 7])
    rojo(persona(), ny(22, dia=11))
    assert rojos.en_horario(ny(10, dia=12)) is True
    assert pasada(ny(8, dia=12)) == 1


@pytest.mark.parametrize("malo", [[], [0], [8], ["lunes"], "1-5", [True], None, [1] * 8])
def test_working_days_that_make_no_sense_are_monday_to_friday(conn, restore_config, malo):
    ajuste("rojos_dias_laborables", malo)
    assert rojos.dias_laborables() == frozenset({1, 2, 3, 4, 5})


def test_the_panel_can_set_the_working_days_but_only_real_ones(conn, restore_config):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    as_user(
        ALLOWED, "update config set value = '[1, 2, 3]'::jsonb where key = 'rojos_dias_laborables'"
    )
    guardado = db.fetch_one("select value from config where key = 'rojos_dias_laborables'")
    assert guardado["value"] == [1, 2, 3]
    for malo in ([], [0], [8], [1.5], ["mon"], 5, "all", [1] * 8):
        with pytest.raises(psycopg.errors.Error):
            as_user(
                ALLOWED,
                "update config set value = %s::jsonb where key = 'rojos_dias_laborables'",
                (json.dumps(malo),),
            )


# ---------------------------------------------------------------------------------
# 3. Una espera, una fila
# ---------------------------------------------------------------------------------


def test_a_second_notice_of_the_same_wait_moves_the_row_instead_of_adding_one(activo):
    """El seguimiento vuelve a avisar de la misma conversación cada pocas horas. Antes
    cada aviso era una fila: tres juegos de recordatorios, tres líneas en el cierre del
    día y "Raised: 3" por una sola conversación."""
    ada = persona()
    primero = rojo(ada, ny(9), tipo=prioridad.HILO)
    assert pasada(ny(9, 30)) == 1
    segundo = rojo(ada, ny(13), ts="1700000000.000050", tipo=prioridad.HILO)

    assert segundo == primero
    (unica,) = filas()
    assert unica["message_ts"] == "1700000000.000050"
    # Ni se reinician los recordatorios ni cambia cuándo empezó a esperar.
    assert (unica["recordatorios"], unica["publicado_at"]) == (1, ny(9))
    assert unica["ultimo_recordatorio_at"] == ny(9, 30)
    # El siguiente recordatorio es el segundo del calendario, y va al hilo del aviso nuevo.
    assert pasada(ny(13, 15)) == 1
    assert activo.posted[-1]["thread_ts"] == "1700000000.000050"
    assert "open for 4 hours" in textos(activo)[-1]
    # Registrar otra vez lo mismo sigue sin cambiar nada.
    assert rojo(ada, ny(14), ts="1700000000.000050", tipo=prioridad.HILO) == primero
    assert len(filas()) == 1


def test_another_kind_of_alert_or_another_person_is_its_own_row(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    ids = {
        rojo(ada, ny(9), tipo=prioridad.HILO),
        rojo(ada, ny(10), ts="1.2", tipo=prioridad.PIDIERON),
        rojo(bob, ny(11), ts="1.3", tipo=prioridad.HILO),
    }
    assert len(ids) == 3 and len(filas()) == 3


def test_a_closed_alert_is_not_reopened_by_a_new_one(conn):
    ada = persona()
    primero = rojo(ada, ny(9), tipo=prioridad.HILO)
    rojos.cerrar_de_persona(ada, rojos.CONTACTADO, AG)
    segundo = rojo(ada, ny(13), ts="1.2", tipo=prioridad.HILO)
    assert segundo != primero
    assert fila(primero)["estado"] == "atendido" and fila(primero)["message_ts"] == TS
    assert fila(segundo)["estado"] == "abierto"


def test_a_private_alert_and_a_channel_alert_never_share_a_row(bot):  # noqa: F811
    """Lo de los mensajes directos no se muda a un mensaje del canal principal, ni al
    revés: son filas distintas aunque el tipo coincidiera."""
    ajuste("canal_dms", DMS)
    ada = persona()
    privado = rojos.registrar(DMS, "1.1", prioridad.HILO, ada)
    publico = rojos.registrar(PRINCIPAL, "1.2", prioridad.HILO, ada)
    assert privado != publico
    assert fila(privado)["channel_id"] == DMS and fila(privado)["de_dms"] is True
    assert fila(publico)["channel_id"] == PRINCIPAL and fila(publico)["de_dms"] is False


def test_the_follow_up_notifying_twice_keeps_one_open_row_and_counts_once(bot):  # noqa: F811
    """El camino real: `seguimiento.publicar_avisos` avisa de la conversación de un lead
    caliente, ella vuelve a escribir y avisa otra vez."""
    ajuste("canal_dms", DMS)
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, prospect_id, ultimo_ts, "
        "ultimo_de, sin_leer) values ('DAAA', 'T0OWNER', 'USUNNY', %s, %s, 'otro', 0)",
        (sunny, f"{time.time() - 30 * 3600:.6f}"),
    )
    assert seguimiento.publicar_avisos() == 1
    (primera,) = filas()
    db.execute("update dm_rastro set ultimo_ts = %s", (f"{time.time() - 25 * 3600:.6f}",))
    # No se repite hasta pasadas unas horas (`seguimiento_recordar_horas`): ya pasaron.
    db.execute("update dm_rastro set avisado_at = avisado_at - interval '2 days'")
    assert seguimiento.publicar_avisos() == 1

    assert len(bot.posted) == 2
    (unica,) = filas()
    assert unica["id"] == primera["id"] and unica["estado"] == "abierto"
    assert unica["message_ts"] == "1700000000.000002" != primera["message_ts"]
    assert unica["publicado_at"] == primera["publicado_at"]
    hoy = datetime.now(UTC).astimezone(rojos.zona()).date()
    lunes = hoy - timedelta(days=hoy.weekday())
    assert marcador_rojos.contar(lunes, datetime.now(UTC) + timedelta(minutes=1)).rojos == 1


def test_remind_me_later_still_works_on_the_reminder_left_in_the_old_thread(activo):
    ada = persona()
    aviso = rojo(ada, ny(9), tipo=prioridad.HILO)
    pasada(ny(9, 30))
    recordatorio_ts = fila(aviso)["ultimo_recordatorio_ts"]
    rojo(ada, ny(10), ts="1700000000.000050", tipo=prioridad.HILO)
    payload = {
        "user": {"id": AG, "username": "anthony"},
        "channel": {"id": PRINCIPAL},
        "message": {"ts": recordatorio_ts, "thread_ts": TS, "blocks": []},
    }
    accion = {"action_id": "rojo_posponer", "value": aviso}
    assert recordatorios_rojos.atender_boton(payload, accion, PRINCIPAL, ahora=ny(10, 5)) is True
    assert fila(aviso)["pospuesto_hasta"] is not None
    # Un botón de cualquier otro hilo sigue sin valer.
    db.execute("update avisos_rojos set pospuesto_hasta = null")
    assert clic(aviso, ny(10, 6), hilo="1700000000.000777") is False
    assert fila(aviso)["pospuesto_hasta"] is None


# ---------------------------------------------------------------------------------
# 4. El resultado de un contacto, en el marcador y en el cierre del día
# ---------------------------------------------------------------------------------


def esta_semana():
    hoy = datetime.now(UTC).astimezone(rojos.zona()).date()
    lunes: date = hoy - timedelta(days=hoy.weekday())
    return marcador_rojos.contar(lunes, datetime.now(UTC) + timedelta(minutes=1))


def test_one_contacted_closing_two_alerts_gives_both_the_outcome(client, bot):  # noqa: F811
    """Por el camino real: dos avisos rojos abiertos, un "Contacted" (que cierra los
    dos) y "Call booked". Antes uno de los dos se quedaba en "no outcome yet" para
    siempre."""
    ajuste("resultado_activo", True)
    ada = persona()
    hace = datetime.now(UTC) - timedelta(hours=2)
    rojos.registrar(PRINCIPAL, "1700000100.000100", prioridad.RESEARCH, ada, ahora=hace)
    rojos.registrar(PRINCIPAL, "1700000200.000200", prioridad.PIDIERON, ada, ahora=hace)

    contactado(client, ada)
    assert [f["cierre_motivo"] for f in filas()] == ["contactado", "contactado"]
    c = esta_semana()
    assert (c.contactados, c.llamadas, c.sin_resultado) == (2, 0, 2)
    # Mientras no diga cómo fue, el cierre del día lo pide UNA vez, no una por aviso.
    sin_resultado = [
        f for f in cierre_dia_rojos.pendientes(datetime.now(UTC)) if f["clase"] == "sin_resultado"
    ]
    assert len(sin_resultado) == 1

    pulsar(client, pregunta_de(bot), "Call booked")
    c = esta_semana()
    assert (c.contactados, c.llamadas, c.sin_resultado) == (2, 2, 0)
    assert cierre_dia_rojos.pendientes(datetime.now(UTC)) == []


def test_contacted_after_the_system_already_closed_the_alert_still_counts(client, bot):  # noqa: F811
    """Tarjeta roja a las 9:00, él le escribe por DM a las 9:10 (el sistema la cierra) y
    a las 9:20 pulsa "Contacted" y dice "Call booked". La llamada que salió de un aviso
    rojo tiene que estar en el marcador."""
    ajuste("resultado_activo", True)
    ada = persona()
    hace = datetime.now(UTC) - timedelta(hours=2)
    aviso = rojos.registrar(PRINCIPAL, "1700000100.000100", prioridad.RESEARCH, ada, ahora=hace)
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, prospect_id, ultimo_ts, ultimo_de) "
        "values ('DADA', 'T0OWNER', 'UADA', %s, %s, 'dueno')",
        (ada, f"{time.time() - 3600:.6f}"),
    )
    assert rojos.barrer() == 1
    assert fila(aviso)["cierre_motivo"] == "respuesta_detectada"
    c = esta_semana()
    assert (c.contactados, c.respondidos) == (0, 1)

    contactado(client, ada)
    (pendiente,) = cierre_dia_rojos.pendientes(datetime.now(UTC))
    assert (pendiente["clase"], pendiente["id"]) == ("sin_resultado", aviso)
    pulsar(client, pregunta_de(bot), "Call booked")
    c = esta_semana()
    assert (c.contactados, c.llamadas, c.respondidos, c.sin_resultado) == (1, 1, 0, 0)
    assert c.atendidos == c.contactados + c.respondidos + c.descartes


# ---------------------------------------------------------------------------------
# 5. "Red, still open" trae al resumen lo que el resumen no traía
# ---------------------------------------------------------------------------------


def agotar(aviso):
    db.execute(
        "update avisos_rojos set recordatorios = 3, ultimo_recordatorio_at = %s where id = %s",
        (ny(8, dia=10), aviso),
    )
    return aviso


def test_a_comeback_whose_reminders_ran_out_is_in_the_daily_brief(activo, monkeypatch):
    """Quien vuelve ya está `contactado`, y las fuentes de siempre del resumen dejan
    fuera a los contactados: el aviso desaparecía justo después de prometer "it stays in
    the Daily Brief as red, still open"."""
    monkeypatch.setattr(
        cierre_dia_rojos.slack_writer, "card_permalink", lambda c, t: f"https://h.slack.com/{c}/{t}"
    )
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    aviso = agotar(
        rojos.registrar(PRINCIPAL, TS, prioridad.PIDIERON, sunny, reaviso=True, ahora=ny(10))
    )
    ahora = ny(9, dia=10)

    (item,) = resumen_prioridad.pendientes(ahora)
    assert item.nivel == prioridad.AHORA and item.tipo == prioridad.PIDIERON
    linea = item.pintar()
    assert linea.startswith("• 🔴 _red, still open_ · *Sunny Patel* — Acme · they asked · open for")
    assert "Open alert" in linea
    # Con su menú: es la forma de cerrarlo desde ahí.
    assert item.menu is not None and sunny in item.menu.block_id
    assert resumen_prioridad.es_de_dms(item) is False

    # En cuanto se atiende, deja de salir.
    rojos.cerrar_de_persona(sunny, rojos.CONTACTADO, AG)
    assert resumen_prioridad.pendientes(ahora) == []
    assert fila(aviso)["estado"] == "atendido"


def test_a_person_already_in_the_brief_gets_the_mark_and_no_second_line(activo):
    ada = persona()
    agotar(rojo(ada, ny(10)))
    ya = resumen_prioridad.Item(
        nivel=prioridad.HOY,
        tipo=prioridad.RESEARCH,
        desempate=0.0,
        pintar=lambda: "• *Ada Ruiz* — Acme · today",
        menu=resumen_prioridad.acciones_linea.menu(ada),
    )
    (unico,) = resumen_prioridad._marcar_rojos([ya], ny(9, dia=10))
    assert unico.pintar() == "• 🔴 _red, still open_ · *Ada Ruiz* — Acme · today"


def test_a_dm_alert_added_to_the_brief_only_goes_to_the_private_part(activo):
    ajuste("canal_dms", DMS)
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    agotar(rojo(sunny, ny(10), canal=DMS, tipo=prioridad.RESPONDER))
    (item,) = resumen_prioridad._marcar_rojos([], ny(9, dia=10))
    assert resumen_prioridad.es_de_dms(item) is True
    grupos = resumen_prioridad.agrupar([item], 10)
    principal, privado = resumen_prioridad._repartir(grupos, [item])
    assert principal == [] and len(privado) == 1

    # Sin canal privado un aviso de DM no admite seguimiento: no se lista en ningún sitio.
    ajuste("canal_dms", "")
    assert resumen_prioridad._marcar_rojos([], ny(9, dia=10)) == []


def test_adding_red_lines_can_never_cost_the_brief(activo, monkeypatch):
    agotar(rojo(persona(estado="contactado"), ny(10)))
    monkeypatch.setattr(resumen_prioridad.cierre_dia_rojos, "linea", lambda *a: 1 / 0)
    (item,) = resumen_prioridad.pendientes(ny(9, dia=10))
    # La línea que no se puede pintar se cae sola (`agrupar`), sin llevarse el resumen.
    assert resumen_prioridad.agrupar([item], 10) == []
