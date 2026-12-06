"""Un canal para las presentaciones y otro, privado, para los mensajes directos (0051).

Aquí el escritor es el de verdad (`slack_writer.post_card`) y lo único sustituido es el
cliente de Slack: así se prueba de punta a punta a qué canal llega cada mensaje. Lo que
cuidan estos tests:

1. Con las dos claves vacías nada cambia: todo va al canal principal.
2. Las presentaciones y los miembros nuevos van a su canal, salvo los que traen señal de
   posible cliente.
3. Todo lo que sale de los mensajes directos va al canal privado, y lo demás no.
4. Un destino malo -- mal escrito, vigilado, o en el que el bot no está -- cae al canal
   principal y nunca cuesta un mensaje. Nunca se escribe en el Founders Club.
5. Los botones de los canales nuevos se aceptan, y una tarjeta publicada allí se puede
   actualizar.
"""

import json
import logging
import re
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from slack_sdk.errors import SlackApiError

from handoff_agent import db, llm, ops_alerts
from handoff_agent.delivery import (
    destinos,
    resumen_prioridad,
    resumen_saludos,
    seguimiento,
    slack_writer,
    sugerencia,
)
from handoff_agent.signals import eventos, miembros
from handoff_agent.web import app as web_app
from tests.slack_fakes import FakeReader
from tests.test_deliver import a_person
from tests.test_panel_rls import ALLOWED, STRANGER, as_user
from tests.test_web_buttons import press, state_of

PRINCIPAL = "CHANDOFF"
INTROS = "C0HELLOS99"
DMS = "G0PRIVATE1"
OWNER = "UOWNER"
# El canal de presentaciones del Founders Club (el que se LEE), no un destino.
CLUB_INTROS = "C0INTROS"
CLUB_GENERAL = "CGEN"
SECRETO = "necesitamos tres ingenieros para marzo"


class FakeBot:
    """El cliente de Slack de Handoff. `errores` dice qué contesta Slack al publicar en
    cada canal: un código de error, o una excepción cualquiera."""

    def __init__(self):
        self.posted, self.updated = [], []
        self.errores: dict[str, str | Exception] = {}

    def chat_postMessage(self, **kwargs):
        error = self.errores.get(kwargs["channel"])
        if isinstance(error, Exception):
            raise error
        if error:
            raise SlackApiError(error, {"ok": False, "error": error})
        self.posted.append({**kwargs, "json": json.dumps(kwargs["blocks"], ensure_ascii=False)})
        return {
            "ok": True,
            "channel": kwargs["channel"],
            "ts": f"1700000000.{len(self.posted):06d}",
        }

    def chat_update(self, **kwargs):
        self.updated.append(kwargs)
        return {"ok": True}

    def chat_getPermalink(self, **kwargs):
        return {"ok": True, "permalink": "https://handoff.slack.com/archives/X/p1"}

    def en(self, canal):
        return [p for p in self.posted if p["channel"] == canal]


@pytest.fixture
def bot(monkeypatch, conn, restore_config):
    fake = FakeBot()
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", PRINCIPAL)
    monkeypatch.setattr(slack_writer, "_client", lambda: fake)
    # Lo que el escritor recuerda haber anotado es por proceso: cada test empieza limpio.
    slack_writer._ya_anotado.clear()
    resumen_saludos._no_antes_de = None
    return fake


@pytest.fixture(autouse=True)
def modelo(monkeypatch):
    """El saludo sugerido es lo único de aquí que llamaría al modelo: sustituido."""
    monkeypatch.setattr(
        llm, "complete", lambda *a, **k: SimpleNamespace(text=json.dumps({"saludo": "Hi!"}))
    )


def ajuste(clave, valor):
    db.execute("update config set value = %s::jsonb where key = %s", (json.dumps(valor), clave))


def ts(horas: float) -> str:
    return f"{time.time() - horas * 3600:.6f}"


def alertas_de_destino():
    return [
        a["payload"]
        for a in db.fetch_all(
            "select payload from agent_actions where action = 'alerta_operativa' order by created_at"
        )
        if a["payload"]["tipo"] == slack_writer.TIPO_ALERTA_DESTINO
    ]


BLOQUES = [{"type": "divider"}]


# ---------------------------------------------------------------------------------
# La migración y Settings
# ---------------------------------------------------------------------------------


def test_both_keys_are_born_empty(bot):
    for clave in ("canal_introducciones", "canal_dms"):
        assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == ""
    assert destinos.introducciones() is None and destinos.dms() is None
    assert destinos.aceptados() == set()
    assert destinos.hacia(None) == {} and destinos.hacia(INTROS) == {"canal": INTROS}


@pytest.fixture
def equipo(bot):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))


@pytest.mark.parametrize("clave", ["canal_introducciones", "canal_dms"])
@pytest.mark.parametrize("bueno", ["C0123456789", "G0PRIVATE1", ""])
def test_the_panel_can_set_and_clear_each_channel(equipo, clave, bueno):
    sql = "update config set value = %s::jsonb where key = %s"
    assert as_user(ALLOWED, sql, (json.dumps(bueno), clave)) == 1
    assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == bueno


@pytest.mark.parametrize("clave", ["canal_introducciones", "canal_dms"])
@pytest.mark.parametrize(
    "malo",
    [
        '"general"',
        '"#intros"',
        '"c0123456789"',
        '"C0123"',
        '"D0123456789"',
        '"C0123456789 "',
        '"C0123456789\\nC0123456780"',
        "12345678901",
        "true",
        "null",
        '["C0123456789"]',
    ],
)
def test_the_database_only_takes_a_channel_id_or_nothing(equipo, clave, malo):
    with pytest.raises(psycopg.errors.Error):
        as_user(ALLOWED, "update config set value = %s::jsonb where key = %s", (malo, clave))
    assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == ""


def test_a_stranger_cannot_touch_them_and_the_policy_opens_nothing_else(equipo):
    sql = "update config set value = '\"C0123456789\"'::jsonb where key = %s"
    for clave in ("canal_introducciones", "canal_dms"):
        assert as_user(STRANGER, sql, (clave,)) == 0
        assert as_user(None, sql, (clave,)) == 0
    # Otra clave de texto que el panel no puede tocar sigue sin poder tocarse.
    assert as_user(ALLOWED, sql, ("zona_horaria",)) == 0
    assert as_user(ALLOWED, sql, ("kill_switch",)) == 0


def test_the_validation_is_the_same_in_the_writer_and_in_the_database(equipo):
    """La expresión de la política y la del escritor no pueden separarse."""
    politica = db.fetch_one(
        "select with_check from pg_policies where policyname = 'panel_ajusta_canales_destino'"
    )["with_check"]
    assert "^([CG][A-Z0-9]{8,})?$" in politica
    assert slack_writer.CANAL_DESTINO.pattern == "^[CG][A-Z0-9]{8,}$"


# ---------------------------------------------------------------------------------
# El escritor
# ---------------------------------------------------------------------------------


def test_without_a_destination_the_card_goes_to_the_main_channel(bot):
    assert slack_writer.post_card(BLOQUES, "hola") == (PRINCIPAL, "1700000000.000001")
    assert slack_writer.post_card(BLOQUES, "hola", canal=None)[0] == PRINCIPAL
    assert slack_writer.post_card(BLOQUES, "hola", canal="")[0] == PRINCIPAL
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] * 3


def test_with_a_destination_the_card_goes_there_and_says_where_it_landed(bot):
    assert slack_writer.post_card(BLOQUES, "hola", canal=INTROS) == (INTROS, "1700000000.000001")
    # Normalizado: minúsculas y espacios de una fuente ajena no cambian el destino.
    assert slack_writer.post_card(BLOQUES, "hola", canal=f"  {DMS.lower()} ")[0] == DMS
    assert [p["channel"] for p in bot.posted] == [INTROS, DMS]


def test_the_main_channel_as_destination_is_one_message_not_two(bot):
    assert slack_writer.post_card(BLOQUES, "hola", canal=PRINCIPAL.lower())[0] == PRINCIPAL
    assert len(bot.posted) == 1


@pytest.mark.parametrize(
    "malo", ["general", "#intros", "C0123", "D0123456789", "U0123456789", "C01234 56789", 7]
)
def test_a_destination_that_is_not_a_channel_id_falls_back_and_is_logged_once(bot, malo, caplog):
    with caplog.at_level(logging.WARNING, logger=slack_writer.logger.name):
        for _ in range(3):
            assert slack_writer.post_card(BLOQUES, "hola", canal=malo)[0] == PRINCIPAL
    # Ningún mensaje se perdió, ninguno fue al destino malo, y se anotó una sola vez.
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] * 3
    descartes = [r for r in caplog.records if "descartado" in r.getMessage()]
    assert len(descartes) == (0 if malo == 7 else 1)


def test_a_watched_founders_club_channel_is_never_a_destination(bot, monkeypatch, caplog):
    """La invariante del proyecto: aunque alguien pegue en Settings un canal vigilado,
    no se escribe allí. El mensaje sale en el principal."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "C0CLUBGENERAL")
    db.execute(
        "update config set value = '[\"C0CLUBINTROS\"]'::jsonb where key = 'slack_channel_ids'"
    )
    with caplog.at_level(logging.WARNING, logger=slack_writer.logger.name):
        for vigilado in ("C0CLUBGENERAL", "C0CLUBINTROS", "c0clubintros", "C0CLUBGENERAL"):
            assert slack_writer.post_card(BLOQUES, "hola", canal=vigilado)[0] == PRINCIPAL
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] * 4
    assert sum("Founders Club" in r.getMessage() for r in caplog.records) == 2


def test_a_watched_main_channel_still_refuses_everything(bot, monkeypatch):
    """El principal es la red de los demás: si está mal, no se publica en ningún sitio."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", PRINCIPAL)
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card(BLOQUES, "hola", canal=INTROS)
    assert bot.posted == []


@pytest.mark.parametrize("error", ["not_in_channel", "channel_not_found", "is_archived"])
def test_a_channel_the_bot_cannot_post_in_falls_back_and_warns_once(bot, error):
    bot.errores[INTROS] = error
    for _ in range(3):
        assert slack_writer.post_card(BLOQUES, "hola", canal=INTROS)[0] == PRINCIPAL
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] * 3
    (alerta,) = alertas_de_destino()
    assert INTROS in alerta["mensaje"] and error in alerta["mensaje"]
    assert "invite the Handoff Agent app" in alerta["mensaje"]
    assert "going to the main channel instead" in alerta["mensaje"]


def test_the_warning_is_throttled_across_processes_and_comes_back_after_a_day(bot):
    bot.errores[INTROS] = "not_in_channel"
    slack_writer.post_card(BLOQUES, "hola", canal=INTROS)
    # Otro proceso (el servicio web, o el worker tras un reinicio) no recuerda nada: lo
    # que frena la repetición es el ledger.
    slack_writer._ya_anotado.clear()
    slack_writer.post_card(BLOQUES, "hola", canal=INTROS)
    assert len(alertas_de_destino()) == 1
    # Otro canal, u otro error, es otro aviso.
    bot.errores[DMS] = "not_in_channel"
    slack_writer.post_card(BLOQUES, "hola", canal=DMS)
    assert len(alertas_de_destino()) == 2
    # Pasado el plazo, si sigue así, se vuelve a avisar.
    db.execute(
        "update agent_actions set created_at = created_at - make_interval(hours => %s)",
        (slack_writer.HORAS_ENTRE_ALERTAS_DESTINO + 1,),
    )
    slack_writer.post_card(BLOQUES, "hola", canal=INTROS)
    assert len(alertas_de_destino()) == 3


def test_the_warning_has_a_title_for_the_team(bot):
    assert slack_writer.TIPO_ALERTA_DESTINO in ops_alerts.TITLES


def test_a_failing_warning_never_costs_the_message(bot, monkeypatch):
    bot.errores[INTROS] = "not_in_channel"
    monkeypatch.setattr(ops_alerts, "alert", lambda *a: 1 / 0)
    assert slack_writer.post_card(BLOQUES, "hola", canal=INTROS)[0] == PRINCIPAL


def test_without_the_ledger_the_warning_is_at_least_once_per_process(bot, monkeypatch):
    bot.errores[INTROS] = "not_in_channel"
    avisos = []
    monkeypatch.setattr(ops_alerts, "alert", lambda tipo, mensaje: avisos.append(tipo))
    de_verdad = db.fetch_one

    def fetch_one(sql, params=()):
        if "alerta_operativa" in sql:
            raise RuntimeError("ledger caído")
        return de_verdad(sql, params)

    monkeypatch.setattr(slack_writer.db, "fetch_one", fetch_one)
    for _ in range(3):
        assert slack_writer.post_card(BLOQUES, "hola", canal=INTROS)[0] == PRINCIPAL
    assert avisos == [slack_writer.TIPO_ALERTA_DESTINO]


@pytest.mark.parametrize(
    "fallo",
    [SlackApiError("ratelimited", {"ok": False, "error": "ratelimited"}), TimeoutError("lento")],
)
def test_any_other_slack_failure_is_not_blamed_on_the_destination(bot, fallo):
    """Slack caído no es un canal mal puesto: se propaga, para que quien publica
    reintente, y no se manda al principal lo que luego saldría otra vez."""
    bot.errores[INTROS] = fallo
    with pytest.raises(type(fallo)):
        slack_writer.post_card(BLOQUES, "hola", canal=INTROS)
    assert bot.posted == [] and alertas_de_destino() == []


def test_a_card_posted_in_a_new_channel_can_be_updated_in_place(bot):
    canal, marca = slack_writer.post_card(BLOQUES, "hola", canal=DMS)
    slack_writer.update_card(canal, marca, BLOQUES, "actualizada")
    assert bot.updated == [{"channel": DMS, "ts": marca, "blocks": BLOQUES, "text": "actualizada"}]


# ---------------------------------------------------------------------------------
# Presentaciones
# ---------------------------------------------------------------------------------


class Lector:
    def owner_id(self):
        return OWNER

    def permalink(self, channel, ts):
        return f"https://fake.slack.com/archives/{channel}/p{ts.replace('.', '')}"

    def user_profile(self, user_id):
        return SimpleNamespace(
            real_name="Mike Black", title="COO at Acme", is_bot=False, deleted=False
        )


@pytest.fixture
def club(bot):
    """El canal de presentaciones del club configurado, como en producción."""
    ajuste("canal_presentaciones", CLUB_INTROS)
    return Lector()


def se_presenta(user="UMIKE", texto="Hi all, I run logistics for 40 trucks."):
    marca = f"{time.time():.6f}"
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, %s, %s)",
        (CLUB_INTROS, marca, user, texto),
    )
    return marca


def ficha(user="UMIKE", nombre="Mike Black", nota=None, estado="investigado", evidencia=None):
    pid = db.fetch_one(
        "insert into prospects (slack_user_id, full_name, company_name, state) "
        "values (%s, %s, 'Acme', %s) returning id::text as id",
        (user, nombre, estado),
    )["id"]
    if nota is not None:
        encaje = {"puntuacion": nota, "razon": "r"}
        if evidencia:
            encaje["evidencia"] = evidencia
        db.execute(
            "insert into dossiers (prospect_id, version, content, sources) "
            "values (%s, 1, %s, '[]'::jsonb)",
            (pid, json.dumps({"encaje_handoff": encaje})),
        )
    return pid


def senal(marca, detectada=True, confianza="media"):
    db.execute(
        "insert into message_signals (channel_id, ts, detectada, tipo, cita, confianza) "
        "values (%s, %s, %s, %s, %s, %s)",
        (
            CLUB_INTROS,
            marca,
            detectada,
            "contratacion" if detectada else None,
            "we are hiring" if detectada else None,
            confianza if detectada else None,
        ),
    )


def pasada(lector, minutos=None):
    """Una pasada del bucle, ya vencida la espera al detector de señales."""
    minutos = destinos.ESPERA_SENAL_MIN + 1 if minutos is None else minutos
    return eventos.publicar_pendientes(lector, datetime.now(UTC) + timedelta(minutes=minutos))


def evento(marca):
    return db.fetch_one(
        "select * from eventos_canal where ts = %s and tipo = 'presentacion'", (marca,)
    )


def test_with_the_keys_empty_an_introduction_goes_to_the_main_channel_as_always(club, bot):
    marca = se_presenta()
    assert pasada(club) == 1
    (aviso,) = bot.posted
    assert aviso["channel"] == PRINCIPAL and "NEW INTRODUCTION" in aviso["json"]
    guardado = evento(marca)
    assert (guardado["aviso_channel_id"], guardado["aviso_ts"]) == (PRINCIPAL, "1700000000.000001")


def test_with_the_keys_empty_the_writer_is_called_exactly_as_before(club, bot, monkeypatch):
    """Dos argumentos y ninguno más: quien sustituya `post_card` no nota la diferencia."""
    llamadas = []

    def post_card(blocks, text):
        llamadas.append(text)
        return PRINCIPAL, "1700000000.000001"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    se_presenta()
    ficha("UNEW", "Nia New")
    db.execute(
        "insert into miembros_nuevos (slack_user_id, channel_id, created_at) "
        "values ('UNEW', 'C1', now() - interval '2 hours')"
    )
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert pasada(club) == 1
    assert miembros.publicar_pendientes(FakeReader()) == 1
    assert seguimiento.publicar_avisos() == 1
    assert seguimiento.publicar_resumen() == 1
    ajuste("resumen_prioridad_hora", 0)
    db.execute("delete from agent_actions where action = %s", (seguimiento.ACCION_RESUMEN,))
    assert resumen_prioridad.publicar() == 1
    assert len(llamadas) == 5


def test_an_introduction_goes_to_the_introductions_channel(club, bot):
    ajuste("canal_introducciones", INTROS)
    marca = se_presenta()
    assert pasada(club) == 1
    (aviso,) = bot.posted
    assert aviso["channel"] == INTROS and "NEW INTRODUCTION" in aviso["json"]
    guardado = evento(marca)
    assert (guardado["aviso_channel_id"], guardado["aviso_ts"]) == (INTROS, "1700000000.000001")


def test_a_mention_never_goes_to_the_introductions_channel(club, bot):
    ajuste("canal_introducciones", INTROS)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, 'UMIKE', %s)",
        (CLUB_GENERAL, f"{time.time():.6f}", f"<@{OWNER}> can you help?"),
    )
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL and "YOU WERE MENTIONED" in bot.posted[0]["json"]


@pytest.mark.parametrize("confianza", ["alta", "media", "baja"])
def test_an_introduction_that_states_a_need_stays_in_the_main_channel(club, bot, confianza):
    """La regla 1: el detector de señales vio una necesidad en ESA presentación."""
    ajuste("canal_introducciones", INTROS)
    marca = se_presenta(texto="Hi all! We are hiring three engineers, any tips?")
    senal(marca, detectada=True, confianza=confianza)
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL
    assert evento(marca)["aviso_channel_id"] == PRINCIPAL


def test_an_introduction_the_detector_read_and_found_nothing_in_goes_to_its_channel(club, bot):
    ajuste("canal_introducciones", INTROS)
    marca = se_presenta()
    senal(marca, detectada=False)
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_a_need_stated_in_some_other_message_does_not_keep_the_introduction(club, bot):
    ajuste("canal_introducciones", INTROS)
    se_presenta()
    otra = ts(1)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, 'UMIKE', 'x')",
        (CLUB_GENERAL, otra),
    )
    db.execute(
        "insert into message_signals (channel_id, ts, detectada, tipo, cita, confianza) "
        "values (%s, %s, true, 'contratacion', 'x', 'alta')",
        (CLUB_GENERAL, otra),
    )
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_an_introduction_from_a_high_signal_person_stays_in_the_main_channel(club, bot):
    """La regla 2: su último dossier da banda alta, la que las tarjetas llaman HIGH
    SIGNAL y `prioridad.nivel` pone en ACT NOW."""
    ajuste("canal_introducciones", INTROS)
    ficha(nota=3)
    se_presenta()
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL


@pytest.mark.parametrize(
    ("nota", "evidencia"),
    [(2, None), (1, None), (None, None), (3, "ninguna"), (3, "vacantes")],
)
def test_anything_below_high_signal_goes_to_the_introductions_channel(club, bot, nota, evidencia):
    """Banda media o baja, sin dossier, una nota alta sin prueba, o solo vacantes
    publicadas (que no es una tarjeta sino una línea del reporte semanal)."""
    ajuste("canal_introducciones", INTROS)
    ficha(nota=nota, evidencia=evidencia)
    se_presenta()
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_only_the_latest_dossier_counts(club, bot):
    ajuste("canal_introducciones", INTROS)
    pid = ficha(nota=3)
    db.execute(
        "insert into dossiers (prospect_id, version, content, sources) "
        "values (%s, 2, %s, '[]'::jsonb)",
        (pid, json.dumps({"encaje_handoff": {"puntuacion": 1, "razon": "r"}})),
    )
    se_presenta()
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_if_the_signal_cannot_be_read_the_introduction_stays_in_the_main_channel(
    club, bot, monkeypatch
):
    """Ante la duda, donde nadie se pierde un posible cliente."""
    ajuste("canal_introducciones", INTROS)
    monkeypatch.setattr(destinos, "alta_senal", lambda *a, **k: 1 / 0)
    se_presenta()
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL


def test_an_introduction_falls_back_when_the_bot_is_not_in_the_channel(club, bot):
    ajuste("canal_introducciones", INTROS)
    bot.errores[INTROS] = "not_in_channel"
    marca = se_presenta()
    assert pasada(club) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL
    # Se guarda donde de verdad quedó, no donde se quiso mandar.
    assert evento(marca)["aviso_channel_id"] == PRINCIPAL
    assert len(alertas_de_destino()) == 1


@pytest.mark.parametrize("malo", ["general", "C0CLUBWATCHED"])
def test_an_introduction_with_a_bad_destination_in_config_still_goes_out(club, bot, malo):
    """Directo en la base, saltándose el panel: mal escrito o un canal vigilado."""
    db.execute(
        "update config set value = '[\"C0CLUBWATCHED\"]'::jsonb where key = 'slack_channel_ids'"
    )
    ajuste("canal_introducciones", malo)
    se_presenta()
    assert pasada(club) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL]


# ---------------------------------------------------------------------------------
# Miembros nuevos
# ---------------------------------------------------------------------------------


def entra(user="UNEW"):
    db.execute(
        "insert into miembros_nuevos (slack_user_id, channel_id, created_at) "
        "values (%s, 'C1', now() - interval '2 hours')",
        (user,),
    )


def miembro(user="UNEW"):
    return db.fetch_one("select * from miembros_nuevos where slack_user_id = %s", (user,))


def test_a_new_member_goes_to_the_introductions_channel(bot):
    ajuste("canal_introducciones", INTROS)
    ficha("UNEW", "Nia New", nota=2)
    entra()
    assert miembros.publicar_pendientes(FakeReader()) == 1
    assert bot.posted[0]["channel"] == INTROS and "NEW MEMBER" in bot.posted[0]["json"]
    guardado = miembro()
    assert (guardado["aviso_channel_id"], guardado["aviso_ts"]) == (INTROS, "1700000000.000001")


def test_a_high_signal_new_member_stays_in_the_main_channel(bot):
    ajuste("canal_introducciones", INTROS)
    ficha("UNEW", "Nia New", nota=3)
    entra()
    assert miembros.publicar_pendientes(FakeReader()) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL
    assert miembro()["aviso_channel_id"] == PRINCIPAL


def test_with_the_key_empty_a_new_member_goes_to_the_main_channel(bot):
    ficha("UNEW", "Nia New")
    entra()
    assert miembros.publicar_pendientes(FakeReader()) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL
    assert miembro()["aviso_channel_id"] == PRINCIPAL


# ---------------------------------------------------------------------------------
# Mensajes directos: los avisos inmediatos
# ---------------------------------------------------------------------------------


def dm(dm_id, pid, user, de="otro", horas=30.0, sin_leer=0):
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, prospect_id, ultimo_ts, "
        "ultimo_de, sin_leer) values (%s, 'T0OWNER', %s, %s, %s, %s, %s)",
        (dm_id, user, pid, ts(horas), de, sin_leer),
    )


@pytest.fixture
def canales_club(bot):
    """Los recordatorios de hilos, menciones y gente sin ficha encendidos hace un mes."""
    ajuste("leer_hilos", True)
    ajuste("seguimiento_sin_ficha_activo", True)
    db.execute(
        "update config set updated_at = now() - interval '30 days' where key in "
        "('seguimiento_hilos_activo', 'seguimiento_menciones_activo', "
        "'seguimiento_sin_ficha_activo', 'leer_hilos')"
    )
    db.execute(
        "insert into canales (channel_id, nombre) values (%s, 'founders-general')",
        (CLUB_GENERAL,),
    )
    lector = FakeReader(owner=OWNER)
    lector.add_profile("UDANA", "Dana Reyes")
    return lector


def menciona(reader, user="UBOB", horas=5.0):
    marca = ts(horas)
    texto = f"<@{OWNER}> {SECRETO}"
    reader.post(CLUB_GENERAL, user, texto, marca)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, %s, %s)",
        (CLUB_GENERAL, marca, user, texto),
    )
    db.execute(
        "insert into eventos_canal (channel_id, ts, tipo, slack_user_id, estado) "
        "values (%s, %s, 'mencion', %s, 'publicada')",
        (CLUB_GENERAL, marca, user),
    )
    return marca


def test_every_follow_up_type_has_a_destination_decided(bot):
    """Si mañana el seguimiento gana un tipo de caso, este test obliga a decidir si sale
    de sus mensajes directos. Hoy: todo menos las menciones y los hilos."""
    ajuste("canal_dms", DMS)
    pendiente = seguimiento.seguimiento_canal.Pendiente(
        tipo=seguimiento.MENCION, channel_id="C1", clave_ts="1.0", ts="1.0", en_hilo=False
    )
    de_canal = {seguimiento.MENCION, seguimiento.HILO}
    de_dms = {
        seguimiento.NO_LEIDO,
        seguimiento.RESPONDER,
        seguimiento.SIN_FICHA,
        seguimiento.SIN_RESPUESTA,
        seguimiento.SIN_CONVERSACION,
    }
    assert de_canal | de_dms == set(seguimiento.ORDEN)
    casos = [
        seguimiento.Caso(
            tipo=tipo,
            dias=1,
            nombre="Ada",
            canal=replace(pendiente, tipo=tipo) if tipo in de_canal else None,
        )
        for tipo in seguimiento.ORDEN
    ]
    por_destino = dict(seguimiento._por_destino(casos))
    assert {c.tipo for c in por_destino[DMS]} == de_dms
    assert {c.tipo for c in por_destino[None]} == de_canal
    # Y las líneas del resumen del día se reparten con la misma regla.
    items = [resumen_prioridad.Item("hoy", c.tipo, 0.0, lambda: "", caso=c) for c in casos]
    assert {i.tipo for i in items if resumen_prioridad.es_de_dms(i)} == de_dms
    assert not resumen_prioridad.es_de_dms(resumen_prioridad.Item("hoy", "research", 0.0, str))


def test_with_the_key_empty_dms_and_mentions_share_one_message_in_the_main_channel(
    canales_club, bot
):
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    assert seguimiento.publicar_avisos(reader=canales_club) == 2
    (aviso,) = bot.posted
    assert aviso["channel"] == PRINCIPAL
    assert "Sunny replied" in aviso["json"] and "mentioned you" in aviso["json"]


def test_dm_reminders_go_to_the_private_channel_and_mentions_stay(canales_club, bot):
    ajuste("canal_dms", DMS)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY", horas=30)
    dm("DBBB", ficha("UFRESH", "Fresh Lead"), "UFRESH", horas=2, sin_leer=3)
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, ultimo_ts, ultimo_de) "
        "values ('DZZZ', 'T0OWNER', 'UDANA', %s, 'otro')",
        (ts(30),),
    )
    menciona(canales_club)

    assert seguimiento.publicar_avisos(reader=canales_club) == 4
    (privado,) = bot.en(DMS)
    (principal,) = bot.en(PRINCIPAL)
    assert len(bot.posted) == 2
    # Los tres tipos que salen de sus mensajes directos, en el canal privado.
    assert "Unread message" in privado["json"] and "Fresh wrote" in privado["json"]
    assert "They replied, you haven't" in privado["json"] and "Sunny replied" in privado["json"]
    assert "aren't leads yet" in privado["json"] and "Dana replied" in privado["json"]
    assert "mentioned you" not in privado["json"]
    # En el principal, solo la mención.
    assert "mentioned you in #founders-general" in principal["json"]
    for nombre in ("Sunny", "Fresh", "Dana"):
        assert nombre not in principal["json"] and nombre not in principal["text"]
    # Cada mensaje queda apuntado con el canal en el que salió.
    apuntes = db.fetch_all(
        "select payload from agent_actions where action = %s", (seguimiento.ACCION_MENSAJE,)
    )
    assert {a["payload"]["canal"] for a in apuntes} == {DMS, PRINCIPAL}
    # Y los DMs quedan marcados como avisados, igual que antes.
    assert (
        db.fetch_one("select count(*) as n from dm_rastro where avisado_ts = ultimo_ts")["n"] == 3
    )


def test_a_suggested_reply_and_its_context_only_reach_the_private_channel(
    canales_club, bot, monkeypatch
):
    """La sugerencia y el contexto salen del TEXTO de la conversación: lo más privado."""
    ajuste("canal_dms", DMS)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    monkeypatch.setattr(
        seguimiento.sugerencia,
        "sugerir",
        lambda dm_id, now=None: sugerencia.Sugerencia(
            contexto="Sunny asked about pricing for two agents.",
            texto="Happy to walk you through pricing tomorrow.",
        ),
    )
    assert seguimiento.publicar_avisos(reader=canales_club) == 2
    (privado,) = bot.en(DMS)
    (principal,) = bot.en(PRINCIPAL)
    assert "Suggested reply" in privado["json"] and "walk you through pricing" in privado["json"]
    assert "asked about pricing" in privado["json"]
    assert "pricing" not in principal["json"] and "Suggested reply" not in principal["json"]


def test_with_only_dm_cases_nothing_is_posted_in_the_main_channel(bot):
    ajuste("canal_dms", DMS)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert seguimiento.publicar_avisos() == 1
    assert [p["channel"] for p in bot.posted] == [DMS]


def test_many_dm_cases_are_still_split_in_batches_inside_the_private_channel(bot):
    ajuste("canal_dms", DMS)
    for i in range(seguimiento.MAX_CASOS_POR_AVISO + 2):
        dm(f"D{i:03d}", ficha(f"U{i:03d}", f"Persona {i}"), f"U{i:03d}", horas=30 + i)
    assert seguimiento.publicar_avisos() == seguimiento.MAX_CASOS_POR_AVISO + 2
    assert [p["channel"] for p in bot.posted] == [DMS, DMS]


def sin_nada_privado_fuera(bot):
    """Nada de lo que sale de sus mensajes directos llegó a un canal que no sea el suyo."""
    for publicado in bot.posted:
        if publicado["channel"] != DMS:
            # "Already replied" es una opción del menú de cada línea (0052), no un DM: se
            # quita antes de buscar "replied".
            visto = publicado["json"].replace("Already replied", "")
            for privado in ("Sunny", "replied", "pricing", "Suggested reply", "direct message"):
                assert privado not in visto, publicado["json"]
                assert privado not in publicado["text"], publicado["text"]
            assert resumen_prioridad.PIE_DMS not in publicado["json"]
            assert resumen_prioridad.CABECERA_DMS not in publicado["json"]
    return True


@pytest.mark.parametrize("error", ["not_in_channel", "channel_not_found", "is_archived"])
def test_dm_reminders_never_fall_back_to_the_main_channel(canales_club, bot, error, monkeypatch):
    """La privacidad falla cerrada: si el bot no puede publicar en el canal privado, lo de
    sus mensajes directos no se publica en ningún sitio."""
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = error
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    monkeypatch.setattr(
        seguimiento.sugerencia,
        "sugerir",
        lambda dm_id, now=None: sugerencia.Sugerencia(
            contexto="Sunny asked about pricing.", texto="Happy to talk pricing."
        ),
    )
    # La mención sale; el DM, no.
    assert seguimiento.publicar_avisos(reader=canales_club) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL]
    assert "mentioned you" in bot.posted[0]["json"] and sin_nada_privado_fuera(bot)
    # El caso queda sin marcar y sin gastar cupo: solo cuenta el aviso de la mención.
    assert db.fetch_one("select avisado_ts, avisado_at from dm_rastro") == {
        "avisado_ts": None,
        "avisado_at": None,
    }
    avisos = db.fetch_all(
        "select payload from agent_actions where action = %s", (seguimiento.ACCION_AVISO,)
    )
    assert [a["payload"]["tipos"] for a in avisos] == [[seguimiento.MENCION]]
    # Se avisa, una vez, y el aviso no lleva nada de la conversación.
    for _ in range(3):
        assert seguimiento.publicar_avisos(reader=canales_club) == 0
    (alerta,) = alertas_de_destino()
    assert DMS in alerta["mensaje"] and error in alerta["mensaje"]
    assert "held back" in alerta["mensaje"] and "main channel instead" not in alerta["mensaje"]
    for privado in ("Sunny", "pricing", "Patel"):
        assert privado not in alerta["mensaje"]
    assert len(bot.posted) == 1
    # Arreglado el canal, vuelve a salir, en el suyo.
    bot.errores.clear()
    assert seguimiento.publicar_avisos(reader=canales_club) == 1
    assert bot.posted[-1]["channel"] == DMS and "Sunny replied" in bot.posted[-1]["json"]
    assert sin_nada_privado_fuera(bot)


@pytest.mark.parametrize(
    ("malo", "motivo"),
    [
        ("general", "not a Slack channel ID"),
        ("C0CLUBWATCHED", "a Founders Club channel"),
        ("C0CLUBSEEN1", "a Founders Club channel"),
        (CLUB_INTROS + "X9", "a Founders Club channel"),
    ],
)
def test_a_private_channel_that_is_not_valid_holds_the_dm_messages_back(bot, malo, motivo):
    """Mal escrito, o un canal del Founders Club por cualquiera de sus fuentes: tampoco
    cae al principal, y se avisa con una alerta, no solo con una línea de log."""
    db.execute(
        "update config set value = '[\"C0CLUBWATCHED\"]'::jsonb where key = 'slack_channel_ids'"
    )
    db.execute(
        "insert into canales (channel_id, nombre, es_miembro) values ('C0CLUBSEEN1', 'x', false)"
    )
    ajuste("canal_presentaciones", CLUB_INTROS + "X9")
    ajuste("canal_dms", malo)
    ajuste("resumen_prioridad_hora", 0)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert seguimiento.publicar_avisos() == 0
    assert seguimiento.publicar_resumen() == 0
    db.execute("delete from agent_actions where action = %s", (seguimiento.ACCION_RESUMEN,))
    assert resumen_prioridad.publicar() == 0
    assert bot.posted == []
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is None
    (alerta,) = alertas_de_destino()
    assert malo.upper() in alerta["mensaje"] and motivo in alerta["mensaje"]
    assert "held back" in alerta["mensaje"] and "Sunny" not in alerta["mensaje"]


def test_a_long_bad_value_is_cut_in_the_alert(bot):
    with pytest.raises(slack_writer.DestinoNoDisponible):
        slack_writer.post_card(BLOQUES, "hola", canal="x" * 500, obligatorio=True)
    (alerta,) = alertas_de_destino()
    assert "X" * 30 in alerta["mensaje"] and "X" * 31 not in alerta["mensaje"]
    assert bot.posted == []


def test_a_mandatory_destination_without_a_channel_never_reaches_the_main_one(bot):
    for vacio in (None, "", "  "):
        with pytest.raises(slack_writer.DestinoNoDisponible):
            slack_writer.post_card(BLOQUES, "hola", canal=vacio, obligatorio=True)
    assert bot.posted == []


def test_the_main_channel_as_the_private_one_means_nothing_is_configured(canales_club, bot):
    """No hay canal privado que proteger: todo va junto al principal, como siempre, y el
    pie "solo en este canal privado" no aparece."""
    ajuste("canal_dms", PRINCIPAL.lower())
    ajuste("resumen_prioridad_hora", 0)
    assert destinos.dms() is None
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    assert resumen_prioridad.publicar(reader=canales_club) == 2
    (resumen,) = bot.posted
    assert resumen["channel"] == PRINCIPAL and resumen_prioridad.PIE_DMS not in resumen["json"]


def test_the_follow_up_summary_holds_the_dm_part_back_too(canales_club, bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = "not_in_channel"
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    assert seguimiento.publicar_resumen(reader=canales_club) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] and sin_nada_privado_fuera(bot)
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is None
    assert len(alertas_de_destino()) == 1


def test_a_slack_outage_on_the_private_channel_leaves_the_dm_cases_unmarked(bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = TimeoutError("lento")
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert seguimiento.publicar_avisos() == 0
    assert bot.posted == []
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is None
    # Slack vuelve: sale en la pasada siguiente, en su canal.
    bot.errores.clear()
    assert seguimiento.publicar_avisos() == 1
    assert [p["channel"] for p in bot.posted] == [DMS]


# ---------------------------------------------------------------------------------
# Mensajes directos: el resumen "FOLLOW-UPS" (cuando el resumen del día está apagado)
# ---------------------------------------------------------------------------------


def test_the_follow_up_summary_is_split_by_destination(canales_club, bot):
    ajuste("canal_dms", DMS)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY", de="otro", horas=30)
    dm("DBBB", ficha("UCLEO", "Cleo Diaz"), "UCLEO", de="dueno", horas=24 * 4)
    quieto = ficha("UQUIET", "Quinn Quiet", estado="contactado")
    db.execute(
        "update prospects set updated_at = now() - interval '5 days' where id = %s", (quieto,)
    )
    menciona(canales_club)

    assert seguimiento.publicar_resumen(reader=canales_club) == 4
    (privado,) = bot.en(DMS)
    (principal,) = bot.en(PRINCIPAL)
    assert "FOLLOW-UPS" in privado["json"] and "FOLLOW-UPS" in principal["json"]
    assert "They replied, you haven't" in privado["json"]
    assert "No answer yet" in privado["json"]
    assert "Marked contacted, no conversation" in privado["json"]
    assert "mentioned you" not in privado["json"]
    assert "Mentions you haven't answered" in principal["json"]
    for nombre in ("Sunny", "Cleo", "Quinn"):
        assert nombre not in principal["json"]
    # Un solo resumen al día, aunque sean dos mensajes.
    assert seguimiento.publicar_resumen(reader=canales_club) == 0
    assert len(bot.posted) == 2


def test_the_follow_up_summary_with_the_key_empty_is_one_message(canales_club, bot):
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(canales_club)
    assert seguimiento.publicar_resumen(reader=canales_club) == 2
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL]


# ---------------------------------------------------------------------------------
# Mensajes directos: el resumen del día
# ---------------------------------------------------------------------------------


@pytest.fixture
def brief(canales_club):
    ajuste("resumen_prioridad_hora", 0)
    return canales_club


def con_tarjeta(user="UADA", nombre="Ada Ruiz"):
    pid = ficha(user, nombre, nota=3)
    db.execute(
        "insert into deliveries (prospect_id, kind, band, dossier_version, channel_id, "
        "message_ts) values (%s, 'slack', 'alta', 1, %s, '1699999999.000100')",
        (pid, PRINCIPAL),
    )
    return pid


NIVELES = ("🔴 *ACT NOW*", "🟡 *TODAY*", "⚪ *FYI*")


def textos(publicado):
    """Un elemento por nivel: desde 0052 cada línea con menú va en su propio bloque y
    aquí se vuelve a juntar con su nivel, que es como se lee."""
    salida: list[str] = []
    for i, bloque in enumerate(publicado["blocks"]):
        if bloque["type"] != "section":
            salida.append(bloque["elements"][0]["text"])
        elif i > 1 and not bloque["text"]["text"].startswith(NIVELES):
            salida[-1] += "\n" + bloque["text"]["text"]
        else:
            salida.append(bloque["text"]["text"])
    return salida


def test_the_daily_brief_with_the_key_empty_is_one_message_with_everything(brief, bot):
    con_tarjeta()
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(brief)
    assert resumen_prioridad.publicar(reader=brief) == 3
    (resumen,) = bot.posted
    assert resumen["channel"] == PRINCIPAL
    assert all(n in resumen["json"] for n in ("Ada Ruiz", "Sunny replied", "mentioned you"))
    guardada = db.fetch_one("select * from resumenes_prioridad")
    assert guardada["channel_id"] == PRINCIPAL and guardada["dms_channel_id"] is None


def test_the_daily_brief_sends_the_dm_lines_to_the_private_channel(brief, bot):
    ajuste("canal_dms", DMS)
    con_tarjeta()
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY", de="otro", horas=30)
    dm("DBBB", ficha("UCLEO", "Cleo Diaz"), "UCLEO", de="dueno", horas=24 * 4)
    menciona(brief)

    assert resumen_prioridad.publicar(reader=brief) == 4
    (principal,) = bot.en(PRINCIPAL)
    (privado,) = bot.en(DMS)
    assert len(bot.posted) == 2

    # El principal: la tarjeta y la mención, con su cabecera y su pie de siempre.
    assert textos(principal)[0] == resumen_prioridad.CABECERA
    assert "Ada Ruiz" in principal["json"] and "mentioned you" in principal["json"]
    assert textos(principal)[-1].startswith(resumen_prioridad.PIE)
    for nombre in ("Sunny", "Cleo"):
        assert nombre not in principal["json"]
    assert principal["text"] == "Daily brief: 1 act now · 1 today"

    # El privado: solo lo de sus mensajes directos, con la misma forma por niveles.
    assert textos(privado) == [
        resumen_prioridad.CABECERA_DMS,
        (
            "🟡 *TODAY* — worth a few minutes before the day ends (1)\n"
            "• *Sunny Patel* — Acme · Sunny replied 1 day ago · "
            "<https://app.slack.com/client/T0OWNER/DAAA|Open in Slack> · "
            "<slack://channel?team=T0OWNER&id=DAAA|Open in app>"
        ),
        (
            "⚪ *FYI* — good to know, nothing waiting on you (1)\n"
            "• *Cleo Diaz* — Acme · you wrote 4 days ago, no answer yet · "
            "<https://app.slack.com/client/T0OWNER/DBBB|Open in Slack> · "
            "<slack://channel?team=T0OWNER&id=DBBB|Open in app>"
        ),
        resumen_prioridad.PIE_DMS,
    ]
    assert privado["text"] == "Daily brief, direct messages: 1 today · 1 FYI"

    # Una sola fila del día, con dónde quedó cada mensaje y la suma de las líneas.
    guardada = db.fetch_one("select * from resumenes_prioridad")
    assert guardada["estado"] == "publicado"
    assert (guardada["channel_id"], guardada["message_ts"]) == (PRINCIPAL, principal_ts(bot))
    assert (guardada["dms_channel_id"], guardada["dms_message_ts"]) == (DMS, privado_ts(bot))
    assert (guardada["ahora"], guardada["hoy"], guardada["fyi"]) == (1, 2, 1)
    apuntes = db.fetch_all(
        "select payload from agent_actions where action = %s order by created_at",
        (resumen_prioridad.ACCION_PUBLICADO,),
    )
    assert [(a["payload"].get("parte"), a["payload"]["canal"]) for a in apuntes] == [
        (None, PRINCIPAL),
        ("dms", DMS),
    ]
    # Los casos de DM quedan marcados como avisados, igual que antes.
    assert (
        db.fetch_one("select count(*) as n from dm_rastro where avisado_ts = ultimo_ts")["n"] == 2
    )
    # Y sigue siendo un resumen al día.
    assert resumen_prioridad.publicar(reader=brief) == 0
    assert len(bot.posted) == 2


def principal_ts(bot):
    return next(
        f"1700000000.{i + 1:06d}" for i, p in enumerate(bot.posted) if p["channel"] == PRINCIPAL
    )


def privado_ts(bot):
    return next(f"1700000000.{i + 1:06d}" for i, p in enumerate(bot.posted) if p["channel"] == DMS)


def test_a_day_with_only_dm_lines_posts_only_in_the_private_channel(brief, bot):
    ajuste("canal_dms", DMS)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert [p["channel"] for p in bot.posted] == [DMS]
    guardada = db.fetch_one("select * from resumenes_prioridad")
    assert guardada["channel_id"] is None and guardada["dms_channel_id"] == DMS
    assert (guardada["estado"], guardada["hoy"]) == ("publicado", 1)
    assert resumen_prioridad.publicar(reader=brief) == 0


def test_a_day_without_dm_lines_posts_only_in_the_main_channel(brief, bot):
    ajuste("canal_dms", DMS)
    con_tarjeta()
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL]
    assert db.fetch_one("select dms_channel_id from resumenes_prioridad")["dms_channel_id"] is None


@pytest.mark.parametrize("error", ["not_in_channel", "channel_not_found", "is_archived"])
def test_the_brief_never_posts_the_dm_part_in_the_main_channel(brief, bot, error):
    """El bot no está en el canal privado: la parte de mensajes directos no sale en
    ningún sitio, lo demás sí, y se avisa."""
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = error
    con_tarjeta()
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL] and sin_nada_privado_fuera(bot)
    guardada = db.fetch_one("select * from resumenes_prioridad")
    assert (guardada["estado"], guardada["dms_channel_id"]) == ("publicado", None)
    assert (guardada["ahora"], guardada["hoy"]) == (1, 0)
    # El caso queda sin marcar: vuelve mañana, ya con el canal arreglado.
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is None
    (alerta,) = alertas_de_destino()
    assert "held back" in alerta["mensaje"] and "Sunny" not in alerta["mensaje"]
    bot.errores.clear()
    mañana = datetime.now(UTC) + timedelta(days=1)
    assert resumen_prioridad.publicar(mañana, reader=brief) == 2
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL, PRINCIPAL, DMS]


def test_a_day_with_only_dm_lines_and_no_usable_private_channel_posts_nothing(brief, bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = "not_in_channel"
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    for _ in range(resumen_prioridad.MAX_INTENTOS + 2):
        assert resumen_prioridad.publicar(reader=brief) == 0
    assert bot.posted == []
    guardada = db.fetch_one("select * from resumenes_prioridad")
    assert (guardada["estado"], guardada["intentos"]) == ("fallido", resumen_prioridad.MAX_INTENTOS)
    assert len(alertas_de_destino()) == 1


def test_the_cap_per_level_counts_both_parts_together(brief, bot):
    """Como antes de partir el resumen: el tope es por nivel, no por mensaje. Lo que no
    cabe se cuenta en la parte a la que pertenece."""
    ajuste("canal_dms", DMS)
    ajuste("resumen_prioridad_max_por_nivel", 3)
    # Cinco líneas FYI de DM (él escribió y no le contestan) y nada más en ese nivel;
    # dos de TODAY: un DM por responder y una mención.
    for i in range(5):
        dm(f"D{i:03d}", ficha(f"U{i:03d}", f"Persona {i}"), f"U{i:03d}", de="dueno", horas=100 + i)
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    menciona(brief)
    assert resumen_prioridad.publicar(reader=brief) == 5
    (principal,) = bot.en(PRINCIPAL)
    (privado,) = bot.en(DMS)
    assert principal["json"].count("• ") == 1 and "mentioned you" in principal["json"]
    hoy, fyi = textos(privado)[1:3]
    assert hoy.startswith("🟡 *TODAY* — worth a few minutes before the day ends (1)")
    assert fyi.startswith("⚪ *FYI* — good to know, nothing waiting on you (5)")
    assert fyi.count("• ") == 3 and fyi.endswith("_+2 more not shown_")


def test_the_private_part_does_not_depend_on_the_shape_of_the_brief_blocks(bot, monkeypatch):
    """`bloques` puede cambiar de forma (una sección por línea, un menú, otro pie): la
    parte privada solo le cambia la cabecera y le quita el pie, sea cual sea."""
    cuerpo = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "🟡 *TODAY* (1)"}},
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "• *Sunny*"},
            "accessory": {"type": "overflow", "action_id": "linea_menu", "options": []},
        },
    ]
    monkeypatch.setattr(
        resumen_prioridad,
        "bloques",
        lambda grupos: [
            {"type": "section", "text": {"type": "mrkdwn", "text": resumen_prioridad.CABECERA}},
            *cuerpo,
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "Use the ⋯ menu."}]},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "Another footer."}]},
        ],
    )
    assert resumen_prioridad.bloques_dms([]) == [
        {"type": "section", "text": {"type": "mrkdwn", "text": resumen_prioridad.CABECERA_DMS}},
        *cuerpo,
        {"type": "context", "elements": [{"type": "mrkdwn", "text": resumen_prioridad.PIE_DMS}]},
    ]


def test_if_the_private_part_fails_the_main_one_is_not_repeated(brief, bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = TimeoutError("lento")
    con_tarjeta()
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL]
    # El día queda publicado (reintentar repetiría la parte que sí salió) y el caso de
    # DM, sin marcar: vuelve mañana.
    assert db.fetch_one("select estado from resumenes_prioridad")["estado"] == "publicado"
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is None
    bot.errores.clear()
    assert resumen_prioridad.publicar(reader=brief) == 0
    mañana = datetime.now(UTC) + timedelta(days=1)
    assert resumen_prioridad.publicar(mañana, reader=brief) == 2
    assert [p["channel"] for p in bot.posted] == [PRINCIPAL, PRINCIPAL, DMS]


def test_if_nothing_at_all_could_be_posted_the_day_is_retried(brief, bot):
    ajuste("canal_dms", DMS)
    bot.errores[DMS] = TimeoutError("lento")
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert resumen_prioridad.publicar(reader=brief) == 0
    assert db.fetch_one("select estado from resumenes_prioridad")["estado"] == "fallido"
    bot.errores.clear()
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert [p["channel"] for p in bot.posted] == [DMS]


# ---------------------------------------------------------------------------------
# Lo que NO sale de los mensajes directos se queda donde estaba
# ---------------------------------------------------------------------------------


def test_the_other_writers_do_not_know_about_the_new_channels():
    """Las tarjetas de research, los "they asked", el aviso de la credencial, el "What's
    new", el reporte semanal y el resumen de evento no llevan nada de un DM ni son
    presentaciones: siguen publicando sin destino, en el canal principal."""
    import inspect

    from handoff_agent.delivery import (
        aviso_lector,
        deliver,
        novedades,
        reporte_contratando,
        resumen_evento,
    )
    from handoff_agent.signals import alertas

    for modulo in (deliver, alertas, aviso_lector, novedades, reporte_contratando, resumen_evento):
        fuente = inspect.getsource(modulo)
        assert "destinos." not in fuente, modulo.__name__
        assert not re.search(r"post_card\([^)]*canal\s*=", fuente), modulo.__name__


# ---------------------------------------------------------------------------------
# Los botones
# ---------------------------------------------------------------------------------


@pytest.fixture
def client(bot, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s3cr3t")
    actualizadas = []
    monkeypatch.setattr(web_app.slack_writer, "update_card", lambda *a, **k: actualizadas.append(a))
    cliente = TestClient(web_app.app)
    cliente.actualizadas = actualizadas
    return cliente


@pytest.mark.parametrize(("clave", "canal"), [("canal_introducciones", INTROS), ("canal_dms", DMS)])
def test_a_click_from_a_configured_channel_is_accepted(client, clave, canal):
    ajuste(clave, canal)
    person = a_person()
    assert press(client, "contactado", person["id"], channel=canal).status_code == 200
    assert state_of(person["id"]) == "contactado"
    # La tarjeta se repinta en el canal del que vino el clic.
    assert client.actualizadas[0][0] == canal


def test_a_click_from_a_configured_channel_is_accepted_in_any_case(client):
    ajuste("canal_dms", DMS)
    person = a_person()
    press(client, "contactado", person["id"], channel=f" {DMS.lower()} ")
    assert state_of(person["id"]) == "contactado"


def test_a_click_from_the_main_channel_is_still_accepted(client):
    ajuste("canal_dms", DMS)
    person = a_person()
    press(client, "contactado", person["id"], channel=PRINCIPAL)
    assert state_of(person["id"]) == "contactado"


def test_a_click_from_any_other_channel_is_still_rejected(client):
    ajuste("canal_introducciones", INTROS)
    person = a_person()
    for otro in ("C0SOMEOTHER", DMS, "", "D0123456789"):
        assert press(client, "contactado", person["id"], channel=otro).status_code == 200
    assert state_of(person["id"]) == "investigado"
    assert client.actualizadas == []


def test_with_the_keys_empty_only_the_main_channel_is_accepted(client):
    person = a_person()
    for otro in (INTROS, DMS):
        press(client, "contactado", person["id"], channel=otro)
    assert state_of(person["id"]) == "investigado"


def test_a_click_from_a_watched_or_malformed_configured_channel_is_rejected(client):
    """Lo que el escritor no usaría como destino, el receptor no lo acepta como origen."""
    db.execute(
        "update config set value = '[\"C0CLUBWATCHED\"]'::jsonb where key = 'slack_channel_ids'"
    )
    ajuste("canal_introducciones", "C0CLUBWATCHED")
    ajuste("canal_dms", "general")
    person = a_person()
    for canal in ("C0CLUBWATCHED", "GENERAL", "general"):
        press(client, "contactado", person["id"], channel=canal)
    assert state_of(person["id"]) == "investigado"


def test_if_the_destinations_cannot_be_read_the_click_is_rejected_not_an_error(client, monkeypatch):
    monkeypatch.setattr(web_app.destinos, "aceptados", lambda: 1 / 0)
    person = a_person()
    assert press(client, "contactado", person["id"], channel=INTROS).status_code == 200
    assert state_of(person["id"]) == "investigado"
    # El canal principal no depende de esa lectura.
    press(client, "contactado", person["id"], channel=PRINCIPAL)
    assert state_of(person["id"]) == "contactado"


# ---------------------------------------------------------------------------------
# Qué es un canal del Founders Club: todas las fuentes, en la guarda misma
# ---------------------------------------------------------------------------------

CLUB_AUTO = "C0CLUBAUTO1"
CLUB_VISTO = "C0CLUBSEEN1"
CLUB_PRESENTACIONES = "C0CLUBHELLO"
CLUB_MANUAL = "C0CLUBMANUAL"
CLUB_ENTORNO = "C0CLUBENVIRON"
DEL_CLUB = [CLUB_AUTO, CLUB_VISTO, CLUB_PRESENTACIONES, CLUB_MANUAL, CLUB_ENTORNO]


@pytest.fixture
def fuentes(bot, monkeypatch):
    """Un canal del club por cada sitio del que el agente sabe de ellos."""
    # El modo automático (0028): los canales salen de la tabla, no de ninguna lista.
    ajuste("slack_canales_todos", True)
    db.execute(
        "insert into canales (channel_id, nombre, es_miembro) values (%s, 'auto', true), "
        "(%s, 'seen', false)",
        (CLUB_AUTO, CLUB_VISTO),
    )
    ajuste("canal_presentaciones", CLUB_PRESENTACIONES)
    ajuste("slack_channel_ids", [CLUB_MANUAL])
    monkeypatch.setenv("SLACK_CHANNEL_IDS", CLUB_ENTORNO)
    return bot


@pytest.mark.parametrize("canal", DEL_CLUB)
def test_no_founders_club_channel_is_ever_written_to_whatever_the_source(fuentes, canal):
    from handoff_agent.config import load_settings

    for forma in (canal, canal.lower(), f"  {canal} "):
        # La guarda misma: de ella heredan publicar, actualizar y aceptar un clic.
        with pytest.raises(slack_writer.SlackWriteRefused):
            slack_writer._guard_target_channel(forma, load_settings())
        with pytest.raises(slack_writer.SlackWriteRefused):
            slack_writer.update_card(forma, "1.0", BLOQUES, "x")
        # Como destino de las introducciones: cae al principal.
        assert slack_writer.post_card(BLOQUES, "hola", canal=forma)[0] == PRINCIPAL
        # Como destino obligatorio: no se publica.
        with pytest.raises(slack_writer.DestinoNoDisponible):
            slack_writer.post_card(BLOQUES, "hola", canal=forma, obligatorio=True)
        assert slack_writer.destino_valido(forma) is None
    assert fuentes.updated == []
    assert {p["channel"] for p in fuentes.posted} == {PRINCIPAL}


@pytest.mark.parametrize("canal", DEL_CLUB)
def test_a_founders_club_channel_as_the_main_one_refuses_everything(fuentes, canal, monkeypatch):
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", canal)
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card(BLOQUES, "hola")
    assert fuentes.posted == []


@pytest.mark.parametrize("canal", DEL_CLUB)
def test_configured_as_a_destination_nothing_reaches_it_and_no_click_is_accepted(
    fuentes, canal, monkeypatch
):
    ajuste("canal_introducciones", canal)
    ajuste("canal_dms", canal)
    assert destinos.aceptados() == set()
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s3cr3t")
    monkeypatch.setattr(web_app.slack_writer, "update_card", lambda *a, **k: 1 / 0)
    person = a_person()
    press(TestClient(web_app.app), "contactado", person["id"], channel=canal)
    assert state_of(person["id"]) == "investigado"
    # Un miembro nuevo cae al principal; lo de un DM no sale.
    ficha("UNEW", "Nia New")
    entra()
    dm("DAAA", ficha("USUNNY", "Sunny Patel"), "USUNNY")
    assert miembros.publicar_pendientes(FakeReader()) == 1
    assert seguimiento.publicar_avisos() == 0
    assert [p["channel"] for p in fuentes.posted] == [PRINCIPAL]
    assert "NEW MEMBER" in fuentes.posted[0]["json"]


def test_if_the_club_channels_cannot_be_checked_nothing_is_written(bot, monkeypatch):
    monkeypatch.setattr(slack_writer, "_del_club", lambda canal: 1 / 0)
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card(BLOQUES, "hola")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.update_card(PRINCIPAL, "1.0", BLOQUES, "x")
    assert bot.posted == [] and bot.updated == []


@pytest.mark.parametrize("clave", ["canal_introducciones", "canal_dms"])
@pytest.mark.parametrize("canal", [CLUB_AUTO, CLUB_VISTO, CLUB_PRESENTACIONES, CLUB_MANUAL])
def test_settings_refuses_a_founders_club_channel(fuentes, clave, canal):
    """La base lo rechaza al guardarlo, y la función que usa el panel para decir por qué
    contesta lo mismo. (La lista del entorno solo la ve el worker: esa la para la guarda.)"""
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    with pytest.raises(psycopg.errors.Error):
        as_user(
            ALLOWED,
            "update config set value = %s::jsonb where key = %s",
            (json.dumps(canal), clave),
        )
    assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == ""
    for forma in (canal, canal.lower(), f" {canal} "):
        assert as_user(ALLOWED, "select public.canal_destino_libre(%s) as libre", (forma,)) == [
            {"libre": False}
        ]
    assert as_user(ALLOWED, "select public.canal_destino_libre(%s) as libre", (INTROS,)) == [
        {"libre": True}
    ]


def test_the_check_function_is_closed_to_the_public_and_pinned(bot):
    fila = db.fetch_one(
        "select prosecdef, proconfig::text as cfg, coalesce(proacl::text, '') as acl "
        "from pg_proc where proname = 'canal_destino_libre'"
    )
    assert fila["prosecdef"] and "search_path=" in fila["cfg"]
    assert "anon=" not in fila["acl"] and "authenticated=X" in fila["acl"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction() as cur:
        cur.execute("set local role anon")
        cur.execute("select public.canal_destino_libre('C0123456789')")


def test_the_cleanup_script_passes_the_stored_channel_through_the_guard():
    import pathlib

    fuente = (pathlib.Path(__file__).parent.parent / "scripts" / "borrar_avisos.py").read_text()
    guarda = fuente.index('slack_writer._guard_target_channel(a["aviso_canal"], settings)')
    assert guarda < fuente.index("cliente.chat_delete(")


# ---------------------------------------------------------------------------------
# La presentación espera al detector de señales, pero poco
# ---------------------------------------------------------------------------------


def test_an_introduction_waits_for_the_detector_before_choosing_its_channel(club, bot):
    """Sin fila en `message_signals` no se sabe si trae señal: mandarla ya al canal de
    introducciones sería decidir que no sin haber mirado."""
    ajuste("canal_introducciones", INTROS)
    marca = se_presenta(texto="Hi all! We are hiring three engineers.")
    assert pasada(club, minutos=0) == 0
    assert pasada(club, minutos=destinos.ESPERA_SENAL_MIN - 1) == 0
    assert bot.posted == [] and evento(marca)["estado"] == "pendiente"
    # El detector la lee y ve la necesidad: se queda en el principal.
    senal(marca, detectada=True)
    assert pasada(club, minutos=1) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL


def test_once_the_detector_has_read_it_there_is_no_wait(club, bot):
    ajuste("canal_introducciones", INTROS)
    senal(se_presenta(), detectada=False)
    assert pasada(club, minutos=0) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_the_wait_is_bounded_and_then_it_goes_to_the_introductions_channel(club, bot):
    ajuste("canal_introducciones", INTROS)
    se_presenta()
    assert pasada(club, minutos=destinos.ESPERA_SENAL_MIN - 1) == 0
    assert pasada(club, minutos=destinos.ESPERA_SENAL_MIN + 1) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_without_the_introductions_channel_nothing_ever_waits(club, bot):
    se_presenta()
    assert pasada(club, minutos=0) == 1
    assert bot.posted[0]["channel"] == PRINCIPAL


def test_with_signals_switched_off_nothing_waits_for_a_row_that_will_not_come(club, bot):
    ajuste("canal_introducciones", INTROS)
    ajuste("senales_activas", False)
    se_presenta()
    assert pasada(club, minutos=0) == 1
    assert bot.posted[0]["channel"] == INTROS


def test_a_waiting_introduction_does_not_hold_a_mention_back(club, bot):
    ajuste("canal_introducciones", INTROS)
    se_presenta()
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, 'UMIKE', %s)",
        (CLUB_GENERAL, f"{time.time():.6f}", f"<@{OWNER}> can you help?"),
    )
    assert pasada(club, minutos=0) == 1
    assert "YOU WERE MENTIONED" in bot.posted[0]["json"]


def test_if_the_wait_cannot_be_worked_out_the_introduction_is_not_stuck(club, bot, monkeypatch):
    ajuste("canal_introducciones", INTROS)
    se_presenta()
    monkeypatch.setattr(destinos.db, "fetch_one", lambda *a, **k: 1 / 0)
    assert (
        destinos.esperar_senal("00000000-0000-0000-0000-000000000000", datetime.now(UTC)) is False
    )


# ---------------------------------------------------------------------------------
# Sin canal de introducciones, la sección sigue en el resumen del día
# ---------------------------------------------------------------------------------


def presentada_sin_saludo(reader, user="UDANA"):
    marca = ts(5)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, %s, 'Hi all')",
        (CLUB_INTROS, marca, user),
    )
    db.execute(
        "insert into eventos_canal (channel_id, ts, tipo, slack_user_id, estado, aviso_ts) "
        "values (%s, %s, 'presentacion', %s, 'publicada', '1.1')",
        (CLUB_INTROS, marca, user),
    )
    reader.post(CLUB_INTROS, user, "Hi all", marca)


def test_without_the_introductions_channel_the_brief_keeps_its_no_hello_section(brief, bot):
    presentada_sin_saludo(brief)
    assert resumen_saludos.publicar(reader=brief) == 0
    assert bot.posted == [] and db.fetch_one("select 1 as hay from resumenes_saludos") is None
    assert resumen_prioridad.publicar(reader=brief) == 1
    (resumen,) = bot.posted
    assert resumen["channel"] == PRINCIPAL
    assert textos(resumen)[1].startswith(
        "🟡 *TODAY* — worth a few minutes before the day ends (1)\n"
        "• *Dana Reyes* · introduced themselves 5 hours ago, no hello from you yet"
    )


def test_with_the_introductions_channel_the_section_moves_to_its_own_summary(brief, bot):
    ajuste("canal_introducciones", INTROS)
    presentada_sin_saludo(brief)
    con_tarjeta()
    assert resumen_prioridad.publicar(reader=brief) == 1
    assert resumen_saludos.publicar(reader=brief) == 1
    del_dia, saludos = bot.posted
    assert del_dia["channel"] == PRINCIPAL and "Dana" not in del_dia["json"]
    assert saludos["channel"] == INTROS and "Dana Reyes" in saludos["json"]
    assert "no hello from you yet" in saludos["json"]
