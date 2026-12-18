"""OAuth del MCP remoto: el flujo completo y, sobre todo, lo que NO debe poder hacerse.

Esto expone un formulario de contraseña a internet, así que la mayoría de estos tests son
sobre lo que tiene que fallar: PKCE obligatorio, redirect_uri exacta, códigos de un solo
uso y de vida corta, refresh rotatorio, límite de intentos, y nada de secretos en los
logs ni en las respuestas.

Supabase Auth no se llama de verdad (respx simula GoTrue), y los tokens estáticos de 0023
tienen que seguir funcionando exactamente igual: lo vigila `tests/test_mcp_auth.py` entero
más `test_a_static_token_and_an_oauth_token_work_side_by_side` de aquí.
"""

import base64
import hashlib
import json
import logging
import re
import secrets

import httpx
import psycopg
import pytest
import respx
from fastapi.testclient import TestClient

from handoff_agent import db
from handoff_agent.web import app as web_app
from handoff_agent.web import oauth, oauth_login
from handoff_agent.web import oauth_almacen as almacen
from tests.test_mcp_auth import es_el_tope, permitir_mcp
from tests.test_panel_rls import as_user

ANA = "ana@example.com"
BEA = "bea@example.com"
EXTRANO = "intruso@example.com"
# Está en el panel, pero no en la lista de quienes pueden usar el MCP (0061).
CARLA = "carla@example.com"
NO_PERMITIDA = "This account is not allowed to connect an assistant to Handoff."
PASSWORD = "no-es-la-de-nadie"

BASE = "https://handoff.example"
RECURSO = BASE + "/mcp"
SUPA = "https://supa.example"
SUPA_HOST = "supa.example"
CALLBACK = "https://claude.example/api/mcp/auth_callback"

HEADERS_MCP = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
ID_RE = re.compile(r'name="request_id" value="([^"]+)"')


# --- fixtures y ayudantes --------------------------------------------------------


@pytest.fixture
def equipo(conn):
    """Ana y Bea: en el panel y en la lista del MCP. Carla: solo en el panel."""
    for email in (ANA, BEA, CARLA):
        db.execute("insert into panel_users (email) values (%s)", (email,))
    permitir_mcp(ANA, BEA)


@pytest.fixture
def entorno(monkeypatch, equipo):
    """El OAuth encendido: la URL pública de este servicio y el Supabase simulado."""
    monkeypatch.setenv("MCP_PUBLIC_URL", BASE)
    monkeypatch.setenv("SUPABASE_URL", SUPA)
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_de_prueba")


@pytest.fixture
def cli(entorno):
    # Sin seguir redirecciones: la redirección ES lo que se comprueba.
    with TestClient(web_app.app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def apagado(monkeypatch, equipo):
    """Sin MCP_PUBLIC_URL: el OAuth no existe y el MCP sigue con tokens estáticos."""
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    with TestClient(web_app.app, follow_redirects=False) as c:
        yield c


def gotrue(email=ANA, status=200):
    """La respuesta de Supabase Auth al login por contraseña."""
    cuerpo = (
        {"access_token": "jwt-de-supabase", "token_type": "bearer", "user": {"email": email}}
        if status == 200
        else {"error_code": "invalid_credentials", "msg": "Invalid login credentials"}
    )
    return respx.route(method="POST", host=SUPA_HOST, path="/auth/v1/token").mock(
        return_value=httpx.Response(status, json=cuerpo)
    )


def pkce():
    verifier = secrets.token_urlsafe(32)
    reto = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, reto


def registrar(cli, redirect_uris=(CALLBACK,), **extra):
    return cli.post(
        "/oauth/register",
        json={"redirect_uris": list(redirect_uris), "client_name": "Claude", **extra},
    )


def client_id(cli, **kwargs):
    respuesta = registrar(cli, **kwargs)
    assert respuesta.status_code == 201, respuesta.text
    return respuesta.json()["client_id"]


def autorizar(cli, cid, reto, **cambios):
    params = {
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": CALLBACK,
        "code_challenge": reto,
        "code_challenge_method": "S256",
        "state": "xyz-123",
        "resource": RECURSO,
        **cambios,
    }
    params = {k: v for k, v in params.items() if v is not None}
    return cli.get("/oauth/authorize", params=params)


def id_de_solicitud(pagina):
    encontrado = ID_RE.search(pagina.text)
    assert encontrado, pagina.text[:400]
    return encontrado.group(1)


def entrar(cli, solicitud_id, email=ANA, password=PASSWORD):
    return cli.post(
        "/oauth/authorize",
        data={"request_id": solicitud_id, "email": email, "password": password},
    )


def codigo_de(redireccion):
    assert redireccion.status_code == 303, redireccion.text[:400]
    return dict(httpx.URL(redireccion.headers["location"]).params)


def canjear(cli, cid, codigo, verifier, **cambios):
    datos = {
        "grant_type": "authorization_code",
        "code": codigo,
        "client_id": cid,
        "redirect_uri": CALLBACK,
        "code_verifier": verifier,
        "resource": RECURSO,
        **cambios,
    }
    return cli.post("/oauth/token", data={k: v for k, v in datos.items() if v is not None})


def conectar(cli, email=ANA):
    """El flujo entero de un usuario, tal como lo hace el cliente: registro, autorización,
    login, canje. Devuelve `(client_id, verifier, respuesta del token)`."""
    cid = client_id(cli)
    verifier, reto = pkce()
    with respx.mock:
        gotrue(email)
        pagina = autorizar(cli, cid, reto)
        assert pagina.status_code == 200
        redireccion = entrar(cli, id_de_solicitud(pagina), email)
    codigo = codigo_de(redireccion)["code"]
    return cid, verifier, canjear(cli, cid, codigo, verifier)


def llamada_mcp(cli, token):
    return cli.post(
        "/mcp",
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_agent_status", "arguments": {}},
            }
        ),
        headers={**HEADERS_MCP, "Authorization": f"Bearer {token}"},
    )


# --- metadatos (RFC 9728 y RFC 8414) ---------------------------------------------


@pytest.mark.parametrize(
    "ruta", ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"]
)
def test_the_resource_metadata_is_served_where_the_spec_looks_for_it(cli, ruta):
    datos = cli.get(ruta).json()
    assert datos["resource"] == RECURSO
    assert datos["authorization_servers"] == [BASE]
    assert datos["scopes_supported"] == ["mcp"]
    assert datos["bearer_methods_supported"] == ["header"]


def test_the_authorization_server_metadata_describes_what_is_implemented(cli):
    datos = cli.get("/.well-known/oauth-authorization-server").json()
    # RFC 8414 §3.3: el cliente rechaza el documento si el emisor no es idéntico.
    assert datos["issuer"] == BASE
    assert datos["authorization_endpoint"] == BASE + "/oauth/authorize"
    assert datos["token_endpoint"] == BASE + "/oauth/token"
    assert datos["registration_endpoint"] == BASE + "/oauth/register"
    assert datos["revocation_endpoint"] == BASE + "/oauth/revoke"
    assert datos["code_challenge_methods_supported"] == ["S256"]
    assert datos["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert datos["token_endpoint_auth_methods_supported"] == ["none"]
    assert datos["authorization_response_iss_parameter_supported"] is True


def test_the_401_of_the_mcp_points_at_the_metadata(cli):
    respuesta = cli.post("/mcp", content="{}", headers=HEADERS_MCP)
    assert respuesta.status_code == 401
    desafio = respuesta.headers["www-authenticate"]
    assert desafio.startswith("Bearer ")
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in desafio
    assert 'scope="mcp"' in desafio
    # Y esa URL existe de verdad: es el primer paso del cliente.
    assert cli.get("/.well-known/oauth-protected-resource/mcp").status_code == 200


def test_a_credential_that_does_not_work_says_invalid_token(cli):
    respuesta = cli.post(
        "/mcp", content="{}", headers={**HEADERS_MCP, "Authorization": "Bearer " + "a" * 64}
    )
    assert respuesta.status_code == 401
    assert 'error="invalid_token"' in respuesta.headers["www-authenticate"]


def test_without_the_public_url_oauth_is_off_and_static_tokens_still_work(apagado, cli_estatico):
    assert apagado.get("/.well-known/oauth-authorization-server").status_code == 503
    assert apagado.get("/.well-known/oauth-protected-resource").status_code == 503
    assert registrar(apagado).status_code == 503
    assert apagado.post("/oauth/token", data={"grant_type": "refresh_token"}).status_code == 503
    # El desafío vuelve a ser el de antes del OAuth, sin metadatos que anunciar.
    respuesta = apagado.post("/mcp", content="{}", headers=HEADERS_MCP)
    assert respuesta.headers["www-authenticate"] == "Bearer"
    # Y lo que ya funcionaba sigue funcionando: un token estático del panel.
    assert llamada_mcp(apagado, cli_estatico).status_code == 200


@pytest.fixture
def cli_estatico(equipo):
    """Un token estático de los de siempre (0023)."""
    return as_user(ANA, "select public.panel_crear_token_mcp('Claude de Ana')")[0][
        "panel_crear_token_mcp"
    ]


# --- registro dinámico de cliente (RFC 7591) -------------------------------------


def test_registering_a_client_needs_nothing_and_returns_no_secret(cli):
    respuesta = registrar(cli)
    assert respuesta.status_code == 201
    datos = respuesta.json()
    assert datos["client_id"].startswith("cli_")
    assert datos["redirect_uris"] == [CALLBACK]
    assert datos["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in datos
    assert datos["grant_types"] == ["authorization_code", "refresh_token"]
    assert respuesta.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "uris",
    [
        ["http://claude.example/cb"],  # http fuera de loopback
        ["https://claude.example/cb#frag"],  # con fragmento (RFC 6749 §3.1.2)
        ["javascript:alert(1)"],
        ["/relativa"],
        [""],
        ["x" * 600],
        [f"https://c.example/{i}" for i in range(6)],  # más de las permitidas
    ],
)
def test_bad_redirect_uris_are_refused(cli, uris):
    respuesta = registrar(cli, redirect_uris=uris)
    assert respuesta.status_code == 400
    assert respuesta.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "uri",
    [
        "http://localhost:51703/callback",
        "http://127.0.0.1:8976/oauth/callback",
        "https://claude.ai/api/mcp/auth_callback",
        "com.anthropic.claude:/oauth/callback",
    ],
)
def test_the_redirect_uris_real_clients_use_are_accepted(cli, uri):
    assert registrar(cli, redirect_uris=[uri]).status_code == 201


@pytest.mark.parametrize("metodo", ["client_secret_post", "client_secret_basic", "none"])
def test_a_client_asking_for_a_secret_is_registered_as_public_and_told_so(cli, metodo):
    """RFC 7591 §3.2.1: el servidor puede sustituir lo pedido. Hay asistentes que piden
    secreto por defecto; se les registra igual, sin secreto, y la respuesta lo dice."""
    respuesta = registrar(cli, token_endpoint_auth_method=metodo)
    assert respuesta.status_code == 201
    datos = respuesta.json()
    assert datos["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in datos
    assert "client_secret_expires_at" not in datos
    # Y en la base tampoco hay nada que se parezca a un secreto.
    assert not [c for c in db.fetch_one("select * from oauth_clients") if "secret" in c]


def test_such_a_client_still_needs_pkce_and_gets_tokens_without_a_secret(cli):
    """Pedir secreto no cambia nada del canje: PKCE sigue siendo lo que lo protege."""
    cid = client_id(cli, token_endpoint_auth_method="client_secret_post")
    verifier, reto = pkce()
    sin_pkce = autorizar(cli, cid, None, code_challenge=None, code_challenge_method=None)
    assert codigo_de(sin_pkce)["error"] == "invalid_request"
    with respx.mock:
        gotrue()
        codigo = codigo_de(entrar(cli, id_de_solicitud(autorizar(cli, cid, reto))))["code"]
    assert canjear(cli, cid, codigo, "x" * 43).json()["error"] == "invalid_grant"
    with respx.mock:
        gotrue()
        codigo = codigo_de(entrar(cli, id_de_solicitud(autorizar(cli, cid, reto))))["code"]
    assert canjear(cli, cid, codigo, verifier, client_secret="lo-que-sea").status_code == 200


def test_a_client_asking_for_an_auth_method_we_cannot_serve_or_the_wrong_grant_is_refused(cli):
    for metodo in ("private_key_jwt", "tls_client_auth", "client_secret_jwt", "", 7):
        malo = registrar(cli, token_endpoint_auth_method=metodo)
        assert malo.status_code == 400
        assert malo.json()["error"] == "invalid_client_metadata"
    assert registrar(cli, grant_types=["client_credentials"]).status_code == 400
    assert registrar(cli, response_types=["token"]).status_code == 400


def test_a_refused_registration_logs_why_but_never_the_uri_or_the_body(cli, caplog):
    caplog.set_level(logging.DEBUG)
    registrar(cli, redirect_uris=["http://secreto.example/vuelta"], client_name="NombreRaro")
    registrar(cli, token_endpoint_auth_method="private_key_jwt")
    assert "registro rechazado (invalid_redirect_uri)" in caplog.text
    assert "registro rechazado (invalid_client_metadata)" in caplog.text
    assert "secreto.example" not in caplog.text
    assert "NombreRaro" not in caplog.text


@pytest.mark.parametrize(
    "uri", ["cursor://anysphere.cursor-mcp/oauth/callback", "vscode://x/cb", "myapp:/cb"]
)
def test_a_private_scheme_without_a_dot_is_still_refused(cli, uri):
    """La regla del punto (RFC 8252 §7.1) es la que deja fuera `javascript:` y `data:`
    sin lista negra. No se ha abierto, a propósito."""
    assert registrar(cli, redirect_uris=[uri]).status_code == 400


def test_a_body_that_is_not_json_is_a_400_not_a_500(cli):
    assert cli.post("/oauth/register", content="no soy json").status_code == 400
    assert cli.post("/oauth/register", json=["lista"]).status_code == 400
    grande = cli.post("/oauth/register", content="x" * (oauth.CUERPO_REGISTRO_MAXIMO + 1))
    assert grande.status_code == 400


def test_registering_over_and_over_from_one_place_starts_costing_time(cli):
    for _ in range(oauth.UMBRAL_REGISTROS):
        assert registrar(cli).status_code == 201
    frenado = registrar(cli)
    assert frenado.status_code == 429
    assert int(frenado.headers["retry-after"]) > 0


# --- autorización: lo que no se puede ---------------------------------------------


def test_an_unknown_client_never_gets_a_redirect(cli):
    respuesta = autorizar(cli, "cli_inventado", pkce()[1])
    assert respuesta.status_code == 400
    assert "location" not in respuesta.headers
    assert "not registered" in respuesta.text


@pytest.mark.parametrize(
    "destino",
    [
        "https://claude.example/api/mcp/auth_callback2",  # prefijo
        "https://claude.example/api/mcp/auth_callback/x",  # subruta
        "https://claude.example/api/mcp/auth_callback?x=1",  # con query
        "http://claude.example/api/mcp/auth_callback",  # otro esquema
        "https://malo.example/?u=https://claude.example/api/mcp/auth_callback",
        "",
    ],
)
def test_a_redirect_uri_that_is_not_exactly_the_registered_one_never_redirects(cli, destino):
    cid = client_id(cli)
    respuesta = autorizar(cli, cid, pkce()[1], redirect_uri=destino)
    assert respuesta.status_code == 400
    assert "location" not in respuesta.headers


@pytest.mark.parametrize(
    ("cambios", "error"),
    [
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": "corto"}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"scope": 'mcp "admin"'}, "invalid_scope"),  # no es una lista de scopes
        ({"scope": "mcp " + "x" * 600}, "invalid_scope"),
        ({"resource": "https://otro.example/mcp"}, "invalid_target"),
    ],
)
def test_a_request_the_protocol_does_not_allow_comes_back_as_an_error(cli, cambios, error):
    cid = client_id(cli)
    respuesta = autorizar(cli, cid, pkce()[1], **cambios)
    params = codigo_de(respuesta)
    assert params["error"] == error
    assert params["state"] == "xyz-123"  # RFC 6749: el state vuelve también en los errores
    assert params["iss"] == BASE  # RFC 9207
    assert "code" not in params
    # Y no se guardó ninguna solicitud que luego pudiera canjearse.
    assert db.fetch_one("select count(*) as n from oauth_solicitudes")["n"] == 0


def test_without_pkce_nothing_is_authorized_even_if_the_client_insists(cli):
    cid = client_id(cli)
    sin_pkce = autorizar(cli, cid, None, code_challenge=None, code_challenge_method=None)
    assert "code" not in codigo_de(sin_pkce)


# --- la página de login ----------------------------------------------------------


def test_the_login_page_cannot_be_framed_or_cached(cli):
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    assert pagina.status_code == 200
    assert pagina.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in pagina.headers["content-security-policy"]
    assert "form-action 'self'" in pagina.headers["content-security-policy"]
    assert "no-store" in pagina.headers["cache-control"]
    assert pagina.headers["referrer-policy"] == "no-referrer"


def test_the_login_page_says_who_is_asking_and_escapes_it(cli):
    cid = client_id(cli, client_name='<script>alert("x")</script>')
    pagina = autorizar(cli, cid, pkce()[1])
    assert "<script>" not in pagina.text
    assert "&lt;script&gt;" in pagina.text
    assert 'type="password"' in pagina.text


def test_the_form_only_carries_the_request_id_not_the_parameters(cli):
    _, reto = pkce()
    pagina = autorizar(cli, client_id(cli), reto)
    assert reto not in pagina.text
    assert CALLBACK not in pagina.text


# --- el login en sí --------------------------------------------------------------


@respx.mock
def test_a_wrong_password_gives_no_code_and_says_nothing_useful(cli):
    gotrue(status=400)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    respuesta = entrar(cli, id_de_solicitud(pagina))
    assert respuesta.status_code == 401
    assert "location" not in respuesta.headers
    assert "Incorrect email or password" in respuesta.text
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0
    assert db.fetch_one("select code_hash from oauth_solicitudes")["code_hash"] is None


@respx.mock
@pytest.mark.parametrize("quien", [EXTRANO, CARLA])
def test_the_right_password_of_someone_outside_the_list_gets_a_clear_refusal_and_nothing_else(
    cli, quien
):
    """Fuera del panel, o en el panel pero fuera de la lista: lo mismo. La contraseña es
    correcta, así que se dice claro por qué no entra; no hay código, ni sesión."""
    gotrue(quien)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    respuesta = entrar(cli, id_de_solicitud(pagina), quien)
    assert respuesta.status_code == 403
    assert "location" not in respuesta.headers
    assert NO_PERMITIDA in respuesta.text
    assert "Access is limited to an approved list of people." in respuesta.text
    assert "Incorrect" not in respuesta.text
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0
    assert db.fetch_one("select count(*) as n from oauth_tokens")["n"] == 0
    assert db.fetch_one("select code_hash, email from oauth_solicitudes") == {
        "code_hash": None,
        "email": None,
    }
    # No es un intento fallido de contraseña: no se le cobra espera por ello.
    assert db.fetch_all("select clave from oauth_intentos where clave like %s", ("email:%",)) == []


@respx.mock
def test_a_wrong_password_reads_the_same_whether_or_not_the_email_is_on_the_list(cli):
    """Sin la contraseña no se aprende nada: ni si el correo existe, ni si está en la lista."""
    gotrue(status=400)
    textos = []
    for quien in (ANA, CARLA, EXTRANO):
        pagina = autorizar(cli, client_id(cli), pkce()[1])
        respuesta = entrar(cli, id_de_solicitud(pagina), quien)
        assert respuesta.status_code == 401
        assert NO_PERMITIDA not in respuesta.text
        textos.append(re.sub(r'value="[^"]*"', "", respuesta.text))
        # El freno por IP no es lo que se compara aquí.
        db.execute("delete from oauth_intentos")
    assert textos[0] == textos[1] == textos[2]


@respx.mock
def test_with_an_empty_list_nobody_signs_in(cli):
    permitir_mcp()
    gotrue(ANA)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    respuesta = entrar(cli, id_de_solicitud(pagina), ANA)
    assert respuesta.status_code == 403
    assert NO_PERMITIDA in respuesta.text
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0


@respx.mock
def test_if_the_list_cannot_be_read_nobody_signs_in(cli, monkeypatch):
    def roto(email):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(oauth_login, "puede_usar_mcp", roto)
    gotrue(ANA)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    respuesta = entrar(cli, id_de_solicitud(pagina), ANA)
    assert respuesta.status_code == 503
    assert "location" not in respuesta.headers
    assert "check your sign-in right now. Try again in a moment." in respuesta.text
    assert "Incorrect" not in respuesta.text
    assert db.fetch_one("select code_hash from oauth_solicitudes")["code_hash"] is None


@respx.mock
def test_the_identity_is_the_one_supabase_confirms_not_the_one_typed(cli):
    """Si Supabase dice que el token es de bea@, la sesión es de bea@ aunque el formulario
    trajera otro correo: la identidad la decide el proveedor, no la entrada."""
    gotrue(BEA)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    entrar(cli, id_de_solicitud(pagina), email="ana@example.com")
    assert db.fetch_one("select email from oauth_solicitudes")["email"] == BEA


@respx.mock
def test_when_supabase_is_down_nobody_is_told_their_password_is_wrong(cli):
    gotrue(status=503)
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    respuesta = entrar(cli, id_de_solicitud(pagina))
    assert respuesta.status_code == 503
    assert "Incorrect" not in respuesta.text
    # Y no cuenta como intento fallido: la culpa no es de quien escribe. (La fila
    # "reg:" la deja el registro del cliente, que sí se cuenta, con su umbral holgado.)
    assert db.fetch_all("select clave from oauth_intentos where clave like %s", ("email:%",)) == []


@respx.mock
def test_an_expired_or_invented_request_cannot_be_used_to_log_in(cli):
    gotrue()
    pagina = autorizar(cli, client_id(cli), pkce()[1])
    solicitud_id = id_de_solicitud(pagina)
    db.execute("update oauth_solicitudes set expira_at = now() - interval '1 second'")
    assert entrar(cli, solicitud_id).status_code == 400
    assert entrar(cli, "11111111-1111-1111-1111-111111111111").status_code == 400
    # Y una entrada que ni siquiera es un id: página de error, nunca un 500.
    assert entrar(cli, "no-soy-un-uuid").status_code == 400
    assert entrar(cli, "").status_code == 400
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0


@respx.mock
def test_trying_passwords_starts_costing_time_and_a_good_login_clears_it(cli):
    gotrue(status=400)
    cid = client_id(cli)

    for _ in range(almacen.UMBRAL_INTENTOS):
        pagina = autorizar(cli, cid, pkce()[1])
        assert entrar(cli, id_de_solicitud(pagina)).status_code == 401

    pagina = autorizar(cli, cid, pkce()[1])
    frenado = entrar(cli, id_de_solicitud(pagina))
    assert frenado.status_code == 429
    assert "Too many attempts" in frenado.text

    # La espera crece: el bloqueo de ahora es mayor que el primero.
    primera = almacen.espera_restante(f"email:{ANA}")
    db.execute("update oauth_intentos set bloqueado_hasta = null")
    pagina = autorizar(cli, cid, pkce()[1])
    entrar(cli, id_de_solicitud(pagina))
    assert almacen.espera_restante(f"email:{ANA}") > primera

    # Un login correcto borra el historial de esa persona.
    db.execute("update oauth_intentos set bloqueado_hasta = null")
    gotrue()
    pagina = autorizar(cli, cid, pkce()[1])
    assert entrar(cli, id_de_solicitud(pagina)).status_code == 303
    assert almacen.espera_restante(f"email:{ANA}") == 0


@respx.mock
def test_the_limit_counts_the_email_and_the_place_it_comes_from(cli):
    gotrue(status=400)
    cid = client_id(cli)
    for _ in range(almacen.UMBRAL_INTENTOS):
        pagina = autorizar(cli, cid, pkce()[1])
        entrar(cli, id_de_solicitud(pagina))
    filas = db.fetch_all(
        "select clave, intentos from oauth_intentos where clave not like %s", ("reg:%",)
    )
    assert {f["clave"] for f in filas} == {f"email:{ANA}", "ip:testclient"}
    assert {f["intentos"] for f in filas} == {almacen.UMBRAL_INTENTOS}


@respx.mock
def test_a_good_login_comes_back_with_the_code_the_state_and_the_issuer(cli):
    gotrue()
    cid = client_id(cli)
    pagina = autorizar(cli, cid, pkce()[1], state="estado con espacios & símbolos")
    redireccion = entrar(cli, id_de_solicitud(pagina))
    params = codigo_de(redireccion)
    assert params["code"].startswith(almacen.PREFIJO_CODIGO)
    # El state vuelve tal cual, sin interpretarlo (RFC 6749 §4.1.2).
    assert params["state"] == "estado con espacios & símbolos"
    assert params["iss"] == BASE  # RFC 9207
    # Y vuelve exactamente a la dirección registrada, no a otra.
    assert redireccion.headers["location"].startswith(CALLBACK + "?")


@respx.mock
def test_a_client_that_does_not_send_the_resource_parameter_still_works(cli):
    """RFC 8707 obliga al CLIENTE a mandar `resource`; un servidor que lo exigiera
    rompería con cualquier cliente que aún no lo haga."""
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto, resource=None)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    tokens = canjear(cli, cid, codigo, verifier, resource=None)
    assert tokens.status_code == 200
    assert llamada_mcp(cli, tokens.json()["access_token"]).status_code == 200


# --- el canje del código ---------------------------------------------------------


def test_the_whole_flow_works_end_to_end(cli):
    cid, _verifier, tokens = conectar(cli)
    assert tokens.status_code == 200
    datos = tokens.json()
    assert datos["token_type"] == "Bearer"
    assert datos["expires_in"] == almacen.VIDA_ACCESS_SEGUNDOS
    assert datos["scope"] == "mcp"
    assert datos["access_token"].startswith(almacen.PREFIJO_ACCESS)
    assert datos["refresh_token"].startswith(almacen.PREFIJO_REFRESH)
    assert tokens.headers["cache-control"] == "no-store"

    # El access token abre el MCP, y la herramienta corre de verdad.
    respuesta = llamada_mcp(cli, datos["access_token"])
    assert respuesta.status_code == 200
    assert not respuesta.json()["result"].get("isError")

    # Y queda constancia de quién conectó y con qué cliente, sin ningún token.
    [fila] = db.fetch_all("select action, payload from agent_actions where action = 'oauth_sesion'")
    assert fila["payload"]["email"] == ANA
    assert fila["payload"]["cliente"] == cid
    volcado = json.dumps(db.fetch_all("select * from agent_actions"), default=str)
    for secreto in (datos["access_token"], datos["refresh_token"], PASSWORD):
        assert secreto not in volcado


def test_only_the_hash_of_a_token_is_stored(cli):
    _, _, tokens = conectar(cli)
    datos = tokens.json()
    filas = db.fetch_all("select * from oauth_tokens")
    assert {f["tipo"] for f in filas} == {"access", "refresh"}
    volcado = json.dumps(filas, default=str)
    assert datos["access_token"] not in volcado
    assert datos["refresh_token"] not in volcado
    assert almacen.hash_valor(datos["access_token"]) in volcado
    # Del código tampoco queda el valor, y la contraseña no se guarda en ningún sitio.
    todo = json.dumps(db.fetch_all("select * from oauth_solicitudes"), default=str)
    assert PASSWORD not in todo


@respx.mock
def test_a_code_works_once_and_the_second_time_kills_the_session(cli):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]

    primera = canjear(cli, cid, codigo, verifier)
    assert primera.status_code == 200
    access = primera.json()["access_token"]
    assert llamada_mcp(cli, access).status_code == 200

    segunda = canjear(cli, cid, codigo, verifier)
    assert segunda.status_code == 400
    assert segunda.json()["error"] == "invalid_grant"
    # Un código reusado es un robo mientras no se demuestre lo contrario: la sesión que
    # salió de él se corta, así que el token que ya se había emitido deja de valer.
    assert llamada_mcp(cli, access).status_code == 401


@respx.mock
def test_a_code_dies_in_a_minute(cli):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    vida = db.fetch_one(
        "select extract(epoch from (expira_at - now())) as s from oauth_solicitudes"
    )["s"]
    assert 0 < vida <= 60
    db.execute("update oauth_solicitudes set expira_at = now() - interval '1 second'")
    assert canjear(cli, cid, codigo, verifier).json()["error"] == "invalid_grant"


@respx.mock
@pytest.mark.parametrize(
    ("cambios", "error"),
    [
        ({"code_verifier": None}, "invalid_request"),
        ({"client_id": None}, "invalid_request"),
        ({"code": None}, "invalid_request"),
        ({"code": "hmc_inventado"}, "invalid_grant"),
        ({"redirect_uri": "https://claude.example/otra"}, "invalid_grant"),
        ({"redirect_uri": None}, "invalid_grant"),
        ({"resource": "https://otro.example/mcp"}, "invalid_target"),
    ],
)
def test_a_code_exchange_that_does_not_add_up_gets_no_token(cli, cambios, error):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    respuesta = canjear(cli, cid, codigo, verifier, **cambios)
    assert respuesta.status_code == 400
    assert respuesta.json()["error"] == error
    assert "access_token" not in respuesta.text


@respx.mock
def test_the_code_verifier_has_to_be_the_one_that_made_the_challenge(cli):
    gotrue()
    cid = client_id(cli)
    _, reto = pkce()
    otro_verifier, _ = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    respuesta = canjear(cli, cid, codigo, otro_verifier)
    assert respuesta.json()["error"] == "invalid_grant"
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0


@respx.mock
def test_a_stolen_code_is_useless_to_another_client(cli):
    gotrue()
    cid = client_id(cli)
    ladron = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    assert canjear(cli, ladron, codigo, verifier).json()["error"] == "invalid_grant"


@respx.mock
def test_someone_taken_off_the_team_between_login_and_exchange_gets_no_token(cli):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    db.execute("delete from panel_users where email = %s", (ANA,))
    assert canjear(cli, cid, codigo, verifier).json()["error"] == "invalid_grant"


@respx.mock
def test_someone_taken_off_the_list_between_login_and_exchange_gets_no_token(cli):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    permitir_mcp(BEA)
    respuesta = canjear(cli, cid, codigo, verifier)
    assert respuesta.status_code == 400
    assert respuesta.json() == {
        "error": "invalid_grant",
        "error_description": "this account is not allowed to connect",
    }
    assert db.fetch_one("select count(*) as n from oauth_sesiones")["n"] == 0
    assert db.fetch_one("select count(*) as n from oauth_tokens")["n"] == 0


@respx.mock
def test_if_the_list_cannot_be_read_at_the_exchange_no_token_is_issued(cli, monkeypatch):
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    codigo = codigo_de(entrar(cli, id_de_solicitud(autorizar(cli, cid, reto))))["code"]

    def roto(email):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(oauth_login, "puede_usar_mcp", roto)
    respuesta = canjear(cli, cid, codigo, verifier)
    assert respuesta.status_code == 503
    assert respuesta.json()["error"] == "temporarily_unavailable"
    assert "access_token" not in respuesta.text
    assert db.fetch_one("select count(*) as n from oauth_tokens")["n"] == 0


def test_an_unsupported_grant_type_is_refused(cli):
    respuesta = cli.post("/oauth/token", data={"grant_type": "client_credentials"})
    assert respuesta.status_code == 400
    assert respuesta.json()["error"] == "unsupported_grant_type"
    assert cli.post("/oauth/token", data={}).json()["error"] == "unsupported_grant_type"


# --- refresh ---------------------------------------------------------------------


def test_refreshing_gives_new_tokens_and_the_old_refresh_dies(cli):
    cid, _, tokens = conectar(cli)
    primero = tokens.json()

    segundo = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": primero["refresh_token"],
            "client_id": cid,
        },
    )
    assert segundo.status_code == 200
    nuevo = segundo.json()
    assert nuevo["access_token"] != primero["access_token"]
    assert nuevo["refresh_token"] != primero["refresh_token"]
    assert llamada_mcp(cli, nuevo["access_token"]).status_code == 200

    # Presentar el refresh viejo revoca la sesión entera (OAuth 2.1: o lo robaron, o el
    # cliente guardó una copia, y desde aquí no se distingue).
    reusado = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": primero["refresh_token"],
            "client_id": cid,
        },
    )
    assert reusado.json()["error"] == "invalid_grant"
    assert llamada_mcp(cli, nuevo["access_token"]).status_code == 401


def test_a_refresh_token_is_useless_to_another_client_or_unknown(cli):
    cid, _, tokens = conectar(cli)
    otro = client_id(cli)
    ajeno = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.json()["refresh_token"],
            "client_id": otro,
        },
    )
    assert ajeno.json()["error"] == "invalid_grant"
    desconocido = cli.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": "hmr_nada", "client_id": cid},
    )
    assert desconocido.json()["error"] == "invalid_grant"


def test_refreshing_does_not_work_for_someone_off_the_team_or_a_revoked_session(cli):
    cid, _, tokens = conectar(cli)
    refresh = tokens.json()["refresh_token"]
    db.execute("delete from panel_users where email = %s", (ANA,))
    respuesta = cli.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid},
    )
    assert respuesta.json()["error"] == "invalid_grant"
    # Y la sesión queda cerrada, no solo este intento.
    assert db.fetch_one("select revocado_at from oauth_sesiones")["revocado_at"] is not None


def test_refreshing_does_not_work_for_someone_taken_off_the_list(cli):
    cid, _, tokens = conectar(cli)
    refresh = tokens.json()["refresh_token"]
    permitir_mcp(BEA)
    respuesta = cli.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid},
    )
    # `invalid_grant`, que es lo que hace que el cliente deje de reintentar y pida
    # conectar de nuevo.
    assert respuesta.status_code == 400
    assert respuesta.json() == {
        "error": "invalid_grant",
        "error_description": "this account is not allowed to connect",
    }
    assert "access_token" not in respuesta.text
    assert db.fetch_one("select revocado_at from oauth_sesiones")["revocado_at"] is not None
    # Volver a la lista no resucita la sesión: hay que conectar otra vez.
    permitir_mcp(ANA, BEA)
    assert llamada_mcp(cli, tokens.json()["access_token"]).status_code == 401


def test_if_the_list_cannot_be_read_a_refresh_issues_nothing(cli, monkeypatch):
    cid, _, tokens = conectar(cli)

    def roto(email):
        raise psycopg.OperationalError("la base no contesta")

    monkeypatch.setattr(oauth_login, "puede_usar_mcp", roto)
    respuesta = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.json()["refresh_token"],
            "client_id": cid,
        },
    )
    assert respuesta.status_code == 503
    assert "access_token" not in respuesta.text


def test_an_oauth_session_of_someone_taken_off_the_list_is_403_on_the_next_request(cli):
    """Sin caché: el access token sigue siendo válido, pero la persona ya no puede."""
    _, _, tokens = conectar(cli)
    access = tokens.json()["access_token"]
    assert llamada_mcp(cli, access).status_code == 200
    permitir_mcp(BEA)
    respuesta = llamada_mcp(cli, access)
    assert respuesta.status_code == 403
    assert respuesta.json() == {
        "error": "This account is not allowed to use the Handoff MCP server. "
        "Access is limited to an approved list of people."
    }
    # Sin desafío: el cliente no debe volver a lanzar el OAuth, que no arreglaría nada.
    assert "www-authenticate" not in respuesta.headers
    # La sesión no se revoca por esto: devolverla a la lista le devuelve el acceso.
    permitir_mcp(ANA)
    assert llamada_mcp(cli, access).status_code == 200


def test_an_oauth_session_of_someone_taken_off_the_panel_is_403_too(cli):
    _, _, tokens = conectar(cli)
    db.execute("delete from panel_users where email = %s", (ANA,))
    assert llamada_mcp(cli, tokens.json()["access_token"]).status_code == 403


# --- caducidad y revocación ------------------------------------------------------


def test_an_expired_access_token_stops_working_on_the_next_request(cli):
    _, _, tokens = conectar(cli)
    access = tokens.json()["access_token"]
    vida = db.fetch_one(
        "select extract(epoch from (expira_at - now())) as s from oauth_tokens"
        " where tipo = 'access'"
    )["s"]
    assert 0 < vida <= almacen.VIDA_ACCESS_SEGUNDOS
    assert llamada_mcp(cli, access).status_code == 200
    db.execute("update oauth_tokens set expira_at = now() - interval '1 second'")
    assert llamada_mcp(cli, access).status_code == 401


def test_revoking_from_the_panel_stops_an_oauth_session_at_once(cli):
    _, _, tokens = conectar(cli)
    access, refresh = tokens.json()["access_token"], tokens.json()["refresh_token"]
    assert llamada_mcp(cli, access).status_code == 200

    [sesion] = as_user(ANA, "select * from public.panel_sesiones_oauth()")
    as_user(ANA, "select public.panel_revocar_sesion_oauth(%s)", (sesion["id"],))

    assert llamada_mcp(cli, access).status_code == 401
    rechazado = cli.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": "x"},
    )
    assert rechazado.json()["error"] == "invalid_grant"


def test_the_client_can_revoke_its_own_session(cli):
    _, _, tokens = conectar(cli)
    datos = tokens.json()
    respuesta = cli.post("/oauth/revoke", data={"token": datos["refresh_token"]})
    assert respuesta.status_code == 200
    assert llamada_mcp(cli, datos["access_token"]).status_code == 401
    # RFC 7009 §2.2: un token que no existe no es un error (si no, sería un oráculo).
    assert cli.post("/oauth/revoke", data={"token": "hmr_nada"}).status_code == 200
    assert cli.post("/oauth/revoke", data={}).status_code == 400


def test_revoking_the_access_token_closes_the_session_too(cli):
    cid, _, tokens = conectar(cli)
    datos = tokens.json()
    cli.post("/oauth/revoke", data={"token": datos["access_token"]})
    rechazado = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": datos["refresh_token"],
            "client_id": cid,
        },
    )
    assert rechazado.json()["error"] == "invalid_grant"


# --- topes diarios ---------------------------------------------------------------


def test_the_daily_cap_applies_to_an_oauth_session_and_a_refresh_does_not_reset_it(
    cli, restore_config
):
    db.execute("update config set value = '2'::jsonb where key = 'mcp_llamadas_por_dia'")
    cid, _, tokens = conectar(cli)
    access = tokens.json()["access_token"]
    assert llamada_mcp(cli, access).status_code == 200
    assert llamada_mcp(cli, access).status_code == 200
    assert es_el_tope(llamada_mcp(cli, access))

    # Un token nuevo por refresh NO devuelve el cupo: el contador vive en la sesión.
    nuevo = cli.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.json()["refresh_token"],
            "client_id": cid,
        },
    ).json()["access_token"]
    assert es_el_tope(llamada_mcp(cli, nuevo))
    assert db.fetch_one("select usos_hoy from oauth_sesiones")["usos_hoy"] == 2


def test_a_static_token_and_an_oauth_token_work_side_by_side(cli, cli_estatico):
    _, _, tokens = conectar(cli)
    assert llamada_mcp(cli, tokens.json()["access_token"]).status_code == 200
    assert llamada_mcp(cli, cli_estatico).status_code == 200
    # Cada uno cuenta en su sitio, y revocar uno no toca al otro.
    assert db.fetch_one("select usos_hoy from mcp_tokens")["usos_hoy"] == 1
    assert db.fetch_one("select usos_hoy from oauth_sesiones")["usos_hoy"] == 1
    [sesion] = as_user(ANA, "select * from public.panel_sesiones_oauth()")
    as_user(ANA, "select public.panel_revocar_sesion_oauth(%s)", (sesion["id"],))
    assert llamada_mcp(cli, cli_estatico).status_code == 200


# --- nada de secretos en los logs ------------------------------------------------


@respx.mock
def test_no_password_code_or_token_ever_reaches_the_logs_or_a_body(cli, caplog):
    caplog.set_level(logging.DEBUG)
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto)
    redireccion = entrar(cli, id_de_solicitud(pagina))
    codigo = codigo_de(redireccion)["code"]
    tokens = canjear(cli, cid, codigo, verifier)
    datos = tokens.json()

    respuestas = [
        pagina,
        tokens,
        canjear(cli, cid, codigo, verifier),  # código reusado
        llamada_mcp(cli, datos["access_token"]),
        cli.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": datos["refresh_token"],
                "client_id": cid,
            },
        ),
    ]
    gotrue(status=400)
    pagina_mala = autorizar(cli, cid, pkce()[1])
    respuestas.append(entrar(cli, id_de_solicitud(pagina_mala), password="otra-contraseña"))

    secretos = [
        PASSWORD,
        "otra-contraseña",
        codigo,
        verifier,
        datos["access_token"],
        datos["refresh_token"],
    ]
    for secreto in secretos:
        assert secreto not in caplog.text, secreto[:8]
    # La redirección lleva el código en la URL (es su sitio), pero ningún cuerpo lleva
    # una contraseña, y el formulario nunca devuelve la contraseña escrita.
    for respuesta in respuestas:
        assert PASSWORD not in respuesta.text
        assert "otra-contraseña" not in respuesta.text
    volcado = json.dumps(db.fetch_all("select * from agent_actions"), default=str)
    for secreto in secretos:
        assert secreto not in volcado


# --- las funciones del panel -----------------------------------------------------


def test_the_panel_sees_its_own_sessions_and_never_a_hash(cli):
    cid, _, tokens = conectar(cli)
    sesiones = as_user(ANA, "select * from public.panel_sesiones_oauth()")
    assert len(sesiones) == 1
    assert sesiones[0]["cliente"] == "Claude"
    assert sesiones[0]["client_id"] == cid
    assert sesiones[0]["revocado_at"] is None
    volcado = json.dumps(sesiones, default=str)
    assert tokens.json()["access_token"] not in volcado
    assert almacen.hash_valor(tokens.json()["access_token"]) not in volcado
    # Otra persona no ve nada de esto.
    assert as_user(BEA, "select * from public.panel_sesiones_oauth()") == []


def test_only_the_owner_revokes_a_session(cli):
    conectar(cli)
    [sesion] = as_user(ANA, "select * from public.panel_sesiones_oauth()")
    with pytest.raises(psycopg.errors.RaiseException, match="session not found"):
        as_user(BEA, "select public.panel_revocar_sesion_oauth(%s)", (sesion["id"],))
    with pytest.raises(psycopg.errors.RaiseException, match="not authorized"):
        as_user(EXTRANO, "select * from public.panel_sesiones_oauth()")
    with pytest.raises(psycopg.errors.RaiseException, match="not authorized"):
        as_user(None, "select * from public.panel_sesiones_oauth()")
    assert db.fetch_one("select revocado_at from oauth_sesiones")["revocado_at"] is None

    # Y revocar dos veces no es un error.
    as_user(ANA, "select public.panel_revocar_sesion_oauth(%s)", (sesion["id"],))
    primera = db.fetch_one("select revocado_at from oauth_sesiones")["revocado_at"]
    as_user(ANA, "select public.panel_revocar_sesion_oauth(%s)", (sesion["id"],))
    assert db.fetch_one("select revocado_at from oauth_sesiones")["revocado_at"] == primera


def test_the_panel_cannot_read_the_oauth_tables_directly(cli):
    conectar(cli)
    for tabla in ("oauth_tokens", "oauth_sesiones", "oauth_clients", "oauth_solicitudes"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(ANA, f"select * from {tabla}")


@respx.mock
def test_a_person_keeps_a_handful_of_connections_and_the_oldest_falls_off(cli):
    """Reconectar es normal; lo que no puede es acumular autorizaciones olvidadas."""
    gotrue()
    cid = client_id(cli)
    primeros = []
    for _ in range(almacen.MAXIMO_SESIONES + 1):
        verifier, reto = pkce()
        pagina = autorizar(cli, cid, reto)
        codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
        primeros.append(canjear(cli, cid, codigo, verifier).json()["access_token"])

    activas = db.fetch_one("select count(*) as n from oauth_sesiones where revocado_at is null")[
        "n"
    ]
    assert activas == almacen.MAXIMO_SESIONES
    # La más vieja se cerró, y su token dejó de valer; la última sigue entrando.
    assert llamada_mcp(cli, primeros[0]).status_code == 401
    assert llamada_mcp(cli, primeros[-1]).status_code == 200


def test_a_write_from_an_oauth_connection_is_signed_with_the_persons_email(cli):
    """Las herramientas de escritura y la auditoría necesitan saber quién llama; da igual
    de qué tipo sea la credencial, el correo sale de ella y nunca de lo que Claude mande."""
    db.execute("insert into prospects (slack_user_id, full_name) values ('U1', 'Ada')")
    _, _, tokens = conectar(cli)
    respuesta = cli.post(
        "/mcp",
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "persona_cambiar_estado",
                    "arguments": {"id_o_slack_user_id": "U1", "estado": "contactado"},
                },
            }
        ),
        headers={**HEADERS_MCP, "Authorization": f"Bearer {tokens.json()['access_token']}"},
    )
    assert respuesta.status_code == 200
    assert not respuesta.json()["result"].get("isError")
    assert db.fetch_one("select state from prospects")["state"] == "contactado"

    [firma] = db.fetch_all("select payload from agent_actions where action = 'mcp_escritura'")
    assert firma["payload"]["email"] == ANA
    assert firma["payload"]["sufijo"] == tokens.json()["access_token"][-4:]
    assert tokens.json()["access_token"] not in json.dumps(firma, default=str)


# -- CORS: el cliente de Claude canjea el código desde el navegador. Sin
# preflight, /oauth/token responde 405 y el canje no llega nunca (pasó en
# producción el 2026-10-13). --


def test_el_preflight_de_claude_pasa(cli):
    r = cli.options(
        "/oauth/token",
        headers={
            "Origin": "https://claude.ai",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://claude.ai"


def test_un_origen_cualquiera_no_recibe_permiso(cli):
    r = cli.options(
        "/oauth/token",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in r.headers


def test_el_401_del_mcp_expone_la_pista_al_navegador(cli):
    r = cli.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
        headers={"Origin": "https://claude.ai"},
    )
    assert r.status_code == 401
    assert "WWW-Authenticate" in r.headers.get("access-control-expose-headers", "")


# -- La CSP de la página de login tiene que dejar salir la redirección al
# callback del cliente: el navegador aplica form-action también al 303. --


def test_el_login_permite_redirigir_al_callback_del_cliente(cli):
    _, reto = pkce()
    pagina = autorizar(cli, client_id(cli), reto)
    csp = pagina.headers["content-security-policy"]
    assert "form-action 'self' https://claude.example" in csp


def test_una_pagina_de_error_no_abre_la_politica(cli):
    r = cli.get("/oauth/authorize", params={"response_type": "code", "client_id": "cli_nope"})
    assert "form-action 'self';" in r.headers["content-security-policy"]


# --- compatibilidad con clientes que no son Claude --------------------------------
# Cada tolerancia va con su negativa: qué sigue sin poder hacerse.


@pytest.mark.parametrize(
    ("registrada", "usada"),
    [
        ("http://localhost/callback", "http://localhost:51703/callback"),
        ("http://localhost:8787/callback", "http://localhost:3118/callback"),
        ("http://127.0.0.1/oauth/callback", "http://127.0.0.1:40123/oauth/callback"),
        ("http://127.0.0.1:1/oauth/callback", "http://127.0.0.1/oauth/callback"),
        ("http://[::1]/cb", "http://[::1]:9000/cb"),
    ],
)
@respx.mock
def test_a_loopback_redirect_matches_on_any_port_and_the_code_is_bound_to_the_one_used(
    cli, registrada, usada
):
    """RFC 8252 §7.3: una app de escritorio abre un puerto efímero cada vez."""
    gotrue()
    cid = client_id(cli, redirect_uris=[registrada])
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto, redirect_uri=usada)
    assert pagina.status_code == 200
    redireccion = entrar(cli, id_de_solicitud(pagina))
    assert redireccion.headers["location"].startswith(usada + "?")
    codigo = codigo_de(redireccion)["code"]
    # El canje exige la URI exacta que se usó, no la registrada ni otro puerto.
    if registrada != usada:
        malo = canjear(cli, cid, codigo, verifier, redirect_uri=registrada)
        assert malo.json()["error"] == "invalid_grant"


@respx.mock
def test_the_loopback_code_is_exchanged_with_the_exact_uri_used(cli):
    gotrue()
    usada = "http://localhost:51703/callback"
    cid = client_id(cli, redirect_uris=["http://localhost/callback"])
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto, redirect_uri=usada)
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    assert canjear(cli, cid, codigo, verifier, redirect_uri=usada).status_code == 200


@pytest.mark.parametrize(
    ("registrada", "usada"),
    [
        # Otro host de loopback, otra ruta, otra query, https: nada de eso es "otro puerto".
        ("http://localhost/callback", "http://127.0.0.1:5000/callback"),
        ("http://localhost/callback", "http://localhost:5000/callback/x"),
        ("http://localhost/callback", "http://localhost:5000/callback?next=https://malo.example"),
        ("http://localhost/callback", "http://localhost:5000/otra"),
        ("http://localhost/callback", "https://localhost:5000/callback"),
        ("http://localhost/callback", "http://localhost:5000/callback#frag"),
        # Trucos para que "localhost" no sea el host de verdad.
        ("http://localhost/callback", "http://localhost@malo.example/callback"),
        ("http://localhost/callback", "http://localhost:5000@malo.example/callback"),
        ("http://localhost/callback", "http://usuario@localhost:5000/callback"),
        ("http://localhost/callback", "http://localhost.malo.example:5000/callback"),
        ("http://localhost/callback", "http://malo.example:5000/callback"),
        ("http://localhost/callback", "http://localhost:puerto/callback"),
        ("http://localhost/callback", "http://localhost:99999/callback"),
        # Lo que no es loopback sigue siendo exacto, puerto incluido.
        ("https://claude.example/cb", "https://claude.example:8443/cb"),
        ("https://claude.example:8443/cb", "https://claude.example/cb"),
        ("com.example.app:/cb", "com.example.app:/cb2"),
    ],
)
def test_the_loopback_allowance_does_not_open_anything_else(cli, registrada, usada):
    cid = client_id(cli, redirect_uris=[registrada])
    respuesta = autorizar(cli, cid, pkce()[1], redirect_uri=usada)
    assert respuesta.status_code == 400
    assert "location" not in respuesta.headers
    assert db.fetch_one("select count(*) as n from oauth_solicitudes")["n"] == 0


@pytest.mark.parametrize(
    "scope",
    ["mcp openid", "openid offline_access", "mcp offline_access profile email", "admin", "", " "],
)
@respx.mock
def test_unknown_scopes_are_ignored_and_only_mcp_is_ever_granted(cli, scope):
    """`openid`, `offline_access` y compañía no tumban la conexión ni conceden nada: el
    token dice el scope que de verdad tiene, que es el único que existe."""
    gotrue()
    cid = client_id(cli)
    verifier, reto = pkce()
    pagina = autorizar(cli, cid, reto, scope=scope)
    assert pagina.status_code == 200
    codigo = codigo_de(entrar(cli, id_de_solicitud(pagina)))["code"]
    tokens = canjear(cli, cid, codigo, verifier).json()
    assert tokens["scope"] == "mcp"
    assert db.fetch_one("select scope from oauth_sesiones")["scope"] == "mcp"
    assert db.fetch_one("select scope from oauth_solicitudes")["scope"] == "mcp"


@pytest.mark.parametrize(
    "ruta",
    [
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
    ],
)
def test_the_metadata_answers_head_too(cli, ruta):
    respuesta = cli.head(ruta)
    assert respuesta.status_code == 200
    assert respuesta.headers["access-control-allow-origin"] == "*"


def test_the_metadata_still_promises_only_what_is_enforced(cli):
    datos = cli.get("/.well-known/oauth-authorization-server").json()
    assert datos["code_challenge_methods_supported"] == ["S256"]
    assert datos["token_endpoint_auth_methods_supported"] == ["none"]
    assert datos["scopes_supported"] == ["mcp"]
    assert datos["client_id_metadata_document_supported"] is False


# --- la página de login: a dónde vuelve, y sin nombrar a ningún asistente ---------


def test_the_login_page_says_where_the_person_will_be_sent_back(cli):
    """El nombre lo declara el cliente (cualquiera puede llamarse "ChatGPT"); el destino
    es el redirect_uri registrado, y es lo que se enseña."""
    cid = client_id(cli, client_name="ChatGPT")
    pagina = autorizar(cli, cid, pkce()[1])
    assert "You will be returned to claude.example." in pagina.text
    assert "An application calling itself &quot;ChatGPT&quot; is asking to connect" in pagina.text
    assert "If you did not start this from your own assistant, close this window." in pagina.text
    # El host, no la URL entera.
    assert CALLBACK not in pagina.text


@pytest.mark.parametrize(
    ("uri", "frase"),
    [
        (
            "http://localhost:8787/callback",
            "You will be returned to an application running on this computer.",
        ),
        (
            "http://127.0.0.1:8976/oauth/callback",
            "You will be returned to an application running on this computer.",
        ),
        (
            "com.example.app:/oauth/callback",
            "You will be returned to the application registered as com.example.app.",
        ),
        ("https://Chat.Example:8443/cb?x=1", "You will be returned to chat.example."),
    ],
)
def test_the_return_line_for_each_kind_of_client(cli, uri, frase):
    cid = client_id(cli, redirect_uris=[uri])
    pagina = autorizar(cli, cid, pkce()[1], redirect_uri=uri)
    assert pagina.status_code == 200
    assert frase in pagina.text


def test_the_return_host_cannot_be_dressed_up_with_userinfo(cli):
    """`https://chatgpt.com@malo.example/` vuelve a malo.example, y eso es lo que se dice."""
    uri = "https://chatgpt.com@malo.example/cb"
    cid = client_id(cli, redirect_uris=[uri], client_name="ChatGPT")
    pagina = autorizar(cli, cid, pkce()[1], redirect_uri=uri)
    assert "You will be returned to malo.example." in pagina.text
    assert "returned to chatgpt.com" not in pagina.text
    # Y la política de la página no se abre con un origen que lleve usuario.
    assert "chatgpt.com@" not in pagina.headers["content-security-policy"]


def test_a_client_without_a_name_is_just_an_application(cli):
    respuesta = cli.post("/oauth/register", json={"redirect_uris": [CALLBACK]})
    pagina = autorizar(cli, respuesta.json()["client_id"], pkce()[1])
    assert "An application is asking to connect" in pagina.text


def test_the_login_page_names_no_assistant_and_is_in_english(cli):
    pagina = autorizar(cli, client_id(cli, client_name="Grok"), pkce()[1])
    assert 'lang="en"' in pagina.text
    assert "Access is limited to authorised people." in pagina.text
    assert "You can disconnect it at any time from Settings in the Handoff panel." in pagina.text
    assert "Connect your Claude" not in pagina.text
    assert "Only people on the team" not in pagina.text
    # "Claude" no aparece por nuestra cuenta: solo lo que declare el cliente.
    assert "Claude" not in pagina.text


def test_the_login_page_lets_a_desktop_app_scheme_take_the_redirect(cli):
    """Un esquema propio no tiene origen: CSP lo nombra por el esquema. Sin esto el
    navegador bloquea siempre la vuelta a una app de escritorio."""
    uri = "com.example.app:/oauth/callback"
    cid = client_id(cli, redirect_uris=[uri])
    csp = autorizar(cli, cid, pkce()[1], redirect_uri=uri).headers["content-security-policy"]
    assert "form-action 'self' com.example.app:;" in csp
    assert "frame-ancestors 'none'" in csp
    assert "default-src 'none'" in csp


def test_a_refused_authorization_or_token_logs_why_and_no_secret(cli, caplog):
    caplog.set_level(logging.DEBUG)
    cid = client_id(cli)
    autorizar(cli, cid, pkce()[1], code_challenge_method="plain", state="estado-secreto")
    cli.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": "hmr_secretisimo", "client_id": cid},
    )
    # Solo lo que escribe este servicio: el cliente de pruebas registra sus propias URLs.
    nuestro = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("handoff_agent")
    )
    assert "autorización rechazada (invalid_request): code_challenge_method must be S256" in nuestro
    assert "token rechazado (invalid_grant): unknown or expired refresh token" in nuestro
    assert "estado-secreto" not in nuestro
    assert "hmr_secretisimo" not in nuestro
    assert CALLBACK not in nuestro
