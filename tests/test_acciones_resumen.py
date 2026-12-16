"""El menú de cada línea del resumen del día (0052): "Contacted", "Already replied",
"Not qualified" y "Discard", sin salir de Slack.

Lo que cuidan estos tests:

1. Que cada línea salga con su menú y sus opciones, y que ni con el máximo de personas
   se pase un solo tope de Slack.
2. Cada acción de punta a punta por la puerta de Slack: la firma, el cambio en la base,
   el apunte en el ledger, y que solo se repinte esa línea.
3. Que pulsar dos veces, o dos personas a la vez, deje lo mismo.
4. Que "Already replied" calle la conversación y que un mensaje nuevo la reabra.
5. Que "Not qualified" saque a la persona del resumen siguiente y de los avisos nuevos,
   y que quede distinto de un descarte sin más.
6. Que un valor desconocido o falsificado no haga nada.
"""

import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import psycopg
import pytest
from fastapi.testclient import TestClient

from handoff_agent import db
from handoff_agent.delivery import (
    acciones_linea,
    deliver,
    resumen_prioridad,
    seguimiento,
    slack_writer,
)
from handoff_agent.ingest import dms
from handoff_agent.web import app as web_app
from tests.slack_fakes import FakeReader
from tests.test_panel_rls import ALLOWED, STRANGER, as_user
from tests.test_resumen_prioridad import (
    CANAL,
    OWNER,
    ajuste,
    con_tarjeta,
    dm,
    menciona,
    persona,
    ts,
)
from tests.test_web_buttons import CHANNEL, SECRET, _post, _sign

AG = {"id": "UAG", "username": "anthony"}
EVA = {"id": "UEVA", "username": "eva"}

CONTACTED = {"text": {"type": "plain_text", "text": "Contacted"}}
REPLIED = {"text": {"type": "plain_text", "text": "Already replied"}}
NOT_QUALIFIED = {"text": {"type": "plain_text", "text": "Not qualified"}}
DISCARD = {"text": {"type": "plain_text", "text": "Discard"}}


@pytest.fixture
def slack(conn, restore_config, monkeypatch):
    """El bot de Handoff configurado y Slack sustituido: lo publicado y lo repintado
    quedan apuntados, y nada sale a la red. A cualquier hora toca resumen."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    ajuste("resumen_prioridad_hora", 0)
    apuntes = SimpleNamespace(publicados=[], repintados=[])

    def post_card(blocks, text):
        # Recién publicado: su `ts` es hasta donde llega un "Already replied".
        mensaje = {"ts": f"{time.time():.6f}", "blocks": blocks}
        apuntes.publicados.append(mensaje)
        return CHANNEL, mensaje["ts"]

    def update_card(channel, ts, blocks, text):
        apuntes.repintados.append({"channel": channel, "ts": ts, "blocks": blocks, "text": text})

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    monkeypatch.setattr(slack_writer, "update_card", update_card)
    monkeypatch.setattr(
        slack_writer,
        "card_permalink",
        lambda canal, ts: f"https://handoff.slack.com/archives/{canal}/p{ts.replace('.', '')}",
    )
    return apuntes


@pytest.fixture
def client(slack):
    return TestClient(web_app.app)


@pytest.fixture
def reader(slack):
    """El lector del Founders Club (falso), con los recordatorios de canal encendidos
    hace un mes, como en `test_resumen_prioridad`."""
    ajuste("leer_hilos", True)
    db.execute(
        "update config set updated_at = now() - interval '30 days' "
        "where key in ('seguimiento_hilos_activo', 'seguimiento_menciones_activo', 'leer_hilos')"
    )
    db.execute("insert into canales (channel_id, nombre) values (%s, 'founders-general')", (CANAL,))
    return FakeReader(owner=OWNER)


def resumen(slack, reader=None):
    """Publica el resumen de hoy y devuelve el mensaje, tal como lo tendría Slack."""
    assert resumen_prioridad.publicar(reader=reader) > 0
    return slack.publicados[-1]


def bloque(mensaje, block_id):
    (encontrado,) = [
        b for b in mensaje["blocks"] if isinstance(b, dict) and b.get("block_id") == block_id
    ]
    return encontrado


def con_menu(mensaje):
    return [b for b in mensaje["blocks"] if "accessory" in b]


def valor_de(mensaje, block_id, etiqueta):
    """El valor que Slack mandaría al elegir esa opción en esa línea."""
    accesorio = bloque(mensaje, block_id)["accessory"]
    if accesorio["type"] == "button":
        assert accesorio["text"]["text"] == etiqueta
        return accesorio["value"]
    (valor,) = [o["value"] for o in accesorio["options"] if o["text"]["text"] == etiqueta]
    return valor


def cuerpo(payload) -> bytes:
    """Como lo manda Slack: un formulario con el JSON en el campo `payload`."""
    return urlencode({"payload": json.dumps(payload)}).encode()


def enviar(client, payload):
    return _post(client, cuerpo(payload))


def pulsar(client, mensaje, block_id, etiqueta=None, valor=None, user=AG, channel=CHANNEL):
    """Un clic de verdad: el payload firmado que Slack manda, con el mensaje dentro."""
    valor = valor if valor is not None else valor_de(mensaje, block_id, etiqueta)
    accion = {"action_id": acciones_linea.ACTION_ID, "block_id": block_id}
    tipo = next(
        (
            b["accessory"]["type"]
            for b in mensaje["blocks"]
            if isinstance(b, dict) and b.get("block_id") == block_id and "accessory" in b
        ),
        "overflow",
    )
    if tipo == "button":
        accion |= {"type": "button", "value": valor}
    else:
        accion |= {"type": "overflow", "selected_option": {"value": valor}}
    payload = {
        "type": "block_actions",
        "user": user,
        "channel": {"id": channel},
        "actions": [accion],
        "message": {"ts": mensaje["ts"], "blocks": mensaje["blocks"], "text": "<!channel> x"},
    }
    return enviar(client, payload)


def hilo(reader, horas=50.0):
    """Un hilo que abrió él en el canal. Devuelve el `ts` de su principal."""
    raiz = ts(horas)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text) values (%s, %s, %s, 'hilo')",
        (CANAL, raiz, OWNER),
    )
    reader.post(CANAL, OWNER, "hilo", raiz)
    return raiz


def responde(reader, raiz, horas, user="USUNNY"):
    """Alguien contesta en ese hilo, y el watcher ya lo ha guardado."""
    marca = ts(horas)
    db.execute(
        "insert into slack_messages (channel_id, ts, user_id, text, thread_ts) "
        "values (%s, %s, %s, 'r', %s)",
        (CANAL, marca, user, raiz),
    )
    reader.reply(CANAL, raiz, user, "r", marca)
    return marca


def publicado_hace(mensaje, horas):
    """El mismo mensaje, como si el resumen hubiera salido hace `horas` horas."""
    return {**mensaje, "ts": ts(horas)}


def persona_en_base(pid):
    return db.fetch_one("select state::text, descarte_motivo from prospects where id = %s", (pid,))


def pulsaciones():
    return db.fetch_all(
        "select prospect_id::text as prospect_id, payload from agent_actions "
        "where action = 'boton_pulsado' order by created_at"
    )


def pendientes(dias=0, reader=None):
    """Las líneas que traería el resumen de dentro de `dias` días."""
    ahora = datetime.now(UTC) + timedelta(days=dias)
    return "\n".join(i.pintar() for i in resumen_prioridad.pendientes(ahora, reader))


# ---------------------------------------------------------------------------------
# Cómo sale: una línea, un bloque, un menú
# ---------------------------------------------------------------------------------


def test_a_person_line_is_its_own_block_with_a_menu(slack):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    assert [b["type"] for b in mensaje["blocks"]] == ["section", "section", "section", "context"]
    assert mensaje["blocks"][2] == {
        "type": "section",
        "block_id": f"ln|{ada}|-",
        "text": {
            "type": "mrkdwn",
            "text": (
                "• *Ada Ruiz* — Acme · high signal, fit 3/3 · today · "
                "<https://handoff.slack.com/archives/CHANDOFF/p1699999999000100|Open card>"
            ),
        },
        "accessory": {
            "type": "overflow",
            "action_id": "linea_menu",
            "options": [
                {**CONTACTED, "value": f"contactado|{ada}"},
                {**NOT_QUALIFIED, "value": f"no_califica|{ada}"},
                {**DISCARD, "value": f"descartar|{ada}"},
            ],
        },
    }
    # El título del nivel va solo, y el pie explica el menú.
    assert mensaje["blocks"][1]["text"]["text"].startswith("🔴 *ACT NOW*")
    assert "accessory" not in mensaje["blocks"][1]
    assert mensaje["blocks"][3]["elements"][0]["text"] == (
        "Use the ⋯ menu on a line to mark it Contacted, Already replied, Not qualified or "
        "Discard — it then drops off this list."
    )


def test_a_conversation_waiting_on_him_also_offers_already_replied(slack):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    accesorio = bloque(resumen(slack), f"ln|{ada}|dm:DADA")["accessory"]
    assert accesorio["options"] == [
        {**CONTACTED, "value": f"contactado|{ada}"},
        {**REPLIED, "value": "respondido|dm:DADA"},
        {**NOT_QUALIFIED, "value": f"no_califica|{ada}"},
        {**DISCARD, "value": f"descartar|{ada}"},
    ]


def test_already_replied_is_only_where_he_is_the_one_who_owes_a_reply(slack):
    """En "you wrote, no answer yet" es él quien espera; y a quien sale por estar ya
    marcado como contactado no se le ofrece "Contacted"."""
    bob = persona("UBOB", "Bob Lee", estado="nuevo")
    dm("DBOB", bob, "UBOB", de="dueno", horas=24 * 4)
    cleo = persona("UCLEO", "Cleo Diaz", estado="contactado")
    db.execute("update prospects set updated_at = now() - interval '9 days' where id = %s", (cleo,))
    mensaje = resumen(slack)

    def etiquetas(block_id):
        return [o["text"]["text"] for o in bloque(mensaje, block_id)["accessory"]["options"]]

    assert etiquetas(f"ln|{bob}|dm:DBOB") == ["Contacted", "Not qualified", "Discard"]
    assert etiquetas(f"ln|{cleo}|sc") == ["Not qualified", "Discard"]


def test_someone_without_a_file_only_gets_already_replied_as_a_button(reader, slack):
    """Sin ficha no hay a quién marcar: queda una sola acción, y para una no hace falta
    desplegar un menú."""
    reader.add_profile("UNORA", "Nora Free")
    marca = menciona(reader, "UNORA", 6)
    mensaje = resumen(slack, reader)
    assert bloque(mensaje, f"ln|-|mencion:{CANAL}:{marca}")["accessory"] == {
        "type": "button",
        "action_id": "linea_menu",
        "text": {"type": "plain_text", "text": "Already replied"},
        "value": f"respondido|mencion:{CANAL}:{marca}",
    }


def test_the_credential_line_has_no_menu(slack):
    db.execute(
        "insert into config (key, value) values ('lector_estado', %s::jsonb) "
        "on conflict (key) do update set value = excluded.value",
        (json.dumps({"ok": False, "en": "x", "error": "SlackAuthFailed"}),),
    )
    mensaje = resumen(slack)
    assert con_menu(mensaje) == []
    assert "I can no longer read Slack" in mensaje["blocks"][1]["text"]["text"]


def test_with_the_maximum_number_of_people_no_slack_limit_is_crossed(slack, monkeypatch):
    """El tope de líneas por nivel se puede subir hasta 20 desde Settings: 60 líneas, y
    Slack solo admite 50 bloques. Salen todas; las últimas, sin menú."""
    monkeypatch.setenv("PANEL_URL", "https://panel.example.com")
    ajuste("resumen_prioridad_max_por_nivel", 20)
    ajuste("seguimiento_max_por_resumen", 20)
    for i in range(20):
        con_tarjeta(f"UA{i}", f"Alta {i:02d} " + "&" * 200, "alta", empresa="&" * 200)
        con_tarjeta(f"UM{i}", f"Media {i:02d}", "media")
        dm(f"DF{i}", persona(f"UF{i}", f"Fyi {i:02d}", estado="nuevo"), f"UF{i}", "dueno", 96)
    assert resumen_prioridad.publicar() == 60
    (mensaje,) = slack.publicados
    bloques = mensaje["blocks"]
    crudo = json.dumps(bloques, ensure_ascii=False)

    assert len(bloques) <= 50
    assert all(len(b["text"]["text"]) <= 3000 for b in bloques if b["type"] == "section")
    assert all(len(b["elements"]) <= 10 for b in bloques if b["type"] == "context")
    menus = con_menu(mensaje)
    assert all(m["accessory"]["type"] == "overflow" for m in menus)
    assert all(2 <= len(m["accessory"]["options"]) <= 5 for m in menus)
    ids = [b["block_id"] for b in bloques if "block_id" in b]
    assert len(ids) == len(set(ids)) and all(len(i) <= 255 for i in ids)
    for m in menus:
        for opcion in m["accessory"]["options"]:
            assert len(opcion["value"]) <= 75 and len(opcion["text"]["text"]) <= 75
    # Ninguna línea se pierde por no tener sitio para su menú...
    for i in range(20):
        assert f"Alta {i:02d}" in crudo and f"Media {i:02d}" in crudo and f"Fyi {i:02d}" in crudo
    # ...y los menús que caben son los de arriba: los dos primeros niveles enteros, y
    # del tercero los que quedan hasta 50 bloques.
    assert len(menus) == 44 and len(bloques) == 50
    assert sum("Alta" in m["text"]["text"] for m in menus) == 20
    assert sum("Media" in m["text"]["text"] for m in menus) == 20
    assert [m["text"]["text"].split("*")[1] for m in menus[40:]] == [
        f"Fyi {i:02d}" for i in range(4)
    ]


def test_neither_the_ids_nor_the_values_carry_anyones_text(reader, slack):
    """Solo identificadores con forma fija: ni un nombre, ni una palabra de un mensaje."""
    ada = persona("UADA", "Ada <!channel> Ruiz", empresa="Acme | corp", nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    con_tarjeta("UBOB", "Bob | Lee")
    reader.add_profile("UNORA", "Nora Free")
    menciona(reader, "UNORA", 6)
    mensaje = resumen(slack, reader)
    un_id = r"[0-9a-f-]{36}"
    conversacion = r"(dm:D[A-Z0-9]+|(hilo|mencion):C[A-Z0-9]+:\d+\.\d+)"
    assert len(con_menu(mensaje)) == 3
    for b in con_menu(mensaje):
        assert re.fullmatch(rf"ln\|({un_id}|-)\|({conversacion}|sc|-)", b["block_id"])
        accesorio = b["accessory"]
        valores = (
            [accesorio["value"]]
            if accesorio["type"] == "button"
            else [o["value"] for o in accesorio["options"]]
        )
        for valor in valores:
            assert re.fullmatch(
                rf"((contactado|no_califica|descartar)\|{un_id}|respondido\|{conversacion})", valor
            )


def test_a_line_that_would_repeat_an_id_or_span_two_lines_goes_out_as_text():
    """Slack rechaza el mensaje entero si dos bloques comparten `block_id`."""
    pid = str(uuid.uuid4())
    menu = acciones_linea.menu(pid)
    bloques = acciones_linea.repartir(
        [("*T*", [("• uno", menu), ("• dos", menu), ("• tres\ncuatro", acciones_linea.menu(None))])]
    )
    assert [b.get("block_id") for b in bloques] == [None, f"ln|{pid}|-", None]
    assert bloques[2]["text"]["text"] == "• dos\n• tres\ncuatro"


def test_a_menu_is_never_built_from_ids_with_the_wrong_shape():
    assert acciones_linea.menu("no-es-un-uuid") is None
    assert acciones_linea.menu(None, "dm:DADA hola", responder=True) is None
    assert acciones_linea.menu(None, "mencion:C1:no-es-ts", responder=True) is None
    assert acciones_linea.menu(None, "dm:DADA") is None


# ---------------------------------------------------------------------------------
# Cada acción, de punta a punta
# ---------------------------------------------------------------------------------


def test_contacted_does_what_the_card_button_does_and_repaints_only_that_line(slack, client):
    ada = con_tarjeta("UADA", "Ada Ruiz")
    bob = con_tarjeta("UBOB", "Bob Lee")
    mensaje = resumen(slack)
    antes = json.loads(json.dumps(mensaje["blocks"]))

    assert pulsar(client, mensaje, f"ln|{ada}|-", "Contacted").status_code == 200

    assert persona_en_base(ada) == {"state": "contactado", "descarte_motivo": None}
    assert persona_en_base(bob)["state"] == "investigado"
    assert pulsaciones() == [
        {
            "prospect_id": ada,
            "payload": {
                "accion": "contactado",
                "usuario": "anthony",
                "usuario_id": "UAG",
                "origen": "resumen",
            },
        }
    ]
    (repintado,) = slack.repintados
    assert (repintado["channel"], repintado["ts"]) == (CHANNEL, mensaje["ts"])
    # El texto de reserva es fijo: el del mensaje viene en la petición y no se copia.
    assert repintado["text"] == "Daily brief"
    indice = next(i for i, b in enumerate(antes) if b.get("block_id") == f"ln|{ada}|-")
    assert repintado["blocks"][indice] == {
        "type": "section",
        "block_id": f"ln|{ada}|-",
        "text": {
            "type": "mrkdwn",
            "text": antes[indice]["text"]["text"] + "\n↳ _✅ Marked as contacted · by <@UAG>_",
        },
    }
    # Todo lo demás vuelve tal cual, con el menú de Bob intacto.
    assert [b for i, b in enumerate(repintado["blocks"]) if i != indice] == [
        b for i, b in enumerate(antes) if i != indice
    ]
    assert "accessory" in bloque(repintado, f"ln|{bob}|-")
    assert "Ada Ruiz" not in pendientes(1) and "Bob Lee" in pendientes(1)


def test_discard_does_what_the_card_button_does(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|-", "Discard")
    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": None}
    assert pulsaciones()[0]["payload"]["accion"] == "descartar"
    texto = bloque(slack.repintados[0], f"ln|{ada}|-")["text"]["text"]
    assert texto.endswith("\n↳ _🚫 Discarded: won't show up again · by <@UAG>_")
    assert pendientes(1) == ""


def test_not_qualified_is_a_discard_with_a_reason(slack, client):
    ada = con_tarjeta()
    dm("DADA", ada, "UADA", de="otro", horas=30)
    bob = con_tarjeta("UBOB", "Bob Lee")
    mensaje = resumen(slack)

    assert pulsar(client, mensaje, f"ln|{ada}|-", "Not qualified").status_code == 200

    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": "no_califica"}
    assert pulsaciones() == [
        {
            "prospect_id": ada,
            "payload": {
                "accion": "no_califica",
                "usuario": "anthony",
                "usuario_id": "UAG",
                "origen": "resumen",
            },
        }
    ]
    # Se puede contar aparte de un descarte sin más.
    pulsar(client, mensaje, f"ln|{bob}|-", "Discard")
    assert db.fetch_all(
        "select coalesce(descarte_motivo, 'sin motivo') as motivo, count(*) as n "
        "from prospects where state = 'descartado' group by 1 order by 1"
    ) == [{"motivo": "no_califica", "n": 1}, {"motivo": "sin motivo", "n": 1}]


def test_not_qualified_closes_every_line_of_that_person_and_no_other(slack, client):
    """Una persona puede salir dos veces: por su tarjeta y por una conversación."""
    ada = con_tarjeta()
    dm("DADA", ada, "UADA", de="otro", horas=30)
    bob = con_tarjeta("UBOB", "Bob Lee")
    mensaje = resumen(slack)
    assert len(con_menu(mensaje)) == 3

    pulsar(client, mensaje, f"ln|{ada}|-", "Not qualified")

    repintado = slack.repintados[-1]
    nota = "\n↳ _🚫 Not qualified: won't show up again · by <@UAG>_"
    for block_id in (f"ln|{ada}|-", f"ln|{ada}|dm:DADA"):
        assert "accessory" not in bloque(repintado, block_id)
        assert bloque(repintado, block_id)["text"]["text"].endswith(nota)
    assert bloque(repintado, f"ln|{bob}|-") == bloque(mensaje, f"ln|{bob}|-")


def test_not_qualified_keeps_the_person_out_of_the_next_brief_and_of_new_alerts(slack, client):
    ada = con_tarjeta()
    dm("DADA", ada, "UADA", de="otro", horas=30)
    assert seguimiento._casos_para_avisar(datetime.now(UTC)) != []
    pulsar(client, resumen(slack), f"ln|{ada}|-", "Not qualified")

    # Ni mañana ni dentro de unos días, por ninguna de las fuentes del resumen.
    assert pendientes(1) == "" and pendientes(3) == ""
    assert resumen_prioridad.publicar(now=datetime.now(UTC) + timedelta(days=1)) == 0
    # Ni un aviso inmediato de su conversación, ni "FOLLOW-UPS", ni una tarjeta nueva.
    assert seguimiento._casos_para_avisar(datetime.now(UTC)) == []
    assert seguimiento.publicar_avisos() == 0
    assert seguimiento.casos() == []
    assert deliver.deliver_for(ada, FakeReader()) is None
    assert len(slack.publicados) == 1


def test_bringing_someone_back_clears_the_reason(slack, client):
    """El motivo es del descarte: si alguien la recupera -- desde el panel, que solo puede
    tocar `state` y `updated_at` -- no se queda colgando."""
    ada = con_tarjeta()
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|-", "Not qualified")
    # Seguir descartada no lo borra.
    db.execute("update prospects set updated_at = now() where id = %s", (ada,))
    assert persona_en_base(ada)["descarte_motivo"] == "no_califica"
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    as_user(
        ALLOWED,
        "update prospects set state = 'investigado', updated_at = now() where id = %s",
        (ada,),
    )
    assert persona_en_base(ada) == {"state": "investigado", "descarte_motivo": None}


def test_a_stale_menu_cannot_bring_a_discarded_person_back(slack, client):
    """Alguien la descartó (aquí, desde el panel) y el resumen sigue en pantalla con su
    menú: "Contacted" no la resucita. No cambia nada, y la línea lo dice."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    db.execute(
        "update prospects set state = 'descartado', descarte_motivo = 'no_califica' where id = %s",
        (ada,),
    )

    assert pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Contacted", user=EVA).status_code == 200

    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": "no_califica"}
    assert pulsaciones() == []
    assert db.fetch_one("select respondido_a_mano_hasta from dm_rastro") == {
        "respondido_a_mano_hasta": None
    }
    (repintado,) = slack.repintados
    linea = bloque(repintado, f"ln|{ada}|dm:DADA")
    assert "accessory" not in linea
    assert linea["text"]["text"].endswith(
        "\n↳ _🚫 Already discarded: nothing changed · by <@UEVA>_"
    )


def test_contacted_after_not_qualified_on_the_same_message_changes_nothing(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|-", "Not qualified")
    pulsar(client, mensaje, f"ln|{ada}|-", "Contacted", user=EVA)
    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": "no_califica"}
    assert [p["payload"]["accion"] for p in pulsaciones()] == ["no_califica"]
    # La nota sigue siendo la primera.
    texto = bloque(slack.repintados[-1], f"ln|{ada}|-")["text"]["text"]
    assert texto.endswith("↳ _🚫 Not qualified: won't show up again · by <@UAG>_")


def test_the_card_button_is_not_touched_by_that_rule(slack, client):
    """La regla es del menú del resumen; el botón de la tarjeta hace lo de siempre."""
    ada = con_tarjeta(estado="descartado")
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [{"action_id": "contactado", "value": ada}],
        "message": {"ts": "1.1", "blocks": []},
    }
    assert enviar(client, payload).status_code == 200
    assert persona_en_base(ada)["state"] == "contactado"


def test_the_reason_only_takes_a_known_value(conn):
    pid = persona()
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "update prospects set state = 'descartado', descarte_motivo = 'porque sí' "
            "where id = %s",
            (pid,),
        )


# ---------------------------------------------------------------------------------
# "Already replied"
# ---------------------------------------------------------------------------------


def test_already_replied_silences_the_dm_and_says_who_and_when(slack, client):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    bob = persona("UBOB", "Bob Lee", nota=3)
    dm("DBOB", bob, "UBOB", de="otro", horas=40)
    mensaje = resumen(slack)

    assert pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied").status_code == 200

    rastro = db.fetch_one("select * from dm_rastro where dm_id = 'DADA'")
    assert rastro["respondido_a_mano_por"] == "UAG"
    assert abs((datetime.now(UTC) - rastro["respondido_a_mano_at"]).total_seconds()) < 60
    # Cubre hasta el momento en que se publicó el resumen, que es lo que tenía delante.
    assert rastro["respondido_a_mano_hasta"].timestamp() == pytest.approx(
        float(mensaje["ts"]), abs=0.001
    )
    # No se finge nada: el rastro sigue diciendo que el último mensaje es de ella, y la
    # marca del emoji (que el rastro recalcula solo) no se toca.
    assert (rastro["ultimo_de"], rastro["respondido_con_emoji"]) == ("otro", False)
    otro = db.fetch_one("select * from dm_rastro where dm_id = 'DBOB'")
    assert otro["respondido_a_mano_at"] is None
    # La persona no cambia: sigue siendo un lead sin marcar.
    assert persona_en_base(ada)["state"] == "investigado"
    assert pulsaciones() == [
        {
            "prospect_id": ada,
            "payload": {
                "accion": "respondido",
                "usuario": "anthony",
                "usuario_id": "UAG",
                "origen": "resumen",
                "conversacion": "dm:DADA",
                # Salió de un mensaje directo: no es historia para el canal principal.
                "privado": True,
            },
        }
    ]
    (repintado,) = slack.repintados
    linea = bloque(repintado, f"ln|{ada}|dm:DADA")
    assert "accessory" not in linea
    assert linea["text"]["text"].endswith(
        "\n↳ _💬 Marked as already replied: quiet until they write again · by <@UAG>_"
    )
    assert bloque(repintado, f"ln|{bob}|dm:DBOB") == bloque(mensaje, f"ln|{bob}|dm:DBOB")
    # Ni en el resumen de mañana, ni en el aviso inmediato, ni en "FOLLOW-UPS".
    assert "Ada" not in pendientes(1) and "Bob replied" in pendientes(1)
    quienes = [c.nombre for c in seguimiento._casos_para_avisar(datetime.now(UTC))]
    assert quienes == ["Bob Lee"]
    assert [c.nombre for c in seguimiento.casos()] == ["Bob Lee"]


def test_the_trail_keeps_the_mark_and_a_new_message_reopens_the_conversation(slack, client):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    pulsar(client, resumen(slack), f"ln|{ada}|dm:DADA", "Already replied")
    visto = db.fetch_one("select ultimo_ts from dm_rastro")["ultimo_ts"]

    # El rastro vuelve a pasar y la conversación sigue igual: la marca aguanta (la del
    # emoji, en cambio, se recalcula en cada pasada: por eso no se reutilizó).
    dms._guardar("DADA", "T0OWNER", "UADA", visto, "otro", False)
    assert pendientes(1) == "" and pendientes(5) == ""

    # Ella vuelve a escribir: hay algo nuevo que contestar.
    dms._guardar("DADA", "T0OWNER", "UADA", ts(-0.01), "otro", False)
    assert "Ada replied" in pendientes(2)
    assert [c.nombre for c in seguimiento.casos(datetime.now(UTC) + timedelta(days=2))] == [
        "Ada Ruiz"
    ]
    # Y quién lo marcó la vez anterior sigue apuntado.
    assert db.fetch_one("select respondido_a_mano_por from dm_rastro") == {
        "respondido_a_mano_por": "UAG"
    }


def test_an_unread_message_he_says_he_answered_does_not_alert_either(slack, client):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    db.execute("update dm_rastro set sin_leer = 2, ultimo_ts = %s, avisado_ts = null", (ts(2),))
    assert [c.tipo for c in seguimiento._casos_no_leidos(datetime.now(UTC))] == ["no_leido"]
    pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied")
    assert seguimiento._casos_no_leidos(datetime.now(UTC)) == []


def test_already_replied_on_a_mention_and_a_later_mention_reopens_it(reader, slack, client):
    """Alguien sin ficha: el botón es lo único que hay, y hace lo mismo."""
    reader.add_profile("UNORA", "Nora Free")
    marca = menciona(reader, "UNORA", 6)
    mensaje = resumen(slack, reader)
    block_id = f"ln|-|mencion:{CANAL}:{marca}"

    assert pulsar(client, mensaje, block_id, "Already replied").status_code == 200

    apunte = db.fetch_one("select * from seguimiento_canal")
    assert (apunte["channel_id"], apunte["clave_ts"], apunte["tipo"]) == (CANAL, marca, "mencion")
    assert apunte["resuelto_a_mano_por"] == "UAG" and apunte["resuelto_a_mano_at"] is not None
    # La marca es el `ts` del resumen: todo lo anterior a él queda contestado.
    assert apunte["resuelto_ts"] == mensaje["ts"]
    assert pulsaciones() == [
        {
            "prospect_id": None,
            "payload": {
                "accion": "respondido",
                "usuario": "anthony",
                "usuario_id": "UAG",
                "origen": "resumen",
                "conversacion": f"mencion:{CANAL}:{marca}",
            },
        }
    ]
    assert "accessory" not in bloque(slack.repintados[0], block_id)
    assert pendientes(1, reader) == ""

    # Vuelve a mencionarle después del clic: eso sí espera respuesta.
    menciona(reader, "UNORA", -0.01)
    assert "Nora mentioned you in #founders-general" in pendientes(1, reader)


def test_already_replied_on_a_thread_covers_every_reply_that_was_waiting(reader, slack, client):
    """En un hilo pueden esperar varias respuestas: "ya contesté" son todas, no la primera."""
    sunny = persona("USUNNY", "Sunny Patel", nota=3)
    raiz = hilo(reader)
    responde(reader, raiz, 30)
    responde(reader, raiz, 28)
    mensaje = resumen(slack, reader)
    block_id = f"ln|{sunny}|hilo:{CANAL}:{raiz}"
    assert "(+1 more reply)" in bloque(mensaje, block_id)["text"]["text"]

    pulsar(client, mensaje, block_id, "Already replied")

    assert pendientes(1, reader) == ""
    assert pulsaciones()[0]["prospect_id"] == sunny


# -- La marca cubre lo que la línea enseñaba, no lo que llegó después ---------------


def test_a_dm_that_arrived_after_the_brief_is_still_flagged_after_the_click(slack, client):
    """El resumen sale a las 8:00. A las 14:00 ella vuelve a escribir. A las 15:00 él
    pulsa "Already replied" en la línea de las 8:00: lo que contestó es lo de antes, y el
    mensaje de las 14:00 -- que esa línea nunca enseñó -- sigue esperando."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    a_las_8 = publicado_hace(resumen(slack), 7)
    dms._guardar("DADA", "T0OWNER", "UADA", ts(1), "otro", False)

    assert pulsar(client, a_las_8, f"ln|{ada}|dm:DADA", "Already replied").status_code == 200

    rastro = db.fetch_one("select * from dm_rastro")
    assert rastro["respondido_a_mano_hasta"].timestamp() == pytest.approx(
        float(a_las_8["ts"]), abs=0.001
    )
    # Quién y cuándo pulsó se guardan aparte del corte.
    assert rastro["respondido_a_mano_por"] == "UAG"
    assert abs((datetime.now(UTC) - rastro["respondido_a_mano_at"]).total_seconds()) < 60
    assert "Ada replied" in pendientes(2)
    assert [c.nombre for c in seguimiento._casos_para_avisar(datetime.now(UTC) + timedelta(1))] == [
        "Ada Ruiz"
    ]


def test_a_dm_not_ingested_yet_at_click_time_is_flagged_once_it_arrives(slack, client):
    """El rastro pasa cada quince minutos: el mensaje de las 14:00 puede no estar aún en
    la base cuando pulsa. Cuando llegue, cuenta."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    a_las_8 = publicado_hace(resumen(slack), 7)
    pulsar(client, a_las_8, f"ln|{ada}|dm:DADA", "Already replied")
    assert pendientes(1) == ""
    dms._guardar("DADA", "T0OWNER", "UADA", ts(1), "otro", False)
    assert "Ada replied" in pendientes(2)


def test_a_thread_reply_that_arrived_after_the_brief_is_still_flagged(reader, slack, client):
    sunny = persona("USUNNY", "Sunny Patel", nota=3)
    raiz = hilo(reader)
    responde(reader, raiz, 30)
    a_las_8 = publicado_hace(resumen(slack, reader), 7)
    nueva = responde(reader, raiz, 1)

    pulsar(client, a_las_8, f"ln|{sunny}|hilo:{CANAL}:{raiz}", "Already replied")

    assert db.fetch_one("select resuelto_ts from seguimiento_canal") == {
        "resuelto_ts": a_las_8["ts"]
    }
    (caso,) = seguimiento.casos(datetime.now(UTC) + timedelta(days=2), reader=reader)
    assert (caso.tipo, caso.canal.ts) == ("hilo", nueva)


@pytest.mark.parametrize("raro", [None, "", "ayer", "1.1; drop", 17, "99999999999.000001"])
def test_without_a_usable_message_time_the_mark_is_the_click(slack, client, raro):
    """Sin `ts`, con uno que no lo es, o con uno que aún no ha llegado: el del clic."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = {**resumen(slack), "ts": raro}
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [
            {
                "action_id": "linea_menu",
                "block_id": f"ln|{ada}|dm:DADA",
                "selected_option": {"value": "respondido|dm:DADA"},
            }
        ],
        "message": mensaje,
    }
    assert enviar(client, payload).status_code == 200
    hasta = db.fetch_one("select respondido_a_mano_hasta from dm_rastro")["respondido_a_mano_hasta"]
    assert hasta.timestamp() == pytest.approx(time.time(), abs=60)


def test_an_older_brief_never_moves_the_mark_backwards(slack, client):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied")
    antes = db.fetch_one("select respondido_a_mano_hasta from dm_rastro")
    pulsar(client, publicado_hace(mensaje, 20), f"ln|{ada}|dm:DADA", "Already replied", user=EVA)
    assert db.fetch_one("select respondido_a_mano_hasta from dm_rastro") == antes


# -- "Contacted" en la línea de una conversación -----------------------------------


def test_contacted_on_a_dm_line_also_marks_the_conversation_as_replied(slack, client):
    """El pie promete que la línea se va. Las fuentes del seguimiento no miran si la
    persona está contactada: sin la marca, mañana volvería."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)

    assert pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Contacted").status_code == 200

    assert persona_en_base(ada)["state"] == "contactado"
    rastro = db.fetch_one("select * from dm_rastro")
    assert rastro["respondido_a_mano_por"] == "UAG"
    assert rastro["respondido_a_mano_hasta"].timestamp() == pytest.approx(
        float(mensaje["ts"]), abs=0.001
    )
    assert pulsaciones() == [
        {
            "prospect_id": ada,
            "payload": {
                "accion": "contactado",
                "usuario": "anthony",
                "usuario_id": "UAG",
                "origen": "resumen",
                "conversacion": "dm:DADA",
                # Salió de un mensaje directo: no es historia para el canal principal.
                "privado": True,
            },
        }
    ]
    texto = bloque(slack.repintados[0], f"ln|{ada}|dm:DADA")["text"]["text"]
    assert texto.endswith("\n↳ _✅ Marked as contacted · by <@UAG>_")
    assert pendientes(1) == "" and pendientes(5) == ""
    assert seguimiento._casos_para_avisar(datetime.now(UTC) + timedelta(days=1)) == []
    # Y si ella vuelve a escribir, vuelve a esperar respuesta, contactada o no.
    dms._guardar("DADA", "T0OWNER", "UADA", ts(-0.01), "otro", False)
    assert "Ada replied" in pendientes(2)


def test_contacted_on_a_no_answer_yet_line_takes_it_off_the_list_too(slack, client):
    bob = persona("UBOB", "Bob Lee", estado="nuevo")
    dm("DBOB", bob, "UBOB", de="dueno", horas=24 * 4)
    pulsar(client, resumen(slack), f"ln|{bob}|dm:DBOB", "Contacted")
    assert persona_en_base(bob)["state"] == "contactado"
    assert pendientes(1) == ""


def test_contacted_on_a_thread_line_also_marks_the_thread_as_replied(reader, slack, client):
    sunny = persona("USUNNY", "Sunny Patel", nota=3)
    raiz = hilo(reader)
    responde(reader, raiz, 30)
    mensaje = resumen(slack, reader)

    pulsar(client, mensaje, f"ln|{sunny}|hilo:{CANAL}:{raiz}", "Contacted")

    assert persona_en_base(sunny)["state"] == "contactado"
    apunte = db.fetch_one("select * from seguimiento_canal")
    assert (apunte["clave_ts"], apunte["resuelto_ts"]) == (raiz, mensaje["ts"])
    assert apunte["resuelto_a_mano_por"] == "UAG"
    assert pulsaciones()[0]["payload"]["conversacion"] == f"hilo:{CANAL}:{raiz}"
    assert pendientes(1, reader) == ""


def test_contacted_on_a_card_line_marks_no_conversation(slack, client):
    """La línea de la tarjeta no es de ninguna conversación: su DM, si lo hay, tiene su
    propia línea y su propio menú."""
    ada = con_tarjeta()
    dm("DADA", ada, "UADA", de="otro", horas=30)
    pulsar(client, resumen(slack), f"ln|{ada}|-", "Contacted")
    assert db.fetch_one("select respondido_a_mano_hasta from dm_rastro") == {
        "respondido_a_mano_hasta": None
    }
    assert "conversacion" not in pulsaciones()[0]["payload"]
    assert "Ada replied" in pendientes(1)


def test_the_automatic_check_never_moves_a_manual_mark_backwards(reader, slack, client):
    reader.add_profile("UNORA", "Nora Free")
    marca = menciona(reader, "UNORA", 6)
    mensaje = resumen(slack, reader)
    pulsar(client, mensaje, f"ln|-|mencion:{CANAL}:{marca}", "Already replied")
    a_mano = db.fetch_one("select resuelto_ts from seguimiento_canal")["resuelto_ts"]
    pendiente = seguimiento.seguimiento_canal.Pendiente("mencion", CANAL, marca, marca, False)
    seguimiento.seguimiento_canal.resolver(pendiente)
    assert db.fetch_one("select resuelto_ts from seguimiento_canal")["resuelto_ts"] == a_mano


# ---------------------------------------------------------------------------------
# Dos veces, o dos personas
# ---------------------------------------------------------------------------------


def test_clicking_twice_changes_nothing_the_second_time(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    for _ in range(2):
        assert pulsar(client, mensaje, f"ln|{ada}|-", "Not qualified").status_code == 200
    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": "no_califica"}
    assert db.fetch_one("select count(*) as n from resumen_lineas_cerradas")["n"] == 1
    # Los dos repintados dicen exactamente lo mismo, con una sola nota.
    assert slack.repintados[0]["blocks"] == slack.repintados[1]["blocks"]
    assert bloque(slack.repintados[1], f"ln|{ada}|-")["text"]["text"].count("↳") == 1


def test_two_people_clicking_the_same_line_leave_one_note(slack, client):
    """El segundo llega con el mensaje sin refrescar: ve el menú todavía."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied", user=AG)
    pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied", user=EVA)
    texto = bloque(slack.repintados[-1], f"ln|{ada}|dm:DADA")["text"]["text"]
    assert texto.count("↳") == 1 and texto.endswith("by <@UAG>_")
    assert [p["payload"]["usuario_id"] for p in pulsaciones()] == ["UAG", "UEVA"]


def test_two_people_clicking_different_lines_do_not_undo_each_other(slack, client):
    """Cada clic trae su foto del mensaje, las dos con todos los menús. El repintado sale
    de lo apuntado en la base, así que el segundo no le devuelve el menú al primero."""
    ada = con_tarjeta("UADA", "Ada Ruiz")
    bob = con_tarjeta("UBOB", "Bob Lee")
    cleo = con_tarjeta("UCLEO", "Cleo Diaz")
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|-", "Contacted", user=AG)
    pulsar(client, mensaje, f"ln|{bob}|-", "Discard", user=EVA)
    final = slack.repintados[-1]
    assert bloque(final, f"ln|{ada}|-")["text"]["text"].endswith(
        "↳ _✅ Marked as contacted · by <@UAG>_"
    )
    assert bloque(final, f"ln|{bob}|-")["text"]["text"].endswith(
        "↳ _🚫 Discarded: won't show up again · by <@UEVA>_"
    )
    assert bloque(final, f"ln|{cleo}|-") == bloque(mensaje, f"ln|{cleo}|-")
    assert [b["block_id"] for b in con_menu(final)] == [f"ln|{cleo}|-"]


def test_a_later_different_action_on_the_same_line_keeps_the_first_note(slack, client):
    """El segundo clic se aplica y queda en el ledger, pero la nota es la de quien cerró
    la línea primero."""
    ada = con_tarjeta()
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{ada}|-", "Contacted", user=AG)
    pulsar(client, mensaje, f"ln|{ada}|-", "Discard", user=EVA)
    assert persona_en_base(ada)["state"] == "descartado"
    assert [p["payload"]["accion"] for p in pulsaciones()] == ["contactado", "descartar"]
    texto = bloque(slack.repintados[-1], f"ln|{ada}|-")["text"]["text"]
    assert texto.count("↳") == 1
    assert texto.endswith("↳ _✅ Marked as contacted · by <@UAG>_")
    assert db.fetch_all("select accion, usuario_id from resumen_lineas_cerradas") == [
        {"accion": "contactado", "usuario_id": "UAG"}
    ]


def test_the_line_is_found_in_whatever_message_and_position_it_is(slack, client):
    """El resumen puede ir partido en varios mensajes: la línea se busca por su `block_id`
    en el mensaje del que vino el clic, y lo que haya alrededor no se toca."""
    ada = con_tarjeta()
    original = resumen(slack)
    ajeno = {"type": "section", "block_id": "otro", "text": {"type": "mrkdwn", "text": "x"}}
    partido = {"ts": "1712345678.000900", "blocks": [ajeno, bloque(original, f"ln|{ada}|-")]}
    pulsar(client, partido, f"ln|{ada}|-", "Contacted")
    (repintado,) = slack.repintados
    assert repintado["ts"] == "1712345678.000900"
    assert repintado["blocks"][0] == ajeno
    assert "accessory" not in repintado["blocks"][1]


def test_a_failed_repaint_does_not_lose_the_action(slack, client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("slack caído")

    monkeypatch.setattr(slack_writer, "update_card", boom)
    ada = con_tarjeta()
    assert pulsar(client, resumen(slack), f"ln|{ada}|-", "Not qualified").status_code == 200
    assert persona_en_base(ada)["descarte_motivo"] == "no_califica"
    assert len(pulsaciones()) == 1


def test_the_note_never_trusts_the_user_in_the_payload(slack, client):
    ada = con_tarjeta()
    raro = {"id": "<!channel>", "username": "<!here> *eve*"}
    pulsar(client, resumen(slack), f"ln|{ada}|-", "Contacted", user=raro)
    texto = bloque(slack.repintados[0], f"ln|{ada}|-")["text"]["text"]
    assert "<!channel>" not in texto and "<!here>" not in texto
    assert "&lt;!here&gt;" in texto


# ---------------------------------------------------------------------------------
# Lo que no es nuestro no hace nada
# ---------------------------------------------------------------------------------


def nada_cambio(slack, pid=None):
    assert pulsaciones() == [] and slack.repintados == []
    assert db.fetch_one("select count(*) as n from resumen_lineas_cerradas")["n"] == 0
    assert db.fetch_one("select count(*) as n from seguimiento_canal")["n"] == 0
    assert (
        db.fetch_one(
            "select count(*) as n from dm_rastro where respondido_a_mano_hasta is not null"
        )["n"]
        == 0
    )
    if pid:
        assert persona_en_base(pid) == {"state": "investigado", "descarte_motivo": None}


def test_a_bad_signature_is_rejected_before_anything_happens(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [
            {
                "action_id": "linea_menu",
                "block_id": f"ln|{ada}|-",
                "selected_option": {"value": f"descartar|{ada}"},
            }
        ],
        "message": mensaje,
    }
    body = cuerpo(payload)
    ahora = str(int(time.time()))
    assert _post(client, body, ts=ahora, signature="v0=" + "0" * 64).status_code == 401
    # Y una firma buena de otro cuerpo tampoco vale.
    assert _post(client, body, ts=ahora, signature=_sign(b"payload={}", ahora)).status_code == 401
    nada_cambio(slack, ada)


def test_a_click_from_another_channel_is_ignored(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    assert pulsar(client, mensaje, f"ln|{ada}|-", "Discard", channel="COTRO").status_code == 200
    nada_cambio(slack, ada)


def test_a_value_for_someone_who_does_not_exist_is_ignored(slack, client):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    nadie = str(uuid.uuid4())
    assert pulsar(client, mensaje, f"ln|{nadie}|-", valor=f"descartar|{nadie}").status_code == 200
    nada_cambio(slack, ada)


def test_a_value_that_points_at_someone_other_than_the_line_is_ignored(slack, client):
    ada = con_tarjeta("UADA", "Ada Ruiz")
    bob = con_tarjeta("UBOB", "Bob Lee")
    mensaje = resumen(slack)
    assert pulsar(client, mensaje, f"ln|{ada}|-", valor=f"descartar|{bob}").status_code == 200
    nada_cambio(slack, ada)
    nada_cambio(slack, bob)


@pytest.mark.parametrize(
    "valor",
    [
        "",
        "descartar",
        "descartar|",
        "descartar|no-es-un-uuid",
        "borrar|{ada}",
        "DESCARTAR|{ada}",
        "descartar|{ada}|y algo más",
        "descartar|{ada}\n",
        " descartar|{ada}",
        "respondido|{ada}",
        "contactado|dm:DADA",
        "respondido|dm:DADA hola, ¿me mandas el contrato?",
        "respondido|dm:dada",
        "respondido|mencion:CGEN",
        "respondido|mencion:CGEN:1.1; drop table prospects",
        "x" * 500,
    ],
)
def test_a_value_with_the_wrong_shape_is_ignored(slack, client, valor):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    forjado = valor.replace("{ada}", ada)
    assert pulsar(client, mensaje, f"ln|{ada}|dm:DADA", valor=forjado).status_code == 200
    nada_cambio(slack, ada)


@pytest.mark.parametrize("valor", [None, 7, ["descartar"], {"value": "x"}])
def test_a_value_that_is_not_even_text_is_ignored(slack, client, valor):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [
            {"action_id": "linea_menu", "block_id": f"ln|{ada}|-", "selected_option": valor}
        ],
        "message": mensaje,
    }
    assert enviar(client, payload).status_code == 200
    nada_cambio(slack, ada)


@pytest.mark.parametrize(
    "block_id", [None, "", "otro", "ln|{ada}", "ln|{ada}|-|x", "ln|{ada}|dm:DADA hola", "x" * 300]
)
def test_a_block_id_that_is_not_one_of_ours_is_ignored(slack, client, block_id):
    ada = con_tarjeta()
    mensaje = resumen(slack)
    forjado = block_id.replace("{ada}", ada) if block_id else block_id
    assert pulsar(client, mensaje, forjado, valor=f"descartar|{ada}").status_code == 200
    nada_cambio(slack, ada)


def test_already_replied_for_a_conversation_we_do_not_know_is_ignored(slack, client):
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    mensaje = resumen(slack)
    for conversacion in ("dm:DNADIE", "mencion:CNADIE:1700000000.000100", f"hilo:{CANAL}:1.1"):
        respuesta = pulsar(
            client, mensaje, f"ln|-|{conversacion}", valor=f"respondido|{conversacion}"
        )
        assert respuesta.status_code == 200
    nada_cambio(slack, ada)


def test_already_replied_for_another_persons_dm_is_ignored(slack, client):
    """El DM es de verdad, pero no es el de la persona de esa línea."""
    ada = persona(nota=3)
    dm("DADA", ada, "UADA", de="otro", horas=30)
    bob = persona("UBOB", "Bob Lee", nota=3)
    mensaje = resumen(slack)
    pulsar(client, mensaje, f"ln|{bob}|dm:DADA", valor="respondido|dm:DADA")
    nada_cambio(slack, ada)


def test_forged_blocks_in_the_message_cannot_close_anyone_elses_line(slack, client):
    """Al descartar se cierran las demás líneas de ESA persona en el mensaje; un bloque
    con otra ficha, o con un id que no es nuestro, se queda como está."""
    ada = con_tarjeta("UADA", "Ada Ruiz")
    bob = con_tarjeta("UBOB", "Bob Lee")
    mensaje = resumen(slack)
    raro = {
        "type": "section",
        "block_id": f"ln|{ada}|-; x",
        "text": {"type": "mrkdwn", "text": "x"},
    }
    forjado = {"ts": mensaje["ts"], "blocks": [*mensaje["blocks"], raro, "no-es-un-bloque"]}
    assert pulsar(client, forjado, f"ln|{ada}|-", "Discard").status_code == 200
    assert persona_en_base(bob)["state"] == "investigado"
    cerradas = db.fetch_all("select block_id from resumen_lineas_cerradas")
    assert cerradas == [{"block_id": f"ln|{ada}|-"}]
    assert slack.repintados[-1]["blocks"][-2:] == [raro, "no-es-un-bloque"]


def test_a_click_without_the_message_still_applies_and_repaints_nothing(slack, client):
    ada = con_tarjeta()
    resumen(slack)
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [
            {
                "action_id": "linea_menu",
                "block_id": f"ln|{ada}|-",
                "selected_option": {"value": f"contactado|{ada}"},
            }
        ],
    }
    assert enviar(client, payload).status_code == 200
    assert persona_en_base(ada)["state"] == "contactado"
    assert len(pulsaciones()) == 1 and slack.repintados == []


def test_the_card_buttons_keep_working_exactly_as_before(slack, client):
    """La puerta es la misma: el menú nuevo no cambia lo que hacen los botones."""
    ada = con_tarjeta()
    payload = {
        "type": "block_actions",
        "user": AG,
        "channel": {"id": CHANNEL},
        "actions": [{"action_id": "descartar", "value": ada}],
        "message": {"ts": "1.1", "blocks": [{"type": "actions", "elements": []}]},
    }
    assert enviar(client, payload).status_code == 200
    assert persona_en_base(ada) == {"state": "descartado", "descarte_motivo": None}
    assert pulsaciones()[0]["payload"] == {
        "accion": "descartar",
        "usuario": "anthony",
        "usuario_id": "UAG",
    }
    assert slack.repintados[0]["text"] == "🚫 Discarded: won't show up again · by <@UAG>"


# ---------------------------------------------------------------------------------
# "FOLLOW-UPS", el resumen de reserva, lleva los mismos menús
# ---------------------------------------------------------------------------------


def test_follow_ups_carries_the_same_menus_and_the_same_door_handles_them(slack, client):
    ajuste("resumen_prioridad_activo", False)
    ada = persona(estado="nuevo")
    dm("DADA", ada, "UADA", de="otro", horas=30)
    cleo = persona("UCLEO", "Cleo Diaz", estado="contactado")
    db.execute("update prospects set updated_at = now() - interval '9 days' where id = %s", (cleo,))
    assert seguimiento.publicar_resumen() == 2
    (mensaje,) = slack.publicados
    assert [b.get("block_id") for b in mensaje["blocks"]] == [
        None,
        None,
        f"ln|{ada}|dm:DADA",
        None,
        f"ln|{cleo}|sc",
        None,
    ]
    assert mensaje["blocks"][-1]["elements"][0]["text"] == acciones_linea.PIE

    pulsar(client, mensaje, f"ln|{ada}|dm:DADA", "Already replied")
    pulsar(client, mensaje, f"ln|{cleo}|sc", "Not qualified")

    assert seguimiento.casos() == []
    assert persona_en_base(cleo) == {"state": "descartado", "descarte_motivo": "no_califica"}
    assert [b["block_id"] for b in con_menu(slack.repintados[-1])] == []


def test_the_immediate_alert_is_still_plain_text(slack):
    dm("DADA", persona(estado="nuevo"), "UADA", de="otro", horas=30)
    assert seguimiento.publicar_avisos() == 1
    assert con_menu(slack.publicados[0]) == []
    assert len(slack.publicados[0]["blocks"]) == 1


def test_follow_ups_with_more_cases_than_blocks_still_goes_out(slack):
    ajuste("seguimiento_max_por_resumen", 80)
    for i in range(60):
        dm(
            f"DX{i}",
            persona(f"UX{i}", f"Persona {i:02d}", estado="nuevo"),
            f"UX{i}",
            "otro",
            30 + i,
        )
    assert seguimiento.publicar_resumen() == 60
    bloques = slack.publicados[0]["blocks"]
    assert len(bloques) == 50 and len(con_menu(slack.publicados[0])) == 46
    assert all(len(b["text"]["text"]) <= 3000 for b in bloques if b["type"] == "section")
    crudo = json.dumps(bloques)
    assert all(f"Persona {i:02d}" in crudo for i in range(60))


# ---------------------------------------------------------------------------------
# Lo que se guarda de cada línea cerrada no se guarda para siempre
# ---------------------------------------------------------------------------------


def test_closed_lines_older_than_thirty_days_are_cleaned_up(slack, client):
    ada = con_tarjeta()
    pulsar(client, resumen(slack), f"ln|{ada}|-", "Contacted")
    db.execute(
        "insert into resumen_lineas_cerradas (channel_id, message_ts, block_id, accion, created_at) "
        "values ('CHANDOFF', '1.1', 'ln|-|sc', 'descartar', now() - interval '31 days'), "
        "       ('CHANDOFF', '1.2', 'ln|-|sc', 'descartar', now() - interval '29 days')"
    )
    assert acciones_linea.RETENCION_DIAS == 30
    assert acciones_linea.limpiar() == 1
    quedan = db.fetch_all("select message_ts from resumen_lineas_cerradas order by created_at")
    assert quedan[0]["message_ts"] == "1.2" and len(quedan) == 2


def test_the_cleanup_runs_with_the_periodic_follow_up_pass(reader, slack):
    """Junto a la limpieza de `seguimiento_canal`, en la pasada de avisos del worker."""
    db.execute(
        "insert into resumen_lineas_cerradas (channel_id, message_ts, block_id, accion, created_at) "
        "values ('CHANDOFF', '1.1', 'ln|-|sc', 'descartar', now() - interval '31 days')"
    )
    seguimiento.publicar_avisos(reader=reader)
    assert db.fetch_one("select count(*) as n from resumen_lineas_cerradas")["n"] == 0


# ---------------------------------------------------------------------------------
# Lo que el panel puede ver
# ---------------------------------------------------------------------------------


def test_the_closed_lines_table_is_internal_bookkeeping(conn):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    for quien in (ALLOWED, STRANGER, None):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(quien, "select * from resumen_lineas_cerradas")
    assert db.fetch_one(
        "select relrowsecurity from pg_class where relname = 'resumen_lineas_cerradas'"
    )["relrowsecurity"]


def test_the_panel_can_read_the_reason_but_not_write_it(conn):
    pid = persona(estado="descartado")
    db.execute("update prospects set descarte_motivo = 'no_califica' where id = %s", (pid,))
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    assert as_user(ALLOWED, "select descarte_motivo from prospects") == [
        {"descarte_motivo": "no_califica"}
    ]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_user(ALLOWED, "update prospects set descarte_motivo = null where id = %s", (pid,))
