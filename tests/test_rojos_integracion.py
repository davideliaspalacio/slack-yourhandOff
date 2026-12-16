"""El seguimiento de lo rojo, todo junto (0055 y 0058): lo que ninguna de sus piezas
podía probar sola.

Los recordatorios y el cierre del día, el resultado tras "Contacted", la respuesta
sugerida con el reaviso y el marcador semanal se hicieron cada uno por su lado sobre el
mismo registro (`delivery/rojos.py`). Estos tests cuidan las costuras:

1. "Contacted" en un aviso rojo lo cierra (se acabaron los recordatorios) Y abre el
   hilo que pregunta cómo fue, una sola vez.
2. Un aviso pospuesto ("Remind me later") ni se recuerda ni se escala antes de tiempo,
   y aun así sale en el cierre del día.
3. Quien ya fue contactado y vuelve queda apuntado como aviso rojo y recibe su
   respuesta sugerida, que sabe que es un seguimiento.
4. El marcador semanal cuenta lo mismo que escribieron las otras tres piezas.
5. Con todo apagado -- como nace -- el bucle y los botones hacen lo de siempre: ni una
   llamada nueva a Slack ni al modelo.
6. El orden y el coste de las pasadas nuevas en el bucle: van detrás de las de siempre,
   y con Slack o la base caídos no las retrasan ni tumban la vuelta.

Slack y OpenAI, siempre sustituidos.
"""

import json
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from handoff_agent import db, llm
from handoff_agent.crm import hubspot_resultado
from handoff_agent.delivery import (
    cierre_dia_rojos,
    marcador_rojos,
    prioridad,
    recordatorios_rojos,
    resultado_contacto,
    rojos,
    slack_writer,
    sugerencia_rojo,
)
from handoff_agent.ingest import loop
from handoff_agent.signals import alertas
from handoff_agent.web import app as web_app
from tests.test_alertas import senal
from tests.test_loop import FakeClock, run, wiring  # noqa: F401
from tests.test_reaviso import alerta_previa, contactar
from tests.test_resultado_contacto import contactado, enviar, pulsar
from tests.test_rojos import AG, DMS, NY, PRINCIPAL, FakeBot, ajuste, fila, persona, rota
from tests.test_sugerencia import lead
from tests.test_web_buttons import SECRET

SEGUNDA = "U0SECOND12"
SUGERIDA = {
    "contexto": "She is back asking for two SDRs after you reached out last week.",
    "sugerencia": "Good to hear from you again. Happy to pick this up where we left it. Chat?",
}


class BotQueCuenta(FakeBot):
    """El Slack falso de siempre, que además cuenta cada intento de publicar: los que
    fallan también cuestan tiempo, y eso es lo que aquí se mide."""

    def __init__(self):
        super().__init__()
        self.intentos = 0
        self.al_intentar = None

    def chat_postMessage(self, **kwargs):
        self.intentos += 1
        if self.al_intentar:
            self.al_intentar()
        return super().chat_postMessage(**kwargs)


@pytest.fixture
def bot(monkeypatch, conn, restore_config):
    """El escritor de verdad con un Slack falso debajo, y todo como nace: apagado."""
    fake = BotQueCuenta()
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", PRINCIPAL)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setattr(slack_writer, "_client", lambda: fake)
    slack_writer._ya_anotado.clear()
    resultado_contacto._sugeridas.clear()
    return fake


@pytest.fixture
def client(bot):
    return TestClient(web_app.app)


@pytest.fixture
def modelo(monkeypatch):
    """Sustituye `llm.complete`: apunta cada llamada y contesta `respuesta`."""
    caja = SimpleNamespace(respuesta=SUGERIDA, llamadas=[], al_llamar=None)

    def complete(prompt, **kwargs):
        caja.llamadas.append({"prompt": prompt, **kwargs})
        if caja.al_llamar:
            caja.al_llamar()
        r = caja.respuesta
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(text=json.dumps(r))

    monkeypatch.setattr(llm, "complete", complete)
    return caja


def ny(hora, minuto=0, dia=9):
    """Un momento de septiembre de 2026 en Nueva York. El 9 es miércoles."""
    return datetime(2026, 9, dia, hora, minuto, tzinfo=NY)


def ts_de(n: int) -> str:
    return f"1700000{n:03d}.000100"


def en_horario_ya() -> datetime:
    """El primer momento, de ahora en adelante, en el que un recordatorio puede salir."""
    return rojos.proxima_apertura(datetime.now(UTC)) + timedelta(minutes=1)


def en_hilo(fake, ts):
    return [m for m in fake.posted if m.get("thread_ts") == ts]


def resultados(pid=None):
    return db.fetch_all(
        "select * from resultados_contacto where (%(p)s::uuid is null or prospect_id = %(p)s) "
        "order by created_at",
        {"p": pid},
    )


def boton_de_tarjeta(client, accion, pid, ts):
    return enviar(
        client,
        {
            "type": "block_actions",
            "user": {"id": AG, "username": "anthony"},
            "channel": {"id": PRINCIPAL},
            "actions": [{"action_id": accion, "value": pid}],
            "message": {"ts": ts, "blocks": [{"type": "actions", "elements": []}]},
        },
    )


# ---------------------------------------------------------------------------------
# 1. "Contacted" cierra el aviso y abre el hilo del resultado, una vez
# ---------------------------------------------------------------------------------


def test_contacted_on_a_red_alert_stops_the_nudges_and_asks_how_it_went_once(client, bot):
    ajuste("rojos_recordatorios_activos", True)
    ajuste("resultado_activo", True)
    ajuste("avisar_a", AG)
    hace_un_rato = datetime.now(UTC) - timedelta(minutes=40)
    ada, bo = persona(), persona("UBO", "Bo Chen")
    aviso_ada = rojos.registrar(PRINCIPAL, ts_de(1), prioridad.RESEARCH, ada, ahora=hace_un_rato)
    aviso_bo = rojos.registrar(PRINCIPAL, ts_de(2), prioridad.RESEARCH, bo, ahora=hace_un_rato)

    assert contactado(client, ada, ts=ts_de(1)).status_code == 200
    # Otro clic sobre la misma tarjeta (o Slack reintentando la petición).
    assert contactado(client, ada, ts=ts_de(1)).status_code == 200

    # El aviso quedó cerrado por ese botón, y solo el suyo.
    cerrado = fila(aviso_ada)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "contactado")
    assert cerrado["cerrado_por"] == AG
    assert fila(aviso_bo)["estado"] == "abierto"
    # Una sola pregunta, en el hilo de su tarjeta, enlazada al aviso que cerró.
    (pregunta,) = bot.posted
    assert (pregunta["channel"], pregunta["thread_ts"]) == (PRINCIPAL, ts_de(1))
    assert "how did it go with *Ada Ruiz*?" in pregunta["blocks"][0]["text"]["text"]
    (guardado,) = resultados()
    assert str(guardado["aviso_rojo_id"]) == aviso_ada
    assert guardado["estado"] == "publicado"

    # Los dos avisos ya pasaron de sus 30 minutos: solo se recuerda el que sigue abierto.
    assert recordatorios_rojos.pasada(en_horario_ya()) == 1
    assert len(en_hilo(bot, ts_de(2))) == 1
    assert en_hilo(bot, ts_de(1)) == [pregunta]
    assert fila(aviso_ada)["recordatorios"] == 0
    # Y lo ya contactado no cuenta como "red, still open" en el resumen del día.
    publicas, privadas = recordatorios_rojos.sin_atender()
    assert ada not in publicas | privadas


def test_a_slack_failure_on_the_outcome_thread_still_closes_the_alert_and_asks_once(client, bot):
    """Slack rechaza la pregunta: el aviso ya está cerrado y no se recuerda más, y el
    clic siguiente pregunta una vez, sin duplicar nada."""
    ajuste("rojos_recordatorios_activos", True)
    ajuste("resultado_activo", True)
    ada = persona()
    aviso = rojos.registrar(
        PRINCIPAL,
        ts_de(1),
        prioridad.RESEARCH,
        ada,
        ahora=datetime.now(UTC) - timedelta(minutes=40),
    )
    bot.errores[PRINCIPAL] = "internal_error"
    assert contactado(client, ada, ts=ts_de(1)).status_code == 200
    assert bot.posted == []
    assert fila(aviso)["cierre_motivo"] == "contactado"
    assert resultados()[0]["estado"] == "fallido"

    bot.errores.clear()
    assert recordatorios_rojos.pasada(en_horario_ya()) == 0
    assert bot.posted == []

    contactado(client, ada, ts=ts_de(1))
    contactado(client, ada, ts=ts_de(1))
    (pregunta,) = bot.posted
    assert pregunta["thread_ts"] == ts_de(1)
    (guardado,) = resultados()
    # La fila es la misma, y sigue enlazada al aviso que el primer clic cerró.
    assert (guardado["estado"], str(guardado["aviso_rojo_id"])) == ("publicado", aviso)


def test_a_reminder_left_in_the_thread_cannot_reopen_or_snooze_a_contacted_alert(client, bot):
    """El recordatorio que ya estaba en el hilo conserva su "Remind me later": pulsarlo
    después de "Contacted" no pospone ni reabre nada."""
    ajuste("rojos_recordatorios_activos", True)
    ajuste("resultado_activo", True)
    ada = persona()
    aviso = rojos.registrar(PRINCIPAL, ts_de(1), prioridad.RESEARCH, ada, ahora=ny(10))
    assert recordatorios_rojos.pasada(ny(10, 30)) == 1
    (recordatorio,) = bot.posted
    contactado(client, ada, ts=ts_de(1))

    pospuesto = recordatorios_rojos.atender_boton(
        {
            "user": {"id": AG},
            "message": {"ts": "1700000000.000001", "thread_ts": ts_de(1), **recordatorio},
        },
        {"value": aviso},
        PRINCIPAL,
        ahora=ny(10, 40),
    )
    assert pospuesto is False
    guardado = fila(aviso)
    assert (guardado["estado"], guardado["pospuesto_hasta"]) == ("atendido", None)
    assert bot.updated[-1]["blocks"][-1]["elements"][0]["text"] == recordatorios_rojos.NOTA_CERRADO
    assert recordatorios_rojos.pasada(ny(12)) == 0


# ---------------------------------------------------------------------------------
# 2. Un aviso pospuesto: ni recordatorio ni escalado antes de tiempo, y sí en el cierre
# ---------------------------------------------------------------------------------


def test_a_snoozed_alert_is_not_nudged_or_escalated_early_but_is_in_the_end_of_day_list(bot):
    ajuste("rojos_recordatorios_activos", True)
    ajuste("rojos_cierre_dia_activo", True)
    ajuste("avisar_a", AG)
    ajuste("rojos_escalar_a", SEGUNDA)
    ajuste("rojos_escalar_horas", 2)
    ajuste("rojos_posponer_minutos", 180)
    ada = persona()
    aviso = rojos.registrar(PRINCIPAL, ts_de(1), prioridad.RESEARCH, ada, ahora=ny(14))

    assert recordatorios_rojos.pasada(ny(14, 30)) == 1
    (recordatorio,) = bot.posted
    assert recordatorios_rojos.atender_boton(
        {
            "user": {"id": AG},
            "message": {"ts": "1700000000.000001", "thread_ts": ts_de(1), **recordatorio},
        },
        {"value": aviso},
        PRINCIPAL,
        ahora=ny(14, 40),
    )
    assert fila(aviso)["pospuesto_hasta"] == ny(17, 40)

    # A las 16:00 tocaban el segundo recordatorio y el escalado: pospuesto, ninguno.
    assert recordatorios_rojos.pasada(ny(16, 10)) == 0
    assert cierre_dia_rojos.publicar(ny(16, 59)) == 0
    assert len(bot.posted) == 1
    # A las 17:00 sigue pospuesto, y el cierre del día lo lista igual: sigue abierto.
    assert recordatorios_rojos.pasada(ny(17, 5)) == 0
    assert cierre_dia_rojos.publicar(ny(17, 5)) == 1
    cierre = bot.posted[-1]
    assert cierre["channel"] == PRINCIPAL and "thread_ts" not in cierre
    pintado = json.dumps(cierre["blocks"], ensure_ascii=False)
    assert "No action yet* (1)" in pintado and "*Ada Ruiz*" in pintado
    assert "1 reminder" in pintado
    guardado = fila(aviso)
    assert (guardado["estado"], guardado["escalado_at"]) == ("abierto", None)
    assert guardado["fin_de_dia"] == ny(17).date()
    # El cierre no sale dos veces, ni gasta la pausa.
    assert cierre_dia_rojos.publicar(ny(17, 6)) == 0
    assert recordatorios_rojos.pasada(ny(17, 39)) == 0
    assert len(bot.posted) == 2

    # Se acaba la pausa: ahora sí, el recordatorio y el escalado, los dos en su hilo.
    assert recordatorios_rojos.pasada(ny(17, 41)) == 2
    nuevos = bot.posted[2:]
    assert [m["thread_ts"] for m in nuevos] == [ts_de(1), ts_de(1)]
    assert f"<@{SEGUNDA}>" in nuevos[1]["blocks"][0]["text"]["text"]
    assert recordatorios_rojos.pasada(ny(17, 42)) == 0


# ---------------------------------------------------------------------------------
# 3. Quien ya fue contactado y vuelve: aviso rojo apuntado, y con sugerencia
# ---------------------------------------------------------------------------------


def test_someone_contacted_who_comes_back_is_a_red_alert_and_gets_a_suggestion(
    bot, modelo, monkeypatch
):
    ajuste("rojos_reaviso_activo", True)
    ajuste("rojos_sugerencia_activa", True)
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)
    ada = lead(slack_user_id="UADA", nombre="Ada Ruiz")
    alerta_previa(user="UADA", hace_horas=48)
    contactar(ada, 24)
    senal(user="UADA", cita="now we need two SDRs", tipo="ventas")

    # Sin el reaviso, la ventana de la misma persona se habría comido esta señal.
    assert alertas.publicar_pendientes() == 1
    (tarjeta,) = bot.posted
    assert tarjeta["channel"] == PRINCIPAL and "thread_ts" not in tarjeta
    assert tarjeta["blocks"][0]["text"]["text"].startswith("🔴 *ACT NOW*")
    assert "Contacted before" in json.dumps(tarjeta["blocks"])
    (aviso,) = rojos.abiertos(prospect_id=ada)
    assert (aviso["reaviso"], aviso["tipo"], aviso["de_dms"]) == (True, prioridad.PIDIERON, False)
    assert aviso["message_ts"] == "1700000000.000001"

    # La sugerencia llega después, al hilo de esa tarjeta, y sabe que es un seguimiento.
    assert modelo.llamadas == []
    assert sugerencia_rojo.publicar() == 1
    (llamada,) = modelo.llamadas
    assert "Anthony already contacted this person on" in llamada["prompt"]
    assert "They are back with a new need." in llamada["prompt"]
    assert "now we need two SDRs" in llamada["prompt"]
    sugerida = bot.posted[-1]
    assert (sugerida["channel"], sugerida["thread_ts"]) == (PRINCIPAL, aviso["message_ts"])
    assert "Suggested reply for Ada Ruiz" in sugerida["text"]
    assert SUGERIDA["sugerencia"] in json.dumps(sugerida["blocks"])
    intento = db.fetch_one("select * from sugerencias_rojo where aviso_id = %s", (aviso["id"],))
    assert intento["estado"] == "publicado"

    # Ni otra alerta ni otra sugerencia por repetir las pasadas.
    assert alertas.publicar_pendientes() == 0
    assert sugerencia_rojo.publicar() == 0
    assert len(bot.posted) == 2 and len(modelo.llamadas) == 1


def test_the_reraised_alert_is_followed_up_and_closed_like_any_other_red_alert(
    client, bot, modelo, monkeypatch
):
    """El aviso de quien vuelve entra en el mismo registro: se le recuerda, "Contacted"
    lo cierra, y el hilo del resultado se enlaza a él."""
    for clave in ("rojos_reaviso_activo", "rojos_recordatorios_activos", "resultado_activo"):
        ajuste(clave, True)
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)
    ada = lead(slack_user_id="UADA", nombre="Ada Ruiz")
    alerta_previa(user="UADA", hace_horas=48)
    contactar(ada, 24)
    senal(user="UADA", cita="now we need two SDRs", tipo="ventas")
    assert alertas.publicar_pendientes() == 1
    (aviso,) = rojos.abiertos(prospect_id=ada)

    despues = rojos.proxima_apertura(datetime.now(UTC) + timedelta(minutes=31))
    assert recordatorios_rojos.pasada(despues) == 1
    assert bot.posted[-1]["thread_ts"] == aviso["message_ts"]

    contactado(client, ada, ts=aviso["message_ts"])
    assert fila(aviso["id"])["cierre_motivo"] == "contactado"
    (guardado,) = resultados(ada)
    assert str(guardado["aviso_rojo_id"]) == aviso["id"]
    assert "how did it go with *Ada Ruiz*?" in bot.posted[-1]["blocks"][0]["text"]["text"]
    assert recordatorios_rojos.pasada(despues + timedelta(hours=3)) == 0


# ---------------------------------------------------------------------------------
# 4. El marcador semanal cuenta lo que escribieron las otras tres piezas
# ---------------------------------------------------------------------------------


def test_the_weekly_scoreboard_counts_what_the_other_features_wrote(client, bot):
    for clave in ("resultado_activo", "rojos_recordatorios_activos", "rojos_marcador_activo"):
        ajuste(clave, True)
    # La semana en curso (en Nueva York) es la que contará el marcador del lunes que viene.
    hoy = datetime.now(UTC).astimezone(NY)
    lunes = datetime.combine(hoy.date() - timedelta(days=hoy.weekday()), time.min, tzinfo=NY)
    lunes_que_viene = lunes + timedelta(days=7, hours=10)

    def rojo(n, nombre, **extra):
        pid = persona(f"UP{n:07d}", nombre)
        canal = extra.pop("canal", PRINCIPAL)
        tipo = extra.pop("tipo", prioridad.RESEARCH)
        return pid, rojos.registrar(canal, ts_de(n), tipo, pid, ahora=lunes, **extra)

    # Tres "Contacted" con su resultado dicho en el hilo, y uno sin decir nada.
    for n, etiqueta in enumerate(("Call booked", "Waiting on their reply", "Not a fit", None), 1):
        pid, _ = rojo(n, f"Persona {n}")
        contactado(client, pid, ts=ts_de(n))
        if etiqueta:
            pulsar(client, bot.posted[-1], etiqueta)
    # Un descarte desde la tarjeta.
    descartada, _ = rojo(5, "Persona 5")
    boton_de_tarjeta(client, "descartar", descartada, ts_de(5))
    # Tres que siguen abiertos: uno pospuesto, uno que vuelve y uno de mensajes directos.
    _, pospuesto = rojo(6, "Persona 6")
    assert rojos.posponer(pospuesto, datetime.now(UTC) + timedelta(hours=2))
    rojo(7, "Persona 7", reaviso=True, tipo=prioridad.PIDIERON)
    rojo(8, "Persona 8", canal=DMS, tipo=prioridad.RESPONDER)

    corte = datetime.now(UTC) + timedelta(minutes=1)
    cuentas = marcador_rojos.contar(lunes.date(), corte)
    assert cuentas.rojos == 8
    assert (cuentas.de_dms, cuentas.reavisos) == (1, 1)
    assert (cuentas.atendidos, cuentas.abiertos, cuentas.caducados) == (5, 3, 0)
    assert (cuentas.contactados, cuentas.respondidos, cuentas.descartes) == (4, 0, 1)
    assert (cuentas.llamadas, cuentas.esperando, cuentas.no_encaja, cuentas.sin_resultado) == (
        1,
        1,
        1,
        1,
    )
    # Lo mismo que hay en las tablas de las otras piezas.
    assert len(rojos.abiertos()) == cuentas.abiertos
    dichos = [r["resultado"] for r in resultados() if r["resultado"]]
    assert sorted(dichos) == ["esperando_respuesta", "llamada_agendada", "no_encaja"]
    assert all(r["aviso_rojo_id"] is not None for r in resultados())

    antes = len(bot.posted)
    assert marcador_rojos.publicar(lunes_que_viene) == 1
    (marcador,) = bot.posted[antes:]
    assert marcador["channel"] == PRINCIPAL and "thread_ts" not in marcador
    pintado = marcador["blocks"][1]["text"]["text"]
    assert "*Raised:* 8 · 1 from direct messages · 1 from people coming back" in pintado
    assert "*Responded to:* 5 of 8" in pintado
    assert "*Contacted:* 4 · already replied: 0 · not qualified or discarded: 1" in pintado
    assert (
        "*Calls booked:* 1 · waiting on their reply: 1 · not a fit: 1 · no outcome yet: 1"
        in pintado
    )
    assert "*Still open:* 3 · expired or dropped without a response: 0" in pintado
    # Solo números: ni un nombre, tampoco el de quien escribió por mensaje directo.
    assert "Persona" not in json.dumps(marcador, ensure_ascii=False)
    guardado = db.fetch_one("select * from marcadores_rojos where semana = %s", (lunes.date(),))
    assert (guardado["estado"], guardado["rojos"], guardado["atendidos"]) == ("publicado", 8, 5)
    assert (guardado["contactados"], guardado["llamadas"], guardado["abiertos"]) == (4, 1, 3)
    assert marcador_rojos.publicar(lunes_que_viene + timedelta(minutes=2)) == 0


# ---------------------------------------------------------------------------------
# 5. Con todo apagado, como nace: lo de siempre
# ---------------------------------------------------------------------------------

INTERRUPTORES = (
    "rojos_recordatorios_activos",
    "rojos_escalar_sms",
    "resultado_activo",
    "rojos_sugerencia_activa",
    "rojos_reaviso_activo",
    "rojos_cierre_dia_activo",
    "rojos_marcador_activo",
)


def test_every_switch_that_publishes_ships_off(conn):
    filas = db.fetch_all(
        "select key, value from config where key = any(%s)", (list(INTERRUPTORES),)
    )
    assert {f["key"]: f["value"] for f in filas} == dict.fromkeys(INTERRUPTORES, False)
    assert db.fetch_one("select value from config where key = 'rojos_escalar_a'")["value"] == ""


def _nada_del_modelo(monkeypatch):
    def complete(*a, **k):
        raise AssertionError("con todo apagado no se llama al modelo")

    monkeypatch.setattr(llm, "complete", complete)


def test_with_every_switch_off_the_worker_passes_make_no_slack_call(bot, monkeypatch):
    _nada_del_modelo(monkeypatch)
    ada = persona()
    # Un aviso rojo que, encendido todo, tendría recordatorios, escalado, sugerencia,
    # cierre del día y marcador; y un "Waiting on their reply" de hace una semana.
    hace_horas = datetime.now(UTC) - timedelta(hours=6)
    rojos.registrar(PRINCIPAL, ts_de(1), prioridad.PIDIERON, ada, ahora=hace_horas)
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, estado, "
        "resultado, resultado_at, hubspot_estado) values (%s, %s, %s, 'publicado', "
        "'esperando_respuesta', now() - interval '7 days', 'pendiente')",
        (ada, PRINCIPAL, ts_de(2)),
    )

    loop._rojos_cierre()
    loop._rojos_recordatorios()
    loop._marcador_rojos()
    loop._rojos_sugerencias()
    loop._resultados_contacto()

    assert bot.intentos == 0 and bot.updated == [] and bot.modales == []
    assert recordatorios_rojos.sin_atender() == (set(), set())
    for tabla in ("cierres_dia_rojos", "marcadores_rojos", "sugerencias_rojo"):
        assert db.fetch_all(f"select 1 from {tabla}") == []
    (aviso,) = rojos.abiertos()
    assert (aviso["recordatorios"], aviso["escalado_at"], aviso["sms_at"]) == (0, None, None)
    (espera,) = resultados()
    assert (espera["espera_avisos"], espera["hubspot_estado"]) == (0, "pendiente")


def test_with_every_switch_off_the_buttons_do_what_they_always_did(client, bot, monkeypatch):
    _nada_del_modelo(monkeypatch)
    ada, bo = persona(), persona("UBO", "Bo Chen")
    aviso = rojos.registrar(PRINCIPAL, ts_de(1), prioridad.RESEARCH, ada)
    rojos.registrar(PRINCIPAL, ts_de(2), prioridad.RESEARCH, bo)

    assert contactado(client, ada, ts=ts_de(1)).status_code == 200
    assert boton_de_tarjeta(client, "descartar", bo, ts_de(2)).status_code == 200

    # Lo de siempre: el estado cambia y la tarjeta se repinta. Nada más llega a Slack.
    estados = db.fetch_all("select full_name, state::text as state from prospects order by 1")
    assert [(e["full_name"], e["state"]) for e in estados] == [
        ("Ada Ruiz", "contactado"),
        ("Bo Chen", "descartado"),
    ]
    assert bot.intentos == 0 and bot.modales == []
    assert [u["ts"] for u in bot.updated] == [ts_de(1), ts_de(2)]
    assert resultados() == []
    # El registro (lo único encendido) sigue apuntando el cierre, sin publicar nada.
    assert fila(aviso)["cierre_motivo"] == "contactado"

    # Un botón del hilo del resultado, que apagado no existe, es un clic sin efecto.
    assert (
        boton_de_tarjeta(client, "resultado_llamada_agendada", aviso, ts_de(1)).status_code == 200
    )
    assert bot.intentos == 0 and len(bot.updated) == 2
    assert fila(aviso)["estado"] == "atendido"


# ---------------------------------------------------------------------------------
# 6. El orden y el coste de las pasadas nuevas en el bucle
# ---------------------------------------------------------------------------------

DE_SIEMPRE_EN_EL_RASTRO = (
    "_rastro_dms",
    "_rojos_cierre",
    "_texto_dms",
    "_avisos_seguimiento",
    "_resumen_del_dia",
    "_resumen_saludos",
    "_reporte_contratando",
    "_resumen_evento",
)
DE_SIEMPRE_EN_CADA_VUELTA = (
    "_radar",
    "_decisor",
    "_senales",
    "_eventos_canal",
    "_miembros_nuevos",
    "_listas_evento",
    "_hubspot_evento",
    "_hubspot",
)
NUEVAS_EN_EL_RASTRO = ("_rojos_recordatorios", "_marcador_rojos")
NUEVAS_EN_CADA_VUELTA = ("_rojos_sugerencias", "_resultados_contacto")


def test_the_new_passes_run_after_every_existing_pass_of_their_block(wiring, monkeypatch):  # noqa: F811
    orden = []
    for nombre in (
        *DE_SIEMPRE_EN_EL_RASTRO,
        *DE_SIEMPRE_EN_CADA_VUELTA,
        *NUEVAS_EN_EL_RASTRO,
        *NUEVAS_EN_CADA_VUELTA,
    ):
        monkeypatch.setattr(loop, nombre, lambda *a, nombre=nombre: orden.append(nombre))
    monkeypatch.setattr(loop, "run_next_job", lambda reader: orden.append("research"))

    run(FakeClock(), max_cycles=1)

    assert sorted(orden) == sorted(
        [
            *DE_SIEMPRE_EN_EL_RASTRO,
            *DE_SIEMPRE_EN_CADA_VUELTA,
            *NUEVAS_EN_EL_RASTRO,
            *NUEVAS_EN_CADA_VUELTA,
            "research",
        ]
    )
    rastro = orden[: len(DE_SIEMPRE_EN_EL_RASTRO) + len(NUEVAS_EN_EL_RASTRO)]
    assert tuple(rastro) == (*DE_SIEMPRE_EN_EL_RASTRO, *NUEVAS_EN_EL_RASTRO)
    resto = orden[len(rastro) :]
    assert tuple(resto) == (*DE_SIEMPRE_EN_CADA_VUELTA, *NUEVAS_EN_CADA_VUELTA, "research")


def test_new_passes_that_blow_up_do_not_cost_the_cycle_or_any_existing_pass(wiring, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("slack y la base no contestan")

    monkeypatch.setattr(recordatorios_rojos, "pasada", boom)
    monkeypatch.setattr(cierre_dia_rojos, "publicar", boom)
    monkeypatch.setattr(marcador_rojos, "publicar", boom)
    monkeypatch.setattr(sugerencia_rojo, "publicar", boom)
    monkeypatch.setattr(resultado_contacto, "seguir_esperas", boom)
    monkeypatch.setattr(hubspot_resultado, "escribir_pendientes", boom)
    monkeypatch.setattr(rojos, "barrer", boom)

    assert run(FakeClock(), max_cycles=2) == 2

    assert wiring["alerts"] == []
    assert wiring["watch"] == 1 and wiring["radar"] == 2 and wiring["decisor"] == 2
    assert len(wiring["senales"]) == 2 and wiring["hubspot"] == 1
    assert len(wiring["rastro"]) == 1 and len(wiring["texto"]) == 1
    assert wiring["resumenes"] == 1 and wiring["reportes"] == 1
    assert len(wiring["saludos"]) == 1 and wiring["resumenes_evento"] == 1


def test_with_the_database_down_no_new_pass_raises_or_reaches_slack(bot, monkeypatch):
    for clave in INTERRUPTORES:
        ajuste(clave, True)
    rojos.registrar(PRINCIPAL, ts_de(1), prioridad.RESEARCH, persona(), ahora=ny(10))
    rota(monkeypatch)

    loop._rojos_cierre()
    loop._rojos_recordatorios()
    loop._marcador_rojos()
    loop._rojos_sugerencias()
    loop._resultados_contacto()

    assert bot.intentos == 0 and bot.updated == []


@pytest.fixture
def red_lenta(bot, monkeypatch):
    """Un reloj falso para `rojos.plazo`: cada llamada a Slack o al modelo tarda lo que
    el tiempo de espera de la red (30 segundos), y lo demás no tarda nada."""
    reloj = SimpleNamespace(ahora=0.0)

    def tarda():
        reloj.ahora += 30.0

    monkeypatch.setattr(rojos, "_reloj", lambda: reloj.ahora)
    bot.al_intentar = tarda
    return tarda


def _tres_avisos_vencidos():
    for n in range(1, 4):
        rojos.registrar(
            PRINCIPAL, ts_de(n), prioridad.RESEARCH, persona(f"U{n}", f"Persona {n}"), ahora=ny(10)
        )


def test_a_reminder_pass_stops_trying_once_its_time_is_up(bot, monkeypatch):
    """Con Slack caído cada intento tarda lo que el tiempo de espera de la red. Sin el
    reloj de la pasada, cada aviso abierto costaría uno, con el bucle parado."""
    ajuste("rojos_recordatorios_activos", True)
    _tres_avisos_vencidos()
    bot.errores[PRINCIPAL] = "internal_error"

    # Con tiempo de sobra (Slack falla deprisa) se intentan todos: uno no se lleva a otro.
    assert recordatorios_rojos.pasada(ny(10, 30)) == 0
    assert bot.intentos == 3

    # Slack tarda en fallar: un intento, y el resto espera a la pasada siguiente.
    reloj = SimpleNamespace(ahora=0.0)
    monkeypatch.setattr(rojos, "_reloj", lambda: reloj.ahora)
    bot.al_intentar = lambda: setattr(reloj, "ahora", reloj.ahora + 30.0)
    assert recordatorios_rojos.pasada(ny(10, 31)) == 0
    assert bot.intentos == 4
    assert bot.posted == []


def test_what_did_not_fit_in_a_reminder_pass_goes_out_in_the_next_ones(bot, red_lenta):
    ajuste("rojos_recordatorios_activos", True)
    _tres_avisos_vencidos()

    assert [recordatorios_rojos.pasada(ny(10, 30 + n)) for n in range(4)] == [1, 1, 1, 0]
    assert sorted(m["thread_ts"] for m in bot.posted) == [ts_de(1), ts_de(2), ts_de(3)]
    assert [a["recordatorios"] for a in rojos.abiertos()] == [1, 1, 1]


def test_a_suggestion_pass_stops_once_its_time_is_up_and_loses_nothing(bot, modelo, red_lenta):
    ajuste("rojos_sugerencia_activa", True)
    modelo.al_llamar = red_lenta
    for n in (1, 2):
        pid = lead(slack_user_id=f"USUNNY{n}", nombre=f"Persona {n}")
        rojos.registrar(PRINCIPAL, ts_de(n), prioridad.RESEARCH, pid)

    assert sugerencia_rojo.publicar() == 1
    # La que no cupo no quedó reservada: sale en la vuelta siguiente, y ninguna dos veces.
    assert len(db.fetch_all("select 1 from sugerencias_rojo")) == 1
    assert sugerencia_rojo.publicar() == 1
    assert sugerencia_rojo.publicar() == 0
    assert len(modelo.llamadas) == 2
    assert sorted(m["thread_ts"] for m in bot.posted) == [ts_de(1), ts_de(2)]


def test_a_waiting_pass_stops_once_its_time_is_up_and_loses_nothing(bot, modelo, red_lenta):
    ajuste("resultado_activo", True)
    modelo.al_llamar = red_lenta
    modelo.respuesta = {"mensaje": "Hi, any thoughts on my last note? Happy to adapt."}
    en_horario = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    for n in (1, 2):
        db.execute(
            "insert into resultados_contacto (prospect_id, channel_id, message_ts, estado, "
            "resultado, resultado_at) values (%s, %s, %s, 'publicado', 'esperando_respuesta', %s)",
            (persona(f"U{n}", f"Persona {n}"), PRINCIPAL, ts_de(n), en_horario - timedelta(days=4)),
        )

    assert resultado_contacto.seguir_esperas(en_horario) == 1
    assert resultado_contacto.seguir_esperas(en_horario) == 1
    assert resultado_contacto.seguir_esperas(en_horario) == 0
    assert sorted(m["thread_ts"] for m in bot.posted) == [ts_de(1), ts_de(2)]
    assert [r["espera_avisos"] for r in resultados()] == [1, 1]
