"""Alguien ya contactado que vuelve con una necesidad nueva (punto 10,
`delivery/reaviso.py` y su enganche en `signals/alertas.py`).

Lo que cuidan estos tests:

1. Apagado (como nace), nada cambia: la señal nueva se sigue omitiendo por la ventana de
   la misma persona.
2. Encendido, vuelve en rojo, con su historia en inglés, y apuntada como reaviso.
3. Solo una señal NUEVA y posterior al contacto, y como mucho una vez por ventana: las
   reglas contra duplicados de la misma necesidad no se aflojan.
4. Nada de esto puede costar una alerta: si el reaviso falla, la señal sigue el camino
   de siempre; y un fallo de Slack no lo gasta ni lo duplica.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg
import pytest

from handoff_agent import db, ledger
from handoff_agent.delivery import alerta_card, prioridad, reaviso, rojos
from handoff_agent.signals import alertas
from tests.test_alertas import (
    LectorConNombres,
    estado,
    principal_hilo,
    respuesta_hilo,
    senal,
)
from tests.test_panel_rls import ALLOWED, as_user
from tests.test_rojos import ajuste, persona

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def slack(monkeypatch, conn, restore_config):
    """Bot configurado y `post_card` sustituido, como en `test_alertas.py`. `falla` hace
    que Slack rechace la publicación."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "CHANDOFF")
    caja = SimpleNamespace(posted=[], falla=False)

    def post_card(blocks, text):
        if caja.falla:
            raise RuntimeError("slack is down")
        caja.posted.append(
            {"blocks": blocks, "text": text, "json": json.dumps(blocks, ensure_ascii=False)}
        )
        return "CHANDOFF", f"1700000000.{len(caja.posted):06d}"

    monkeypatch.setattr(alertas.slack_writer, "post_card", post_card)
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)
    return caja


@pytest.fixture
def encendido(slack):
    ajuste("rojos_reaviso_activo", True)
    return slack


def contactar(pid: str, hace_horas: float) -> datetime:
    """Alguien pulsó "Contacted" sobre la persona hace `hace_horas` horas."""
    cuando = datetime.now(UTC) - timedelta(hours=hace_horas)
    ledger.record_action("boton_pulsado", {"accion": "contactado"}, prospect_id=pid)
    db.execute(
        "update agent_actions set created_at = %s where action = 'boton_pulsado' "
        "and prospect_id = %s and created_at > %s",
        (cuando, pid, datetime.now(UTC) - timedelta(minutes=1)),
    )
    db.execute("update prospects set state = 'contactado' where id = %s", (pid,))
    return cuando


def alerta_previa(user="UADA", hace_horas=48.0) -> str:
    """Una alerta suya ya publicada hace `hace_horas` horas (dentro de la ventana de la
    misma persona, que es de 7 días)."""
    ts = senal(user=user, horas=hace_horas, cita="we need a support rep")
    db.execute(
        "update message_signals set alerta_estado = 'publicada', alerta_channel_id = 'CHANDOFF', "
        "alerta_ts = '1600000000.000001', alerta_at = %s where ts = %s",
        (datetime.now(UTC) - timedelta(hours=hace_horas), ts),
    )
    return ts


def vuelve(hace_alerta=48.0, hace_contacto=24.0, **nueva) -> tuple[str, str]:
    """El caso entero: salió una alerta suya, se la contactó, y ahora escribe otra cosa."""
    pid = persona()
    alerta_previa(hace_horas=hace_alerta)
    contactar(pid, hace_contacto)
    return pid, senal(user="UADA", cita="now we need two SDRs", tipo="ventas", **nueva)


def rojos_de(pid):
    return db.fetch_all(
        "select * from avisos_rojos where prospect_id = %s order by created_at", (pid,)
    )


def reavisos():
    return db.fetch_all("select * from agent_actions where action = %s", (reaviso.ACCION,))


# ---------------------------------------------------------------------------------
# Apagado, nada cambia
# ---------------------------------------------------------------------------------


def test_it_ships_switched_off_and_the_new_signal_is_still_held_back(slack):
    _, ts = vuelve()
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"
    assert slack.posted == [] and reavisos() == []


def test_switched_off_a_contacted_person_alerts_exactly_as_before(slack):
    """Sin alerta previa la señal sale, como siempre: sin historia y con el nivel que da
    su confianza."""
    pid = persona()
    contactar(pid, 24)
    senal(user="UADA", confianza="media")
    assert alertas.publicar_pendientes() == 1
    (alerta,) = slack.posted
    assert "Contacted before" not in alerta["json"]
    assert alerta["blocks"][0]["text"]["text"].startswith("🟡 *TODAY*")
    assert rojos_de(pid) == []


# ---------------------------------------------------------------------------------
# Encendido: vuelve en rojo y con su historia
# ---------------------------------------------------------------------------------


def test_a_contacted_person_with_a_new_need_comes_back_red_with_their_history(encendido):
    pid, ts = vuelve(hace_contacto=24.0)
    assert alertas.publicar_pendientes() == 1
    (alerta,) = encendido.posted
    assert alerta["blocks"][0]["text"]["text"].startswith("🔴 *ACT NOW* · 🗣️ *THEY ASKED · sales*")
    historia = alerta["blocks"][1]
    assert historia["type"] == "context"
    texto = historia["elements"][0]["text"]
    assert texto.startswith("🔁 *Contacted before* · marked Contacted on ")
    assert "no outcome recorded" in texto
    assert alerta["text"].startswith("🔴 Act now · They asked: sales")
    assert alerta["text"].endswith("· contacted before")
    # Los botones siguen donde estaban: la historia va arriba, no los empuja fuera.
    assert [b["type"] for b in alerta["blocks"]][:4] == ["section", "context", "section", "context"]
    assert any(b["type"] == "actions" for b in alerta["blocks"])

    assert estado(ts)["alerta_estado"] == "publicada"
    (apunte,) = rojos_de(pid)
    assert (apunte["reaviso"], apunte["estado"], apunte["tipo"]) == (True, "abierto", "pidieron")
    (anotado,) = reavisos()
    assert str(anotado["prospect_id"]) == pid


def test_it_comes_back_red_even_when_the_detector_was_only_fairly_sure(encendido):
    pid, _ = vuelve(confianza="media")
    assert alertas.publicar_pendientes() == 1
    assert encendido.posted[0]["blocks"][0]["text"]["text"].startswith("🔴 *ACT NOW*")
    assert rojos_de(pid)[0]["reaviso"] is True


def test_the_last_outcome_is_shown_when_there_is_one(encendido):
    pid, _ = vuelve(hace_contacto=72.0, hace_alerta=96.0)
    db.execute(
        "insert into resultados_contacto (prospect_id, channel_id, message_ts, contactado_at, "
        "resultado, resultado_at) values (%s, 'CHANDOFF', '1.1', %s, 'esperando_respuesta', %s)",
        (
            pid,
            datetime.now(UTC) - timedelta(hours=72),
            datetime.now(UTC) - timedelta(hours=70),
        ),
    )
    assert alertas.publicar_pendientes() == 1
    texto = encendido.posted[0]["blocks"][1]["elements"][0]["text"]
    assert "(3 days ago)" in texto
    assert "last outcome: *Waiting on their reply* (" in texto


def test_a_person_in_a_thread_alert_carries_their_own_history(encendido):
    pid = persona(user="U1", nombre="Ada Ruiz")
    otra = persona(user="U2", nombre="Bo Chen")
    contactar(pid, 24)
    hilo = principal_hilo()
    respuesta_hilo(hilo, "U1", 0.5)
    respuesta_hilo(hilo, "U2", 0.4)
    assert alertas.publicar_pendientes(LectorConNombres()) == 1
    (alerta,) = encendido.posted
    secciones = [b["text"]["text"] for b in alerta["blocks"] if b["type"] == "section"]
    (de_ada,) = [s for s in secciones if "Ada Ruiz" in s]
    (de_bo,) = [s for s in secciones if "Bo Chen" in s]
    assert "🔁 *Contacted before*" in de_ada and "Contacted before" not in de_bo
    assert rojos_de(pid)[0]["reaviso"] is True
    assert rojos_de(otra)[0]["reaviso"] is False


# ---------------------------------------------------------------------------------
# Solo una señal nueva, y como mucho una vez
# ---------------------------------------------------------------------------------


def test_what_they_said_before_the_contact_does_not_bring_them_back(encendido):
    """El mensaje es anterior a "Contacted": esa necesidad ya se atendió."""
    pid = persona()
    alerta_previa(hace_horas=48)
    contactar(pid, 1)
    ts = senal(user="UADA", horas=3, cita="also need an assistant")
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"
    assert reavisos() == []


def test_a_person_comes_back_only_once_and_running_twice_changes_nothing(encendido):
    pid, _ = vuelve()
    assert alertas.publicar_pendientes() == 1
    assert alertas.publicar_pendientes() == 0
    otra = senal(user="UADA", cita="and a bookkeeper too", tipo="contabilidad")
    assert alertas.publicar_pendientes() == 0
    assert estado(otra)["alerta_motivo"] == "same_person_window"
    assert len(encendido.posted) == 1 and len(reavisos()) == 1 and len(rojos_de(pid)) == 1


def test_two_new_signals_in_the_same_pass_bring_them_back_once(encendido):
    pid, primera = vuelve(horas=0.2)
    segunda = senal(user="UADA", horas=0.1, cita="and a bookkeeper too", tipo="contabilidad")
    assert alertas.publicar_pendientes() == 1
    motivos = {estado(primera)["alerta_motivo"], estado(segunda)["alerta_motivo"]}
    assert motivos == {None, "same_person_window"}
    assert len(encendido.posted) == 1 and len(rojos_de(pid)) == 1


def test_being_marked_contacted_again_does_not_reopen_the_window(encendido):
    """Dentro de la ventana vuelve una vez, aunque en medio la vuelvan a contactar."""
    pid, _ = vuelve()
    assert alertas.publicar_pendientes() == 1
    # Lo publicado y el segundo "Contacted", llevados al pasado para que la señal
    # siguiente sea posterior a los dos.
    db.execute("update message_signals set alerta_at = alerta_at - interval '2 hours'")
    contactar(pid, 1)
    persona_fila = db.fetch_one("select * from prospects where id = %s", (pid,))
    nueva = {"ts": f"{time.time():.6f}", "confianza": "alta"}
    assert reaviso.de(persona_fila, nueva) is None
    # Pasada la ventana, sí puede volver.
    db.execute("update avisos_rojos set publicado_at = publicado_at - interval '3 days'")
    db.execute(
        "update agent_actions set created_at = created_at - interval '3 days' where action = %s",
        (reaviso.ACCION,),
    )
    ajuste("rojos_reaviso_dias", 2)
    assert reaviso.de(persona_fila, nueva) is not None


def test_an_alert_that_already_went_out_after_the_contact_is_the_new_need(encendido):
    """Si desde el contacto ya salió una alerta suya, esa era la necesidad nueva: lo que
    venga detrás no es un reaviso y lo frena la ventana de siempre."""
    pid = persona()
    contactar(pid, 30)
    alerta_previa(hace_horas=20)
    ts = senal(user="UADA", cita="now we need two SDRs")
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"


@pytest.mark.parametrize(
    "preparar",
    [
        # Marcada contactada desde el panel: no hay pulsación, no se sabe cuándo.
        lambda pid: db.execute("update prospects set state = 'contactado' where id = %s", (pid,)),
        # Se pulsó, pero la ficha ya no dice contactado.
        lambda pid: (
            contactar(pid, 24),
            db.execute("update prospects set state = 'investigado' where id = %s", (pid,)),
        ),
    ],
)
def test_without_a_known_contact_nobody_comes_back(encendido, preparar):
    pid = persona()
    alerta_previa()
    preparar(pid)
    ts = senal(user="UADA", cita="now we need two SDRs")
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"


def test_a_low_confidence_signal_does_not_bring_anyone_back(encendido):
    _, ts = vuelve(confianza="baja")
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"


def test_a_discarded_person_never_comes_back(encendido):
    pid, ts = vuelve()
    db.execute("update prospects set state = 'descartado' where id = %s", (pid,))
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "discarded"


@pytest.mark.parametrize("clave", ["prioridad_activa", "rojos_registro_activo"])
def test_without_red_marks_or_registry_there_is_no_comeback(encendido, clave):
    """Un reaviso es un aviso rojo apuntado: sin marca o sin registro, las reglas de
    siempre."""
    ajuste(clave, False)
    _, ts = vuelve()
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_motivo"] == "same_person_window"


def test_the_daily_cap_still_counts_a_comeback(encendido):
    ajuste("alertas_por_dia", 0)
    _, ts = vuelve()
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_estado"] is None and encendido.posted == []


# ---------------------------------------------------------------------------------
# Nunca cuesta una alerta
# ---------------------------------------------------------------------------------


def test_if_the_history_cannot_be_read_the_signal_follows_the_usual_rules(encendido, monkeypatch):
    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(reaviso.rojos, "historial", boom)
    pid = persona()
    contactar(pid, 24)
    senal(user="UADA")
    assert alertas.publicar_pendientes() == 1
    assert "Contacted before" not in encendido.posted[0]["json"]
    assert rojos_de(pid)[0]["reaviso"] is False


def test_deciding_never_raises(encendido, monkeypatch):
    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(reaviso, "db", SimpleNamespace(fetch_one=boom, fetch_all=boom))
    pid = persona()
    contactar(pid, 24)
    fila = db.fetch_one("select * from prospects where id = %s", (pid,))
    assert reaviso.de(fila, {"ts": f"{time.time():.6f}", "confianza": "alta"}) is None
    assert reaviso.de(None, {"ts": "x", "confianza": "alta"}) is None
    assert reaviso.de(fila, {"ts": "not-a-ts", "confianza": "alta"}) is None


def test_a_slack_failure_does_not_spend_the_comeback(encendido):
    pid, ts = vuelve()
    encendido.falla = True
    assert alertas.publicar_pendientes() == 0
    assert estado(ts)["alerta_estado"] is None
    assert reavisos() == [] and rojos_de(pid) == []
    encendido.falla = False
    assert alertas.publicar_pendientes() == 1
    assert "Contacted before" in encendido.posted[0]["json"]
    assert len(reavisos()) == 1


def test_a_ledger_failure_after_publishing_does_not_break_the_pass(encendido, monkeypatch):
    def boom(*a, **k):
        raise psycopg.OperationalError("la base no contesta")

    pid, ts = vuelve()
    monkeypatch.setattr(reaviso, "ledger", SimpleNamespace(record_action=boom))
    assert alertas.publicar_pendientes() == 1
    assert estado(ts)["alerta_estado"] == "publicada"
    # La fila de `avisos_rojos` basta para que no vuelva a volver.
    assert rojos_de(pid)[0]["reaviso"] is True
    senal(user="UADA", cita="and a bookkeeper too")
    assert alertas.publicar_pendientes() == 0


# ---------------------------------------------------------------------------------
# La línea de la historia
# ---------------------------------------------------------------------------------


def test_the_history_line_reads_in_plain_english(conn):
    ahora = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    contacto = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    sin = reaviso.linea(reaviso.Vuelta(contacto), ahora)
    assert sin == (
        "🔁 *Contacted before* · marked Contacted on Dec 3 (12 days ago) · no outcome recorded"
    )
    con = reaviso.linea(
        reaviso.Vuelta(contacto, rojos.LLAMADA_AGENDADA, datetime(2026, 12, 5, 16, tzinfo=UTC)),
        ahora,
    )
    assert con.endswith("· last outcome: *Call booked* (Dec 5)")
    ayer = reaviso.linea(reaviso.Vuelta(datetime(2026, 12, 14, 16, tzinfo=UTC)), ahora)
    assert "(yesterday)" in ayer
    hoy = reaviso.linea(reaviso.Vuelta(datetime(2026, 12, 15, 14, tzinfo=UTC)), ahora)
    assert "(today)" in hoy
    viejo = reaviso.linea(reaviso.Vuelta(datetime(2025, 11, 20, 16, tzinfo=UTC)), ahora)
    assert "on Nov 20, 2025 (" in viejo


def test_the_date_is_the_one_in_the_configured_time_zone(conn, restore_config):
    """Las 02:00 UTC del día 4 son todavía el día 3 en Nueva York."""
    ahora = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
    texto = reaviso.linea(reaviso.Vuelta(datetime(2026, 12, 4, 2, 0, tzinfo=UTC)), ahora)
    assert "on Dec 3 (12 days ago)" in texto


def test_an_outcome_that_is_not_one_of_ours_is_never_printed(conn):
    texto = reaviso.linea(reaviso.Vuelta(datetime(2026, 12, 3, tzinfo=UTC), "<!channel>"))
    assert "channel" not in texto and "no outcome recorded" in texto


def test_the_line_never_raises(conn):
    assert reaviso.linea(SimpleNamespace(contactado_at="ayer")) == reaviso.LINEA_MINIMA


def test_the_card_puts_the_history_right_under_the_header(conn):
    senal_ = {"tipo": "soporte", "cita": "we need a rep", "slack_user_id": "U1"}
    persona_ = {"id": "11111111-1111-1111-1111-111111111111", "full_name": "Ada Ruiz"}
    sin = alerta_card.build(senal_, persona_, None, None, prioridad=prioridad.AHORA)
    con = alerta_card.build(
        senal_, persona_, None, None, prioridad=prioridad.AHORA, historia="🔁 *Contacted before*"
    )
    assert con[0] == sin[0] and con[2:] == sin[1:]
    assert con[1] == {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": "🔁 *Contacted before*"}],
    }


# ---------------------------------------------------------------------------------
# La ventana (0058)
# ---------------------------------------------------------------------------------


def test_the_window_ships_at_seven_days_and_a_bad_value_is_the_default(conn, restore_config):
    assert db.fetch_one("select value from config where key = 'rojos_reaviso_dias'")["value"] == 7
    assert reaviso.dias() == reaviso.DIAS == 7
    ajuste("rojos_reaviso_dias", 14)
    assert reaviso.dias() == 14
    for malo in (0, "soon", True):
        ajuste("rojos_reaviso_dias", malo)
        assert reaviso.dias() == 7


def test_the_panel_can_set_the_window_but_only_to_something_that_makes_sense(conn, restore_config):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    as_user(ALLOWED, "update config set value = '14'::jsonb where key = 'rojos_reaviso_dias'")
    assert db.fetch_one("select value from config where key = 'rojos_reaviso_dias'")["value"] == 14
    for malo in (0, 91, 2.5, "soon", True):
        with pytest.raises(psycopg.errors.Error):
            as_user(
                ALLOWED,
                "update config set value = %s::jsonb where key = 'rojos_reaviso_dias'",
                (json.dumps(malo),),
            )
    assert db.fetch_one("select value from config where key = 'rojos_reaviso_dias'")["value"] == 14
