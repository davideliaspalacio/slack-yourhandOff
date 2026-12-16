"""El marcador semanal de lo rojo (0055, punto 9, `delivery/marcador_rojos.py`).

Lo que cuidan estos tests:

1. Que los números sean exactos: qué semana, qué cuenta como atendido, de dónde sale
   cada resultado, y que las partes sumen el total.
2. Que sea UN mensaje a la semana: su día y su hora en la zona configurada, reservando
   antes, y nunca dos.
3. Que solo lleve números: nada de quién, tampoco de lo que sale de mensajes directos.
4. Que una semana sin avisos se diga en una línea, y que se compare con la anterior
   cuando hay con qué.
5. Que nada de esto lance ni se salte el interruptor, el kill switch o el tope.
"""

import inspect
import itertools
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg
import pytest

from handoff_agent import db
from handoff_agent.delivery import marcador_rojos, rojos, slack_writer
from handoff_agent.delivery.marcador_rojos import Cuentas, Previa
from handoff_agent.ingest import loop

NY = ZoneInfo("America/New_York")
# Lunes 14 de diciembre de 2026, las 10 de la mañana en Nueva York (15:00 UTC). La semana
# que se cuenta es la del lunes 7 al domingo 13.
LUNES = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
SEMANA = date(2026, 12, 7)
# Un momento cualquiera dentro de la semana contada: miércoles 9 a las 11:00 de NY.
DENTRO = datetime(2026, 12, 9, 11, 0, tzinfo=NY)
_n = itertools.count(1)


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """Bot configurado y `post_card` sustituido: lo publicado queda en la lista, con el
    destino que se le pidiera (que tiene que ser ninguno: el canal principal)."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "CHANDOFF")
    posted = []

    def post_card(blocks, text, *args, **kwargs):
        posted.append(
            {
                "blocks": blocks,
                "text": text,
                "destino": (args, kwargs),
                "json": json.dumps(blocks, ensure_ascii=False),
            }
        )
        return "CHANDOFF", f"1700000000.{len(posted):06d}"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    return posted


@pytest.fixture
def listo(conn, restore_config):
    ajuste("rojos_marcador_activo", True)
    return conn


def ajuste(clave, valor):
    db.execute(
        "insert into config (key, value) values (%s, %s::jsonb) "
        "on conflict (key) do update set value = excluded.value",
        (clave, json.dumps(valor)),
    )


def persona(nombre="Ada Ruiz") -> str:
    return db.fetch_one(
        "insert into prospects (slack_user_id, full_name, company_name, state) "
        "values (%s, %s, 'Acme', 'investigado') returning id::text as id",
        (f"U{next(_n):08d}", nombre),
    )["id"]


def aviso(
    publicado=DENTRO,
    cierre=None,
    tras=timedelta(minutes=30),
    *,
    de_dms=False,
    reaviso=False,
    tipo="research",
    pid="nueva",
    nombre="Ada Ruiz",
) -> str:
    """Un aviso rojo publicado en `publicado`; con `cierre`, cerrado por ese motivo
    `tras` ese rato. Devuelve su id."""
    if pid == "nueva":
        pid = persona(nombre)
    estado = (
        "abierto"
        if cierre is None
        else ("atendido" if cierre in rojos.MOTIVOS_ATENDIDO else "caducado")
    )
    return db.fetch_one(
        "insert into avisos_rojos (channel_id, message_ts, prospect_id, tipo, de_dms, reaviso, "
        "publicado_at, estado, cierre_motivo, cerrado_at) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id::text as id",
        (
            "G0PRIVATE1" if de_dms else "CHANDOFF",
            f"1765000000.{next(_n):06d}",
            pid,
            tipo,
            de_dms,
            reaviso,
            publicado,
            estado,
            cierre,
            publicado + tras if cierre else None,
        ),
    )["id"]


def resultado(aviso_id, valor, cuando=DENTRO + timedelta(hours=2), pid=None, contactado=None):
    """Un hilo de "cómo fue" (de la persona de un aviso rojo, o de otra) con su resultado.
    El "Contacted" que lo abrió se pulsó en `contactado` (por omisión, una hora después
    de `DENTRO`: después de salir el aviso y antes de decir nada)."""
    if pid is None:
        fila = (
            db.fetch_one(
                "select prospect_id::text as pid from avisos_rojos where id = %s", (aviso_id,)
            )
            if aviso_id
            else None
        )
        pid = fila["pid"] if fila else persona()
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, estado, "
        "aviso_rojo_id, resultado, resultado_at, contactado_at) "
        "values (%s, 'CHANDOFF', %s, 'publicado', %s, %s, %s, %s)",
        (
            pid,
            f"1766000000.{next(_n):06d}",
            aviso_id,
            valor,
            cuando if valor else None,
            contactado or DENTRO + timedelta(hours=1),
        ),
    )


def contar(corte=LUNES, semana=SEMANA) -> Cuentas:
    return marcador_rojos.contar(semana, corte)


def texto(publicado) -> str:
    return "\n".join(b["text"]["text"] for b in publicado["blocks"] if b["type"] == "section")


def lineas(publicado) -> list[str]:
    return [linea for linea in texto(publicado).splitlines() if linea.startswith("• ")]


def marcador(semana=SEMANA):
    return db.fetch_one("select * from marcadores_rojos where semana = %s", (semana,))


def una_semana_variada() -> None:
    """Nueve avisos: 3 contactados (llamada, esperando, sin resultado), 1 "ya contesté",
    1 respuesta detectada, 1 "Discard", 1 abierto, 1 caducado y 1 descartado por otro
    camino. Tiempos de respuesta: 10, 20, 30, 60, 90 y 400 minutos."""
    a = aviso(cierre="contactado", tras=timedelta(minutes=10))
    resultado(a, "llamada_agendada")
    b = aviso(cierre="contactado", tras=timedelta(minutes=20), reaviso=True)
    resultado(b, "esperando_respuesta")
    aviso(cierre="contactado", tras=timedelta(minutes=30))
    aviso(cierre="respondido", tras=timedelta(minutes=60), de_dms=True, tipo="responder")
    aviso(cierre="respuesta_detectada", tras=timedelta(minutes=90), de_dms=True, tipo="no_leido")
    aviso(cierre="descartar", tras=timedelta(minutes=400))
    aviso()
    aviso(publicado=datetime(2026, 12, 7, 9, 0, tzinfo=NY), cierre="caducado", tras=timedelta(7))
    aviso(cierre="descartado", tras=timedelta(hours=3))


# ---------------------------------------------------------------------------------
# Nace apagado
# ---------------------------------------------------------------------------------


def test_it_is_born_switched_off(conn, slack):
    aviso()
    assert marcador_rojos.activo() is False
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == []
    assert db.fetch_one("select count(*) as n from marcadores_rojos")["n"] == 0


def test_switched_back_off_it_does_nothing(listo, slack):
    ajuste("rojos_marcador_activo", False)
    aviso()
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == [] and marcador() is None


# ---------------------------------------------------------------------------------
# Los números
# ---------------------------------------------------------------------------------


def test_the_scoreboard_as_the_team_sees_it(listo, slack):
    una_semana_variada()
    assert marcador_rojos.publicar(LUNES) == 1
    (publicado,) = slack
    assert publicado["blocks"][0]["text"]["text"] == (
        "📊 *WEEKLY SCOREBOARD · ACT NOW alerts* · Dec 7 – Dec 13"
    )
    assert lineas(publicado) == [
        "• *Raised:* 9 · 2 from direct messages · 1 from people coming back with a new need",
        "• *Responded to:* 6 of 9 · median response 45 min · slowest 6 h 40 min",
        "• *Contacted:* 3 · already replied: 2 · not qualified or discarded: 1",
        "• *Calls booked:* 1 · waiting on their reply: 1 · not a fit: 0 · no outcome yet: 1",
        "• *Still open:* 1 · expired or dropped without a response: 2",
    ]
    assert publicado["blocks"][-1] == {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": marcador_rojos.PIE}],
    }
    assert publicado["text"] == (
        "Weekly scoreboard: 9 ACT NOW alerts, 6 responded to, 1 call booked, 1 still open"
    )


def test_every_number_and_the_parts_add_up(listo):
    una_semana_variada()
    c = contar()
    assert c == Cuentas(
        rojos=9,
        de_dms=2,
        reavisos=1,
        atendidos=6,
        contactados=3,
        respondidos=2,
        descartes=1,
        llamadas=1,
        esperando=1,
        no_encaja=0,
        sin_resultado=1,
        abiertos=1,
        caducados=2,
        minutos_mediana=45,
        minutos_max=400,
    )
    assert c.rojos == c.atendidos + c.abiertos + c.caducados
    assert c.atendidos == c.contactados + c.respondidos + c.descartes
    assert c.contactados == c.llamadas + c.esperando + c.no_encaja + c.sin_resultado


def test_a_week_with_no_rows_counts_zero_and_has_no_response_time(listo):
    assert contar() == Cuentas()
    assert contar().minutos_mediana is None and contar().minutos_max is None


def test_the_discard_button_is_a_response_but_not_a_contact(listo):
    aviso(cierre="descartar", tras=timedelta(minutes=12))
    aviso(cierre="no_califica", tras=timedelta(minutes=14))
    c = contar()
    assert (c.atendidos, c.contactados, c.descartes, c.caducados) == (2, 0, 2, 0)
    assert (c.minutos_mediana, c.minutos_max) == (13, 14)


def test_a_person_discarded_elsewhere_or_an_expired_alert_is_not_a_response(listo):
    aviso(cierre="descartado", tras=timedelta(minutes=5))
    aviso(cierre="caducado", tras=timedelta(days=7))
    c = contar(corte=LUNES + timedelta(days=7))
    assert (c.rojos, c.atendidos, c.caducados, c.abiertos) == (2, 0, 2, 0)
    # Lo que tardaron en caducar no es un tiempo de respuesta.
    assert c.minutos_mediana is None and c.minutos_max is None


def test_an_alert_nobody_touched_is_still_open(listo):
    aviso()
    c = contar()
    assert (c.rojos, c.abiertos, c.atendidos, c.caducados) == (1, 1, 0, 0)


def test_a_closure_after_the_scoreboard_moment_has_not_happened_yet(listo):
    """Cuenta cómo estaba cada aviso en el momento del marcador: uno que se atiende
    después seguía abierto, y su tiempo no entra."""
    aviso(
        publicado=datetime(2026, 12, 13, 20, 0, tzinfo=NY), cierre="contactado", tras=timedelta(1)
    )
    c = contar()
    assert (c.abiertos, c.atendidos, c.contactados, c.minutos_mediana) == (1, 0, 0, None)
    despues = contar(corte=LUNES + timedelta(days=1))
    assert (despues.abiertos, despues.contactados, despues.minutos_mediana) == (0, 1, 1440)


def test_an_alert_raised_friday_and_handled_monday_morning_counts_as_handled(listo):
    viernes = datetime(2026, 12, 11, 17, 0, tzinfo=NY)
    aviso(publicado=viernes, cierre="contactado", tras=timedelta(days=2, hours=15))
    c = contar()
    assert (c.atendidos, c.abiertos, c.minutos_max) == (1, 0, 63 * 60)


def test_the_median_of_an_even_number_is_the_middle_of_the_two(listo):
    for minutos in (10, 20, 40, 1000):
        aviso(cierre="respondido", tras=timedelta(minutes=minutos))
    c = contar()
    assert (c.minutos_mediana, c.minutos_max) == (30, 1000)


def test_seconds_do_not_round_a_response_up(listo):
    aviso(cierre="respondido", tras=timedelta(minutes=29, seconds=59))
    assert contar().minutos_mediana == 29
    aviso(cierre="respondido", tras=timedelta(seconds=40))
    assert contar().minutos_mediana == 15  # la mitad entre 40 s y 29 min 59 s
    assert contar().minutos_max == 29


# -- los resultados ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("valor", "campo"),
    [
        ("llamada_agendada", "llamadas"),
        ("esperando_respuesta", "esperando"),
        ("no_encaja", "no_encaja"),
        (None, "sin_resultado"),
    ],
)
def test_each_outcome_lands_in_its_own_count(listo, valor, campo):
    resultado(aviso(cierre="contactado"), valor)
    c = contar()
    assert c.contactados == 1
    assert {k: getattr(c, k) for k in ("llamadas", "esperando", "no_encaja", "sin_resultado")} == {
        k: int(k == campo) for k in ("llamadas", "esperando", "no_encaja", "sin_resultado")
    }


def test_an_outcome_without_a_red_alert_is_not_counted(listo):
    """Un "Contacted" sobre algo que no era rojo (o que no enlazó con su aviso) deja su
    resultado, pero no es de este marcador."""
    aviso(cierre="contactado")
    resultado(None, "llamada_agendada")
    c = contar()
    assert (c.contactados, c.llamadas, c.sin_resultado) == (1, 0, 1)


def test_the_outcome_counts_for_the_alert_wherever_contacted_was_pressed(listo):
    """El enlace es por persona y por fechas, no por `aviso_rojo_id`: el "Contacted" pudo
    pulsarse en otro mensaje (la línea del resumen) y sigue siendo el de ese aviso."""
    pid = persona()
    aviso(cierre="contactado", pid=pid)
    resultado(None, "llamada_agendada", pid=pid)
    assert contar().llamadas == 1


def test_a_contact_from_before_the_alert_is_not_its_outcome(listo):
    pid = persona()
    aviso(cierre="contactado", pid=pid)
    resultado(
        None,
        "llamada_agendada",
        cuando=DENTRO - timedelta(days=1),
        pid=pid,
        contactado=DENTRO - timedelta(days=2),
    )
    c = contar()
    assert (c.contactados, c.llamadas, c.sin_resultado) == (1, 0, 1)


def test_one_contacted_that_closed_two_alerts_gives_both_its_outcome(listo):
    """ "Contacted" cierra todos los avisos abiertos de la persona: los dos tienen el
    resultado de ese contacto, y ninguno se queda en "no outcome yet" para siempre."""
    pid = persona()
    primero = aviso(cierre="contactado", pid=pid, tipo="research")
    aviso(cierre="contactado", pid=pid, tipo="pidieron")
    resultado(primero, "llamada_agendada")
    c = contar()
    assert (c.contactados, c.llamadas, c.sin_resultado) == (2, 2, 0)


def test_a_later_alert_keeps_its_own_contact(listo):
    """El aviso del lunes (contactado, esperando) y el reaviso del jueves (contactado,
    llamada): el contacto del jueves es del aviso del jueves, no pisa al del lunes."""
    pid = persona()
    lunes = datetime(2026, 12, 7, 10, 0, tzinfo=NY)
    jueves = datetime(2026, 12, 10, 10, 0, tzinfo=NY)
    aviso(publicado=lunes, cierre="contactado", pid=pid)
    aviso(publicado=jueves, cierre="contactado", pid=pid, reaviso=True)
    hora = timedelta(hours=1)
    resultado(
        None, "esperando_respuesta", cuando=lunes + 2 * hora, pid=pid, contactado=lunes + hora
    )
    resultado(None, "llamada_agendada", cuando=jueves + 2 * hora, pid=pid, contactado=jueves + hora)
    c = contar()
    assert (c.contactados, c.llamadas, c.esperando) == (2, 1, 1)


def test_an_outcome_belongs_to_the_week_its_alert_was_raised(listo):
    """Un aviso de la semana anterior cuyo resultado se dice esta semana no suma aquí;
    y uno de esta semana cuyo resultado llega el lunes antes del marcador, sí."""
    viejo = aviso(publicado=DENTRO - timedelta(days=7), cierre="contactado")
    resultado(viejo, "llamada_agendada", cuando=DENTRO)
    nuevo = aviso(cierre="contactado")
    resultado(nuevo, "no_encaja", cuando=LUNES - timedelta(hours=1))
    c = contar()
    assert (c.rojos, c.llamadas, c.no_encaja) == (1, 0, 1)
    assert contar(semana=SEMANA - timedelta(days=7)).llamadas == 1


def test_an_outcome_said_after_the_scoreboard_moment_has_not_happened_yet(listo):
    resultado(aviso(cierre="contactado"), "llamada_agendada", cuando=LUNES + timedelta(hours=1))
    c = contar()
    assert (c.llamadas, c.sin_resultado) == (0, 1)


def test_the_last_outcome_said_is_the_one_that_counts_and_the_alert_counts_once(listo):
    """Dos hilos enlazados al mismo aviso ("Contacted" en la tarjeta y en la línea del
    resumen): un aviso, un resultado, el último."""
    a = aviso(cierre="contactado")
    resultado(a, "esperando_respuesta", cuando=DENTRO + timedelta(hours=1))
    resultado(a, "llamada_agendada", cuando=DENTRO + timedelta(hours=5))
    resultado(a, None)
    c = contar()
    assert (c.contactados, c.llamadas, c.esperando, c.sin_resultado) == (1, 1, 0, 0)


def test_an_outcome_only_counts_under_a_contacted_alert(listo):
    """Las cuatro cuentas de resultado reparten los "Contacted": un resultado de alguien
    cuyo aviso se descartó no puede dar más llamadas que contactos."""
    resultado(aviso(cierre="descartar"), "llamada_agendada")
    c = contar()
    assert (c.contactados, c.llamadas, c.descartes) == (0, 0, 1)


@pytest.mark.parametrize("cierre", ["respuesta_detectada", "respondido"])
def test_contacted_after_the_system_saw_a_reply_counts_as_contacted(listo, cierre):
    """El sistema cerró el aviso al verle contestar y después él pulsó "Contacted" y dijo
    cómo fue: es un contacto con su resultado, no un "already replied" sin llamada."""
    resultado(aviso(cierre=cierre), "llamada_agendada")
    c = contar()
    assert (c.contactados, c.llamadas, c.respondidos, c.atendidos) == (1, 1, 0, 1)
    # Sin "Contacted" detrás sigue siendo lo que era.
    aviso(cierre=cierre)
    c = contar()
    assert (c.contactados, c.respondidos, c.atendidos) == (1, 1, 2)


# -- la semana ----------------------------------------------------------------------


def test_the_week_runs_monday_to_sunday_in_the_configured_time_zone(listo):
    # Dentro: el primer instante del lunes 7 y el último del domingo 13, hora de NY.
    aviso(publicado=datetime(2026, 12, 7, 0, 0, tzinfo=NY))
    aviso(publicado=datetime(2026, 12, 13, 23, 59, 59, tzinfo=NY))
    # Fuera: un segundo antes y el primer instante del lunes 14.
    aviso(publicado=datetime(2026, 12, 6, 23, 59, 59, tzinfo=NY))
    aviso(publicado=datetime(2026, 12, 14, 0, 0, tzinfo=NY))
    assert contar().rojos == 2
    assert contar(semana=SEMANA - timedelta(days=7)).rojos == 1
    assert contar(semana=SEMANA + timedelta(days=7)).rojos == 1


def test_the_boundary_is_the_time_zone_midnight_not_utc(listo):
    """El domingo 13 a las 22:00 de NY ya es lunes 14 en UTC: sigue siendo de la semana
    del 7. Y el lunes 7 a las 02:00 UTC todavía es domingo 6 en NY: no lo es."""
    aviso(publicado=datetime(2026, 12, 14, 3, 0, tzinfo=UTC))
    aviso(publicado=datetime(2026, 12, 7, 2, 0, tzinfo=UTC))
    assert contar().rojos == 1
    ajuste("zona_horaria", "UTC")
    assert contar().rojos == 1
    assert contar(semana=SEMANA + timedelta(days=7)).rojos == 1


def test_another_time_zone_moves_the_week(listo):
    ajuste("zona_horaria", "Asia/Tokyo")
    # Lunes 7 a las 00:30 de Tokio es domingo 6 a las 10:30 de NY.
    aviso(publicado=datetime(2026, 12, 7, 0, 30, tzinfo=ZoneInfo("Asia/Tokyo")))
    assert contar().rojos == 1
    ajuste("zona_horaria", "America/New_York")
    assert contar().rojos == 0


def test_a_week_with_a_clock_change_still_starts_and_ends_at_midnight(listo):
    """El domingo 1 de noviembre de 2026 se atrasa la hora en NY: esa semana dura 169
    horas y sigue acabando a medianoche del lunes."""
    semana = date(2026, 10, 26)
    desde, hasta = marcador_rojos.limites(semana)
    assert desde.astimezone(UTC) == datetime(2026, 10, 26, 4, 0, tzinfo=UTC)
    assert hasta.astimezone(UTC) == datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    aviso(publicado=datetime(2026, 11, 2, 4, 30, tzinfo=UTC))  # domingo 23:30 EST
    aviso(publicado=datetime(2026, 11, 2, 5, 0, tzinfo=UTC))  # lunes 00:00 EST
    assert contar(semana=semana, corte=LUNES).rojos == 1


def test_it_counts_the_last_full_week_whatever_day_it_goes_out(listo, slack):
    ajuste("rojos_marcador_dia", 5)
    aviso()
    aviso(publicado=datetime(2026, 12, 15, 9, 0, tzinfo=NY))  # ya de la semana en curso
    viernes = LUNES + timedelta(days=4)
    assert marcador_rojos.publicar(viernes) == 1
    assert "Dec 7 – Dec 13" in texto(slack[0])
    assert marcador()["rojos"] == 1
    assert marcador_rojos.semana_contada(viernes.astimezone(NY)) == SEMANA
    assert marcador_rojos.semana_contada(LUNES.astimezone(NY)) == SEMANA
    domingo = datetime(2026, 12, 20, 23, 0, tzinfo=NY)
    assert marcador_rojos.semana_contada(domingo) == SEMANA


def test_the_range_reads_across_months_and_years():
    assert marcador_rojos.rango(date(2026, 12, 7)) == "Dec 7 – Dec 13"
    assert marcador_rojos.rango(date(2026, 12, 28)) == "Dec 28 – Jan 3"


@pytest.mark.parametrize(
    ("minutos", "esperado"),
    [
        (0, "under 1 min"),
        (1, "1 min"),
        (59, "59 min"),
        (60, "1 h"),
        (370, "6 h 10 min"),
        (1439, "23 h 59 min"),
        (1440, "1 d"),
        (3060, "2 d 3 h"),
    ],
)
def test_how_a_response_time_reads(minutos, esperado):
    assert marcador_rojos.duracion(minutos) == esperado


# ---------------------------------------------------------------------------------
# Una semana sin avisos, y la comparación
# ---------------------------------------------------------------------------------


def test_a_week_without_red_alerts_is_one_line_not_a_table_of_zeros(listo, slack):
    aviso(publicado=datetime(2026, 12, 14, 9, 0, tzinfo=NY))  # de la semana en curso
    assert marcador_rojos.publicar(LUNES) == 1
    (publicado,) = slack
    assert len(publicado["blocks"]) == 1
    assert texto(publicado) == (
        "📊 *WEEKLY SCOREBOARD · ACT NOW alerts* · Dec 7 – Dec 13\n"
        "No ACT NOW alerts were raised that week."
    )
    assert "0" not in texto(publicado).split("\n")[1]
    assert publicado["text"] == "Weekly scoreboard: no ACT NOW alerts last week"
    fila = marcador()
    assert (fila["estado"], fila["rojos"], fila["minutos_mediana"]) == ("publicado", 0, None)
    # Y esa semana ya está dicha: no se repite.
    assert marcador_rojos.publicar(LUNES + timedelta(hours=1)) == 0


def test_a_week_without_red_alerts_still_says_what_the_week_before_had(listo, slack):
    aviso(publicado=DENTRO - timedelta(days=7))
    aviso(publicado=DENTRO - timedelta(days=7))
    marcador_rojos.publicar(LUNES)
    assert texto(slack[0]).endswith("No ACT NOW alerts were raised that week (2 the week before).")


def test_it_compares_with_what_last_weeks_scoreboard_said(listo, slack):
    """Si el marcador anterior salió, se compara con lo que dijo entonces, no con cómo
    están hoy aquellos avisos."""
    una_semana_variada()
    # Hoy aquella semana tendría otros números: lo publicado manda.
    aviso(publicado=DENTRO - timedelta(days=7), cierre="contactado")
    db.execute(
        "insert into marcadores_rojos (semana, estado, rojos, atendidos, contactados, llamadas, "
        "abiertos, minutos_mediana) values ('2026-11-30', 'publicado', 7, 4, 2, 0, 3, 65)"
    )
    marcador_rojos.publicar(LUNES)
    assert lineas(slack[0]) == [
        (
            "• *Raised:* 9 (7 the week before) · 2 from direct messages · 1 from people coming "
            "back with a new need"
        ),
        (
            "• *Responded to:* 6 of 9 (4 of 7 the week before) · median response 45 min "
            "(1 h 5 min the week before) · slowest 6 h 40 min"
        ),
        "• *Contacted:* 3 (2 the week before) · already replied: 2 · not qualified or discarded: 1",
        (
            "• *Calls booked:* 1 (0 the week before) · waiting on their reply: 1 · not a fit: 0 "
            "· no outcome yet: 1"
        ),
        "• *Still open:* 1 (3 the week before) · expired or dropped without a response: 2",
    ]


def test_the_first_scoreboard_compares_with_the_week_before_as_it_stood_then(listo, slack):
    """Sin marcador anterior, la semana anterior se cuenta como estaba hace justo una
    semana: lo que se atendió después no cuenta, para comparar lo mismo con lo mismo."""
    antes = DENTRO - timedelta(days=7)
    aviso(publicado=antes, cierre="contactado", tras=timedelta(minutes=50))
    aviso(publicado=antes, cierre="respondido", tras=timedelta(days=9))  # después del corte
    aviso(cierre="respondido", tras=timedelta(minutes=5))
    assert marcador_rojos.previa(SEMANA, LUNES) == Previa(2, 1, 1, 0, 1, 50)
    marcador_rojos.publicar(LUNES)
    assert lineas(slack[0])[:2] == [
        "• *Raised:* 1 (2 the week before)",
        (
            "• *Responded to:* 1 of 1 (1 of 2 the week before) · median response 5 min "
            "(50 min the week before) · slowest 5 min"
        ),
    ]


def test_with_nothing_the_week_before_there_is_no_comparison(listo, slack):
    aviso(cierre="contactado")
    assert marcador_rojos.previa(SEMANA, LUNES) is None
    marcador_rojos.publicar(LUNES)
    assert "the week before" not in slack[0]["json"]
    # Sin "Contacted" y sin llamadas que comparar, la línea de resultados no sale.
    assert len(lineas(slack[0])) == 5


def test_without_contacts_the_outcome_line_is_left_out(listo, slack):
    aviso()
    marcador_rojos.publicar(LUNES)
    assert lineas(slack[0]) == [
        "• *Raised:* 1",
        "• *Responded to:* 0 of 1",
        "• *Contacted:* 0 · already replied: 0 · not qualified or discarded: 0",
        "• *Still open:* 1 · expired or dropped without a response: 0",
    ]


def test_a_scoreboard_that_did_not_finish_is_not_something_to_compare_with(listo):
    """Una fila `reservado` o `fallido` no guarda números de verdad."""
    aviso(publicado=DENTRO - timedelta(days=7))
    db.execute("insert into marcadores_rojos (semana, estado) values ('2026-11-30', 'fallido')")
    assert marcador_rojos.previa(SEMANA, LUNES) == Previa(1, 0, 0, 0, 1, None)


def test_a_broken_comparison_does_not_cost_the_scoreboard(listo, slack, monkeypatch):
    aviso()

    def boom(semana, ahora):
        raise psycopg.OperationalError("la base no contesta")

    real = marcador_rojos.contar
    monkeypatch.setattr(
        marcador_rojos,
        "contar",
        lambda semana, corte: real(semana, corte) if semana == SEMANA else boom(semana, corte),
    )
    assert marcador_rojos.publicar(LUNES) == 1
    assert "the week before" not in slack[0]["json"]


def test_next_weeks_scoreboard_compares_with_this_one(listo, slack):
    una_semana_variada()
    marcador_rojos.publicar(LUNES)
    aviso(publicado=DENTRO + timedelta(days=7), cierre="respondido", tras=timedelta(minutes=5))
    assert marcador_rojos.publicar(LUNES + timedelta(days=7)) == 1
    assert lineas(slack[1])[:2] == [
        "• *Raised:* 1 (9 the week before)",
        (
            "• *Responded to:* 1 of 1 (6 of 9 the week before) · median response 5 min "
            "(45 min the week before) · slowest 5 min"
        ),
    ]
    # La semana anterior tuvo una llamada: la línea de resultados sale para compararla.
    assert lineas(slack[1])[3].startswith("• *Calls booked:* 0 (1 the week before)")


# ---------------------------------------------------------------------------------
# Privado: solo números
# ---------------------------------------------------------------------------------


def test_nobody_is_named_and_it_goes_to_the_main_channel(listo, slack):
    """Lo que sale de los mensajes directos entra en las cuentas, pero no hay ningún
    nombre, empresa ni id de nadie, y el mensaje va sin destino: al canal principal."""
    aviso(nombre="Zenobia Quintanilla", de_dms=True, tipo="responder")
    aviso(nombre="Wilhelmina Oyelaran", cierre="contactado")
    marcador_rojos.publicar(LUNES)
    (publicado,) = slack
    assert publicado["destino"] == ((), {})
    todo = publicado["json"] + publicado["text"]
    for prohibido in ("Zenobia", "Quintanilla", "Wilhelmina", "Oyelaran", "Acme", "<@", "G0PRIV"):
        assert prohibido not in todo
    assert lineas(publicado)[0] == "• *Raised:* 2 · 1 from direct messages"
    ids = [f["id"] for f in db.fetch_all("select id::text as id from prospects")]
    assert not any(i in todo for i in ids)


def test_the_module_reads_no_names_and_knows_no_other_channel():
    fuente = inspect.getsource(marcador_rojos)
    assert "destinos." not in fuente and "canal=" not in fuente
    for columna in ("full_name", "company_name", "slack_user_id", "nota"):
        assert columna not in marcador_rojos._SQL_SEMANA
    # La ficha solo sirve para emparejar cada aviso con su contacto: no se lee.
    assert "prospect_id" not in marcador_rojos._SQL_SEMANA.split("from avisos_rojos a")[0]
    # El único que publica es el escritor de Handoff, y aquí no hay cliente de Slack.
    assert "WebClient" not in fuente and "chat_postMessage" not in fuente


def test_it_costs_nothing_and_never_asks_a_model(listo, slack):
    assert "llm" not in inspect.getsource(marcador_rojos)
    una_semana_variada()
    assert marcador_rojos.publicar(LUNES) == 1
    assert db.fetch_one("select count(*) as n from llm_calls")["n"] == 0


# ---------------------------------------------------------------------------------
# Cuándo sale
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize("dias_despues", [1, 2, 3, 4, 5, 6])
def test_any_other_day_of_the_week_nothing_goes_out(listo, slack, dias_despues):
    aviso()
    assert marcador_rojos.publicar(LUNES + timedelta(days=dias_despues)) == 0
    assert slack == [] and marcador() is None


def test_it_waits_for_its_hour_in_the_configured_time_zone(listo, slack):
    aviso()
    # 13:59 UTC son las 8:59 en Nueva York.
    assert marcador_rojos.publicar(datetime(2026, 12, 14, 13, 59, tzinfo=UTC)) == 0
    assert marcador_rojos.publicar(datetime(2026, 12, 14, 14, 0, tzinfo=UTC)) == 1


def test_the_day_and_the_hour_come_from_config(listo, slack):
    ajuste("rojos_marcador_dia", 3)
    ajuste("rojos_marcador_hora", 14)
    aviso()
    assert marcador_rojos.publicar(LUNES) == 0
    miercoles = datetime(2026, 12, 16, 13, 59, tzinfo=NY)
    assert marcador_rojos.publicar(miercoles) == 0
    assert marcador_rojos.publicar(miercoles + timedelta(minutes=1)) == 1
    assert str(marcador()["semana"]) == "2026-12-07"


def test_the_day_is_the_one_in_the_time_zone_not_utc(listo, slack):
    aviso()
    # Martes 15 a las 02:00 UTC todavía es lunes 14 a las 21:00 en Nueva York.
    assert marcador_rojos.publicar(datetime(2026, 12, 15, 2, 0, tzinfo=UTC)) == 1
    # Y lunes 14 a las 03:00 UTC todavía es domingo allí.
    assert marcador_rojos.publicar(datetime(2026, 12, 21, 3, 0, tzinfo=UTC)) == 0


@pytest.mark.parametrize(
    ("clave", "malo"), [("rojos_marcador_dia", 9), ("rojos_marcador_hora", 40)]
)
def test_a_day_or_an_hour_that_cannot_be_falls_back_to_the_default(listo, slack, clave, malo):
    ajuste(clave, malo)
    aviso()
    assert marcador_rojos._dia_y_hora() == (1, 9)
    assert marcador_rojos.publicar(LUNES) == 1


def test_changing_the_day_mid_week_does_not_post_the_same_week_twice(listo, slack):
    aviso()
    assert marcador_rojos.publicar(LUNES) == 1
    ajuste("rojos_marcador_dia", 4)
    assert marcador_rojos.publicar(LUNES + timedelta(days=3)) == 0
    assert len(slack) == 1


# ---------------------------------------------------------------------------------
# Uno a la semana, reservando antes
# ---------------------------------------------------------------------------------


def test_only_one_scoreboard_a_week_and_another_the_next(listo, slack):
    aviso()
    assert marcador_rojos.publicar(LUNES) == 1
    for minutos in (15, 30, 600):
        assert marcador_rojos.publicar(LUNES + timedelta(minutes=minutos)) == 0
    assert len(slack) == 1
    assert marcador_rojos.publicar(LUNES + timedelta(days=7)) == 1
    semanas = db.fetch_all("select semana::text as s from marcadores_rojos order by semana")
    assert [f["s"] for f in semanas] == ["2026-12-07", "2026-12-14"]


def test_what_went_out_is_written_down(listo, slack):
    una_semana_variada()
    marcador_rojos.publicar(LUNES)
    fila = marcador()
    assert (fila["estado"], fila["intentos"]) == ("publicado", 1)
    assert (
        fila["rojos"],
        fila["atendidos"],
        fila["contactados"],
        fila["llamadas"],
        fila["abiertos"],
        fila["minutos_mediana"],
    ) == (9, 6, 3, 1, 1, 45)
    assert (fila["channel_id"], fila["message_ts"]) == ("CHANDOFF", "1700000000.000001")
    accion = db.fetch_one(
        "select payload from agent_actions where action = 'marcador_rojos_publicado'"
    )["payload"]
    assert accion["semana"] == "2026-12-07"
    assert (accion["rojos"], accion["llamadas"], accion["ts"]) == (9, 1, "1700000000.000001")


def test_the_week_is_reserved_before_publishing(listo, slack, monkeypatch):
    aviso()
    visto = []

    def post_card(blocks, text):
        visto.append(marcador()["estado"])
        return "CHANDOFF", "1.1"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    marcador_rojos.publicar(LUNES)
    assert visto == ["reservado"]


@pytest.mark.parametrize("estado", ["reservado", "publicado", "vacio"])
def test_a_week_already_held_or_done_is_not_published_again(listo, slack, estado):
    aviso()
    db.execute("insert into marcadores_rojos (semana, estado) values ('2026-12-07', %s)", (estado,))
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == []


def test_two_workers_at_once_only_one_gets_the_week(listo):
    assert marcador_rojos._reservar(SEMANA) is True
    assert marcador_rojos._reservar(SEMANA) is False


def test_a_slack_failure_is_retried_a_few_times_and_then_given_up(listo, slack, monkeypatch):
    aviso()

    def falla(blocks, text):
        raise RuntimeError("slack caído")

    monkeypatch.setattr(slack_writer, "post_card", falla)
    for _ in range(5):
        assert marcador_rojos.publicar(LUNES) == 0
    fila = marcador()
    assert (fila["estado"], fila["intentos"]) == ("fallido", marcador_rojos.MAX_INTENTOS)
    fallos = db.fetch_one(
        "select count(*) as n from agent_actions where action = 'marcador_rojos_fallido'"
    )["n"]
    assert fallos == marcador_rojos.MAX_INTENTOS


def test_after_a_slack_failure_the_next_pass_publishes_once(listo, slack, monkeypatch):
    aviso()
    real = slack_writer.post_card
    monkeypatch.setattr(slack_writer, "post_card", lambda b, t: (_ for _ in ()).throw(OSError()))
    assert marcador_rojos.publicar(LUNES) == 0
    monkeypatch.setattr(slack_writer, "post_card", real)
    assert marcador_rojos.publicar(LUNES + timedelta(minutes=15)) == 1
    assert marcador_rojos.publicar(LUNES + timedelta(minutes=30)) == 0
    fila = marcador()
    assert (fila["estado"], fila["intentos"], len(slack)) == ("publicado", 2, 1)


def test_posted_but_not_written_down_is_still_never_posted_twice(listo, slack, monkeypatch):
    """Sale a Slack y la base falla al anotarlo: la fila se queda `reservado`, que sigue
    bloqueando un segundo marcador."""
    aviso()
    real = db.execute

    def execute(sql, *a, **k):
        if "estado = 'publicado'" in sql:
            raise psycopg.OperationalError("la base no contesta")
        return real(sql, *a, **k)

    monkeypatch.setattr(marcador_rojos.db, "execute", execute)
    assert marcador_rojos.publicar(LUNES) == 1
    monkeypatch.setattr(marcador_rojos.db, "execute", real)
    assert marcador()["estado"] == "reservado"
    assert marcador_rojos.publicar(LUNES + timedelta(minutes=15)) == 0
    assert len(slack) == 1


def test_posted_but_not_written_down_the_next_pass_stays_quiet(listo, slack):
    aviso()
    db.execute("insert into marcadores_rojos (semana, estado) values ('2026-12-07', 'reservado')")
    for minutos in (0, 15, 300):
        assert marcador_rojos.publicar(LUNES + timedelta(minutes=minutos)) == 0
    assert slack == []


# ---------------------------------------------------------------------------------
# Los frenos, y que nada lance
# ---------------------------------------------------------------------------------


def test_the_kill_switch_stops_it_and_leaves_one_trace(listo, slack):
    ajuste("kill_switch", True)
    aviso()
    for _ in range(3):
        assert marcador_rojos.publicar(LUNES) == 0
    assert slack == []
    paradas = db.fetch_one(
        "select count(*) as n from agent_actions where action = 'marcador_rojos_parada'"
    )["n"]
    assert paradas == 1
    # Sin gastar la semana: al quitar la parada, sale.
    ajuste("kill_switch", False)
    assert marcador_rojos.publicar(LUNES) == 1


def test_over_the_monthly_budget_nothing_goes_out(listo, slack, monkeypatch):
    def tope():
        raise marcador_rojos.guards.MonthlyBudgetExceeded("tope mensual")

    monkeypatch.setattr(marcador_rojos.guards, "check_monthly_budget", tope)
    aviso()
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == [] and marcador() is None


@pytest.mark.parametrize("falta", ["HANDOFF_SLACK_BOT_TOKEN", "HANDOFF_SLACK_CHANNEL_ID"])
def test_without_a_bot_or_a_channel_nothing_is_published_and_the_week_is_kept(
    listo, slack, monkeypatch, falta
):
    monkeypatch.delenv(falta)
    aviso()
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == [] and marcador() is None


def test_if_the_count_fails_nothing_is_posted_and_the_week_is_not_spent(listo, slack, monkeypatch):
    aviso()

    def boom(semana, corte):
        raise psycopg.OperationalError("la base no contesta")

    real = marcador_rojos.contar
    monkeypatch.setattr(marcador_rojos, "contar", boom)
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == [] and marcador() is None
    monkeypatch.setattr(marcador_rojos, "contar", real)
    assert marcador_rojos.publicar(LUNES + timedelta(minutes=15)) == 1


def test_with_the_database_down_it_stays_quiet_and_does_not_raise(slack, monkeypatch):
    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    caida = SimpleNamespace(fetch_one=boom, fetch_all=boom, execute=boom)
    monkeypatch.setattr(marcador_rojos, "db", caida)
    monkeypatch.setattr(rojos, "db_config", SimpleNamespace(value=boom))
    assert marcador_rojos.publicar(LUNES) == 0
    # Y aunque el interruptor se leyera encendido: la base sigue caída, no lanza.
    monkeypatch.setattr(marcador_rojos, "activo", lambda: True)
    assert marcador_rojos.publicar(LUNES) == 0
    assert slack == []


def test_an_unexpected_failure_never_escapes(listo, monkeypatch):
    def boom(now):
        raise RuntimeError("algo inesperado")

    monkeypatch.setattr(marcador_rojos, "_publicar", boom)
    assert marcador_rojos.publicar(LUNES) == 0


# ---------------------------------------------------------------------------------
# El bucle
# ---------------------------------------------------------------------------------


def test_the_loop_checks_it_right_after_the_weekly_report():
    fuente = inspect.getsource(loop.run_loop)
    assert fuente.count("_marcador_rojos()") == 1
    assert fuente.index("_reporte_contratando()") < fuente.index("_marcador_rojos()")


def test_the_loop_step_calls_it_and_survives_its_failure(monkeypatch, caplog):
    llamadas = []
    monkeypatch.setattr(marcador_rojos, "publicar", lambda: llamadas.append(1) or 1)
    loop._marcador_rojos()
    assert llamadas == [1]

    def boom():
        raise RuntimeError("ledger caído")

    monkeypatch.setattr(marcador_rojos, "publicar", boom)
    loop._marcador_rojos()  # no lanza
    assert "marcador semanal fallido" in caplog.text
