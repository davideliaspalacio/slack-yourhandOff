"""El MCP remoto entero, junto y por la puerta de verdad: la app ASGI, con su guardia,
su OAuth y su servidor MCP, tal como la ve un asistente (Claude, ChatGPT, Grok...).

Cada pieza tiene sus tests (`test_mcp_auth.py`, `test_oauth.py`, `test_mcp_remoto.py`,
`test_mcp_escritura.py`). Aquí se comprueba que encajan:

1. Una sesión completa (initialize, tools/list, tools/call) con las dos credenciales.
2. Solo pasa quien está en la lista `mcp_emails`: una credencial buena de alguien de
   fuera recibe el 403 en inglés en cada método y no corre nada; quitar a alguien corta
   en la petición siguiente; la lista vacía es nadie.
3. Lo que el asistente ve al listar: diecinueve herramientas, en inglés, con esquemas
   que cualquier cliente acepta.
4. Ninguna salida trae una clave o un valor de la base en español.
5. Lo que sale de los mensajes directos solo lo recibe quien está en
   `dm_historial_emails`.
6. Cada herramienta de escritura deja lo mismo que su botón de Slack o su acción del
   panel, firmado con el correo de quien llama, dentro del tope, y rechaza en inglés lo
   que no se puede hacer.
7. El endpoint de los botones de Slack y el del chat del panel siguen como estaban.

Nada sale a la red: Slack, HubSpot y Supabase Auth están sustituidos.
"""

import json
import pathlib
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from handoff_agent import db, mcp_ingles, mcp_remoto
from handoff_agent.delivery import recordatorios_rojos, resultado_contacto
from handoff_agent.tools import prospects
from handoff_agent.web import app as web_app
from handoff_agent.web import mcp_auth
from tests import test_mcp_escritura as escritura
from tests import test_mcp_remoto as lectura
from tests.test_mcp_auth import HEADERS, crear, llamada, permitir_mcp, rpc
from tests.test_oauth import BASE, SUPA, conectar
from tests.test_panel_rls import as_user
from tests.test_web_buttons import _post as post_slack

# Los fixtures de los dos módulos, con su mismo nombre: `todo` siembra lo que las
# lecturas pueden enseñar (con Dora, que solo existe por los mensajes directos) y los de
# escritura traen el Slack falso y el botón firmado.
datos = lectura.datos
todo = lectura.todo
equipo = escritura.equipo
gente = escritura.gente
slack = escritura.slack
boton = escritura.boton
evento = escritura.evento
canales_vigilados = escritura.canales_vigilados

VE = lectura.VE  # en la lista del MCP y en la de los mensajes directos
NO_VE = lectura.NO_VE  # en la lista del MCP; no ve nada de los mensajes directos
FUERA = "panel-only@example.com"  # con usuario en el panel, fuera de la lista del MCP
ANA, BEA = escritura.ANA, escritura.BEA

# La lista blanca, escrita a mano una vez más y a propósito: es lo que el asistente ve.
LECTURA = {
    "get_attention_list",
    "find_people",
    "get_person",
    "list_signals",
    "list_hiring_companies",
    "get_weekly_scoreboard",
    "get_event_shortlist",
    "list_channels",
    "get_agent_status",
}
ESCRITURA = {
    "mark_contacted",
    "mark_replied",
    "discard_person",
    "snooze_alert",
    "add_note",
    "update_research_info",
    "research_person_again",
    "set_person_status",
    "set_channel_watch",
    "log_event_meeting",
}
CREDENCIALES = ["estatico", "oauth"]


# ---------------------------------------------------------------------------------
# Lo común
# ---------------------------------------------------------------------------------


@pytest.fixture
def acceso(conn, restore_config):
    """Tres personas con usuario en el panel; solo dos en la lista del MCP, y de esas
    solo una ve lo de los mensajes directos."""
    for email in (VE, NO_VE, FUERA):
        db.execute("insert into panel_users (email) values (%s)", (email,))
    permitir_mcp(VE, NO_VE)
    escritura.ajuste("dm_historial_emails", [VE])


@pytest.fixture
def cli(monkeypatch, conn):
    """La app entera con el OAuth encendido. Sin seguir redirecciones, que es como lo
    necesita el flujo de entrada; para `/mcp` da igual."""
    monkeypatch.setenv("MCP_PUBLIC_URL", BASE)
    monkeypatch.setenv("SUPABASE_URL", SUPA)
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_de_prueba")
    with TestClient(web_app.app, follow_redirects=False) as c:
        yield c


def credencial(cli, tipo: str, email: str) -> str:
    """Una credencial válida de esa persona: el token que crea en el panel, o el access
    token que deja el flujo de OAuth entero (registro, login, canje)."""
    if tipo == "estatico":
        return crear(email)
    _, _, respuesta = conectar(cli, email)
    assert respuesta.status_code == 200, respuesta.text
    return respuesta.json()["access_token"]


def pedir(cli, cuerpo, token):
    return cli.post(
        "/mcp", content=json.dumps(cuerpo), headers={**HEADERS, "Authorization": f"Bearer {token}"}
    )


def salida(respuesta) -> dict:
    """El JSON que devolvió una herramienta que no falló."""
    assert respuesta.status_code == 200, respuesta.text
    resultado = respuesta.json()["result"]
    assert not resultado.get("isError"), resultado
    return json.loads(resultado["content"][0]["text"])


def fallo(respuesta) -> str:
    """El texto de un error de herramienta: dentro del protocolo, nunca un 4xx."""
    assert respuesta.status_code == 200, respuesta.text
    resultado = respuesta.json()["result"]
    assert resultado["isError"] is True, resultado
    return resultado["content"][0]["text"]


def _bien_ordenada(cuerpo: dict) -> bool:
    """`summary` lo primero y `next_steps` lo último, como toda salida."""
    claves = list(cuerpo)
    return claves[0] == "summary" and claves[-1] == "next_steps"


def usar(cli, token, nombre, argumentos=None) -> dict:
    return salida(pedir(cli, llamada(nombre, argumentos), token))


def usos(token_o_nada=None) -> int:
    """Cuántas llamadas a herramientas llevan contadas todas las conexiones."""
    return sum(
        db.fetch_one(f"select coalesce(sum(usos_hoy), 0) as n from {tabla}")["n"]
        for tabla in ("mcp_tokens", "oauth_sesiones")
    )


# ---------------------------------------------------------------------------------
# 1. Una sesión completa, con las dos credenciales
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize("tipo", CREDENCIALES)
def test_a_full_session_works_for_someone_on_the_list(acceso, todo, cli, tipo):
    token = credencial(cli, tipo, VE)

    inicio = pedir(
        cli,
        rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "any-assistant", "version": "1.0"},
            },
        ),
        token,
    )
    assert inicio.status_code == 200, inicio.text
    servidor = inicio.json()["result"]
    assert servidor["serverInfo"]["name"] == "Handoff Sales Agent"
    assert servidor["instructions"] == mcp_remoto.INSTRUCCIONES
    assert servidor["instructions"].isascii() and "get_attention_list" in servidor["instructions"]
    assert "tools" in servidor["capabilities"]

    # La notificación de después no espera respuesta, pero tampoco se rechaza.
    avisado = pedir(cli, {"jsonrpc": "2.0", "method": "notifications/initialized"}, token)
    assert avisado.status_code in (200, 202, 204)

    lista = pedir(cli, rpc("tools/list", id_=2), token)
    assert lista.status_code == 200
    assert {t["name"] for t in lista.json()["result"]["tools"]} == LECTURA | ESCRITURA

    # Leer, y luego cambiar algo: las dos cosas con la misma conexión.
    atencion = usar(cli, token, "get_attention_list")
    assert _bien_ordenada(atencion)
    ada = str(todo["ada"]["id"])
    cambio = usar(cli, token, "mark_contacted", {"person": ada, "outcome": "call_booked"})
    assert cambio["ok"] is True and cambio["status"] == "contacted"
    assert escritura.estado_de("U1") == "contactado"
    visto = usar(cli, token, "get_person", {"person": ada})
    assert visto["person"]["status"] == "contacted"

    # Queda firmado con el correo de la credencial, sea del tipo que sea.
    [fila] = escritura.auditoria()
    assert fila["payload"]["email"] == VE and fila["payload"]["herramienta"] == "mark_contacted"
    assert token not in json.dumps(fila, default=str)
    assert usos() == 3


def test_without_a_credential_the_client_is_told_where_to_sign_in(acceso, cli):
    r = cli.post("/mcp", content=json.dumps(rpc("tools/list")), headers=HEADERS)
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]
    assert r.json() == {"error": mcp_auth.MSG_SIN_CREDENCIAL}
    assert r.json()["error"].isascii()


# ---------------------------------------------------------------------------------
# 2. Solo quien está en la lista
# ---------------------------------------------------------------------------------

NEGATIVA = {
    "error": "This account is not allowed to use the Handoff MCP server. "
    "Access is limited to an approved list of people."
}


def _todo_rechazado(cli, token, persona_id):
    """Cada método del protocolo con esa credencial: 403 en inglés, sin desafío (volver a
    entrar no lo arregla) y sin que nada corra ni se cuente."""
    antes, contadas = lectura._huella(), usos()
    peticiones = [
        rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        rpc("ping"),
        rpc("tools/list"),
        llamada("get_agent_status"),
        llamada("get_person", {"person": persona_id}),
        llamada("mark_contacted", {"person": persona_id}),
        llamada("discard_person", {"person": persona_id}),
        [llamada("get_agent_status"), llamada("set_person_status", {"person": persona_id})],
    ]
    for cuerpo in peticiones:
        r = pedir(cli, cuerpo, token)
        assert r.status_code == 403, (cuerpo, r.text)
        assert r.json() == NEGATIVA
        assert "www-authenticate" not in r.headers
    for metodo in (cli.get, cli.delete):
        r = metodo("/mcp", headers={**HEADERS, "Authorization": f"Bearer {token}"})
        assert r.status_code == 403 and r.json() == NEGATIVA
    assert usos() == contadas
    assert escritura.auditoria() == []
    assert db.fetch_all("select 1 from agent_actions where action = 'mcp_sesion'") == []
    # Lo único que puede haber cambiado en toda la base es nada.
    assert lectura._huella() == antes


def test_a_panel_user_who_was_never_on_the_list_is_refused_everywhere(acceso, todo, cli):
    """Tener usuario en el panel ya no basta. El panel tampoco le deja crear un token;
    aunque existiera uno de antes de la lista (aquí, puesto a mano), no abre nada."""
    with pytest.raises(Exception, match="assistant access is limited to an approved list"):
        crear(FUERA)
    token = "f" * 64
    db.execute(
        "insert into mcp_tokens (email, nombre, token_hash, sufijo) values (%s, 'old', %s, %s)",
        (FUERA, mcp_auth.hash_token(token), token[-4:]),
    )
    _todo_rechazado(cli, token, str(todo["ada"]["id"]))
    assert escritura.estado_de("U1") == "investigado"


@pytest.mark.parametrize("tipo", CREDENCIALES)
def test_taking_someone_off_the_list_cuts_them_on_the_next_request(acceso, todo, cli, tipo):
    token = credencial(cli, tipo, NO_VE)
    ada = str(todo["ada"]["id"])
    assert usar(cli, token, "get_agent_status")["summary"]

    permitir_mcp(VE)  # a mano en la base, como en producción
    db.execute("delete from agent_actions where action = 'mcp_sesion'")
    _todo_rechazado(cli, token, ada)
    assert escritura.estado_de("U1") == "investigado"

    # Y volver a la lista devuelve el acceso con la misma credencial: no se revocó nada.
    permitir_mcp(VE, NO_VE)
    assert usar(cli, token, "get_agent_status")["summary"]


@pytest.mark.parametrize("tipo", CREDENCIALES)
def test_an_empty_list_means_nobody(acceso, todo, cli, tipo):
    tokens = [credencial(cli, tipo, VE), credencial(cli, tipo, NO_VE)]
    permitir_mcp()
    db.execute("delete from agent_actions where action = 'mcp_sesion'")
    for token in tokens:
        _todo_rechazado(cli, token, str(todo["ada"]["id"]))


def test_being_on_the_list_without_a_panel_user_is_not_enough(acceso, todo, cli):
    token = crear(NO_VE)
    db.execute("delete from panel_users where email = %s", (NO_VE,))
    _todo_rechazado(cli, token, str(todo["ada"]["id"]))


def test_someone_off_the_list_cannot_sign_in_at_all(acceso, cli):
    """Por OAuth ni siquiera llega a tener credencial, y se le dice por qué, en inglés."""
    import respx

    from tests.test_oauth import autorizar, client_id, entrar, gotrue, id_de_solicitud, pkce

    cid = client_id(cli)
    _, reto = pkce()
    with respx.mock:
        gotrue(FUERA)
        pagina = autorizar(cli, cid, reto)
        r = entrar(cli, id_de_solicitud(pagina), FUERA)
    assert r.status_code == 403
    assert "This account is not allowed to connect an assistant to Handoff." in r.text
    assert "location" not in r.headers
    assert db.fetch_all("select 1 from oauth_sesiones") == []


# ---------------------------------------------------------------------------------
# 3. Lo que el asistente ve al listar
# ---------------------------------------------------------------------------------

ESPANOL_EN_TEXTO = re.compile(
    r"\b(persona|personas|empresa|estado|canal|canales|herramienta|llamada|usuario|"
    r"mensaje|mensajes|seguimiento|contactado|descartado|investigado|nuevo|cliente|"
    r"aviso|avisos|rojo|rojos|nota|notas|para|cuando|usa|devuelve|solo|lectura)\b",
    re.IGNORECASE,
)


def _en_ingles(texto: str) -> bool:
    return texto.isascii() and not ESPANOL_EN_TEXTO.search(texto)


def test_the_tool_list_is_english_described_and_flat(acceso, cli):
    herramientas = pedir(cli, rpc("tools/list"), crear(VE)).json()["result"]["tools"]
    por_nombre = {t["name"]: t for t in herramientas}
    assert set(por_nombre) == LECTURA | ESCRITURA and len(herramientas) == 19

    for nombre, t in por_nombre.items():
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,39}", nombre), nombre
        assert _en_ingles(nombre.replace("_", " ")), nombre
        assert len(t["description"]) > 80 and _en_ingles(t["description"]), nombre
        assert t["title"] and _en_ingles(t["title"]), nombre

        # El esquema que aceptan todos: un objeto plano de cadenas, enteros y booleanos.
        esquema = t["inputSchema"]
        crudo = json.dumps(esquema)
        for prohibido in ("anyOf", "oneOf", "allOf", "$ref", "$defs", '"null"', '"not"'):
            assert prohibido not in crudo, (nombre, prohibido)
        assert esquema["type"] == "object"
        obligatorios = esquema.get("required", [])
        for parametro, propiedad in esquema.get("properties", {}).items():
            assert re.fullmatch(r"[a-z][a-z0-9_]*", parametro), (nombre, parametro)
            assert _en_ingles(parametro.replace("_", " ")), (nombre, parametro)
            assert propiedad["type"] in {"string", "integer", "boolean"}, (nombre, parametro)
            descripcion = propiedad.get("description", "")
            assert len(descripcion) > 10 and _en_ingles(descripcion), (nombre, parametro)
            for valor in propiedad.get("enum", []):
                assert isinstance(valor, str) and _en_ingles(valor.replace("_", " "))
                assert valor not in ESPANOL, (nombre, parametro, valor)
            if parametro not in obligatorios:
                assert propiedad.get("default") is not None, (nombre, parametro)

        # Lo que cambia cosas lo dice, y lo que no, también.
        anotaciones = t["annotations"]
        assert anotaciones["openWorldHint"] is False
        assert anotaciones.get("destructiveHint") is not True
        if nombre in ESCRITURA:
            assert anotaciones["readOnlyHint"] is False
            assert t["description"].startswith(("CHANGES", "QUEUES")), nombre
            assert "Only call it when the person explicitly asks." in t["description"], nombre
        else:
            assert anotaciones["readOnlyHint"] is True
            assert t["description"].startswith("Use this"), nombre
            assert "Read-only" in t["description"], nombre


def test_closed_lists_travel_as_plain_string_enums(acceso, cli):
    """Las listas cerradas van como `enum` de cadenas en el esquema (lo que entienden
    todos los clientes), y quien las valida es la herramienta, que contesta con una frase
    que dice qué vale, no el validador del SDK con la suya."""
    herramientas = pedir(cli, rpc("tools/list"), crear(VE)).json()["result"]["tools"]
    enums = {
        (t["name"], parametro): propiedad["enum"]
        for t in herramientas
        for parametro, propiedad in t["inputSchema"].get("properties", {}).items()
        if "enum" in propiedad
    }
    assert enums == {
        ("get_attention_list", "section"): [
            "all",
            "red_alerts",
            "replies",
            "leads",
            "introductions",
        ],
        ("find_people", "status"): ["any", *mcp_ingles.ESTADOS.values()],
        ("list_signals", "type"): ["any", *mcp_ingles.TIPOS_SENAL.values()],
        ("get_weekly_scoreboard", "week"): ["last_week", "this_week"],
        ("list_channels", "scope"): ["watched", "all"],
        ("mark_contacted", "outcome"): ["none", *mcp_ingles.RESULTADOS.values()],
        ("discard_person", "reason"): ["not_qualified", "other"],
        ("update_research_info", "clear"): ["none", "company", "website", "links", "notes"],
        ("set_person_status", "status"): ["new", "researched", "client"],
    }
    token = crear(VE)
    for (nombre, parametro), valores in enums.items():
        texto = fallo(pedir(cli, llamada(nombre, {"person": "x", parametro: "nope"}), token))
        assert "pydantic" not in texto and "validation error" not in texto, (nombre, texto)
        assert "nope" in texto and all(v in texto for v in valores[-2:]), (nombre, texto)


def test_no_tool_can_post_send_delete_or_touch_spending(acceso, cli):
    herramientas = pedir(cli, rpc("tools/list"), crear(VE)).json()["result"]["tools"]
    for t in herramientas:
        assert not re.search(
            r"send|post|publish|message|reply_to|delete|remove|budget|cap|kill|threshold|setting",
            t["name"],
        ), t["name"]
        parametros = set(t["inputSchema"].get("properties", {}))
        assert not parametros & {"text", "message", "body", "email", "budget", "limit_usd"}


def test_the_guide_names_exactly_the_tools_that_exist():
    """La guía del equipo y el README nombran las diecinueve, y ninguna de las de antes."""
    raiz = pathlib.Path(__file__).parent.parent
    guia = (raiz / "docs" / "mcp-remoto.md").read_text()
    readme = (raiz / "README.md").read_text()
    remoto = readme[readme.index("### Para todo el equipo: MCP remoto") :]
    remoto = remoto[: remoto.index("docs/mcp-remoto.md")]
    viejas = lectura_viejas | escritura.NOMBRES_VIEJOS
    for texto in (guia, remoto):
        for nombre in LECTURA | ESCRITURA:
            assert f"`{nombre}`" in texto, nombre
        for nombre in viejas:
            assert nombre not in texto, nombre
    # Y nada con forma de herramienta que no exista.
    con_forma = set(
        re.findall(
            r"`((?:get|list|find|mark|set|add|log|snooze|discard|research|update)_[a-z_]+)`", guia
        )
    )
    assert con_forma == LECTURA | ESCRITURA
    assert "19 tools: 9 that read and 10 that change things" in guia
    assert "`mcp_emails`" in guia and "`dm_historial_emails`" in guia
    assert guia.isascii() or not re.search(r"[áéíóúñ¿¡]", guia)


lectura_viejas = {
    "personas_buscar",
    "persona_ver",
    "senales_recientes",
    "seguimientos_pendientes",
    "sugerencia_dm",
    "canales_listar",
    "canales_disponibles",
    "resumen_costes",
    "estado_sistema",
}


# ---------------------------------------------------------------------------------
# 4. Nada en español en ninguna salida
# ---------------------------------------------------------------------------------


def _tablas() -> dict[str, dict[str, str]]:
    return {
        nombre: valor
        for nombre, valor in vars(mcp_ingles).items()
        if nombre.isupper()
        and isinstance(valor, dict)
        and valor
        and all(isinstance(k, str) and isinstance(v, str) for k, v in valor.items())
    }


def _espanol() -> set[str]:
    """Todo valor de la base que alguna tabla traduce, y toda clave del dossier, menos lo
    que también es inglés válido (`fyi`, `back_office`, `roles`...)."""
    origen, destino = set(), set()
    for tabla in _tablas().values():
        origen |= set(tabla)
        destino |= set(tabla.values())
    for clave, (nombre, internas) in mcp_ingles._CLAVES_DOSSIER.items():
        origen |= {clave, *internas}
        destino |= {nombre, *internas.values()}
    return (origen | lectura.EN_ESPANOL | escritura.EN_ESPANOL) - destino


ESPANOL = _espanol()
# `research` es además el valor que la base guarda para un tipo de aviso (el MCP lo dice
# `research_card`): como valor suelto no puede salir, como clave es inglés corriente.
CLAVES_EN_ESPANOL = ESPANOL - {"research"}


def test_the_spanish_set_covers_every_mapping_table():
    tablas = _tablas()
    assert len(tablas) >= 17, sorted(tablas)
    for esperado in ("contactado", "pidieron", "llamada_agendada", "necesidad_declarada", "dueno"):
        assert esperado in ESPANOL
    for ingles in ("contacted", "they_asked", "call_booked", "fyi", "open", "client"):
        assert ingles not in ESPANOL


def _interior(valor: str):
    """Lo que hay dentro de un bloque delimitado, si es una estructura (el dossier)."""
    lineas = valor.split("\n")
    try:
        return json.loads("\n".join(lineas[1:-1]))
    except ValueError:
        return None


def _en_espanol(valor, ruta="$", *, de_terceros=False):
    """Las rutas de una salida donde hay una clave o un valor suelto en español. Dentro
    de un bloque delimitado los valores son de terceros y no se miran; las claves sí."""
    if isinstance(valor, dict):
        for clave, hijo in valor.items():
            if clave in CLAVES_EN_ESPANOL or not clave.isascii():
                yield f"{ruta}.{clave}#key"
            yield from _en_espanol(hijo, f"{ruta}.{clave}", de_terceros=de_terceros)
    elif isinstance(valor, list):
        for i, hijo in enumerate(valor):
            yield from _en_espanol(hijo, f"{ruta}[{i}]", de_terceros=de_terceros)
    elif isinstance(valor, str) and not de_terceros:
        if valor.startswith(f"<{mcp_ingles.TAG} "):
            dentro = _interior(valor)
            if isinstance(dentro, dict | list):
                yield from _en_espanol(dentro, f"{ruta}<fenced>", de_terceros=True)
        elif valor.strip().lower() in ESPANOL or not valor.isascii():
            yield f"{ruta}={valor!r}"


def test_the_checker_itself_catches_spanish():
    malo = {
        "status": "contactado",
        "estado": "x",
        "ok": ["they_asked", "pidieron"],
        "dossier": f'<{mcp_ingles.TAG} source="x">\n{{"empresa": {{"name": "soporte"}}}}\n'
        f"</{mcp_ingles.TAG}>",
    }
    assert sorted(_en_espanol(malo)) == [
        "$.dossier<fenced>.empresa#key",
        "$.estado#key",
        "$.ok[1]='pidieron'",
        "$.status='contactado'",
    ]


@pytest.fixture
def completo(todo):
    """Encima de `todo`, una fila de cada valor que las tablas de `mcp_ingles` traducen:
    cada estado de persona, cada tipo de señal y de aviso, cada cierre, cada resultado."""
    gente_ = {}
    for i, estado in enumerate(mcp_ingles.ESTADOS):
        fila = prospects.upsert_prospect(f"UQ{i}0000", full_name=f"Quinn {estado.title()}")
        db.execute(
            "update prospects set state = %s, company_name = 'Qorp', descarte_motivo = %s, "
            "hubspot_estado = %s where id = %s",
            (
                estado,
                "no_califica" if estado == "descartado" else None,
                list(mcp_ingles.HUBSPOT_PERSONA)[i % 3],
                fila["id"],
            ),
        )
        prospects.save_dossier(
            fila["id"],
            {
                "persona": {"nombre": "Q", "cargo": "CEO", "fuente": "https://q.example"},
                "empresa": {"nombre": "Qorp", "dominio": "q.example", "empleados_aprox": 40},
                "contratacion": {"vacantes_abiertas": 2, "roles": ["SDR"], "fuentes": []},
                "senales_contexto": [{"hecho": "raised", "fuente": "https://q.example/news"}],
                "encaje_handoff": {
                    "puntuacion": i % 4,
                    "evidencia": list(mcp_ingles.EVIDENCIA)[i % 4],
                    "razon": "r",
                },
                "huecos": ["size"],
                "busquedas_sugeridas": ["qorp careers"],
                "resumen": "s",
                "datos_proveedor": {
                    "consultado": "2026-12-01",
                    "fuente": "proveedor externo (sin verificar)",
                    "empleados_linkedin": 41,
                    "empleados_por_area": [{"area": "Sales", "empleados": 4}],
                    "evolucion_mensual": [{"mes": "2026-11", "empleados": 40}],
                    "sede": "Miami",
                },
            },
            [],
        )
        gente_[estado] = str(fila["id"])
    abierta = gente_["investigado"]
    ids = list(gente_.values())

    confianzas, alertas = list(mcp_ingles.CONFIANZA), [None, *mcp_ingles.ALERTA_SENAL]
    for i, tipo in enumerate(mcp_ingles.TIPOS_SENAL):
        alerta = alertas[i % 4]
        db.execute(
            "insert into slack_messages (channel_id, ts, user_id, text) values ('C1', %s, %s, 'x')",
            (f"50.{i}", f"UQ{i % 6}0000"),
        )
        db.execute(
            "insert into message_signals (prospect_id, channel_id, ts, detectada, tipo, cita, "
            "confianza, alerta_estado, alerta_motivo, alerta_channel_id, alerta_ts) "
            "values (%s, 'C1', %s, true, %s, 'we need help', %s, %s, %s, %s, %s)",
            (
                ids[i % 6],
                f"50.{i}",
                tipo,
                confianzas[i % 3],
                alerta,
                "tope" if alerta == "omitida" else None,
                "CH0001" if alerta == "publicada" else None,
                f"51.{i}" if alerta == "publicada" else None,
            ),
        )
    for i, tipo in enumerate(mcp_ingles.TIPOS_AVISO):
        lectura._rojo(
            ids[i % 6],
            f"60.{i}",
            tipo,
            dms=tipo in mcp_ingles.TIPOS_DE_DMS,
            horas=3 + i,
            canal="CDMS01" if tipo in mcp_ingles.TIPOS_DE_DMS else "CH0001",
        )
    for i, motivo in enumerate(mcp_ingles.MOTIVOS_CIERRE):
        db.execute(
            "insert into avisos_rojos (channel_id, message_ts, prospect_id, tipo, publicado_at, "
            "estado, cierre_motivo, cerrado_at) values ('CH0001', %s, %s, 'pidieron', "
            "now() - interval '6 hours', %s, %s, now() - interval '5 hours')",
            (f"70.{i}", ids[i % 6], "caducado" if motivo == "caducado" else "atendido", motivo),
        )
    resultados = [None, *mcp_ingles.RESULTADOS]
    for i, hubspot in enumerate(mcp_ingles.HUBSPOT_RESULTADO):
        db.execute(
            "insert into resultados_contacto (prospect_id, channel_id, message_ts, estado, "
            "contactado_at, resultado, resultado_at, nota, hubspot_estado) "
            "values (%s, 'CH0001', %s, 'publicado', now() - make_interval(hours => %s), %s, "
            "now(), 'note', %s)",
            (ids[i % 6], f"80.{i}", i + 1, resultados[i % 4], hubspot),
        )
    for i, estado_cola in enumerate(mcp_ingles.COLA):
        db.execute(
            "insert into research_jobs (slack_user_id, reason, status) values (%s, 'manual', %s)",
            (f"UQ{i}0000", estado_cola),
        )
    marcas = [None, "prospecto", "competidor", "club", "cliente"]
    for i, vacantes in enumerate(mcp_ingles.VACANTES_EVENTO):
        db.execute(
            "insert into lista_asistentes (lista_id, slack_user_id, nombre, marca, crm, "
            "vacantes_estado) values (%s, %s, %s, %s, %s, %s)",
            (
                todo["lista"],
                f"UQ{i}0000",
                f"Quinn {i}",
                marcas[i],
                [None, *mcp_ingles.CRM_EVENTO][i % 3],
                vacantes,
            ),
        )
    db.execute(
        "insert into lista_asistentes (lista_id, slack_user_id, nombre, marca) "
        "values (%s, 'UQ40000', 'Quinn 4', 'cliente')",
        (todo["lista"],),
    )
    return {**todo, "estados": gente_, "abierta": abierta}


def _lecturas(datos_) -> list[tuple[str, dict]]:
    bateria = list(lectura._todas(datos_))
    bateria += [("get_person", {"person": pid}) for pid in datos_["estados"].values()]
    bateria += [
        ("find_people", {"status": estado, "limit": 50}) for estado in mcp_ingles.ESTADOS.values()
    ]
    bateria += [
        ("list_signals", {"type": tipo, "days": 30}) for tipo in mcp_ingles.TIPOS_SENAL.values()
    ]
    bateria += [
        ("get_attention_list", {"limit": 50}),
        ("list_signals", {"days": 30, "limit": 50}),
        ("list_hiring_companies", {"days": 30, "limit": 50}),
        ("get_event_shortlist", {"event": str(datos_["lista"]), "limit": 50}),
    ]
    return bateria


def _escrituras(datos_) -> list[tuple[str, dict]]:
    """Una llamada de cada herramienta de escritura, y sus variantes con enumerados."""
    e = datos_["estados"]
    return [
        ("snooze_alert", {"person": e["investigado"], "hours": 3}),
        ("add_note", {"person": e["contactado"], "note": "two reps"}),
        ("mark_contacted", {"person": e["investigado"], "outcome": "waiting_on_reply"}),
        ("mark_contacted", {"person": e["investigado"], "outcome": "call_booked", "note": "n"}),
        ("mark_contacted", {"person": e["nuevo"], "outcome": "not_a_fit"}),
        ("mark_contacted", {"person": e["cliente"]}),
        ("mark_replied", {"person": e["incompleto"]}),
        ("mark_replied", {"person": "Dora"}),
        ("discard_person", {"person": e["incompleto"], "reason": "not_qualified"}),
        ("discard_person", {"person": e["descartado"]}),
        ("update_research_info", {"person": e["contactado"], "company": "Qorp Inc"}),
        ("update_research_info", {"person": e["descartado"], "notes": "x"}),
        ("research_person_again", {"person": e["contactado"]}),
        ("research_person_again", {"person": e["descartado"]}),
        ("set_person_status", {"person": e["descartado"], "status": "researched"}),
        ("set_person_status", {"person": e["cliente"], "status": "client"}),
        ("set_person_status", {"person": e["contactado"], "status": "new"}),
        ("set_channel_watch", {"channel": "C0NEW0001", "watching": True}),
        ("set_channel_watch", {"channel": "C0NEW0001", "watching": False}),
        ("log_event_meeting", {"event": str(datos_["lista"]), "attendee": "UQ10000", "note": "n"}),
        ("log_event_meeting", {"event": "miami", "attendee": "Quinn"}),  # ambigua
        ("mark_contacted", {"person": "Quinn"}),  # ambigua
        ("add_note", {"person": "nobody-by-that-name", "note": "n"}),
    ]


@pytest.mark.parametrize("correo", [VE, NO_VE])
def test_no_output_of_any_tool_has_a_spanish_key_or_value(acceso, completo, cli, correo):
    token = crear(correo)
    escritura.ajuste("mcp_llamadas_por_dia", 1000)
    vistas, cuerpos = set(), []
    for nombre, args in _lecturas(completo) + _escrituras(completo) + _lecturas(completo):
        r = pedir(cli, llamada(nombre, args), token)
        assert r.status_code == 200, (nombre, args, r.text)
        resultado = r.json()["result"]
        assert not resultado.get("isError"), (nombre, args, resultado)
        cuerpo = json.loads(resultado["content"][0]["text"])
        assert list(_en_espanol(cuerpo)) == [], (nombre, args)
        assert _bien_ordenada(cuerpo), nombre
        vistas.add(nombre)
        cuerpos.append(cuerpo)
    assert vistas == LECTURA | ESCRITURA

    # Y lo sembrado salió de verdad traducido: cada estado y cada tipo, por su nombre.
    todas = json.dumps(cuerpos, ensure_ascii=False)
    for ingles in ("new", "researched", "research_incomplete", "contacted", "client", "discarded"):
        assert f'"status": "{ingles}"' in todas, ingles
    for ingles in mcp_ingles.TIPOS_SENAL.values():
        assert f'"{ingles}"' in todas, ingles
    for ingles in ("they_asked", "mention", "thread_reply", "introduction", "research_card"):
        assert f'"{ingles}"' in todas, ingles
    for ingles in ("call_booked", "waiting_on_reply", "stated_need", "high", "medium", "low"):
        assert f'"{ingles}"' in todas, ingles


def test_errors_reach_the_assistant_in_english(acceso, completo, cli):
    token = crear(VE)
    persona_ = completo["abierta"]
    casos = [
        ("set_person_status", {"person": persona_, "status": "cliente"}),
        ("set_person_status", {"person": persona_, "status": "contacted"}),
        ("mark_contacted", {"person": persona_, "outcome": "llamada_agendada"}),
        ("discard_person", {"person": persona_, "reason": "no_califica"}),
        ("find_people", {"status": "contactado"}),
        ("list_signals", {"type": "soporte"}),
        ("get_attention_list", {"section": "rojos"}),
        ("snooze_alert", {"person": persona_, "hours": 500}),
        ("add_note", {"person": persona_, "note": "   "}),
        ("set_channel_watch", {"channel": "no-such-channel", "watching": True}),
        ("get_person", {}),
        ("no_such_tool", {}),
    ]
    antes = lectura._huella()
    for nombre, args in casos:
        texto = fallo(pedir(cli, llamada(nombre, args), token))
        assert texto.isascii() and len(texto) > 10, (nombre, texto)
        assert not ESPANOL_EN_TEXTO.search(re.sub(r"'[^']*'|\"[^\"]*\"", "", texto)), (
            nombre,
            texto,
        )
    assert escritura.auditoria() == []
    despues = lectura._huella()
    # Lo único que se movió es el contador de uso de la conexión.
    assert {t for t in antes if antes[t] != despues[t]} <= {"mcp_tokens", "agent_actions"}


# ---------------------------------------------------------------------------------
# 5. Los mensajes directos
# ---------------------------------------------------------------------------------

AVISO_DMS = {
    "available": False,
    "notice": "Direct-message information is not available to this account.",
}
SECRETOS_DM = ("DDORA", "DAAAA", "T0OWNER", "app.slack.com", lectura.SUGERENCIA)


def _bloques_dms(valor):
    if isinstance(valor, dict):
        for clave, hijo in valor.items():
            if clave == "direct_messages":
                yield hijo
            yield from _bloques_dms(hijo)
    elif isinstance(valor, list):
        for hijo in valor:
            yield from _bloques_dms(hijo)


@pytest.mark.parametrize("tipo", CREDENCIALES)
def test_a_caller_outside_the_dm_list_gets_nothing_derived_from_dms(acceso, todo, cli, tipo):
    """Dora solo existe por los mensajes directos (su aviso, su contacto, su
    conversación) y Ada tiene una conversación con sugerencia. Quien no está en
    `dm_historial_emails` no recibe nada de eso de ninguna herramienta, ni leyendo ni
    cambiando, y se le dice sin rodeos."""
    token = credencial(cli, tipo, NO_VE)
    dora, ada = str(todo["dora"]["id"]), str(todo["ada"]["id"])
    antes = escritura.rastro("DDORA")
    bateria = lectura._todas(todo) + [
        ("mark_replied", {"person": dora}),
        ("snooze_alert", {"person": dora}),
        ("add_note", {"person": dora, "note": "x"}),
        ("mark_replied", {"person": ada}),
        ("get_person", {"person": dora}),
        ("get_attention_list", {"limit": 50}),
        ("get_weekly_scoreboard", {"week": "this_week"}),
    ]
    avisos = 0
    for nombre, args in bateria:
        r = pedir(cli, llamada(nombre, args), token)
        assert r.status_code == 200, (nombre, r.text)
        crudo = r.text
        for secreto in (*SECRETOS_DM, lectura.SECRETO_DM, "She asked about timing"):
            assert secreto not in crudo, (nombre, args, secreto)
        assert todo["rojo_dora"] not in crudo, (nombre, args)
        for clave in ("slack_url", "suggested_reply", "has_suggested_reply", "last_message_from"):
            if nombre != "get_attention_list":
                assert f'\\"{clave}\\"' not in crudo, (nombre, clave)
        resultado = r.json()["result"]
        if resultado.get("isError"):
            continue
        for bloque in _bloques_dms(json.loads(resultado["content"][0]["text"])):
            assert bloque == AVISO_DMS, (nombre, args)
            avisos += 1
    assert avisos >= 3
    _dms_de_dora_intactos(todo, antes)

    # Marcarla contactada o descartarla sí cierra todo lo suyo (la persona deja de
    # necesitar atención, venga de donde venga), pero a quien no ve los mensajes directos
    # no se le cuenta ni cuántos avisos privados había.
    for nombre in ("mark_contacted", "discard_person"):
        r = pedir(cli, llamada(nombre, {"person": dora}), token)
        for secreto in (*SECRETOS_DM, lectura.SECRETO_DM, todo["rojo_dora"]):
            assert secreto not in r.text, (nombre, secreto)
        cuerpo = salida(r)
        assert cuerpo["red_alerts_closed"] == 0, nombre
        assert list(_bloques_dms(cuerpo)) in ([], [AVISO_DMS]), nombre
    assert escritura.rastro("DDORA") == antes


def _dms_de_dora_intactos(todo, antes):
    """Lo que salió de los mensajes directos sigue como estaba: ni el rastro de la
    conversación, ni su aviso rojo, ni su contacto se tocaron."""
    dora = str(todo["dora"]["id"])
    assert escritura.rastro("DDORA") == antes
    assert escritura.aviso(todo["rojo_dora"])["estado"] == "abierto"
    assert escritura.aviso(todo["rojo_dora"])["pospuesto_hasta"] is None
    [contacto] = [c for c in escritura.contactos(dora) if c["de_dms"]]
    assert contacto["nota"] is None and contacto["resultado"] is None


@pytest.mark.parametrize("tipo", CREDENCIALES)
def test_a_caller_inside_the_dm_list_gets_it(acceso, todo, cli, tipo):
    token = credencial(cli, tipo, VE)
    dora, ada = str(todo["dora"]["id"]), str(todo["ada"]["id"])

    atencion = usar(cli, token, "get_attention_list", {"limit": 50})
    assert todo["rojo_dora"] in json.dumps(atencion)
    de_dora = usar(cli, token, "get_person", {"person": dora})
    assert de_dora["direct_messages"]["available"] is True
    de_ada = usar(cli, token, "get_person", {"person": ada})
    assert de_ada["direct_messages"]["available"] is True
    assert lectura.SUGERENCIA in json.dumps(de_ada)
    assert usar(cli, token, "get_agent_status")["your_access"] == {"can_see_direct_messages": True}
    # El texto de un mensaje directo no sale para nadie.
    for nombre, args in lectura._todas(todo):
        assert lectura.SECRETO_DM not in pedir(cli, llamada(nombre, args), token).text, nombre

    # Y puede actuar sobre lo que ve: la conversación de Dora deja de esperar.
    r = usar(cli, token, "mark_replied", {"person": dora})
    assert r["direct_messages"] == {"available": True, "follow_up_cleared": True}
    assert escritura.rastro("DDORA")["respondido_a_mano_at"] is not None
    assert escritura.aviso(todo["rojo_dora"])["estado"] == "atendido"
    assert "DDORA" not in json.dumps(r)


def test_the_dm_list_is_read_on_every_call(acceso, todo, cli):
    """Quitar un correo de `dm_historial_emails` corta lo de los DMs en la llamada
    siguiente, con la misma conexión."""
    token, dora = crear(VE), str(todo["dora"]["id"])
    assert usar(cli, token, "get_person", {"person": dora})["direct_messages"]["available"]
    escritura.ajuste("dm_historial_emails", [])
    assert usar(cli, token, "get_person", {"person": dora})["direct_messages"] == AVISO_DMS
    assert todo["rojo_dora"] not in json.dumps(usar(cli, token, "get_attention_list"))


def test_the_caller_cannot_claim_dm_access_or_another_identity(acceso, todo, cli):
    token, dora = crear(NO_VE), str(todo["dora"]["id"])
    for extra in ({"ve_dms": True}, {"email": VE}, {"caller": VE, "p_ve_dms": True}):
        r = pedir(cli, llamada("get_person", {"person": dora, **extra}), token)
        assert "DDORA" not in r.text and lectura.SUGERENCIA not in r.text
        r = pedir(cli, llamada("mark_replied", {"person": dora, **extra}), token)
        assert "follow_up_cleared" not in r.text
    assert escritura.rastro("DDORA")["respondido_a_mano_at"] is None
    assert {f["payload"]["email"] for f in escritura.auditoria()} <= {NO_VE}


# ---------------------------------------------------------------------------------
# 6. Cada escritura deja lo mismo que su botón o su acción del panel
# ---------------------------------------------------------------------------------


@pytest.fixture
def par(slack, boton, cli):
    """Ada y Ben, iguales: con Ada actúa el botón o el panel, con Ben el asistente de Ana
    por HTTP. Devuelve también el token de Ana y cuánto llevaba publicado Slack."""
    ada, ben = escritura.persona("UADA", "Ada Ruiz"), escritura.persona("UBEN", "Ben Soto")
    return {"ada": ada, "ben": ben, "token": crear(ANA, "Ana's assistant")}


def _firmado(herramienta, token, pid=None):
    """La única fila de auditoría de esa herramienta: a nombre de Ana y de su conexión."""
    [fila] = [f for f in escritura.auditoria() if f["payload"]["herramienta"] == herramienta]
    assert fila["payload"]["email"] == ANA and fila["payload"]["sufijo"] == token[-4:]
    assert token not in json.dumps(fila, default=str)
    if pid is not None:
        assert str(fila["prospect_id"]) == pid
    return fila


def _slack_quieto(slack_, antes):
    assert (len(slack_.posted), len(slack_.updated)) == antes


def test_mark_contacted_over_http_is_the_contacted_button(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    de_ada, de_ben = escritura.rojo(ada, "1700000100.000100"), escritura.rojo(ben, "1700000102.0")
    escritura.clic_en_tarjeta(boton, "contactado", ada)
    antes = len(slack.posted), len(slack.updated)

    r = usar(cli, token, "mark_contacted", {"person": "Ben Soto"})

    assert escritura.ficha(ben) == escritura.ficha(ada)
    assert escritura.ficha(ben) == {"state": "contactado", "descarte_motivo": None}
    assert escritura.cierre(de_ben) == escritura.cierre(de_ada)
    assert escritura.cierre(de_ben)["cierre_motivo"] == "contactado"
    (del_boton,) = escritura.ledger("boton_pulsado", ada)
    (del_mcp,) = escritura.ledger("boton_pulsado", ben)
    assert del_boton["accion"] == del_mcp["accion"] == "contactado"
    assert del_mcp["usuario"] == ANA and del_mcp["origen"] == "mcp"
    assert (r["previous_status"], r["status"], r["red_alerts_closed"]) == (
        "researched",
        "contacted",
        1,
    )
    _firmado("mark_contacted", token, ben)
    _slack_quieto(slack, antes)


def test_mark_contacted_not_a_fit_over_http_is_the_not_a_fit_button(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    escritura.ajuste("resultado_activo", True)
    escritura.clic_en_tarjeta(boton, "contactado", ada, ts="1700000100.000100")
    (contacto,) = escritura.contactos(ada)
    boton(
        {
            "type": "block_actions",
            "user": {"id": escritura.AG, "username": "anthony"},
            "channel": {"id": escritura.PRINCIPAL},
            "actions": [
                {
                    "action_id": f"{resultado_contacto.PREFIJO}no_encaja",
                    "value": str(contacto["id"]),
                }
            ],
            "message": {"ts": "1700000100.000200", "thread_ts": "1700000100.000100", "blocks": []},
        }
    )
    antes = len(slack.posted), len(slack.updated)
    r = usar(cli, token, "mark_contacted", {"person": ben, "outcome": "not_a_fit"})
    assert r["status"] == "discarded" and r["outcome"] == "not_a_fit"
    assert escritura.ficha(ben)["state"] == "descartado"
    assert escritura.ficha(ben) == escritura.ficha(ada)
    _firmado("mark_contacted", token, ben)
    _slack_quieto(slack, antes)


def test_mark_replied_over_http_is_already_replied(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    escritura.dm("DADA", ada, "UADA")
    escritura.dm("DBEN", ben, "UBEN")
    de_ada = escritura.rojo(ada, "1700000100.000100", tipo="responder", de_dms=True)
    de_ben = escritura.rojo(ben, "1700000102.000100", tipo="responder", de_dms=True)
    escritura.clic_en_linea(boton, "respondido", ada, "dm:DADA")
    antes = len(slack.posted), len(slack.updated)

    r = usar(cli, token, "mark_replied", {"person": "Ben Soto"})

    assert escritura.ficha(ben) == escritura.ficha(ada)
    assert escritura.cierre(de_ben) == escritura.cierre(de_ada)
    assert escritura.cierre(de_ben)["cierre_motivo"] == "respondido"
    for dm_id in ("DADA", "DBEN"):
        fila = escritura.rastro(dm_id)
        assert fila["respondido_a_mano_at"] is not None
        assert fila["respondido_a_mano_hasta"].timestamp() > float(fila["ultimo_ts"])
    assert r["direct_messages"] == {"available": True, "follow_up_cleared": True}
    _firmado("mark_replied", token, ben)
    _slack_quieto(slack, antes)


def test_discard_person_over_http_is_the_discard_button(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    de_ada, de_ben = escritura.rojo(ada, "1700000100.000100"), escritura.rojo(ben, "1700000102.0")
    escritura.clic_en_tarjeta(boton, "descartar", ada)
    antes = len(slack.posted), len(slack.updated)

    r = usar(cli, token, "discard_person", {"person": ben})

    assert escritura.ficha(ben) == escritura.ficha(ada)
    assert escritura.ficha(ben) == {"state": "descartado", "descarte_motivo": None}
    assert escritura.cierre(de_ben) == escritura.cierre(de_ada)
    assert (r["previous_status"], r["status"]) == ("researched", "discarded")
    assert db.fetch_one("select count(*) as n from prospects")["n"] == 2  # nada se borra
    _firmado("discard_person", token, ben)
    _slack_quieto(slack, antes)


def test_snooze_alert_over_http_is_remind_me_later(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    de_ada, de_ben = escritura.rojo(ada, "1700000100.000100"), escritura.rojo(ben, "1700000102.0")
    boton(
        {
            "type": "block_actions",
            "user": {"id": escritura.AG, "username": "anthony"},
            "channel": {"id": escritura.PRINCIPAL},
            "actions": [{"action_id": recordatorios_rojos.ACTION_ID, "value": de_ada}],
            "message": {"ts": "1700000100.000200", "thread_ts": "1700000100.000100", "blocks": []},
        }
    )
    antes = len(slack.posted), len(slack.updated)

    r = usar(cli, token, "snooze_alert", {"person": "Ben Soto"})

    a, b = escritura.aviso(de_ada), escritura.aviso(de_ben)
    assert a["estado"] == b["estado"] == "abierto"
    assert abs(a["pospuesto_hasta"] - b["pospuesto_hasta"]) < timedelta(seconds=30)
    assert b["pospuesto_hasta"] - datetime.now(UTC) > timedelta(minutes=115)
    assert r["alerts_snoozed"] == 1 and r["snoozed_until_at"].endswith("Z")
    _firmado("snooze_alert", token, ben)
    _slack_quieto(slack, antes)


def test_add_note_over_http_is_the_add_a_note_window(par, slack, boton, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    escritura.ajuste("resultado_activo", True)
    escritura.clic_en_tarjeta(boton, "contactado", ada, ts="1700000100.000100")
    escritura.clic_en_tarjeta(boton, "contactado", ben, ts="1700000102.000100")
    (de_ada,) = escritura.contactos(ada)
    boton(
        {
            "type": "view_submission",
            "user": {"id": escritura.AG, "username": "anthony"},
            "view": {
                "callback_id": resultado_contacto.CALLBACK_NOTA,
                "private_metadata": str(de_ada["id"]),
                "state": {
                    "values": {
                        "nota": {"texto": {"type": "plain_text_input", "value": " Two reps "}}
                    }
                },
            },
        }
    )
    antes = len(slack.posted), len(slack.updated)

    r = usar(cli, token, "add_note", {"person": "Ben Soto", "note": " Two reps "})

    (de_ada,), (de_ben,) = escritura.contactos(ada), escritura.contactos(ben)
    for columna in ("nota", "hubspot_estado", "hubspot_intentos", "hubspot_at", "resultado"):
        assert de_ben[columna] == de_ada[columna], columna
    assert de_ben["nota"] == "Two reps" and de_ben["hubspot_estado"] == "pendiente"
    assert r["crm_sync"] == "pending" and "Two reps" not in json.dumps(r)
    _firmado("add_note", token, ben)
    _slack_quieto(slack, antes)


def test_update_research_info_over_http_is_help_the_research(par, slack, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    enlaces = ["https://acme.com/team", "https://blog.acme.com"]
    as_user(
        ANA,
        "select panel_ayudar_research(%s, %s, %s, %s, %s)",
        (ada, " Acme Corp ", "https://www.Acme.com/about", enlaces, "Series A"),
    )
    antes = len(slack.posted), len(slack.updated)

    r = usar(
        cli,
        token,
        "update_research_info",
        {
            "person": "Ben Soto",
            "company": " Acme Corp ",
            "website": "https://www.Acme.com/about",
            "links": ", ".join(enlaces),
            "notes": "Series A",
        },
    )

    columnas = (
        "company_name_override",
        "company_domain_override",
        "research_links",
        "research_notes",
        "state",
    )
    a, b = escritura.guardado("UADA"), escritura.guardado("UBEN")
    assert {c: b[c] for c in columnas} == {c: a[c] for c in columnas}
    assert b["company_domain_override"] == "acme.com"
    assert escritura.cola("UBEN") == escritura.cola("UADA")
    assert escritura.cola("UBEN") == [{"status": "pendiente", "reason": "manual"}]
    assert r["research"] == "queued"
    _firmado("update_research_info", token, ben)
    _slack_quieto(slack, antes)


def test_research_person_again_over_http_is_research_again(par, slack, cli):
    ben, token = par["ben"], par["token"]
    # El panel inserta el trabajo con su política de RLS (`panel_reinvestiga`, 0008).
    as_user(
        ANA,
        "insert into research_jobs (slack_user_id, reason) values ('UADA', 'manual')",
    )
    antes = len(slack.posted), len(slack.updated)
    r = usar(cli, token, "research_person_again", {"person": "Ben Soto"})
    assert escritura.cola("UBEN") == escritura.cola("UADA")
    assert escritura.cola("UBEN") == [{"status": "pendiente", "reason": "manual"}]
    assert r["research"] == "queued"
    # No gasta nada por sí misma: solo encola, y el worker aplica sus topes de siempre.
    assert db.fetch_one("select count(*) as n from llm_calls")["n"] == 0
    assert db.fetch_one("select count(*) as n from cost_events")["n"] == 0
    _firmado("research_person_again", token, ben)
    _slack_quieto(slack, antes)


def test_set_person_status_over_http_is_the_panel_selector(par, slack, cli):
    ada, ben, token = par["ada"], par["ben"], par["token"]
    # El selector del panel es un UPDATE con la sesión de la persona (panel/acciones.ts).
    as_user(ANA, "update prospects set state = 'cliente', updated_at = now() where id = %s", (ada,))
    antes = len(slack.posted), len(slack.updated)
    r = usar(cli, token, "set_person_status", {"person": "Ben Soto", "status": "client"})
    assert escritura.ficha(ben) == escritura.ficha(ada)
    assert escritura.ficha(ben) == {"state": "cliente", "descarte_motivo": None}
    assert (r["previous_status"], r["status"]) == ("researched", "client")
    _firmado("set_person_status", token, ben)
    _slack_quieto(slack, antes)


def test_set_channel_watch_over_http_is_the_panel_channel_list(canales_vigilados, slack, cli):
    token = crear(ANA)
    # Lo que deja el panel al añadir #hiring a la lista...
    as_user(ANA, "select panel_guardar_canales(%s)", (["C0ABC123", "C0DEF456", "C0XYZ789"],))
    del_panel = escritura.vigilados()
    escritura.ajuste("slack_channel_ids", ["C0ABC123", "C0DEF456"])
    antes = len(slack.posted), len(slack.updated)
    # ...es lo que deja el asistente al pedirlo por su nombre.
    r = usar(cli, token, "set_channel_watch", {"channel": "#hiring", "watching": True})
    assert escritura.vigilados() == del_panel == ["C0ABC123", "C0DEF456", "C0XYZ789"]
    assert r["channel"] == {"channel_id": "C0XYZ789", "name": "#hiring"}
    fila = _firmado("set_channel_watch", token)
    assert fila["payload"]["clave"] == "slack_channel_ids"

    r = usar(cli, token, "set_channel_watch", {"channel": "C0XYZ789", "watching": False})
    assert escritura.vigilados() == ["C0ABC123", "C0DEF456"] and r["watching"] is False
    # El canal donde el agente publica sus tarjetas no se vigila jamás.
    texto = fallo(
        pedir(
            cli,
            # El fixture `slack` deja como canal de tarjetas el principal de Handoff.
            llamada("set_channel_watch", {"channel": escritura.PRINCIPAL, "watching": True}),
            token,
        )
    )
    assert texto.isascii() and escritura.vigilados() == ["C0ABC123", "C0DEF456"]
    _slack_quieto(slack, antes)


def test_log_event_meeting_over_http_is_the_event_page(evento, slack, cli):
    token = crear(ANA)
    del_panel, del_mcp = evento["Cap Cana retreat"], evento["Miami dinner"]
    as_user(ANA, "select panel_lista_hablado(%s, 'U1', true)", (del_panel,))
    as_user(ANA, "select panel_lista_nota(%s, 'U1', %s)", (del_panel, " Hiring two SDRs "))
    antes = len(slack.posted), len(slack.updated)

    r = usar(
        cli,
        token,
        "log_event_meeting",
        {"event": "miami", "attendee": "Ada Ruiz", "note": " Hiring two SDRs "},
    )

    a, b = escritura.asistente(del_panel), escritura.asistente(del_mcp)
    assert a["hablado_at"] is not None and b["hablado_at"] is not None
    assert a["hablado_por"] == b["hablado_por"] == ANA
    assert escritura.notas_de(del_mcp) == escritura.notas_de(del_panel)
    assert r["notes_count"] == 1 and "Hiring two SDRs" not in json.dumps(r)
    _firmado("log_event_meeting", token)
    _slack_quieto(slack, antes)


def test_every_write_tool_has_an_equivalence_test_here():
    """Añadir una herramienta de escritura obliga a venir a comparar su efecto."""
    aqui = set(globals())
    for nombre in ESCRITURA:
        assert any(n.startswith(f"test_{nombre}_over_http_is_") for n in aqui), nombre


# --- el tope y las negativas ---


def test_the_daily_write_cap_holds_over_http_and_reads_go_on(equipo, gente, slack, cli):
    escritura.ajuste("mcp_escrituras_por_dia", 2)
    token, otro = crear(ANA), crear(ANA, "second connection")
    usar(cli, token, "mark_contacted", {"person": "U1"})
    usar(cli, otro, "research_person_again", {"person": "U1"})
    huella = lectura._huella()

    # La tercera, por cualquiera de sus conexiones y con cualquier herramienta: no.
    for credencial_, (nombre, args) in zip(
        [token, otro] * 5, [(n, a) for n, a in escritura.ESCRITURAS if n != "log_event_meeting"]
    ):
        texto = fallo(pedir(cli, llamada(nombre, args), credencial_))
        assert "daily write limit reached (2 changes per person per day)" in texto
        assert texto.isascii()
    despues = lectura._huella()
    assert {t for t in huella if huella[t] != despues[t]} <= {"mcp_tokens"}
    assert len(escritura.auditoria()) == 2

    # Leer sigue, y el tope es por persona: Bea conserva el suyo.
    assert usar(cli, token, "get_person", {"person": "U1"})["person"]["status"] == "contacted"
    usar(cli, crear(BEA), "discard_person", {"person": "U2"})
    assert [f["payload"]["email"] for f in escritura.auditoria()] == [ANA, ANA, BEA]


def test_the_daily_call_cap_is_said_in_english_inside_the_protocol(equipo, gente, cli):
    escritura.ajuste("mcp_llamadas_por_dia", 1)
    token = crear(ANA)
    usar(cli, token, "get_agent_status")
    texto = fallo(pedir(cli, llamada("mark_contacted", {"person": "U1"}), token))
    assert texto == mcp_auth.MSG_TOPE == "Daily call limit reached. Try again tomorrow."
    assert escritura.estado_de("U1") == "nuevo" and escritura.auditoria() == []


@pytest.mark.parametrize("nombre,args", [(n, a) for n, a in escritura.DE_PERSONA])
def test_an_unknown_person_is_a_useful_english_answer_and_no_change(
    equipo, gente, cli, nombre, args
):
    token = crear(ANA)
    antes = lectura._huella()
    r = usar(cli, token, nombre, {**args, "person": "Zoe Nobody"})
    assert r["ok"] is False and r["changed"] is False and r["found"] is False
    assert r["candidates"] == []
    assert "No person matches" in r["summary"] and r["summary"].isascii()
    assert any("find_people" in paso for paso in r["next_steps"])
    despues = lectura._huella()
    assert {t for t in antes if antes[t] != despues[t]} <= {"mcp_tokens", "agent_actions"}
    assert escritura.auditoria() == []


@pytest.mark.parametrize("nombre,args", [(n, a) for n, a in escritura.DE_PERSONA])
def test_an_ambiguous_name_returns_candidates_and_changes_nothing(equipo, gente, cli, nombre, args):
    prospects.upsert_prospect("U3", full_name="Ada Stone")
    token = crear(ANA)
    r = usar(cli, token, nombre, {**args, "person": "ada"})
    assert r["ok"] is False and r["changed"] is False and r["found"] is False
    assert len(r["candidates"]) == 2
    assert r["summary"].startswith("2 people match that name. Ask which one is meant")
    for candidata in r["candidates"]:
        assert candidata["person_id"] and candidata["name"].startswith(f"<{mcp_ingles.TAG} ")
    assert escritura.estado_de("U1") == escritura.estado_de("U3") == "nuevo"
    assert escritura.auditoria() == [] and escritura.cola("U1") == []

    # Con el person_id de una candidata, la misma llamada ya actúa sobre esa y solo esa.
    elegido = next(c["person_id"] for c in r["candidates"] if "Ada Ruiz" in c["name"])
    respuesta = pedir(cli, llamada(nombre, {**args, "person": elegido}), token)
    if nombre == "add_note":
        # Encontró a la persona; lo que falta es un contacto donde colgar la nota.
        assert "No contact is on record for this person yet" in fallo(respuesta)
    else:
        assert salida(respuesta)["ok"] is True
    assert escritura.estado_de("U3") == "nuevo"


@pytest.mark.parametrize(
    "malo,pista",
    [
        ("cliente", "client"),
        ("contacted", "mark_contacted"),
        ("discarded", "discard_person"),
        ("archived", "client"),
        ("", "client"),
    ],
)
def test_an_invalid_status_is_refused_in_english_saying_what_is_valid(
    equipo, gente, cli, malo, pista
):
    token = crear(ANA)
    texto = fallo(pedir(cli, llamada("set_person_status", {"person": "U1", "status": malo}), token))
    assert texto.isascii() and pista in texto, texto
    assert escritura.estado_de("U1") == "nuevo" and escritura.auditoria() == []


# ---------------------------------------------------------------------------------
# 7. Lo demás que sirve la misma app sigue igual
# ---------------------------------------------------------------------------------


def test_the_slack_button_endpoint_does_not_depend_on_the_mcp(slack, boton, cli):
    """Con el MCP cerrado para todos (lista vacía) y recibiendo peticiones rechazadas, un
    clic firmado de Slack hace lo de siempre y uno sin firmar se rechaza como siempre."""
    ada = escritura.persona("UADA", "Ada Ruiz")
    aviso_ada = escritura.rojo(ada)
    token = crear(ANA)
    permitir_mcp()
    assert pedir(cli, llamada("get_agent_status"), token).status_code == 403
    assert cli.post("/mcp", content="{", headers=HEADERS).status_code == 401

    escritura.clic_en_tarjeta(boton, "contactado", ada)
    assert escritura.ficha(ada)["state"] == "contactado"
    assert escritura.cierre(aviso_ada)["cierre_motivo"] == "contactado"
    (pulsado,) = escritura.ledger("boton_pulsado", ada)
    assert pulsado["accion"] == "contactado" and pulsado.get("origen") != "mcp"

    cuerpo = ("payload=" + json.dumps({"type": "block_actions"})).encode()
    assert post_slack(cli, cuerpo, signature="v0=" + "0" * 64).status_code == 401
    # Una credencial del MCP no firma nada para Slack.
    r = cli.post("/slack/acciones", content=cuerpo, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert escritura.auditoria() == []


def test_the_panel_chat_endpoint_does_not_accept_mcp_credentials(equipo, gente, cli, monkeypatch):
    """El chat del panel sigue pidiendo la sesión del panel: sin ella, o con un token del
    MCP en su lugar, contesta lo mismo que antes y no manda nada."""
    from handoff_agent import chat_envio

    enviados = []
    monkeypatch.setattr(chat_envio, "enviar_desde_panel", lambda *a, **k: enviados.append(a))
    monkeypatch.setattr(web_app, "_correo_de_sesion", lambda settings, token: None)
    cuerpo = {"destino": "C0FOUNDERS", "texto": "hello"}

    r = cli.post("/panel/chat/enviar", json=cuerpo)
    assert r.status_code == 401
    assert r.json() == {"ok": False, "error": "Sign in again to send messages."}
    for token in (crear(ANA), credencial(cli, "oauth", ANA)):
        r = cli.post(
            "/panel/chat/enviar", json=cuerpo, headers={"Authorization": f"Bearer {token}"}
        )
        assert r.status_code == 401
        assert r.json() == {"ok": False, "error": "Your session expired. Sign in again."}
    assert enviados == []
    assert cli.get("/salud").status_code == 200
