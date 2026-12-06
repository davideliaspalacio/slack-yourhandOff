"""Las notas de un evento, directas a HubSpot (0050): un contacto por persona con la
que se habló, cada nota una sola vez, y nunca un correo inventado."""

import json
from datetime import UTC, datetime

import httpx
import psycopg
import pytest
import respx

from handoff_agent import db
from handoff_agent.crm import hubspot_evento
from handoff_agent.ingest import loop
from handoff_agent.tools import hubspot as cliente_real
from handoff_agent.tools import prospects
from tests.test_hubspot import (  # noqa: F401 - `env` es un fixture
    BUSCAR_CONTACTOS,
    BUSCAR_EMPRESAS,
    CONTACTOS,
    EMPRESAS,
    NOTAS,
    TOKEN,
    actions,
    env,
)
from tests.test_hubspot_sync import DOSSIER_OK
from tests.test_loop import FakeClock, run, wiring  # noqa: F401 - `wiring` es un fixture
from tests.test_panel_rls import ALLOWED, as_user

ANTHONY = "anthony@yourhandoff.com"
# Cuándo se habló y cuándo se apuntó, en las filas de estos tests: hace semanas.
HABLADO = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
APUNTADO = datetime(2026, 11, 20, 16, 30, tzinfo=UTC)


def fallo(status=None, **kwargs):
    return cliente_real.HubSpotError(f"HubSpot respondió HTTP {status}", status=status, **kwargs)


class FakeHubSpot:
    """El cliente de `tools/hubspot.py`, reducido a lo que este módulo llama. No
    tiene ningún método que borre ni ninguno que actualice (`crear_o_actualizar_*`):
    si el módulo intentara tocar algo que ya existe, fallaría aquí."""

    def __init__(self) -> None:
        self.contactos: dict[str, str] = {}  # los que ya existen en HubSpot
        self.empresas: dict[str, str] = {}
        self.contactos_creados: list[tuple] = []
        self.empresas_creadas: list[tuple] = []
        self.asociaciones: list[tuple] = []
        self.notas: list[dict] = []
        self.llamadas: list[str] = []
        self.esquema = 0
        self.source = "ya estaba"
        self.restantes = 400
        # El índice de búsqueda de HubSpot va con retraso: lo recién creado no sale.
        self.indice_atrasado = False
        # nombre del método -> excepción que lanza
        self.fallos: dict[str, Exception] = {}
        # A partir de qué nota (contando desde 1) falla `crear_nota`, y con qué.
        self.falla_desde_nota: int | None = None
        self.fallo_nota: Exception = fallo(400)
        # Ids de contacto que ya no existen: una nota para ellos da 404.
        self.borrados: set[str] = set()

    def _toca(self, nombre: str) -> None:
        self.llamadas.append(nombre)
        if nombre in self.fallos:
            raise self.fallos[nombre]

    def llamadas_restantes(self) -> int:
        return self.restantes

    def asegurar_propiedades(self):
        self._toca("asegurar_propiedades")
        self.esquema += 1
        return {"creadas": [], "existentes": [], "source": self.source}

    def buscar_contacto_por_email(self, email):
        self._toca("buscar_contacto_por_email")
        return self.contactos.get(email)

    def crear_contacto(self, email, propiedades=None):
        self._toca("crear_contacto")
        self.contactos_creados.append((email, propiedades))
        self.contactos[email] = f"10{len(self.contactos_creados)}"
        return self.contactos[email]

    def buscar_empresa_por_dominio(self, dominio):
        self._toca("buscar_empresa_por_dominio")
        return self.empresas.get(dominio)

    def crear_empresa(self, dominio, propiedades=None):
        self._toca("crear_empresa")
        self.empresas_creadas.append((dominio, propiedades))
        if not self.indice_atrasado:
            self.empresas[dominio] = f"20{len(self.empresas_creadas)}"
        return f"20{len(self.empresas_creadas)}"

    def asociar_contacto_con_empresa(self, contact_id, company_id):
        self._toca("asociar_contacto_con_empresa")
        self.asociaciones.append((contact_id, company_id))

    def crear_nota(self, texto, contact_id=None, company_id=None, *, momento=None, reintentar=True):
        self._toca("crear_nota")
        assert reintentar is False, "una nota nunca se reintenta a ciegas dentro del cliente"
        if contact_id in self.borrados:
            raise fallo(404)
        if self.falla_desde_nota is not None and len(self.notas) + 1 >= self.falla_desde_nota:
            raise self.fallo_nota
        self.notas.append({"texto": texto, "contact_id": contact_id, "momento": momento})
        return f"30{len(self.notas)}"

    def cuerpos(self) -> list[str]:
        """Lo que escribió la persona en cada nota, sin la cabecera."""
        return [n["texto"].split("<br>", 1)[1] for n in self.notas]


def config(key, value) -> None:
    db.execute(
        "insert into config (key, value) values (%s, %s::jsonb) "
        "on conflict (key) do update set value = excluded.value",
        (key, json.dumps(value)),
    )


@pytest.fixture
def hubspot(conn, restore_config, monkeypatch):
    """Interruptor encendido y cliente sustituido: nunca el HubSpot de verdad."""
    config("hubspot_activo", True)
    cliente = FakeHubSpot()
    monkeypatch.setattr(hubspot_evento, "_cliente", lambda: cliente)
    monkeypatch.setattr(hubspot_evento, "_origen_listo", None)
    return cliente


@pytest.fixture
def lista(hubspot):
    return db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) "
        "values ('Cap Cana retreat', 'C0RETIRO') returning id"
    )["id"]


def persona(uid="UADA", nombre="Ada Ruiz", email="ada@acme.com", dominio="acme.com", dossier=None):
    fila = prospects.upsert_prospect(uid, full_name=nombre, email=email)
    db.execute(
        "update prospects set company_domain = %s, company_name = 'Acme' where id = %s",
        (dominio, fila["id"]),
    )
    if dossier is not None:
        prospects.save_dossier(fila["id"], dossier, [])
    return fila


def asistente(lista, uid="UADA", nombre="Ada Ruiz", hablado=True, minutos=0, ahora=False):
    """`ahora=True`: se le acaba de marcar. Si no, se habló con ella hace semanas."""
    db.execute(
        "insert into lista_asistentes (lista_id, slack_user_id, nombre, hablado_at, hablado_por) "
        "values (%s, %s, %s, case when not %s then null when %s then now() "
        "else %s + make_interval(mins => %s) end, case when %s then %s end)",
        (lista, uid, nombre, hablado, ahora, HABLADO, minutos, hablado, ANTHONY),
    )


def nota(lista, texto, uid="UADA", autor=ANTHONY):
    return db.fetch_one(
        "insert into lista_notas (lista_id, slack_user_id, texto, autor, created_at) "
        "values (%s, %s, %s, %s, %s + (select count(*) from lista_notas) * interval '1 minute') "
        "returning id",
        (lista, uid, texto, autor, APUNTADO),
    )["id"]


def fila(uid="UADA") -> dict:
    return db.fetch_one("select * from lista_asistentes where slack_user_id = %s", (uid,))


def notas_guardadas() -> list[dict]:
    return db.fetch_all("select * from lista_notas order by created_at")


def pasar_tiempo(minutos: int, uid="UADA") -> None:
    """Como si el último intento hubiera sido hace `minutos`."""
    db.execute(
        "update lista_asistentes set hubspot_intento_at = now() - make_interval(mins => %s) "
        "where slack_user_id = %s",
        (minutos, uid),
    )


# --- lo que aprobó Anthony ---------------------------------------------------


def test_someone_talked_to_with_a_note_becomes_a_contact_with_that_note(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "Hiring two SDRs in January.\nCall her after the retreat")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.contactos_creados == [
        (
            "ada@acme.com",
            {
                "email": "ada@acme.com",
                "firstname": "Ada",
                "lastname": "Ruiz",
                "source": "Founders Club",
            },
        )
    ]
    assert hubspot.notas == [
        {
            "texto": f"Cap Cana retreat — note by {ANTHONY}, Nov 20, 2026:<br>"
            "Hiring two SDRs in January.<br>Call her after the retreat",
            "contact_id": "101",
            # La hora que enseña HubSpot es la de cuando se apuntó, no la de la pasada.
            "momento": APUNTADO,
        }
    ]
    a = fila()
    assert a["hubspot_estado"] == "sincronizada"
    assert a["hubspot_contact_id"] == "101"
    assert a["hubspot_at"] is not None and a["hubspot_error"] is None
    assert a["hubspot_encuentro_note_id"] is None
    guardada = notas_guardadas()[0]
    assert guardada["hubspot_note_id"] == "301" and guardada["hubspot_at"] is not None


def test_a_second_pass_writes_nothing_new(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "first")
    hubspot_evento.sincronizar_pendientes()
    antes = list(hubspot.llamadas)

    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == antes
    assert len(hubspot.notas) == 1


def test_a_note_added_later_is_the_only_thing_written(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "first")
    hubspot_evento.sincronizar_pendientes()
    antes = len(hubspot.llamadas)

    nota(lista, "second", autor="david@yourhandoff.com")
    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.llamadas[antes:] == ["crear_nota"]
    assert hubspot.cuerpos() == ["first", "second"]
    assert "note by david@yourhandoff.com" in hubspot.notas[1]["texto"]
    assert hubspot.notas[1]["contact_id"] == "101"
    assert [n["hubspot_note_id"] for n in notas_guardadas()] == ["301", "302"]


def test_talked_with_no_note_still_becomes_a_contact_with_a_met_note(hubspot, lista):
    persona()
    asistente(lista)

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert len(hubspot.contactos_creados) == 1
    assert hubspot.notas == [
        {
            "texto": "Cap Cana retreat — met in person on Nov 20, 2026 "
            f"(marked as talked by {ANTHONY}). No note was taken.",
            "contact_id": "101",
            "momento": HABLADO,
        }
    ]
    assert fila()["hubspot_encuentro_note_id"] == "301"
    # Ni una segunda nota de encuentro en las pasadas siguientes.
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert len(hubspot.notas) == 1


def test_a_real_note_after_the_met_note_is_added_and_the_met_note_is_not_repeated(hubspot, lista):
    persona()
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()

    nota(lista, "wants a quote")
    assert hubspot_evento.sincronizar_pendientes() == 1

    assert len(hubspot.notas) == 2
    assert hubspot.notas[1]["texto"].endswith("<br>wants a quote")
    assert len(hubspot.contactos_creados) == 1


def test_what_someone_typed_cannot_break_the_note_html(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "budget <$5k> & wants <b>speed</b>")
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.cuerpos() == ["budget &lt;$5k&gt; &amp; wants &lt;b&gt;speed&lt;/b&gt;"]


def test_someone_not_marked_as_talked_never_reaches_hubspot(hubspot, lista):
    persona()
    asistente(lista, hablado=False)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    assert fila()["hubspot_estado"] is None


# --- el rato de gracia (1) ---------------------------------------------------


def test_someone_just_marked_with_no_note_yet_is_left_alone_for_a_while(hubspot, lista):
    """Marcar "talked" y ponerse a escribir la nota es lo normal: no se manda antes
    un "No note was taken" que luego sería mentira."""
    persona()
    asistente(lista, ahora=True)

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas == []
    a = fila()
    assert a["hubspot_estado"] is None and a["hubspot_intento_at"] is None


def test_a_note_typed_right_after_marking_goes_at_once_and_alone(hubspot, lista):
    persona()
    asistente(lista, ahora=True)
    hubspot_evento.sincronizar_pendientes()
    nota(lista, "she needs two closers")

    assert hubspot_evento.sincronizar_pendientes() == 1

    # La nota de verdad, y ninguna de "No note was taken".
    assert hubspot.cuerpos() == ["she needs two closers"]
    assert fila()["hubspot_encuentro_at"] is None
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert len(hubspot.notas) == 1


def test_a_mis_tap_undone_within_the_grace_period_never_creates_a_contact(hubspot, lista):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista, hablado=False)
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', true)", (lista,))
    hubspot_evento.sincronizar_pendientes()
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', false)", (lista,))
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.llamadas == []


def test_once_the_grace_period_is_over_the_met_note_is_written(hubspot, lista):
    persona()
    asistente(lista, ahora=True)
    db.execute(
        "update lista_asistentes set hablado_at = now() - make_interval(mins => %s)",
        (hubspot_evento.MINUTOS_GRACIA + 1,),
    )
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert "No note was taken" in hubspot.notas[0]["texto"]


# --- lo que ya existe en HubSpot no se toca ----------------------------------


def test_a_contact_the_team_already_has_is_used_and_not_modified(hubspot, lista):
    """Puede ser un cliente con su nombre y su `source` puestos por el equipo."""
    hubspot.contactos["ada@acme.com"] = "777"
    persona()
    asistente(lista)
    nota(lista, "said hi")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.llamadas == ["buscar_contacto_por_email", "crear_nota"]
    assert hubspot.notas[0]["contact_id"] == "777"
    assert fila()["hubspot_contact_id"] == "777"


def test_a_new_contact_goes_without_source_if_their_portal_has_no_such_property(hubspot, lista):
    hubspot.source = "no existe en su portal"
    persona()
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert "source" not in hubspot.contactos_creados[0][1]


def test_the_schema_is_checked_once_and_remembered_across_restarts(hubspot, lista, monkeypatch):
    for uid in ("U1", "U2", "U3"):
        persona(uid, email=f"{uid.lower()}@acme.com")
    asistente(lista, "U1")
    asistente(lista, "U2")
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert hubspot.esquema == 1

    # Otro arranque del worker: lo comprobado está en config y no se repite.
    monkeypatch.setattr(hubspot_evento, "_origen_listo", None)
    asistente(lista, "U3")
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert hubspot.esquema == 1
    assert hubspot.contactos_creados[2][1]["source"] == "Founders Club"


def test_the_name_falls_back_to_the_slack_profile_name(hubspot, lista):
    persona(nombre=None)
    asistente(lista, nombre="Ada R. Ruiz")
    hubspot_evento.sincronizar_pendientes()
    propiedades = hubspot.contactos_creados[0][1]
    assert (propiedades["firstname"], propiedades["lastname"]) == ("Ada", "R. Ruiz")


# --- nunca se inventa un correo (5) ------------------------------------------


def test_without_a_dossier_or_a_profile_there_is_no_email_and_no_contact(hubspot, lista):
    asistente(lista)  # ni siquiera tiene ficha en `prospects`
    nota(lista, "great chat")

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas == []
    a = fila()
    assert a["hubspot_estado"] == "sin_email" and a["hubspot_contact_id"] is None
    assert notas_guardadas()[0]["hubspot_at"] is None


@pytest.mark.parametrize("email", [None, "", "not-an-email"])
def test_a_profile_without_an_email_is_recorded_and_no_contact_is_created(hubspot, lista, email):
    persona(email=email)
    asistente(lista)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    assert fila()["hubspot_estado"] == "sin_email"


@pytest.mark.parametrize("email", ["ada@gmail.com", "ada@yahoo.com"])
def test_a_personal_address_from_the_profile_does_create_the_contact(hubspot, lista, email):
    """A diferencia de la sincronización general: es el correo que puso la persona."""
    # Aunque el research haya dejado el dominio del correo como "su empresa".
    persona(email=email, dominio=email.split("@")[1], dossier=DOSSIER_OK)
    asistente(lista)
    nota(lista, "great chat")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.contactos_creados[0][0] == email
    assert fila()["hubspot_estado"] == "sincronizada"
    # Pero de un dominio de correo gratuito nunca sale una empresa.
    assert hubspot.empresas_creadas == [] and hubspot.asociaciones == []
    assert "buscar_empresa_por_dominio" not in hubspot.llamadas


def test_a_personal_address_still_gets_a_company_confirmed_some_other_way(hubspot, lista):
    persona(email="ada@gmail.com", dominio="acme.com", dossier=DOSSIER_OK)
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.empresas_creadas == [("acme.com", {"name": "Acme"})]


def test_when_the_email_appears_the_person_and_their_notes_are_synced(hubspot, lista):
    asistente(lista)
    nota(lista, "great chat")
    hubspot_evento.sincronizar_pendientes()
    persona()  # el research llegó y trajo el correo del perfil

    # Enseguida no se vuelve a mirar…
    assert hubspot_evento.sincronizar_pendientes() == 0
    # …pero a los pocos minutos sí, sola.
    pasar_tiempo(hubspot_evento.MINUTOS_RECOMPROBAR + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1

    assert fila()["hubspot_estado"] == "sincronizada"
    assert len(hubspot.contactos_creados) == 1 and len(hubspot.notas) == 1


def test_people_without_email_do_not_take_the_place_of_those_who_can_sync(hubspot, lista):
    for i in range(6):
        asistente(lista, f"USIN{i}", minutos=i)
    persona("UADA")
    asistente(lista, "UADA", minutos=30)  # la última en la cola

    assert hubspot_evento.sincronizar_pendientes() == 1
    assert fila("UADA")["hubspot_estado"] == "sincronizada"
    assert all(fila(f"USIN{i}")["hubspot_estado"] == "sin_email" for i in range(6))


# --- la empresa, solo cuando se sabe cuál es (4) -----------------------------


def test_a_confirmed_company_is_created_and_associated(hubspot, lista):
    persona(dossier=DOSSIER_OK)
    asistente(lista)

    hubspot_evento.sincronizar_pendientes()

    assert hubspot.empresas_creadas == [("acme.com", {"name": "Acme"})]
    assert hubspot.asociaciones == [("101", "201")]
    a = fila()
    assert a["hubspot_company_id"] == "201" and a["hubspot_company_dominio"] == "acme.com"
    # La nota cuelga del contacto, que es a quien hay que llamar.
    assert hubspot.notas[0]["contact_id"] == "101"


def test_a_new_person_with_a_new_company_costs_six_calls_and_no_repeated_search(hubspot, lista):
    config("hubspot_origen_listo", True)
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.llamadas == [
        "buscar_contacto_por_email",
        "crear_contacto",
        "buscar_empresa_por_dominio",
        "crear_empresa",
        "asociar_contacto_con_empresa",
        "crear_nota",
    ]


def test_a_company_the_team_already_has_is_associated_and_not_modified(hubspot, lista):
    hubspot.empresas["acme.com"] = "888"
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.empresas_creadas == []
    assert hubspot.asociaciones == [("101", "888")]


def test_two_people_from_the_same_new_company_do_not_create_it_twice(hubspot, lista):
    """El índice de HubSpot aún no ve la empresa recién creada: buscarla otra vez
    no la encontraría y se crearía dos veces. Se reutiliza el id que ya tenemos."""
    hubspot.indice_atrasado = True
    persona("U1", email="ada@acme.com", dossier=DOSSIER_OK)
    persona("U2", email="ben@acme.com", dossier=DOSSIER_OK)
    asistente(lista, "U1")
    asistente(lista, "U2", minutos=1)

    assert hubspot_evento.sincronizar_pendientes() == 2

    assert len(hubspot.empresas_creadas) == 1
    assert hubspot.llamadas.count("buscar_empresa_por_dominio") == 1
    assert hubspot.asociaciones == [("101", "201"), ("102", "201")]
    assert fila("U2")["hubspot_company_id"] == "201"


def test_the_company_id_of_the_general_sync_is_not_trusted(hubspot, lista):
    # El dominio de una ficha puede cambiar después de sincronizarse: su id podría ser
    # ya el de otra empresa. Se pregunta a HubSpot.
    p = persona("UOTRA", email="cto@acme.com")
    db.execute(
        "update prospects set hubspot_estado = 'sincronizada', hubspot_company_id = '555' "
        "where id = %s",
        (p["id"],),
    )
    persona(dossier=DOSSIER_OK)
    asistente(lista)

    hubspot_evento.sincronizar_pendientes()

    assert "buscar_empresa_por_dominio" in hubspot.llamadas
    assert all(empresa != "555" for _, empresa in hubspot.asociaciones)


def test_a_known_company_id_that_no_longer_exists_is_looked_up_again(hubspot, lista):
    db.execute(
        "insert into lista_asistentes (lista_id, slack_user_id, hubspot_company_id, "
        "hubspot_company_dominio) values (%s, 'UOTRA', '555', 'acme.com')",
        (lista,),
    )
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    hubspot.empresas["acme.com"] = "888"
    intentos = []

    def asociar(contact_id, company_id):
        intentos.append(company_id)
        if company_id == "555":
            raise fallo(404)

    hubspot.asociar_contacto_con_empresa = asociar
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert intentos == ["555", "888"]
    assert fila()["hubspot_company_id"] == "888"


def test_an_unconfirmed_domain_never_ties_the_person_to_a_company(hubspot, lista):
    persona(dossier={**DOSSIER_OK, "empresa_no_confirmada": True})
    asistente(lista)
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert hubspot.empresas_creadas == [] and hubspot.asociaciones == []
    assert len(hubspot.contactos_creados) == 1
    assert fila()["hubspot_company_id"] is None


def test_without_a_dossier_the_guessed_domain_is_not_used(hubspot, lista):
    persona(dossier=None)
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert "buscar_empresa_por_dominio" not in hubspot.llamadas
    assert fila()["hubspot_estado"] == "sincronizada"


def test_a_website_set_by_hand_is_enough_to_tie_the_company(hubspot, lista):
    p = persona(dossier=None, dominio=None)
    db.execute("update prospects set company_domain_override = 'acme.io' where id = %s", (p["id"],))
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.empresas_creadas[0][0] == "acme.io"


# --- interruptores, pausas y topes (2, 6) ------------------------------------


@pytest.mark.parametrize(
    ("clave", "valor"),
    [("hubspot_activo", False), ("hubspot_evento_activo", False), ("kill_switch", True)],
)
def test_with_any_switch_against_it_nothing_is_written(hubspot, lista, clave, valor):
    persona()
    asistente(lista)
    nota(lista, "x")
    config(clave, valor)

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas == []
    a = fila()
    assert a["hubspot_estado"] is None and a["hubspot_intento_at"] is None
    assert notas_guardadas()[0]["hubspot_at"] is None


def test_over_the_monthly_budget_nothing_is_written(hubspot, lista):
    persona()
    asistente(lista)
    config("monthly_budget_usd", 0)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []


def test_the_switch_and_the_budget_are_seeded_and_the_main_switch_still_rules(conn):
    def valor(clave):
        return db.fetch_one("select value from config where key = %s", (clave,))["value"]

    assert valor("hubspot_evento_activo") is True
    assert valor("hubspot_evento_por_dia") == 400
    assert valor("hubspot_activo") is False


def test_with_the_days_budget_spent_the_pass_is_skipped_without_touching_anyone(hubspot, lista):
    persona()
    asistente(lista)
    hubspot.restantes = 0

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas == []
    a = fila()
    # Ni se la coge ni se le apunta nada: mañana entra como si nada.
    assert a["hubspot_intento_at"] is None and a["hubspot_error"] is None
    assert a["hubspot_estado"] is None


@pytest.mark.parametrize(
    ("parada", "texto"),
    [
        (cliente_real.HubSpotPausado("apagado"), "HubSpot sync is turned off in Settings"),
        (
            cliente_real.HubSpotTopeDiario("400 llamadas"),
            "Daily HubSpot call limit for events reached; it continues tomorrow",
        ),
        (cliente_real.HubSpotNoConfigurado("sin llave"), "No HubSpot key in Settings"),
        (
            cliente_real.HubSpotRateLimit("limitando", status=429),
            "HubSpot is rate limiting; retrying shortly",
        ),
        (fallo(401), "HubSpot rejected the key; check it in Settings"),
        (fallo(403), "HubSpot rejected the key; check it in Settings"),
    ],
)
def test_a_stop_in_the_client_costs_no_attempt_and_is_retried(hubspot, lista, parada, texto):
    for uid in ("U1", "U2"):
        persona(uid, email=f"{uid.lower()}@acme.com")
        asistente(lista, uid)
    hubspot.fallos["buscar_contacto_por_email"] = parada

    assert hubspot_evento.sincronizar_pendientes() == 0

    # Corta la pasada: a la segunda persona ni se la intenta.
    assert hubspot.llamadas == ["buscar_contacto_por_email"]
    a = fila("U1")
    assert a["hubspot_estado"] is None and a["hubspot_intentos"] == 0
    assert a["hubspot_error"] == texto
    # No llena el ledger: esta pasada va en cada vuelta.
    assert actions("hubspot_evento_fallida") == []
    # En cuanto se arregla, entra en la vuelta siguiente sin esperar.
    hubspot.fallos.clear()
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert fila("U1")["hubspot_error"] is None


def test_a_pass_touches_only_a_few_people(hubspot, lista):
    for i in range(5):
        persona(f"U{i}", email=f"u{i}@acme.com")
        asistente(lista, f"U{i}", minutos=i)

    assert hubspot_evento.sincronizar_pendientes() == hubspot_evento.PERSONAS_POR_PASADA == 3
    # En el orden en que se habló con ellos.
    assert [email for email, _ in hubspot.contactos_creados] == [f"u{i}@acme.com" for i in range(3)]
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert len(hubspot.contactos_creados) == 5


def test_a_slow_hubspot_cannot_hold_the_loop_for_long(hubspot, lista, monkeypatch):
    """Pasado el tiempo de la pasada no se empieza con nadie más."""
    for i in range(3):
        persona(f"U{i}", email=f"u{i}@acme.com")
        asistente(lista, f"U{i}", minutos=i)
    reloj = iter([0, 1, hubspot_evento.SEGUNDOS_POR_PASADA + 2, 9999])
    monkeypatch.setattr(hubspot_evento, "_reloj", lambda: next(reloj))

    assert hubspot_evento.sincronizar_pendientes() == 1
    assert len(hubspot.contactos_creados) == 1


def test_the_real_client_for_events_does_not_retry_and_has_its_own_budget():
    cliente = hubspot_evento._cliente()
    assert cliente._reintentar is False
    assert cliente._clave_tope == "hubspot_evento_por_dia"
    assert cliente._accion == "hubspot_llamada_evento"


# --- cuando HubSpot falla a medias (3) ---------------------------------------


def test_a_rejected_note_frees_its_reservation_and_is_retried_without_repeating(hubspot, lista):
    """Un 4xx es seguro que no creó nada: se puede reintentar."""
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    nota(lista, "one")
    nota(lista, "two")
    nota(lista, "three")
    hubspot.falla_desde_nota = 2
    hubspot.fallo_nota = fallo(400)

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "error" and a["hubspot_intentos"] == 1
    assert a["hubspot_error"] == "Couldn't write the note (HTTP 400); retrying automatically"
    # Lo hecho se queda: contacto, empresa y la primera nota.
    assert a["hubspot_contact_id"] == "101" and a["hubspot_company_id"] == "201"
    guardadas = notas_guardadas()
    assert [n["hubspot_note_id"] for n in guardadas] == ["301", None, None]
    assert guardadas[1]["hubspot_at"] is None

    # No se insiste enseguida: una persona que falla no gasta el cupo del día.
    hubspot.falla_desde_nota = None
    antes = len(hubspot.llamadas)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert len(hubspot.llamadas) == antes

    pasar_tiempo(hubspot_evento.MINUTOS_REINTENTO + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1

    # Solo las dos que faltaban: ni otro contacto, ni otra empresa, ni "one" otra vez.
    assert hubspot.llamadas[antes:] == ["crear_nota", "crear_nota"]
    assert hubspot.cuerpos() == ["one", "two", "three"]
    a = fila()
    assert a["hubspot_estado"] == "sincronizada" and a["hubspot_intentos"] == 0
    assert a["hubspot_error"] is None


@pytest.mark.parametrize(
    ("dudoso", "detalle"),
    [
        (fallo(502), "HTTP 502"),
        (cliente_real.HubSpotError("HubSpot no responde: ReadTimeout"), "HubSpotError"),
        (cliente_real.HubSpotError("HubSpot creó nota pero no devolvió su id"), "HubSpotError"),
        # El ledger falló después de que HubSpot contestara que sí.
        (psycopg.OperationalError("connection lost"), "OperationalError"),
    ],
)
def test_a_note_that_may_have_arrived_is_never_sent_again_and_is_flagged(
    hubspot, lista, dudoso, detalle
):
    persona()
    asistente(lista)
    nota(lista, "one")
    nota(lista, "two")
    hubspot.falla_desde_nota = 1
    hubspot.fallo_nota = dudoso

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "sin_confirmar" and a["hubspot_intentos"] == 0
    assert a["hubspot_error"] == (
        f"Couldn't confirm a note reached HubSpot ({detalle}); check this contact there"
    )
    primera, segunda = notas_guardadas()
    # La reserva se queda puesta: es lo que impide mandarla otra vez.
    assert primera["hubspot_at"] is not None and primera["hubspot_note_id"] is None
    assert segunda["hubspot_at"] is None

    # Mientras HubSpot puede seguir caído no se manda nada más: la pasada siguiente no
    # aparca también "two".
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert notas_guardadas()[1]["hubspot_at"] is None

    # Ni enseguida ni horas después se vuelve a mandar "one"; "two" sí sale.
    hubspot.falla_desde_nota = None
    pasar_tiempo(24 * 60)
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert hubspot.cuerpos() == ["two"]
    a = fila()
    # Y la persona no pasa a "al día": sigue habiendo una nota sin confirmar.
    assert a["hubspot_estado"] == "sin_confirmar"
    assert a["hubspot_error"] == hubspot_evento.TEXTO_SIN_CONFIRMAR
    pasar_tiempo(24 * 60)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.cuerpos() == ["two"]


def test_a_met_note_that_may_have_arrived_is_not_called_synced(hubspot, lista):
    persona()
    asistente(lista)
    hubspot.falla_desde_nota = 1
    hubspot.fallo_nota = fallo(503)

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "sin_confirmar"
    assert a["hubspot_encuentro_at"] is not None and a["hubspot_encuentro_note_id"] is None
    hubspot.falla_desde_nota = None
    pasar_tiempo(24 * 60)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.notas == []


def test_a_note_never_sent_is_freed_even_without_a_status(hubspot, lista):
    """No se pudo ni conectar: la petición no salió, así que se reintenta."""
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot.falla_desde_nota = 1
    hubspot.fallo_nota = cliente_real.HubSpotError("ConnectError", sin_enviar=True)

    hubspot_evento.sincronizar_pendientes()

    assert fila()["hubspot_estado"] == "error"
    assert notas_guardadas()[0]["hubspot_at"] is None


def test_a_note_left_reserved_by_a_dead_worker_is_flagged_not_resent(hubspot, lista):
    persona()
    asistente(lista)
    huerfana = nota(lista, "one")
    db.execute(
        "update lista_notas set hubspot_at = now() - interval '20 minutes' where id = %s",
        (huerfana,),
    )
    db.execute("update lista_asistentes set hubspot_intento_at = now() - interval '20 minutes'")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.notas == []
    assert fila()["hubspot_estado"] == "sin_confirmar"


def test_a_failure_creating_the_contact_is_recorded_and_retried_later(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot.fallos["crear_contacto"] = fallo(400)

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "error" and a["hubspot_contact_id"] is None
    assert a["hubspot_error"] == "Couldn't create the contact (HTTP 400); retrying automatically"
    assert hubspot.notas == []
    assert "HTTP 400" in actions("hubspot_evento_fallida")[0]["payload"]["motivo"]

    hubspot.fallos.clear()
    pasar_tiempo(hubspot_evento.MINUTOS_REINTENTO + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert len(hubspot.notas) == 1


def test_the_wait_between_retries_grows_with_each_failure(hubspot, lista):
    persona()
    asistente(lista)
    hubspot.fallos["buscar_contacto_por_email"] = fallo(500)
    hubspot_evento.sincronizar_pendientes()
    pasar_tiempo(6)
    hubspot_evento.sincronizar_pendientes()
    assert fila()["hubspot_intentos"] == 2

    # Tras el segundo fallo ya no basta con cinco minutos: tocan diez.
    pasar_tiempo(6)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert fila()["hubspot_intentos"] == 2
    pasar_tiempo(11)
    hubspot_evento.sincronizar_pendientes()
    assert fila()["hubspot_intentos"] == 3


def test_a_failure_stops_the_pass_instead_of_hammering_hubspot(hubspot, lista):
    for uid in ("U1", "U2"):
        persona(uid, email=f"{uid.lower()}@acme.com")
        asistente(lista, uid)
    hubspot.fallos["buscar_contacto_por_email"] = fallo(500)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == ["buscar_contacto_por_email"]
    assert fila("U2")["hubspot_estado"] is None


def test_a_contact_deleted_in_hubspot_is_resolved_again_by_email_once(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()
    # Alguien borra el contacto en HubSpot, y después se apunta otra nota.
    hubspot.borrados.add("101")
    del hubspot.contactos["ada@acme.com"]
    nota(lista, "two")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.cuerpos() == ["one", "two"]
    assert hubspot.notas[1]["contact_id"] == "102"
    a = fila()
    assert a["hubspot_contact_id"] == "102" and a["hubspot_estado"] == "sincronizada"


def test_a_404_on_a_contact_just_resolved_is_an_error_not_a_loop(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()
    hubspot.borrados.update({"101", "102"})
    del hubspot.contactos["ada@acme.com"]
    nota(lista, "two")

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas.count("crear_nota") == 3  # "one", y "two" dos veces
    a = fila()
    assert a["hubspot_estado"] == "error" and a["hubspot_intentos"] == 1
    assert notas_guardadas()[1]["hubspot_at"] is None


def test_a_note_another_worker_already_took_is_not_written_again(hubspot, lista):
    persona()
    asistente(lista)
    tomada = nota(lista, "taken")
    nota(lista, "free")
    db.execute("update lista_notas set hubspot_at = now() where id = %s", (tomada,))

    hubspot_evento.sincronizar_pendientes()

    assert hubspot.cuerpos() == ["free"]


def test_a_person_a_worker_is_already_writing_is_left_alone(hubspot, lista):
    persona()
    asistente(lista)
    db.execute("update lista_asistentes set hubspot_intento_at = now()")
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    # Si ese worker murió a medias, la persona vuelve a estar libre al rato.
    pasar_tiempo(hubspot_evento.MINUTOS_RESERVA + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1


def test_the_pass_never_raises(hubspot, lista, monkeypatch):
    def boom():
        raise RuntimeError("la base se cayó")

    monkeypatch.setattr(hubspot_evento, "_siguiente", boom)
    assert hubspot_evento.sincronizar_pendientes() == 0


# --- desmarcar no borra nada -------------------------------------------------


def test_unmarking_talked_deletes_nothing_and_stops_syncing(hubspot, lista):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()
    antes = list(hubspot.llamadas)

    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', false)", (lista,))
    assert hubspot_evento.sincronizar_pendientes() == 0

    # Ninguna llamada nueva (y el cliente falso ni siquiera sabe borrar).
    assert hubspot.llamadas == antes
    a = fila()
    assert a["hablado_at"] is None
    # Lo que ya está en HubSpot sigue apuntado: el panel puede seguir diciéndolo.
    assert a["hubspot_estado"] == "sincronizada" and a["hubspot_contact_id"] == "101"
    assert notas_guardadas()[0]["hubspot_note_id"] == "301"


def test_marking_again_after_unmarking_does_not_duplicate_anything(hubspot, lista):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', false)", (lista,))
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', true)", (lista,))

    assert hubspot_evento.sincronizar_pendientes() == 0
    assert len(hubspot.contactos_creados) == 1 and len(hubspot.notas) == 1


def test_a_note_from_the_panel_ends_up_in_hubspot(hubspot, lista):
    """De punta a punta con la función que usa el panel: la nota marca "talked"."""
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista, hablado=False)
    as_user(ALLOWED, "select panel_lista_nota(%s, 'UADA', 'needs two closers')", (lista,))

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert f"note by {ALLOWED}" in hubspot.notas[0]["texto"]
    assert hubspot.cuerpos() == ["needs two closers"]


# --- lo que ve y lo que no puede tocar el panel ------------------------------


def test_the_panel_reads_the_status_and_cannot_write_it(hubspot, lista):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()

    leido = as_user(
        ALLOWED,
        "select slack_user_id, hubspot_estado, hubspot_at, hubspot_error, hubspot_contact_id, "
        "hubspot_encuentro_at, hubspot_encuentro_note_id from lista_asistentes",
    )
    assert leido[0]["hubspot_estado"] == "sincronizada"
    assert (
        as_user(ALLOWED, "select id, hubspot_at from lista_notas where hubspot_note_id is null")
        == []
    )
    for sql in (
        "update lista_asistentes set hubspot_estado = null",
        "update lista_notas set hubspot_at = null",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(ALLOWED, sql)


# --- el cliente de verdad: cupo propio, crear sin buscar, sin reintentos (2, 3, 6)


def gastar(accion: str, veces: int) -> None:
    for _ in range(veces):
        db.execute(
            "insert into agent_actions (action, payload) values (%s, '{}'::jsonb)", (accion,)
        )


@respx.mock
def test_event_calls_have_their_own_ledger_action_and_their_own_budget(env):  # noqa: F811
    respx.post(BUSCAR_CONTACTOS).mock(return_value=httpx.Response(200, json={"results": []}))
    evento = cliente_real.HubSpot(ambito=cliente_real.AMBITO_EVENTO)
    general = cliente_real.HubSpot()

    evento.buscar_contacto_por_email("ada@acme.com")

    assert len(actions("hubspot_llamada_evento")) == 1 and actions("hubspot_llamada") == []
    assert evento.llamadas_restantes() == 399
    assert general.llamadas_restantes() == 25


@respx.mock
def test_a_spent_general_budget_does_not_stop_the_events_and_vice_versa(env):  # noqa: F811
    ruta = respx.post(BUSCAR_CONTACTOS).mock(return_value=httpx.Response(200, json={"results": []}))
    gastar("hubspot_llamada", 25)
    evento = cliente_real.HubSpot(ambito=cliente_real.AMBITO_EVENTO)
    general = cliente_real.HubSpot()

    with pytest.raises(cliente_real.HubSpotTopeDiario):
        general.buscar_contacto_por_email("ada@acme.com")
    evento.buscar_contacto_por_email("ada@acme.com")
    assert ruta.call_count == 1

    db.execute("delete from agent_actions where action = 'hubspot_llamada'")
    gastar("hubspot_llamada_evento", 400)
    with pytest.raises(cliente_real.HubSpotTopeDiario) as tope:
        evento.buscar_contacto_por_email("ada@acme.com")
    assert tope.value.sin_enviar is True
    general.buscar_contacto_por_email("ada@acme.com")
    assert ruta.call_count == 2


@respx.mock
def test_the_shared_brakes_still_apply_to_the_events_client(env):  # noqa: F811
    from tests.test_hubspot import set_config

    evento = cliente_real.HubSpot(ambito=cliente_real.AMBITO_EVENTO)
    set_config("hubspot_activo", False)
    with pytest.raises(cliente_real.HubSpotPausado):
        evento.buscar_contacto_por_email("ada@acme.com")
    assert respx.calls.call_count == 0


@respx.mock
def test_creating_a_contact_or_a_company_is_one_call_and_never_an_update(env):  # noqa: F811
    crear_contacto = respx.post(CONTACTOS).mock(return_value=httpx.Response(201, json={"id": "77"}))
    crear_empresa = respx.post(EMPRESAS).mock(return_value=httpx.Response(201, json={"id": "500"}))
    buscar = respx.post(BUSCAR_CONTACTOS).mock(return_value=httpx.Response(200, json={}))
    buscar_empresas = respx.post(BUSCAR_EMPRESAS).mock(return_value=httpx.Response(200, json={}))
    cliente = cliente_real.HubSpot()

    assert cliente.crear_contacto(" Ada@Acme.com ", {"firstname": "Ada", "lastname": ""}) == "77"
    assert cliente.crear_empresa("https://www.Acme.com/x", {"name": "Acme"}) == "500"

    assert json.loads(crear_contacto.calls[0].request.content) == {
        "properties": {"firstname": "Ada", "email": "ada@acme.com"}
    }
    assert json.loads(crear_empresa.calls[0].request.content) == {
        "properties": {"name": "Acme", "domain": "acme.com"}
    }
    assert buscar.call_count == 0 and buscar_empresas.call_count == 0
    assert respx.calls.call_count == 2


@respx.mock
def test_a_contact_that_already_exists_is_a_definite_rejection(env):  # noqa: F811
    respx.post(CONTACTOS).mock(return_value=httpx.Response(409, json={"message": "exists"}))
    with pytest.raises(cliente_real.HubSpotError) as rechazo:
        cliente_real.HubSpot().crear_contacto("ada@acme.com")
    assert rechazo.value.status == 409
    assert hubspot_evento._no_se_creo(rechazo.value)


@respx.mock
def test_a_note_can_carry_its_real_time(env):  # noqa: F811
    ruta = respx.post(NOTAS).mock(return_value=httpx.Response(201, json={"id": "900"}))
    cliente_real.HubSpot().crear_nota("hola", contact_id="77", momento=APUNTADO)
    enviado = json.loads(ruta.calls[0].request.content)
    assert enviado["properties"]["hs_timestamp"] == APUNTADO.isoformat()


@respx.mock
@pytest.mark.parametrize(
    "respuesta", [httpx.Response(502, json={}), httpx.ReadTimeout("slow"), httpx.ReadError("cut")]
)
def test_a_note_is_not_resent_on_a_timeout_or_a_5xx_and_the_outcome_is_unknown(env, respuesta):  # noqa: F811
    ruta = respx.post(NOTAS).mock(
        **(
            {"return_value": respuesta}
            if isinstance(respuesta, httpx.Response)
            else {"side_effect": respuesta}
        )
    )
    with pytest.raises(cliente_real.HubSpotError) as error:
        cliente_real.HubSpot().crear_nota("hola", contact_id="77", reintentar=False)
    assert ruta.call_count == 1 and env["sleeps"] == []
    # No se sabe si la creó: quien llama no puede soltar la reserva.
    assert not hubspot_evento._no_se_creo(error.value)


@respx.mock
@pytest.mark.parametrize(
    "respuesta",
    [httpx.Response(400, json={}), httpx.Response(404, json={}), httpx.ConnectError("down")],
)
def test_a_note_rejected_or_never_sent_is_known_not_to_exist(env, respuesta):  # noqa: F811
    respx.post(NOTAS).mock(
        **(
            {"return_value": respuesta}
            if isinstance(respuesta, httpx.Response)
            else {"side_effect": respuesta}
        )
    )
    with pytest.raises(cliente_real.HubSpotError) as error:
        cliente_real.HubSpot().crear_nota("hola", contact_id="77", reintentar=False)
    assert hubspot_evento._no_se_creo(error.value)


@respx.mock
def test_a_note_created_without_an_id_in_the_answer_is_an_unknown_outcome(env):  # noqa: F811
    respx.post(NOTAS).mock(return_value=httpx.Response(201, json={}))
    with pytest.raises(cliente_real.HubSpotError) as error:
        cliente_real.HubSpot().crear_nota("hola", contact_id="77", reintentar=False)
    assert not hubspot_evento._no_se_creo(error.value)


@respx.mock
def test_a_bad_note_is_refused_before_any_request(env):  # noqa: F811
    for kwargs in ({"contact_id": "77/../x"}, {}):
        with pytest.raises(cliente_real.HubSpotError) as error:
            cliente_real.HubSpot().crear_nota("hola", **kwargs)
        assert error.value.sin_enviar is True
    assert respx.calls.call_count == 0


@respx.mock
def test_a_client_that_does_not_retry_gives_up_on_the_first_429(env):  # noqa: F811
    ruta = respx.post(BUSCAR_CONTACTOS).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "30"}, json={})
    )
    cliente = cliente_real.HubSpot(ambito=cliente_real.AMBITO_EVENTO, reintentar=False)
    with pytest.raises(cliente_real.HubSpotRateLimit) as limite:
        cliente.buscar_contacto_por_email("ada@acme.com")
    assert ruta.call_count == 1 and env["sleeps"] == []
    assert hubspot_evento._es_parada(limite.value)


@respx.mock
def test_end_to_end_with_the_real_client_and_its_own_budget(env, monkeypatch):  # noqa: F811
    """El módulo con el cliente de verdad (HubSpot simulado con respx): las llamadas
    cuentan en el cupo de eventos y el general sigue entero."""
    config("hubspot_origen_listo", True)
    monkeypatch.setattr(hubspot_evento, "_origen_listo", None)
    respx.post(BUSCAR_CONTACTOS).mock(return_value=httpx.Response(200, json={"results": []}))
    crear = respx.post(CONTACTOS).mock(return_value=httpx.Response(201, json={"id": "77"}))
    notas = respx.post(NOTAS).mock(return_value=httpx.Response(201, json={"id": "900"}))
    lista = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Cap Cana', 'C0RETIRO') "
        "returning id"
    )["id"]
    persona()
    asistente(lista)
    nota(lista, "one")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert crear.call_count == 1 and notas.call_count == 1
    enviado = json.loads(notas.calls[0].request.content)["properties"]["hs_timestamp"]
    assert datetime.fromisoformat(enviado) == APUNTADO
    assert fila()["hubspot_contact_id"] == "77"
    assert notas_guardadas()[0]["hubspot_note_id"] == "900"
    assert len(actions("hubspot_llamada_evento")) == 3 and actions("hubspot_llamada") == []

    # Con el cupo de eventos a cero, la pasada se salta sin tocar a nadie.
    config("hubspot_evento_por_dia", 0)
    nota(lista, "two")
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert notas.call_count == 1 and fila()["hubspot_error"] is None


# --- en el bucle -------------------------------------------------------------


def test_the_loop_runs_it_on_every_cycle(wiring, monkeypatch):  # noqa: F811
    pasadas = []
    monkeypatch.setattr(
        loop.hubspot_evento, "sincronizar_pendientes", lambda: pasadas.append(1) or 0
    )
    run(FakeClock(), max_cycles=4)
    assert len(pasadas) == 4


def test_a_failure_there_does_not_stop_the_loop(wiring, monkeypatch):  # noqa: F811
    def boom():
        raise RuntimeError("hubspot exploded")

    monkeypatch.setattr(loop.hubspot_evento, "sincronizar_pendientes", boom)
    assert run(FakeClock(), max_cycles=2) == 2
    assert wiring["alerts"] == []
