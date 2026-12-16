"""El registro de avisos rojos y lo común a su seguimiento (0055, `delivery/rojos.py`).

Lo que cuidan estos tests:

1. La migración crea lo que dice, cerrado al panel, y cada clave nace con el valor que
   el módulo da por omisión -- todo lo que publica, apagado.
2. Registrar y cerrar nunca lanzan, nunca cuestan un aviso y no hacen nada dos veces.
3. La pasada de cierre (`barrer`) cierra lo que nadie avisa, y repetirla no cambia nada.
4. Lo que sale de los mensajes directos solo admite seguimiento en su canal privado.
5. Las reservas: dos workers no pueden quedarse el mismo recordatorio.
6. Los enganches: cada sitio que publica algo rojo lo apunta, y cada botón lo cierra.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi.testclient import TestClient
from slack_sdk.errors import SlackApiError

from handoff_agent import db
from handoff_agent.delivery import (
    acciones_linea,
    deliver,
    destinos,
    prioridad,
    resumen_prioridad,
    rojos,
    seguimiento,
    slack_writer,
)
from handoff_agent.ingest import loop
from handoff_agent.signals import alertas, eventos
from handoff_agent.web import app as web_app
from tests.slack_fakes import FakeReader
from tests.test_deliver import a_person
from tests.test_panel_rls import ALLOWED, as_user
from tests.test_web_buttons import SECRET, press

PRINCIPAL = "CHANDOFF"
DMS = "G0PRIVATE1"
AG = "U0AG12345"
NY = ZoneInfo("America/New_York")
TABLAS = ("avisos_rojos", "resultados_contacto", "cierres_dia_rojos", "marcadores_rojos")


class FakeBot:
    """El cliente de Slack de Handoff: lo publicado queda apuntado, con su canal."""

    def __init__(self):
        self.posted, self.updated, self.modales = [], [], []
        self.errores: dict[str, str | Exception] = {}

    def chat_postMessage(self, **kwargs):
        error = self.errores.get(kwargs["channel"])
        if isinstance(error, Exception):
            raise error
        if error:
            raise SlackApiError(error, {"ok": False, "error": error})
        self.posted.append(kwargs)
        return {
            "ok": True,
            "channel": kwargs["channel"],
            "ts": f"1700000000.{len(self.posted):06d}",
        }

    def chat_update(self, **kwargs):
        self.updated.append(kwargs)
        return {"ok": True}

    def views_open(self, **kwargs):
        self.modales.append(kwargs)
        return {"ok": True}


@pytest.fixture
def bot(monkeypatch, conn, restore_config):
    """El escritor de verdad con un Slack falso debajo: se ve a qué canal llega cada cosa."""
    fake = FakeBot()
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", PRINCIPAL)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setattr(slack_writer, "_client", lambda: fake)
    slack_writer._ya_anotado.clear()
    return fake


# Cuándo "se tocó" un interruptor puesto con `ajuste`: antes de cualquier fecha de estos
# tests. Los recordatorios no cuentan lo publicado antes de la última vez que se tocó
# el suyo (`recordatorios_rojos.marca`), y aquí los avisos llevan fechas fijas.
TOCADO = datetime(2026, 1, 1, tzinfo=UTC)


def ajuste(clave, valor, tocado=TOCADO):
    db.execute(
        "insert into config (key, value, updated_at) values (%s, %s::jsonb, %s) "
        "on conflict (key) do update set value = excluded.value, "
        "updated_at = excluded.updated_at",
        (clave, json.dumps(valor), tocado),
    )


def persona(user="UADA", nombre="Ada Ruiz", estado="investigado", nota=None) -> str:
    pid = db.fetch_one(
        "insert into prospects (slack_user_id, full_name, company_name, state) "
        "values (%s, %s, 'Acme', %s) returning id::text as id",
        (user, nombre, estado),
    )["id"]
    if nota is not None:
        db.execute(
            "insert into dossiers (prospect_id, version, content, sources) "
            "values (%s, 1, %s, '[]'::jsonb)",
            (pid, json.dumps({"encaje_handoff": {"puntuacion": nota, "razon": "r"}})),
        )
    return pid


def filas():
    return db.fetch_all("select * from avisos_rojos order by created_at, id")


def fila(aviso_id):
    return db.fetch_one("select * from avisos_rojos where id = %s", (aviso_id,))


def rota(monkeypatch):
    """La base deja de contestar, solo para `rojos`."""

    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(rojos, "db", SimpleNamespace(fetch_one=boom, fetch_all=boom, execute=boom))
    monkeypatch.setattr(rojos, "db_config", SimpleNamespace(value=boom))


# ---------------------------------------------------------------------------------
# La migración
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize("tabla", TABLAS)
def test_every_new_table_is_internal(conn, tabla):
    """RLS encendida y nada para `anon` ni `authenticated`: contabilidad del worker."""
    info = db.fetch_one(
        "select relrowsecurity, coalesce(relacl::text, '') as acl from pg_class "
        "where oid = %s::regclass",
        (f"public.{tabla}",),
    )
    assert info["relrowsecurity"] is True
    assert "anon=" not in info["acl"] and "authenticated=" not in info["acl"]
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_user(ALLOWED, f"select * from {tabla}")


def test_every_key_ships_with_the_default_the_module_assumes(conn):
    guardado = {
        f["key"]: f["value"]
        for f in db.fetch_all(
            "select key, value from config where key = any(%s)", (list(rojos.DEFECTOS),)
        )
    }
    assert guardado == rojos.DEFECTOS


def test_everything_that_posts_ships_switched_off(conn):
    """Lo único encendido es el registro, que solo escribe en la base."""
    interruptores = {k for k, v in rojos.DEFECTOS.items() if isinstance(v, bool)}
    encendidos = {k for k in interruptores if rojos.activo(k)}
    assert encendidos == {"rojos_registro_activo", "rojos_recordatorio_manana"}
    assert not rojos.activo("rojos_recordatorios_activos")
    assert rojos.persona_a_escalar() is None


@pytest.mark.parametrize(
    ("clave", "valor"),
    [
        ("rojos_recordatorios_activos", True),
        ("rojos_recordatorios_minutos", [15, 60, 240]),
        ("rojos_hora_fin", 20),
        ("rojos_escalar_a", AG),
        ("rojos_escalar_a", ""),
        ("rojos_marcador_dia", 5),
        ("resultado_espera_dias", 2),
    ],
)
def test_the_panel_can_set_a_valid_value(conn, restore_config, clave, valor):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    as_user(
        ALLOWED, "update config set value = %s::jsonb where key = %s", (json.dumps(valor), clave)
    )
    assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == valor


@pytest.mark.parametrize(
    ("clave", "valor"),
    [
        ("rojos_recordatorios_activos", "yes"),
        ("rojos_recordatorios_minutos", []),
        ("rojos_recordatorios_minutos", [30, "soon"]),
        ("rojos_recordatorios_minutos", [0]),
        ("rojos_recordatorios_minutos", [30.5]),
        ("rojos_recordatorios_minutos", 30),
        ("rojos_hora_inicio", 25),
        ("rojos_hora_fin", 8.5),
        ("rojos_escalar_horas", 0),
        ("rojos_escalar_a", "anthony"),
        ("rojos_escalar_a", "C0123456789"),
        ("rojos_marcador_dia", 0),
        ("rojos_cierre_dia_hora", 24),
    ],
)
def test_the_panel_cannot_set_a_value_that_means_nothing(conn, restore_config, clave, valor):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    antes = db.fetch_one("select value from config where key = %s", (clave,))["value"]
    with pytest.raises(psycopg.errors.Error):
        as_user(
            ALLOWED,
            "update config set value = %s::jsonb where key = %s",
            (json.dumps(valor), clave),
        )
    assert db.fetch_one("select value from config where key = %s", (clave,))["value"] == antes


def test_the_note_is_capped_and_the_outcome_is_a_closed_list(conn):
    pid = persona()
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, nota) "
        "values (%s, 'CHANDOFF', '1.1', %s)",
        (pid, "x" * rojos.NOTA_CHARS),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("update resultados_contacto set nota = %s", ("x" * (rojos.NOTA_CHARS + 1),))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("update resultados_contacto set resultado = 'maybe'")
    for resultado in rojos.RESULTADOS:
        db.execute("update resultados_contacto set resultado = %s", (resultado,))
    # Un segundo "Contacted" en el mismo mensaje sobre la misma persona no abre otro hilo.
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(
            "insert into resultados_contacto (prospect_id, channel_id, message_ts) "
            "values (%s, 'CHANDOFF', '1.1')",
            (pid,),
        )


def test_an_open_row_has_no_closing_data_and_a_closed_one_has_it(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "insert into avisos_rojos (channel_id, message_ts, tipo, estado) "
            "values ('CHANDOFF', '1.1', 'research', 'atendido')"
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "insert into avisos_rojos (channel_id, message_ts, tipo, cierre_motivo, cerrado_at) "
            "values ('CHANDOFF', '1.1', 'research', 'contactado', now())"
        )


def test_the_button_reasons_are_the_ones_the_buttons_send():
    """Los motivos de cierre de un botón son los `action_id` de las tarjetas y las
    acciones del menú de cada línea: `web/app.py` los pasa tal cual."""
    assert set(web_app.NEW_STATE) <= set(rojos.MOTIVOS_DE_BOTON)
    assert set(rojos.MOTIVOS_DE_BOTON) == {
        acciones_linea.CONTACTADO,
        acciones_linea.RESPONDIDO,
        acciones_linea.NO_CALIFICA,
        acciones_linea.DESCARTAR,
    }
    assert set(rojos.TIPOS_DE_DMS) <= set(prioridad.TIPOS)
    assert set(rojos.ETIQUETAS_RESULTADO) == set(rojos.RESULTADOS)


# ---------------------------------------------------------------------------------
# Los ajustes y el horario
# ---------------------------------------------------------------------------------


def test_a_setting_of_the_wrong_type_falls_back_to_its_default(conn, restore_config):
    ajuste("rojos_recordatorios_activos", "true")
    ajuste("rojos_caducan_dias", "siete")
    ajuste("rojos_recordatorios_minutos", [30, "x"])
    assert rojos.activo("rojos_recordatorios_activos") is False
    assert rojos.ajuste("rojos_caducan_dias") == 7
    assert rojos.calendario() == [30, 120]


def test_the_schedule_is_sorted_and_without_repeats(conn, restore_config):
    ajuste("rojos_recordatorios_minutos", [120, 30, 30, 240])
    assert rojos.calendario() == [30, 120, 240]


def test_if_the_database_is_down_every_switch_reads_off(conn, monkeypatch):
    rota(monkeypatch)
    assert rojos.activo("rojos_registro_activo") is False
    assert rojos.activo("rojos_recordatorios_activos") is False
    assert rojos.ajuste("rojos_caducan_dias") == 7
    assert rojos.calendario() == [30, 120]
    assert rojos.zona() == NY
    assert rojos.horario() == (8, 18)


def test_an_unknown_key_is_a_programming_error(conn):
    with pytest.raises(KeyError):
        rojos.ajuste("rojos_no_existe")


def test_who_to_escalate_to_must_look_like_a_slack_user(conn, restore_config):
    ajuste("rojos_escalar_a", f" {AG.lower()} ")
    assert rojos.persona_a_escalar() == AG
    ajuste("rojos_escalar_a", "anthony")
    assert rojos.persona_a_escalar() is None


def test_working_hours_follow_the_configured_time_zone(conn, restore_config):
    assert rojos.en_horario(datetime(2026, 12, 15, 8, 0, tzinfo=NY))
    assert rojos.en_horario(datetime(2026, 12, 15, 17, 59, tzinfo=NY))
    assert not rojos.en_horario(datetime(2026, 12, 15, 7, 59, tzinfo=NY))
    assert not rojos.en_horario(datetime(2026, 12, 15, 18, 0, tzinfo=NY))
    # Las 14:00 UTC son las 9 de la mañana en Nueva York y las 6 en Los Ángeles.
    las_14_utc = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)
    assert rojos.en_horario(las_14_utc)
    ajuste("zona_horaria", "America/Los_Angeles")
    assert not rojos.en_horario(las_14_utc)


def test_the_next_opening(conn, restore_config):
    dentro = datetime(2026, 12, 15, 10, 30, tzinfo=NY)
    assert rojos.proxima_apertura(dentro) == dentro
    # De madrugada: hoy a las 8. De noche: mañana a las 8.
    assert rojos.proxima_apertura(datetime(2026, 12, 15, 3, 0, tzinfo=NY)) == datetime(
        2026, 12, 15, 8, 0, tzinfo=NY
    )
    assert rojos.proxima_apertura(datetime(2026, 12, 15, 22, 0, tzinfo=NY)) == datetime(
        2026, 12, 16, 8, 0, tzinfo=NY
    )
    assert rojos.proxima_apertura(dentro).tzinfo == UTC
    # "La mañana siguiente" de un aviso, se publicara a la hora que se publicara.
    assert rojos.apertura_siguiente(dentro) == datetime(2026, 12, 16, 8, 0, tzinfo=NY)
    assert rojos.apertura_siguiente(datetime(2026, 12, 15, 23, 0, tzinfo=NY)) == datetime(
        2026, 12, 16, 8, 0, tzinfo=NY
    )


def test_the_next_opening_survives_a_clock_change(conn, restore_config):
    """El 8 de marzo de 2026 Nueva York adelanta la hora: "mañana a las 8" sigue siendo
    las 8 de allí, no 24 horas después."""
    noche = datetime(2026, 3, 7, 22, 0, tzinfo=NY)
    # El 7 es sábado: de lunes a viernes, lo siguiente es el lunes a las 8 de allí.
    assert rojos.proxima_apertura(noche).astimezone(NY) == datetime(2026, 3, 9, 8, 0, tzinfo=NY)
    ajuste("rojos_dias_laborables", [1, 2, 3, 4, 5, 6, 7])
    assert rojos.proxima_apertura(noche).astimezone(NY) == datetime(2026, 3, 8, 8, 0, tzinfo=NY)


@pytest.mark.parametrize(("inicio", "fin"), [(18, 8), (9, 9), (-1, 10), (8, 30)])
def test_hours_that_make_no_sense_are_the_default_ones(conn, restore_config, inicio, fin):
    ajuste("rojos_hora_inicio", inicio)
    ajuste("rojos_hora_fin", fin)
    assert rojos.horario() == (8, 18)


def test_a_bad_time_zone_is_the_default_one(conn, restore_config):
    ajuste("zona_horaria", "Mars/Olympus")
    assert rojos.zona() == NY


# ---------------------------------------------------------------------------------
# Registrar
# ---------------------------------------------------------------------------------


def test_a_red_alert_is_registered_open(conn):
    pid = persona()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, pid)
    (apunte,) = filas()
    assert str(apunte["id"]) == aviso_id
    assert (apunte["channel_id"], apunte["message_ts"]) == (PRINCIPAL, "1.1")
    assert (str(apunte["prospect_id"]), apunte["tipo"]) == (pid, "pidieron")
    assert (apunte["estado"], apunte["de_dms"], apunte["reaviso"]) == ("abierto", False, False)
    assert apunte["recordatorios"] == 0 and apunte["cerrado_at"] is None


def test_registering_twice_is_the_same_row_and_never_reopens_it(conn):
    pid = persona()
    primero = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG)
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid) == primero
    (apunte,) = filas()
    assert apunte["estado"] == "atendido"


def test_one_row_per_person_of_the_same_message(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    ids = {
        rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, ada),
        rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, bob),
        rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, bob),
    }
    assert len(ids) == 2 and None not in ids
    assert len(filas()) == 2


def test_an_alert_without_a_file_is_not_registered(conn):
    """Sin ficha la tarjeta no lleva "Contacted" ni "Discard": nadie podría cerrarlo, así
    que no se apunta y nadie lo recuerda."""
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, None) is None
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, "") is None
    assert filas() == []


@pytest.mark.parametrize("nivel", [prioridad.HOY, prioridad.FYI, None, "rojo"])
def test_only_act_now_is_registered(conn, nivel):
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, persona(), nivel=nivel) is None
    assert filas() == []


def test_what_does_not_look_like_an_alert_is_not_registered(conn):
    pid = persona()
    assert rojos.registrar(PRINCIPAL, "1.1", "inventado", pid) is None
    assert rojos.registrar("", "1.1", prioridad.RESEARCH, pid) is None
    assert rojos.registrar(PRINCIPAL, "", prioridad.RESEARCH, pid) is None
    # Una ficha que no existe (o un id que no lo es) tampoco lanza.
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, "no-es-un-uuid") is None
    assert (
        rojos.registrar(
            PRINCIPAL, "1.1", prioridad.RESEARCH, "00000000-0000-0000-0000-000000000001"
        )
        is None
    )
    assert filas() == []


def test_with_the_registry_off_nothing_is_written(conn, restore_config):
    ajuste("rojos_registro_activo", False)
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, persona()) is None
    assert filas() == []


def test_registering_never_raises_even_with_the_database_down(conn, monkeypatch):
    rota(monkeypatch)
    assert rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, None) is None


def test_what_comes_from_direct_messages_is_marked_private(bot):
    ajuste("canal_dms", DMS)
    ada, bob, eva = persona(), persona("UBOB", "Bob"), persona("UEVA", "Eva")
    # Lo dice quien llama, lo dice el tipo, o lo dice el canal donde quedó.
    rojos.registrar(PRINCIPAL, "1.1", prioridad.MENCION, ada, de_dms=True)
    rojos.registrar(PRINCIPAL, "1.2", prioridad.NO_LEIDO, bob)
    rojos.registrar(DMS, "1.3", prioridad.MENCION, eva)
    rojos.registrar(PRINCIPAL, "1.4", prioridad.MENCION, eva)
    assert [f["de_dms"] for f in filas()] == [True, True, True, False]


# ---------------------------------------------------------------------------------
# Cerrar
# ---------------------------------------------------------------------------------


def test_closing_by_person_closes_all_their_open_alerts_and_no_one_elses(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    a1 = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, ada)
    a2 = rojos.registrar(PRINCIPAL, "1.2", prioridad.PIDIERON, ada)
    rojos.registrar(PRINCIPAL, "1.2", prioridad.PIDIERON, bob)
    antes = datetime.now(UTC)

    assert sorted(rojos.cerrar_de_persona(ada, rojos.CONTACTADO, AG)) == sorted([a1, a2])

    for aviso_id in (a1, a2):
        cerrado = fila(aviso_id)
        assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "contactado")
        assert cerrado["cerrado_por"] == AG and cerrado["cerrado_at"] >= antes
    assert [a["prospect_id"] for a in rojos.abiertos()] == [bob]


def test_the_first_close_wins(conn):
    pid = persona()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    rojos.cerrar_de_persona(pid, rojos.RESPONDIDO, AG)
    assert rojos.cerrar_de_persona(pid, rojos.DESCARTAR, "U0EVA1234") == []
    assert rojos.cerrar_de_mensaje(PRINCIPAL, "1.1", rojos.DESCARTAR) == []
    cerrado = fila(aviso_id)
    assert (cerrado["cierre_motivo"], cerrado["cerrado_por"]) == ("respondido", AG)


@pytest.mark.parametrize(
    ("motivo", "estado"),
    [
        (rojos.CONTACTADO, "atendido"),
        (rojos.RESPONDIDO, "atendido"),
        (rojos.NO_CALIFICA, "atendido"),
        (rojos.DESCARTAR, "atendido"),
        (rojos.RESPUESTA_DETECTADA, "atendido"),
        (rojos.DESCARTADO, "caducado"),
        (rojos.CADUCO, "caducado"),
    ],
)
def test_the_reason_decides_whether_it_was_attended(conn, motivo, estado):
    pid = persona()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    assert rojos.cerrar_de_persona(pid, motivo) == [aviso_id]
    cerrado = fila(aviso_id)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == (estado, motivo)
    assert cerrado["cerrado_por"] is None


def test_who_closed_it_is_only_kept_if_it_looks_like_a_slack_user(conn):
    pid = persona()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, "<script>alert(1)</script>")
    assert fila(aviso_id)["cerrado_por"] is None


def test_closing_by_message_can_be_narrowed_to_one_person(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    de_ada = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, ada)
    de_bob = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, bob)
    otro = rojos.registrar(PRINCIPAL, "2.2", prioridad.RESEARCH, ada)

    assert rojos.cerrar_de_mensaje(PRINCIPAL, "1.1", rojos.CONTACTADO, AG, ada) == [de_ada]
    assert rojos.cerrar_de_mensaje(PRINCIPAL, "1.1", rojos.DESCARTAR, AG) == [de_bob]
    assert [a["id"] for a in rojos.abiertos()] == [otro]


def test_closing_never_raises(conn, monkeypatch):
    pid = persona()
    rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    assert rojos.cerrar_de_persona(None, rojos.CONTACTADO) == []
    assert rojos.cerrar_de_persona("no-es-un-uuid", rojos.CONTACTADO) == []
    assert rojos.cerrar_de_persona(pid, "motivo inventado") == []
    assert rojos.cerrar_de_mensaje("", "", rojos.CONTACTADO) == []
    rota(monkeypatch)
    assert rojos.cerrar_de_persona(pid, rojos.CONTACTADO) == []
    assert rojos.cerrar_de_mensaje(PRINCIPAL, "1.1", rojos.CONTACTADO) == []


# ---------------------------------------------------------------------------------
# La pasada de cierre
# ---------------------------------------------------------------------------------


def rastro(pid, user="UADA", de="otro", hace_min=0.0, dm_id="DADA", **extra):
    columnas = {
        "dm_id": dm_id,
        "team_id": "T0OWNER",
        "slack_user_id": user,
        "prospect_id": pid,
        "ultimo_ts": f"{time.time() - hace_min * 60:.6f}",
        "ultimo_de": de,
        **extra,
    }
    db.execute(
        f"insert into dm_rastro ({', '.join(columnas)}) "
        f"values ({', '.join(['%s'] * len(columnas))})",
        tuple(columnas.values()),
    )


def hace(minutos):
    return datetime.now(UTC) - timedelta(minutes=minutos)


def test_the_sweep_closes_whoever_was_discarded_some_other_way(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    de_ada = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, ada)
    rojos.registrar(PRINCIPAL, "1.2", prioridad.RESEARCH, bob)
    db.execute("update prospects set state = 'descartado' where id = %s", (ada,))

    assert rojos.barrer() == 1
    cerrado = fila(de_ada)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("caducado", "descartado")
    assert [a["prospect_id"] for a in rojos.abiertos()] == [bob]
    # Repetir la pasada no cambia nada.
    assert rojos.barrer() == 0
    assert fila(de_ada)["cerrado_at"] == cerrado["cerrado_at"]


def test_the_sweep_closes_when_he_wrote_to_them_after_the_alert(conn):
    ada, bob, eva = persona(), persona("UBOB", "Bob Lee"), persona("UEVA", "Eva")
    de_ada = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, ada, ahora=hace(60))
    de_bob = rojos.registrar(PRINCIPAL, "1.2", prioridad.PIDIERON, bob, ahora=hace(60))
    de_eva = rojos.registrar(PRINCIPAL, "1.3", prioridad.PIDIERON, eva, ahora=hace(60))
    rastro(ada, "UADA", de="dueno", hace_min=10, dm_id="DADA")
    # A Bob le escribió ANTES del aviso: eso no contesta lo que vino después.
    rastro(bob, "UBOB", de="dueno", hace_min=300, dm_id="DBOB")
    # Eva le escribió a él: sigue esperando.
    rastro(eva, "UEVA", de="otro", hace_min=5, dm_id="DEVA")

    assert rojos.barrer() == 1
    cerrado = fila(de_ada)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "respuesta_detectada")
    assert fila(de_bob)["estado"] == fila(de_eva)["estado"] == "abierto"


@pytest.mark.parametrize(
    "extra",
    [
        {"respondido_con_emoji": True},
        {"respondido_a_mano_hasta": datetime.now(UTC) + timedelta(minutes=1)},
    ],
)
def test_the_sweep_closes_a_dm_alert_answered_with_an_emoji_or_by_hand(conn, extra):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    del_dm = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESPONDER, ada, ahora=hace(60))
    # Un aviso que no es de esa conversación no se cierra por un emoji en el DM.
    de_canal = rojos.registrar(PRINCIPAL, "1.2", prioridad.PIDIERON, bob, ahora=hace(60))
    rastro(ada, "UADA", de="otro", hace_min=120, dm_id="DADA", **extra)
    rastro(bob, "UBOB", de="otro", hace_min=120, dm_id="DBOB", **extra)

    assert rojos.barrer() == 1
    assert fila(del_dm)["cierre_motivo"] == "respuesta_detectada"
    assert fila(de_canal)["estado"] == "abierto"


def test_the_sweep_expires_what_has_been_open_too_long(conn, restore_config):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    viejo = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, ada, ahora=hace(8 * 24 * 60))
    reciente = rojos.registrar(PRINCIPAL, "1.2", prioridad.RESEARCH, bob, ahora=hace(6 * 24 * 60))
    assert rojos.barrer() == 1
    assert (fila(viejo)["estado"], fila(viejo)["cierre_motivo"]) == ("caducado", "caducado")
    assert fila(reciente)["estado"] == "abierto"
    ajuste("rojos_caducan_dias", 5)
    assert rojos.barrer() == 1


def test_the_sweep_never_raises_and_does_nothing_with_the_registry_off(
    conn, restore_config, monkeypatch
):
    pid = persona()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, pid)
    db.execute("update prospects set state = 'descartado' where id = %s", (pid,))
    ajuste("rojos_registro_activo", False)
    assert rojos.barrer() == 0
    assert fila(aviso_id)["estado"] == "abierto"
    rota(monkeypatch)
    assert rojos.barrer() == 0


def test_the_worker_loop_runs_the_sweep_and_survives_it_failing(conn, monkeypatch):
    llamadas = []
    monkeypatch.setattr(loop.rojos, "barrer", lambda dueno=None: llamadas.append(dueno) or 2)
    loop._rojos_cierre()
    # Con el lector delante, `barrer` sabe quién es él para reconocer sus respuestas.
    loop._rojos_cierre(FakeReader())
    assert llamadas == [None, "UOWNER"]

    class SinIdentidad:
        def owner_id(self):
            raise RuntimeError("Slack no contesta")

    loop._rojos_cierre(SinIdentidad())
    assert llamadas[-1] is None

    def boom(dueno=None):
        raise RuntimeError("no debería pasar, pero")

    monkeypatch.setattr(loop.rojos, "barrer", boom)
    loop._rojos_cierre()


# ---------------------------------------------------------------------------------
# Leer
# ---------------------------------------------------------------------------------


def test_open_alerts_come_oldest_first_with_the_persons_name(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    nuevo = rojos.registrar(PRINCIPAL, "1.2", prioridad.RESEARCH, bob, ahora=hace(5))
    viejo = rojos.registrar(PRINCIPAL, "1.1", prioridad.NO_LEIDO, ada, ahora=hace(50))

    todos = rojos.abiertos()
    assert [a["id"] for a in todos] == [viejo, nuevo]
    assert (todos[0]["full_name"], todos[0]["company_name"]) == ("Ada Ruiz", "Acme")
    assert (todos[0]["slack_user_id"], todos[0]["persona_estado"]) == ("UADA", "investigado")
    assert [a["id"] for a in rojos.abiertos(prospect_id=bob)] == [nuevo]
    assert [a["id"] for a in rojos.abiertos(de_dms=True)] == [viejo]
    assert [a["id"] for a in rojos.abiertos(de_dms=False)] == [nuevo]
    assert [a["id"] for a in rojos.abiertos(limite=1)] == [viejo]


def test_one_alert_by_id_and_all_of_a_message(conn):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    de_ada = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, ada)
    de_bob = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, bob)
    rojos.cerrar_de_persona(ada, rojos.CONTACTADO, AG)

    assert rojos.obtener(de_ada)["estado"] == "atendido"
    assert rojos.obtener(de_bob)["full_name"] == "Bob Lee"
    assert rojos.obtener("no-es-un-uuid") is None
    assert rojos.obtener(None) is None
    assert rojos.obtener("00000000-0000-0000-0000-000000000001") is None
    assert {a["id"] for a in rojos.de_mensaje(PRINCIPAL, "1.1")} == {de_ada, de_bob}
    assert rojos.de_mensaje(PRINCIPAL, "9.9") == []


def test_the_history_of_a_contact(conn):
    pid = persona()
    assert rojos.historial(pid) == {"contactado_at": None, "resultado": None, "resultado_at": None}
    assert rojos.historial(None)["contactado_at"] is None

    db.execute(
        "insert into agent_actions (action, payload, prospect_id, created_at) "
        "values ('boton_pulsado', '{\"accion\": \"contactado\"}'::jsonb, %s, now() - interval '9 days')",
        (pid,),
    )
    db.execute(
        "insert into agent_actions (action, payload, prospect_id) "
        "values ('boton_pulsado', '{\"accion\": \"descartar\"}'::jsonb, %s)",
        (pid,),
    )
    historia = rojos.historial(pid)
    assert 8 < (datetime.now(UTC) - historia["contactado_at"]).days + 1 <= 10
    assert historia["resultado"] is None

    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, contactado_at, "
        "resultado, resultado_at) values "
        "(%s, 'CHANDOFF', '1.1', now() - interval '5 days', 'no_encaja', now() - interval '5 days'), "
        "(%s, 'CHANDOFF', '1.2', now() - interval '2 days', 'esperando_respuesta', "
        " now() - interval '1 day'), "
        "(%s, 'CHANDOFF', '1.3', now() - interval '1 hour', null, null)",
        (pid, pid, pid),
    )
    historia = rojos.historial(pid)
    assert (datetime.now(UTC) - historia["contactado_at"]) < timedelta(hours=2)
    assert historia["resultado"] == rojos.ESPERANDO_RESPUESTA
    assert rojos.ETIQUETAS_RESULTADO[historia["resultado"]] == "Waiting on their reply"


# ---------------------------------------------------------------------------------
# Dónde se publica lo que cuelga de un aviso
# ---------------------------------------------------------------------------------


def test_a_follow_up_goes_in_the_thread_of_its_own_card(bot):
    aviso = rojos.obtener(rojos.registrar(PRINCIPAL, "1700000000.000100", "research", persona()))
    assert rojos.hilo_de(aviso) == rojos.Hilo(PRINCIPAL, "1700000000.000100", False)

    ts = rojos.publicar_en_hilo(aviso, [{"type": "divider"}], "Still open")

    (publicado,) = bot.posted
    assert ts == "1700000000.000001"
    assert (publicado["channel"], publicado["thread_ts"]) == (PRINCIPAL, "1700000000.000100")
    assert publicado["text"] == "Still open" and "reply_broadcast" not in publicado


def test_a_dm_alert_is_only_followed_up_inside_the_private_channel(bot):
    ajuste("canal_dms", DMS)
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    en_privado = rojos.obtener(rojos.registrar(DMS, "1700000000.000100", "responder", ada))
    # Se publicó en el principal cuando aún no había canal privado.
    en_principal = rojos.obtener(rojos.registrar(PRINCIPAL, "1700000000.000200", "no_leido", bob))

    assert rojos.hilo_de(en_privado) == rojos.Hilo(DMS, "1700000000.000100", True)
    assert rojos.hilo_de(en_principal) is None
    assert rojos.publicar_en_hilo(en_principal, [], "x") is None
    assert rojos.publicar_en_hilo(en_privado, [], "x") is not None
    assert [(p["channel"], p["thread_ts"]) for p in bot.posted] == [(DMS, "1700000000.000100")]


@pytest.mark.parametrize("canal_dms", ["", "G0OTHER999", PRINCIPAL])
def test_without_its_private_channel_a_dm_alert_gets_no_follow_up_anywhere(bot, canal_dms):
    """Sin canal privado, si el canal privado es ya otro, o si "es" el principal (que es
    no tener ninguno): lo de sus mensajes directos no se recuerda en ningún sitio."""
    aviso_id = rojos.registrar(DMS, "1700000000.000100", "responder", persona(), de_dms=True)
    ajuste("canal_dms", canal_dms)
    aviso = rojos.obtener(aviso_id)
    assert rojos.hilo_de(aviso) is None
    assert rojos.publicar_en_hilo(aviso, [], "x") is None
    assert bot.posted == []


def test_if_the_private_channel_cannot_be_checked_nothing_is_posted(bot, monkeypatch):
    ajuste("canal_dms", DMS)
    aviso = rojos.obtener(rojos.registrar(DMS, "1700000000.000100", "responder", persona()))
    monkeypatch.setattr(rojos.destinos, "dms", lambda: 1 / 0)
    assert rojos.hilo_de(aviso) is None
    assert bot.posted == []


def test_a_slack_failure_in_the_thread_reaches_the_caller_and_falls_back_nowhere(bot):
    ajuste("canal_dms", DMS)
    aviso = rojos.obtener(rojos.registrar(DMS, "1700000000.000100", "responder", persona()))
    bot.errores[DMS] = "not_in_channel"
    with pytest.raises(slack_writer.DestinoNoDisponible):
        rojos.publicar_en_hilo(aviso, [], "x")
    bot.errores[DMS] = TimeoutError("lento")
    with pytest.raises(TimeoutError):
        rojos.publicar_en_hilo(aviso, [], "x")
    assert bot.posted == []


def test_listing_splits_dm_alerts_into_the_private_channel(bot):
    ada, bob = persona(), persona("UBOB", "Bob Lee")
    rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, ada)
    rojos.registrar(PRINCIPAL, "1.2", prioridad.RESPONDER, bob)
    todos = rojos.abiertos()

    # Sin canal privado, lo de los DMs no está en ninguna parte.
    assert [(c, [a["prospect_id"] for a in p]) for c, p in rojos.repartir(todos)] == [(None, [ada])]
    ajuste("canal_dms", DMS)
    assert [(c, [a["prospect_id"] for a in p]) for c, p in rojos.repartir(todos)] == [
        (None, [ada]),
        (DMS, [bob]),
    ]
    assert rojos.repartir([a for a in todos if a["de_dms"]]) == [(DMS, [todos[1]])]
    assert rojos.repartir([]) == []
    # Y los argumentos con los que se publica cada parte: lo privado, obligatorio.
    assert destinos.hacia(DMS, privado=True) == {"canal": DMS, "obligatorio": True}


# ---------------------------------------------------------------------------------
# Las reservas
# ---------------------------------------------------------------------------------


def test_only_one_worker_gets_to_send_a_reminder(conn):
    aviso = rojos.obtener(rojos.registrar(PRINCIPAL, "1.1", "research", persona()))
    assert rojos.reservar_recordatorio(aviso) is True
    # Otro worker, con la misma foto del aviso.
    assert rojos.reservar_recordatorio(aviso) is False

    rojos.confirmar_recordatorio(aviso["id"], "1.5")
    despues = rojos.obtener(aviso["id"])
    assert (despues["recordatorios"], despues["ultimo_recordatorio_ts"]) == (1, "1.5")
    assert despues["recordatorio_reservado_at"] is None and despues["recordatorio_intentos"] == 0
    assert despues["ultimo_recordatorio_at"] is not None
    # El que llegó tarde, con su foto vieja, tampoco puede mandar el mismo otra vez.
    assert rojos.reservar_recordatorio(aviso) is False
    # El siguiente sí, con la foto nueva.
    assert rojos.reservar_recordatorio(despues) is True


def test_a_failed_reminder_is_retried_and_then_given_up(conn):
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", "research", persona())
    for intento in range(1, rojos.MAX_INTENTOS_RECORDATORIO):
        assert rojos.reservar_recordatorio(rojos.obtener(aviso_id)) is True
        rojos.liberar_recordatorio(aviso_id)
        fallido = rojos.obtener(aviso_id)
        assert (fallido["recordatorios"], fallido["recordatorio_intentos"]) == (0, intento)
        assert fallido["recordatorio_reservado_at"] is None
    assert rojos.reservar_recordatorio(rojos.obtener(aviso_id)) is True
    rojos.liberar_recordatorio(aviso_id)
    rendido = rojos.obtener(aviso_id)
    assert (rendido["recordatorios"], rendido["recordatorio_intentos"]) == (1, 0)


def test_a_closed_alert_cannot_be_reserved_postponed_or_escalated(conn):
    pid = persona()
    aviso = rojos.obtener(rojos.registrar(PRINCIPAL, "1.1", "research", pid))
    assert rojos.reservar_recordatorio(aviso) is True
    rojos.cerrar_de_persona(pid, rojos.CONTACTADO, AG)
    # Cerrar suelta la reserva: nadie tiene ya nada que confirmar.
    assert rojos.obtener(aviso["id"])["recordatorio_reservado_at"] is None
    rojos.confirmar_recordatorio(aviso["id"], "1.5")
    assert rojos.obtener(aviso["id"])["recordatorios"] == 0
    assert rojos.reservar_recordatorio(aviso) is False
    assert rojos.posponer(aviso["id"], datetime.now(UTC) + timedelta(hours=2)) is False
    assert rojos.reservar_escalado(aviso["id"]) is False


def test_a_reservation_left_behind_by_a_dead_worker_counts_as_sent(conn):
    aviso = rojos.obtener(rojos.registrar(PRINCIPAL, "1.1", "research", persona()))
    viejo = hace(rojos.RESERVA_MINUTOS + 1)
    assert rojos.reservar_recordatorio(aviso, ahora=viejo) is True
    reciente = rojos.obtener(rojos.registrar(PRINCIPAL, "1.2", "research", persona("UBOB", "B")))
    assert rojos.reservar_recordatorio(reciente) is True

    assert rojos.barrer() == 0
    dado = rojos.obtener(aviso["id"])
    assert (dado["recordatorios"], dado["recordatorio_reservado_at"]) == (1, None)
    assert dado["ultimo_recordatorio_at"] == viejo
    assert rojos.obtener(reciente["id"])["recordatorio_reservado_at"] is not None


def test_postponing_keeps_the_alert_open(conn):
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", "research", persona())
    hasta = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    assert rojos.posponer(aviso_id, hasta) is True
    pospuesto = rojos.obtener(aviso_id)
    assert (pospuesto["estado"], pospuesto["pospuesto_hasta"]) == ("abierto", hasta)


def test_an_escalation_is_spent_once_and_the_sms_separately(conn):
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", "research", persona())
    assert rojos.reservar_escalado(aviso_id) is True
    assert rojos.reservar_escalado(aviso_id) is False
    assert rojos.reservar_escalado(aviso_id, sms=True) is True
    assert rojos.reservar_escalado(aviso_id, sms=True) is False
    escalado = rojos.obtener(aviso_id)
    assert escalado["escalado_at"] is not None and escalado["sms_at"] is not None


def test_no_reservation_ever_raises(conn, monkeypatch):
    aviso = rojos.obtener(rojos.registrar(PRINCIPAL, "1.1", "research", persona()))
    rota(monkeypatch)
    assert rojos.reservar_recordatorio(aviso) is False
    rojos.confirmar_recordatorio(aviso["id"])
    rojos.liberar_recordatorio(aviso["id"])
    assert rojos.posponer(aviso["id"], datetime.now(UTC)) is False
    assert rojos.reservar_escalado(aviso["id"]) is False


# ---------------------------------------------------------------------------------
# Los enganches: quien publica algo rojo lo apunta
# ---------------------------------------------------------------------------------


def test_a_high_signal_card_is_registered_and_a_medium_one_is_not(bot):
    alta = a_person(score=3)
    assert deliver.deliver_for(alta["id"], FakeReader()) == "alta"
    (apunte,) = filas()
    assert (apunte["channel_id"], apunte["message_ts"]) == (PRINCIPAL, "1700000000.000001")
    assert (apunte["prospect_id"], apunte["tipo"], apunte["de_dms"]) == (
        alta["id"],
        "research",
        False,
    )


def test_a_medium_signal_card_is_not_red(bot):
    media = a_person(score=2)
    assert deliver.deliver_for(media["id"], FakeReader()) == "media"
    assert len(bot.posted) == 1 and filas() == []


def test_with_priority_marks_off_no_card_is_red(bot):
    ajuste("prioridad_activa", False)
    assert deliver.deliver_for(a_person(score=3)["id"], FakeReader()) == "alta"
    assert len(bot.posted) == 1 and filas() == []


def test_a_registry_failure_never_costs_the_card(bot, monkeypatch):
    rota(monkeypatch)
    person = a_person(score=3)
    assert deliver.deliver_for(person["id"], FakeReader()) == "alta"
    assert len(bot.posted) == 1
    entrega = db.fetch_one("select channel_id, message_ts from deliveries")
    assert (entrega["channel_id"], entrega["message_ts"]) == (PRINCIPAL, "1700000000.000001")
    assert filas() == []


def senal(user="U1", confianza="alta", hilo=None, hace_horas=0.1):
    """Un mensaje con su señal ya detectada. Con `hilo`, es una respuesta en ese hilo."""
    ts = f"{time.time() - hace_horas * 3600:.6f}"
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
        "values ('C1', %s, %s, 'we need two closers', %s, 'pendiente_scoring')",
        (ts, user, hilo),
    )
    db.execute(
        "insert into message_signals (channel_id, ts, detectada, tipo, cita, confianza, thread_ts) "
        "values ('C1', %s, true, 'ventas', 'we need two closers', %s, %s)",
        (ts, confianza, hilo),
    )
    return ts


@pytest.fixture
def sin_detector(monkeypatch):
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)


def test_a_they_asked_alert_is_red_only_with_high_confidence(bot, sin_detector):
    person = a_person()
    senal("U1", confianza="alta")
    senal("U2", confianza="media")
    assert alertas.publicar_pendientes() == 2
    (apunte,) = filas()
    assert (apunte["prospect_id"], apunte["tipo"]) == (person["id"], "pidieron")
    assert alertas.publicar_pendientes() == 0
    assert len(filas()) == 1


def test_a_thread_alert_registers_one_row_per_person(bot, sin_detector):
    raiz = f"{time.time() - 3 * 3600:.6f}"
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
        "values ('C1', %s, 'UP', 'Anyone recommend a closer agency?', %s, 'nuevo')",
        (raiz, raiz),
    )
    ada = persona("U1", "Ada Ruiz")
    bob = persona("U2", "Bob Lee")
    senal("U1", hilo=raiz, hace_horas=0.6)
    senal("U2", hilo=raiz, hace_horas=0.5)

    assert alertas.publicar_pendientes() == 1
    assert len(bot.posted) == 1
    apuntes = filas()
    assert {str(a["prospect_id"]) for a in apuntes} == {ada, bob}
    assert {(a["channel_id"], a["message_ts"], a["tipo"]) for a in apuntes} == {
        (PRINCIPAL, "1700000000.000001", "pidieron")
    }
    # Cada una se atiende por separado.
    rojos.cerrar_de_persona(ada, rojos.CONTACTADO, AG)
    assert [a["prospect_id"] for a in rojos.abiertos()] == [bob]


class LectorClub:
    def owner_id(self):
        return "UANTHONY"

    def permalink(self, channel, ts):
        return f"https://fake.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def test_a_mention_from_a_hot_lead_is_registered_and_one_from_anyone_else_is_not(bot):
    caliente = persona("UMIKE", "Mike Black", estado="contactado")
    persona("UCOLD", "Cold Carl", estado="nuevo")
    for user in ("UMIKE", "UCOLD"):
        db.execute(
            "insert into slack_messages (channel_id, ts, user_id, text) "
            "values ('C0GENERAL', %s, %s, '<@UANTHONY> can you intro me?')",
            (f"{time.time() - (1 if user == 'UMIKE' else 2):.6f}", user),
        )
    assert eventos.publicar_pendientes(LectorClub()) == 2
    (apunte,) = filas()
    assert (str(apunte["prospect_id"]), apunte["tipo"], apunte["de_dms"]) == (
        caliente,
        "mencion",
        False,
    )
    roja = next(p for p in bot.posted if "ACT NOW" in json.dumps(p["blocks"]))
    assert apunte["channel_id"] == roja["channel"]


def test_a_mention_is_still_announced_if_the_registry_breaks(bot, monkeypatch):
    persona("UMIKE", "Mike Black", estado="contactado")
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) "
        "values ('C0GENERAL', %s, 'UMIKE', '<@UANTHONY> hi')",
        (f"{time.time():.6f}",),
    )
    rota(monkeypatch)
    assert eventos.publicar_pendientes(LectorClub()) == 1
    assert len(bot.posted) == 1 and filas() == []
    assert db.fetch_one("select aviso_ts from eventos_canal")["aviso_ts"] == "1700000000.000001"


def dm(dm_id, pid, user, horas=30.0, sin_leer=0):
    db.execute(
        "insert into dm_rastro (dm_id, team_id, slack_user_id, prospect_id, ultimo_ts, "
        "ultimo_de, sin_leer) values (%s, 'T0OWNER', %s, %s, %s, 'otro', %s)",
        (dm_id, user, pid, f"{time.time() - horas * 3600:.6f}", sin_leer),
    )


def test_dm_alerts_register_only_the_hot_leads_and_as_private(bot):
    """Un aviso con dos conversaciones: el mensaje sale rojo por la del lead caliente,
    pero la otra no es roja por ir a su lado."""
    ajuste("canal_dms", DMS)
    caliente = persona("USUNNY", "Sunny Patel", estado="contactado")
    templado = persona("UCOLD", "Cold Carl", estado="nuevo")
    dm("DAAA", caliente, "USUNNY")
    dm("DBBB", templado, "UCOLD")

    assert seguimiento.publicar_avisos() == 2
    (publicado,) = bot.posted
    assert publicado["channel"] == DMS
    (apunte,) = filas()
    assert (str(apunte["prospect_id"]), apunte["tipo"]) == (caliente, "responder")
    assert (apunte["channel_id"], apunte["de_dms"]) == (DMS, True)
    # Y su seguimiento solo puede ir al hilo de ese mensaje, en el canal privado.
    assert rojos.hilo_de(rojos.abiertos()[0]) == rojos.Hilo(DMS, "1700000000.000001", True)


def test_a_dm_alert_without_hot_leads_registers_nothing(bot):
    dm("DBBB", persona("UCOLD", "Cold Carl", estado="nuevo"), "UCOLD")
    assert seguimiento.publicar_avisos() == 1
    assert filas() == []


def test_a_dm_alert_still_goes_out_if_the_registry_breaks(bot, monkeypatch):
    dm("DAAA", persona("USUNNY", "Sunny Patel", estado="contactado"), "USUNNY")
    rota(monkeypatch)
    assert seguimiento.publicar_avisos() == 1
    assert len(bot.posted) == 1 and filas() == []
    assert db.fetch_one("select avisado_ts from dm_rastro")["avisado_ts"] is not None


# ---------------------------------------------------------------------------------
# Los enganches: lo que cierra un aviso
# ---------------------------------------------------------------------------------


@pytest.fixture
def client(bot):
    return TestClient(web_app.app)


@pytest.mark.parametrize("accion", ["contactado", "descartar"])
def test_a_card_button_closes_every_open_red_alert_of_that_person(client, accion):
    person = a_person()
    otro = persona("UBOB", "Bob Lee")
    a1 = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, person["id"])
    a2 = rojos.registrar(PRINCIPAL, "7.7", prioridad.PIDIERON, person["id"])
    de_otro = rojos.registrar(PRINCIPAL, "1.1", prioridad.PIDIERON, otro)

    usuario = {"id": AG, "username": "anthony"}
    assert press(client, accion, person["id"], user=usuario).status_code == 200

    for aviso_id in (a1, a2):
        cerrado = fila(aviso_id)
        assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", accion)
        assert cerrado["cerrado_por"] == AG
    assert fila(de_otro)["estado"] == "abierto"


def test_a_button_that_changes_nobody_closes_nothing(client):
    person = a_person()
    aviso_id = rojos.registrar(PRINCIPAL, "1.1", prioridad.RESEARCH, person["id"])
    for accion in ("investigar_mas", "ver_original", "abrir_panel", "inventada"):
        assert press(client, accion, person["id"]).status_code == 200
    # Y un clic desde un canal que no es nuestro, tampoco.
    assert press(client, "contactado", person["id"], channel="C0CLUB1234").status_code == 200
    assert fila(aviso_id)["estado"] == "abierto"


def test_the_button_still_works_if_the_registry_breaks(client, monkeypatch):
    person = a_person()
    rota(monkeypatch)
    assert press(client, "contactado", person["id"]).status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "contactado"
    assert db.fetch_one("select count(*) as n from agent_actions where action = 'boton_pulsado'")[
        "n"
    ]
    monkeypatch.setattr(web_app.rojos, "cerrar_de_persona", lambda *a, **k: 1 / 0)
    assert press(client, "descartar", person["id"]).status_code == 200
    assert db.fetch_one("select state from prospects")["state"] == "descartado"


def pulsar_linea(client, mensaje, block_id, etiqueta):
    accesorio = next(b for b in mensaje["blocks"] if b.get("block_id") == block_id)["accessory"]
    if accesorio["type"] == "button":
        accion = {"type": "button", "value": accesorio["value"]}
    else:
        (valor,) = [o["value"] for o in accesorio["options"] if o["text"]["text"] == etiqueta]
        accion = {"type": "overflow", "selected_option": {"value": valor}}
    payload = {
        "type": "block_actions",
        "user": {"id": AG, "username": "anthony"},
        "channel": {"id": PRINCIPAL},
        "actions": [{"action_id": acciones_linea.ACTION_ID, "block_id": block_id, **accion}],
        "message": {"ts": mensaje["ts"], "blocks": mensaje["blocks"]},
    }
    from tests.test_acciones_resumen import enviar

    return enviar(client, payload)


@pytest.fixture
def resumen(bot, monkeypatch):
    """El resumen del día con una persona con tarjeta y una conversación que espera."""
    ajuste("resumen_prioridad_hora", 0)
    monkeypatch.setattr(slack_writer, "card_permalink", lambda canal, ts: None)

    def publicar():
        assert resumen_prioridad.publicar() > 0
        ultimo = bot.posted[-1]
        return {"ts": f"{time.time():.6f}", "blocks": ultimo["blocks"]}

    return publicar


@pytest.mark.parametrize(
    ("etiqueta", "motivo"),
    [
        ("Contacted", "contactado"),
        ("Already replied", "respondido"),
        ("Not qualified", "no_califica"),
        ("Discard", "descartar"),
    ],
)
def test_every_action_of_a_daily_brief_line_closes_that_persons_red_alerts(
    client, resumen, etiqueta, motivo
):
    ada = persona("UADA", "Ada Ruiz", nota=3)
    bob = persona("UBOB", "Bob Lee", nota=3)
    dm("DADA", ada, "UADA")
    dm("DBOB", bob, "UBOB")
    de_ada = rojos.registrar(PRINCIPAL, "5.5", prioridad.RESPONDER, ada)
    de_bob = rojos.registrar(PRINCIPAL, "5.5", prioridad.RESPONDER, bob)
    mensaje = resumen()

    assert pulsar_linea(client, mensaje, f"ln|{ada}|dm:DADA", etiqueta).status_code == 200

    cerrado = fila(de_ada)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", motivo)
    assert cerrado["cerrado_por"] == AG
    assert fila(de_bob)["estado"] == "abierto"


def test_a_stale_contacted_on_a_discarded_person_closes_their_alerts_as_discarded(client, resumen):
    ada = persona("UADA", "Ada Ruiz", nota=3)
    dm("DADA", ada, "UADA")
    aviso_id = rojos.registrar(PRINCIPAL, "5.5", prioridad.RESPONDER, ada)
    mensaje = resumen()
    db.execute("update prospects set state = 'descartado' where id = %s", (ada,))

    assert pulsar_linea(client, mensaje, f"ln|{ada}|dm:DADA", "Contacted").status_code == 200

    cerrado = fila(aviso_id)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("caducado", "descartado")


def test_a_reply_seen_live_in_slack_closes_that_persons_red_alerts(bot):
    """El hilo que él abrió, alguien contestó y él ya respondió: la comprobación en vivo
    lo ve, no avisa, y de paso cierra lo rojo que esa persona tuviera abierto."""
    ajuste("leer_hilos", True)
    db.execute(
        "update config set updated_at = now() - interval '30 days' "
        "where key in ('seguimiento_hilos_activo', 'seguimiento_menciones_activo', 'leer_hilos')"
    )
    db.execute("insert into canales (channel_id, nombre) values ('C0GENERAL1', 'general')")
    reader = FakeReader(owner="UOWNER")
    sunny = persona("USUNNY", "Sunny Patel", estado="contactado")
    otro = persona("UBOB", "Bob Lee")
    aviso_id = rojos.registrar(PRINCIPAL, "5.5", prioridad.PIDIERON, sunny)
    de_otro = rojos.registrar(PRINCIPAL, "5.6", prioridad.PIDIERON, otro)

    def ts(horas):
        return f"{time.time() - horas * 3600:.6f}"

    raiz, respuesta, suya = ts(50), ts(30), ts(1)
    for marca, user, hilo in ((raiz, "UOWNER", None), (respuesta, "USUNNY", raiz)):
        db.execute(
            "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
            "values ('C0GENERAL1', %s, %s, 'x', %s, %s)",
            (marca, user, hilo, "ignorado" if user == "UOWNER" else "nuevo"),
        )
    reader.post("C0GENERAL1", "UOWNER", "x", raiz)
    reader.reply("C0GENERAL1", raiz, "USUNNY", "x", respuesta)
    # Su respuesta está en Slack y el watcher todavía no la ha traído.
    reader.reply("C0GENERAL1", raiz, "UOWNER", "x", suya)

    assert seguimiento.publicar_avisos(reader=reader) == 0
    assert bot.posted == []
    cerrado = fila(aviso_id)
    assert (cerrado["estado"], cerrado["cierre_motivo"]) == ("atendido", "respuesta_detectada")
    assert cerrado["cerrado_por"] is None
    assert fila(de_otro)["estado"] == "abierto"
