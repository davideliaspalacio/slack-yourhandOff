"""La fila de botones de una persona, de punta a punta: del aviso publicado al clic.

AG vio dos alertas seguidas con botones distintos. Aquí se publica cada tipo de aviso
sobre una persona con su publicador de verdad, y se comprueba que todos llevan la misma
fila y que un clic sobre ella llega al receptor (`web/app.py`), cambia a la persona y
repinta la tarjeta -- tenga la forma y la prioridad que tenga, también un FYI.
"""

import json
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from handoff_agent import db
from handoff_agent.delivery import alerta_card, card, slack_writer
from handoff_agent.ingest import watcher
from handoff_agent.signals import alertas, eventos, miembros
from handoff_agent.slack_client import SlackUnavailable
from handoff_agent.tools import prospects
from handoff_agent.web import app as web_app
from tests.slack_fakes import FakeReader
from tests.test_web_buttons import CHANNEL, SECRET, _post

DUENO = "UANTHONY"
INTROS = "C0INTROS"
PANEL = "https://panel.example.com"
FILA_COMPLETA = ["Contacted", "Discard", "Open in panel", "View original message"]


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """El bot de Handoff configurado y Slack sustituido: lo publicado y lo repintado
    quedan en dos listas. Sin saludo sugerido: es lo único de aquí que llama al modelo."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("PANEL_URL", PANEL)
    publicados, repintados = [], []

    def post_card(blocks, text):
        # Ida y vuelta por JSON, como en Slack: lo que vuelve con el clic no son los
        # mismos objetos que se mandaron.
        publicados.append({"blocks": json.loads(json.dumps(blocks)), "text": text})
        return CHANNEL, f"1700000000.{len(publicados):06d}"

    def update_card(channel, ts, blocks, text):
        repintados.append({"channel": channel, "ts": ts, "blocks": blocks, "text": text})

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    monkeypatch.setattr(slack_writer, "update_card", update_card)
    monkeypatch.setattr(alertas.procesar, "procesar_pendientes", list)
    monkeypatch.setattr(eventos.saludo, "sugerir", lambda *a, **k: None)
    return type("Slack", (), {"publicados": publicados, "repintados": repintados})


@pytest.fixture
def client():
    return TestClient(web_app.app)


@pytest.fixture
def lector():
    reader = FakeReader(owner=DUENO)
    reader.add_profile("UDANA", "Dana Reyes", title="COO at Northwind")
    reader.add_profile("UMIKE", "Mike Black", title="CEO at Hauler")
    return reader


def mensaje(user, texto, canal="C1", thread_ts=None, hace=60.0):
    ts = f"{time.time() - hace:.6f}"
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts, status) "
        "values (%s, %s, %s, %s, %s, 'pendiente_scoring')",
        (canal, ts, user, texto, thread_ts),
    )
    return ts


def senal(user, cita, tipo="reclutamiento", thread_ts=None, hace=60.0, confianza="alta"):
    ts = mensaje(user, cita, thread_ts=thread_ts, hace=hace)
    db.execute(
        "insert into message_signals (channel_id, ts, detectada, tipo, cita, confianza, thread_ts) "
        "values ('C1', %s, true, %s, %s, %s, %s)",
        (ts, tipo, cita, confianza, thread_ts),
    )
    return ts


def ficha(user):
    return db.fetch_one(
        "select id::text as id, full_name, state::text as state from prospects "
        "where slack_user_id = %s",
        (user,),
    )


def filas(blocks):
    return [b for b in blocks if b["type"] == "actions"]


def textos(fila):
    return [e["text"]["text"] for e in fila["elements"]]


def pulsar(client, aviso, accion, fila=None, ts="1700000000.000001"):
    """El clic tal como lo manda Slack: la acción con su `value` y el `block_id` de la
    fila pulsada, y el mensaje entero con sus bloques."""
    fila = fila or filas(aviso["blocks"])[0]
    boton = next(e for e in fila["elements"] if e["action_id"] == accion)
    payload = {
        "type": "block_actions",
        "user": {"id": "U0ANTHONY", "username": "anthony"},
        "channel": {"id": CHANNEL},
        "actions": [
            {"action_id": accion, "value": boton["value"], "block_id": fila.get("block_id")}
        ],
        "message": {"ts": ts, "blocks": aviso["blocks"]},
    }
    # Codificado como lo manda Slack: las citas llevan "&" y "<" de sobra.
    respuesta = _post(client, urlencode({"payload": json.dumps(payload)}).encode())
    assert respuesta.status_code == 200
    return respuesta


def cabecera(blocks):
    return blocks[0]["text"]["text"]


def nota(blocks):
    return blocks[-1]["elements"][0]["text"]


# ---------------------------------------------------------------------------------
# Todos los avisos sobre una persona llevan la misma fila
# ---------------------------------------------------------------------------------


def publicar_alerta(lector):
    senal("UDANA", "we need a recruiter for 3 roles")
    assert alertas.publicar_pendientes(lector) == 1


def publicar_presentacion(lector):
    db.execute(
        "update config set value = %s::jsonb where key = 'canal_presentaciones'",
        (json.dumps(INTROS),),
    )
    mensaje("UDANA", "Hi all, I run ops at Northwind", canal=INTROS)
    assert eventos.publicar_pendientes(lector) == 1


def publicar_mencion(lector):
    mensaje("UDANA", f"hey <@{DUENO}> quick question")
    assert eventos.publicar_pendientes(lector) == 1


def publicar_miembro_nuevo(lector):
    lector.set_members("C1", "U1")
    watcher.watch_tick(lector, ["C1"], lookback_hours=1, now=lambda: 1_726_000_000.0)
    lector.set_members("C1", "U1", "UDANA")
    watcher.watch_tick(lector, ["C1"], lookback_hours=1, now=lambda: 1_726_000_000.0)
    db.execute("update research_jobs set status = 'hecho', finished_at = now()")
    assert miembros.publicar_pendientes(lector) == 1


PUBLICADORES = {
    "they_asked": (publicar_alerta, FILA_COMPLETA),
    "introduction": (publicar_presentacion, FILA_COMPLETA),
    "mention": (publicar_mencion, FILA_COMPLETA),
    # Quien acaba de entrar no ha escrito nada: no hay mensaje original que abrir.
    "new_member": (publicar_miembro_nuevo, FILA_COMPLETA[:3]),
}


@pytest.mark.parametrize("tipo", PUBLICADORES)
def test_every_alert_about_a_person_carries_the_same_row_and_a_name(
    conn, slack, lector, restore_config, tipo
):
    """Nadie tenía ficha al publicarse el aviso (el research no había llegado): es el
    caso en que la tarjeta salía con un solo botón y con el código de usuario."""
    publicar, esperada = PUBLICADORES[tipo]
    assert ficha("UDANA") is None
    publicar(lector)
    (aviso,) = slack.publicados
    persona = ficha("UDANA")
    assert persona["full_name"] == "Dana Reyes"
    (fila,) = filas(aviso["blocks"])
    assert textos(fila) == esperada
    permalink = fila["elements"][-1]["url"] if len(esperada) == 4 else None
    assert fila == card.bloque_botones(persona["id"], permalink)
    volcado = json.dumps(aviso["blocks"]) + aviso["text"]
    assert "*Dana Reyes*" in volcado and "UDANA" not in volcado


@pytest.mark.parametrize("tipo", PUBLICADORES)
@pytest.mark.parametrize(
    "accion, estado, texto",
    [("descartar", "descartado", "Discarded"), ("contactado", "contactado", "contacted")],
)
def test_a_click_works_from_every_kind_of_alert(
    conn, slack, lector, client, restore_config, tipo, accion, estado, texto
):
    PUBLICADORES[tipo][0](lector)
    (aviso,) = slack.publicados
    pulsar(client, aviso, accion)
    assert ficha("UDANA")["state"] == estado
    (repintado,) = slack.repintados
    assert repintado["channel"] == CHANNEL and repintado["ts"] == "1700000000.000001"
    # Sin botones, sin marca de prioridad y con la nota de quién lo hizo.
    assert filas(repintado["blocks"]) == []
    assert texto in nota(repintado["blocks"]) and "<@U0ANTHONY>" in nota(repintado["blocks"])
    assert not cabecera(repintado["blocks"]).startswith(("🔴", "🟡", "⚪"))
    # Lo demás de la tarjeta sigue ahí.
    assert "*Dana Reyes*" in cabecera(repintado["blocks"])
    accion_registrada = db.fetch_one(
        "select payload, prospect_id::text as p from agent_actions where action = 'boton_pulsado'"
    )
    assert accion_registrada["payload"]["accion"] == accion
    assert accion_registrada["p"] == ficha("UDANA")["id"]


def test_discard_on_an_fyi_card_repaints_it_like_the_others(conn, slack, lector, client):
    """El miembro nuevo sin research es un FYI: también se puede descartar, y al hacerlo
    pierde la marca "FYI" igual que otra perdería "ACT NOW"."""
    publicar_miembro_nuevo(lector)
    (aviso,) = slack.publicados
    assert cabecera(aviso["blocks"]).startswith("⚪ *FYI* · 🆕 *NEW MEMBER · welcome them*")
    pulsar(client, aviso, "descartar")
    assert ficha("UDANA")["state"] == "descartado"
    (repintado,) = slack.repintados
    assert cabecera(repintado["blocks"]).startswith("🆕 *NEW MEMBER · welcome them*")
    assert filas(repintado["blocks"]) == []
    assert nota(repintado["blocks"]).startswith("🚫 Discarded: won't show up again · by ")


def test_discard_on_an_introduction_card_works_end_to_end(
    conn, slack, lector, client, restore_config
):
    publicar_presentacion(lector)
    (aviso,) = slack.publicados
    assert "NEW INTRODUCTION" in cabecera(aviso["blocks"])
    pulsar(client, aviso, "descartar")
    assert ficha("UDANA")["state"] == "descartado"
    (repintado,) = slack.repintados
    assert cabecera(repintado["blocks"]).startswith("👋 *NEW INTRODUCTION · say hi*")
    assert filas(repintado["blocks"]) == []
    # Y un descartado ya no genera más avisos.
    mensaje("UDANA", f"<@{DUENO}> one more thing", hace=10)
    assert eventos.publicar_pendientes(lector) == 0


def test_a_click_from_another_channel_is_still_refused(conn, slack, lector, client, monkeypatch):
    publicar_alerta(lector)
    (aviso,) = slack.publicados
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "COTRO")
    pulsar(client, aviso, "descartar")
    assert ficha("UDANA")["state"] == "nuevo" and slack.repintados == []


# ---------------------------------------------------------------------------------
# El nombre
# ---------------------------------------------------------------------------------


class SinPerfil(FakeReader):
    def user_profile(self, user_id):
        raise SlackUnavailable("users_info: internal_error")


def test_a_card_posted_without_a_name_gets_it_when_it_is_next_updated(conn, slack, client):
    """Slack no dio el perfil al publicar: la tarjeta dice "A club member". Cuando el
    research llega guarda el nombre, y el siguiente repintado lo pone."""
    senal("UDANA", "we need a recruiter")
    assert alertas.publicar_pendientes(SinPerfil(owner=DUENO)) == 1
    (aviso,) = slack.publicados
    assert "*A club member*" in cabecera(aviso["blocks"])
    assert textos(filas(aviso["blocks"])[0]) == FILA_COMPLETA
    # Lo que hace el research al leer el perfil (`research/worker.py`).
    prospects.upsert_prospect("UDANA", full_name="Dana <!channel> Reyes")
    pulsar(client, aviso, "contactado")
    (repintado,) = slack.repintados
    assert "*Dana &lt;!channel&gt; Reyes*" in cabecera(repintado["blocks"])
    assert "A club member" not in json.dumps(repintado["blocks"])


def test_a_name_still_unknown_stays_a_club_member_after_the_click(conn, slack, client):
    senal("UDANA", "we need a recruiter")
    alertas.publicar_pendientes(SinPerfil(owner=DUENO))
    pulsar(client, slack.publicados[0], "descartar")
    assert "*A club member*" in cabecera(slack.repintados[0]["blocks"])


# ---------------------------------------------------------------------------------
# La alerta de un hilo: una fila por persona
# ---------------------------------------------------------------------------------


def publicar_hilo(lector):
    hilo = mensaje("UP", "Anyone recommend a recruiting agency?", hace=3600)
    db.execute("update slack_messages set thread_ts = ts where ts = %s", (hilo,))
    senal("UDANA", "we need the same", thread_ts=hilo, hace=300)
    senal("UMIKE", "same here, 2 recruiters", thread_ts=hilo, hace=200)
    assert alertas.publicar_pendientes(lector) == 1


def test_each_person_in_a_thread_alert_has_their_own_full_row(conn, slack, lector):
    publicar_hilo(lector)
    (aviso,) = slack.publicados
    dana, mike = filas(aviso["blocks"])
    assert textos(dana) == textos(mike) == FILA_COMPLETA
    assert dana["block_id"] == f"persona:{ficha('UDANA')['id']}"
    assert mike["block_id"] == f"persona:{ficha('UMIKE')['id']}"
    assert dana["elements"][0]["value"] == ficha("UDANA")["id"]


def test_a_click_in_a_thread_alert_only_replaces_that_persons_row(conn, slack, lector, client):
    """Antes el repintado quitaba todas las filas: un clic sobre una persona se habría
    llevado los botones de la otra."""
    publicar_hilo(lector)
    (aviso,) = slack.publicados
    dana, mike = filas(aviso["blocks"])
    posicion = aviso["blocks"].index(dana)

    pulsar(client, aviso, "descartar", fila=dana)
    assert ficha("UDANA")["state"] == "descartado" and ficha("UMIKE")["state"] == "nuevo"
    primero = slack.repintados[0]["blocks"]
    # La nota ocupa el sitio de la fila de Dana; la de Mike sigue con sus botones.
    assert primero[posicion]["type"] == "context"
    assert "Discarded" in primero[posicion]["elements"][0]["text"]
    assert filas(primero) == [mike]
    assert len(primero) == len(aviso["blocks"])
    # Queda alguien por atender: la tarjeta sigue diciendo cuánto corre.
    assert cabecera(primero).startswith("🔴 *ACT NOW* · ")

    # El segundo clic llega con la tarjeta tal como quedó.
    pulsar(client, {"blocks": json.loads(json.dumps(primero))}, "contactado", fila=mike)
    assert ficha("UMIKE")["state"] == "contactado"
    segundo = slack.repintados[1]["blocks"]
    assert filas(segundo) == []
    notas = [b["elements"][0]["text"] for b in segundo if b["type"] == "context"]
    assert ["Discarded" in n for n in notas] == [True, False]
    assert "Marked as contacted" in notas[1]
    assert segundo.index(next(b for b in segundo if "contacted" in json.dumps(b))) > posicion
    # Ya no queda nadie: fuera la marca.
    assert cabecera(segundo).startswith("🗣️ *THEY ASKED")


def test_an_old_card_without_block_ids_is_repainted_as_before(conn, slack, lector, client):
    """Las tarjetas ya publicadas no llevan nuestro `block_id` (Slack les puso uno
    suyo): el clic sigue funcionando y se repinta como siempre."""
    publicar_alerta(lector)
    (aviso,) = slack.publicados
    for bloque, generado in zip(aviso["blocks"], ("aB1", "cD2", "eF3", "gH4", "iJ5"), strict=False):
        bloque["block_id"] = generado
    pulsar(client, aviso, "contactado")
    (repintado,) = slack.repintados
    assert filas(repintado["blocks"]) == []
    assert "Marked as contacted" in nota(repintado["blocks"])
    assert ficha("UDANA")["state"] == "contactado"


# ---------------------------------------------------------------------------------
# En un hilo, lo de una persona no toca a la de al lado
# ---------------------------------------------------------------------------------


def hilo_con_alguien_sin_ficha(permalink_del_primero):
    """Una alerta de hilo en la que el primero salió sin ficha -- no debería pasar, pero
    la tarjeta lo admite --: dice "A club member" y no tiene fila propia, o solo la del
    enlace. La segunda es Mike, con su ficha y su fila entera."""
    mike = prospects.upsert_prospect("UMIKE", full_name="Mike Black")
    blocks = alerta_card.build_hilo(
        "Anyone recommend a recruiting agency?",
        [
            {
                "senal": {"slack_user_id": "UX", "tipo": "reclutamiento", "cita": "we need it"},
                "person": None,
                "permalink": permalink_del_primero,
            },
            {
                "senal": {"slack_user_id": "UMIKE", "tipo": "reclutamiento", "cita": "same here"},
                "person": mike,
                "permalink": "https://fake.slack.com/archives/C1/p2",
            },
        ],
        prioridad="ahora",
    )
    return {"blocks": json.loads(json.dumps(blocks))}, mike


def test_a_click_never_puts_that_persons_name_on_someone_else(conn, slack, client):
    """El primero no tiene fila de botones que marque dónde acaba lo suyo: buscando hacia
    arriba desde la fila de Mike se llegaba a su "A club member" y se le ponía "Mike
    Black". La búsqueda se para en el bloque con el nombre de quien se pulsó."""
    aviso, _ = hilo_con_alguien_sin_ficha(None)
    assert len(filas(aviso["blocks"])) == 1
    pulsar(client, aviso, "contactado")
    repintado = json.dumps(slack.repintados[0]["blocks"])
    assert repintado.count("*A club member*") == 1
    assert repintado.count("Mike Black") == 1


def test_a_click_keeps_the_link_only_row_of_someone_else(conn, slack, client):
    """El primero solo tiene el enlace a su respuesta. Pulsar a Mike no se lo lleva: su
    fila queda donde estaba y la nota ocupa el sitio de la de Mike."""
    aviso, mike = hilo_con_alguien_sin_ficha("https://fake.slack.com/archives/C1/p1")
    del_primero, de_mike = filas(aviso["blocks"])
    assert textos(del_primero) == ["View original message"]
    posicion = aviso["blocks"].index(de_mike)
    pulsar(client, aviso, "descartar", fila=de_mike)
    repintado = slack.repintados[0]["blocks"]
    assert filas(repintado) == [del_primero]
    assert repintado[posicion]["type"] == "context"
    assert repintado[posicion]["block_id"] == f"hecho:{mike['id']}"
    assert "Discarded" in repintado[posicion]["elements"][0]["text"]
    assert json.dumps(repintado).count("*A club member*") == 1
    # Ya no queda nadie a quien marcar: fuera la marca de prioridad.
    assert cabecera(repintado).startswith("🗣️ *THEY ASKED")


def test_the_name_goes_only_to_the_person_clicked_when_both_lack_it(conn, slack, client):
    """Dos personas publicadas sin nombre; el research ya se lo puso a las dos. Cada clic
    pone el suyo, en su bloque."""
    dana = prospects.upsert_prospect("UDANA")
    mike = prospects.upsert_prospect("UMIKE")
    blocks = alerta_card.build_hilo(
        "Anyone?",
        [
            {"senal": {"tipo": "ventas", "cita": "we need it"}, "person": dana, "permalink": None},
            {"senal": {"tipo": "ventas", "cita": "us too"}, "person": mike, "permalink": None},
        ],
    )
    aviso = {"blocks": json.loads(json.dumps(blocks))}
    prospects.upsert_prospect("UDANA", full_name="Dana Reyes")
    prospects.upsert_prospect("UMIKE", full_name="Mike Black")
    pulsar(client, aviso, "contactado", fila=filas(aviso["blocks"])[1])
    repintado = slack.repintados[0]["blocks"]
    nombres = [b["text"]["text"] for b in repintado if b["type"] == "section"][2::2]
    assert nombres == ["*A club member*", "*Mike Black*"]
