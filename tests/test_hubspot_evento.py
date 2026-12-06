"""Las notas de un evento, directas a HubSpot (0050): un contacto por persona con la
que se habló, cada nota una sola vez, y nunca un correo inventado."""

import json

import psycopg
import pytest

from handoff_agent import db
from handoff_agent.crm import hubspot_evento
from handoff_agent.ingest import loop
from handoff_agent.tools import hubspot as cliente_real
from handoff_agent.tools import prospects
from tests.test_hubspot_sync import DOSSIER_OK
from tests.test_loop import FakeClock, run, wiring  # noqa: F401 - `wiring` es un fixture
from tests.test_panel_rls import ALLOWED, as_user

ANTHONY = "anthony@yourhandoff.com"


class FakeHubSpot:
    """El cliente de `tools/hubspot.py`, reducido a lo que este módulo llama. No
    tiene ningún método que borre: si el módulo intentara borrar algo, fallaría."""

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
        # nombre del método -> excepción que lanza
        self.fallos: dict[str, Exception] = {}
        # A partir de qué nota (contando desde 1) falla `crear_nota`.
        self.falla_desde_nota: int | None = None

    def _toca(self, nombre: str) -> None:
        self.llamadas.append(nombre)
        if nombre in self.fallos:
            raise self.fallos[nombre]

    def asegurar_propiedades(self):
        self._toca("asegurar_propiedades")
        self.esquema += 1
        return {"creadas": [], "existentes": [], "source": self.source}

    def buscar_contacto_por_email(self, email):
        self._toca("buscar_contacto_por_email")
        return self.contactos.get(email)

    def crear_o_actualizar_contacto(self, email, propiedades=None):
        self._toca("crear_o_actualizar_contacto")
        self.contactos_creados.append((email, propiedades))
        self.contactos[email] = f"10{len(self.contactos_creados)}"
        return self.contactos[email]

    def buscar_empresa_por_dominio(self, dominio):
        self._toca("buscar_empresa_por_dominio")
        return self.empresas.get(dominio)

    def crear_o_actualizar_empresa(self, dominio, propiedades=None):
        self._toca("crear_o_actualizar_empresa")
        self.empresas_creadas.append((dominio, propiedades))
        self.empresas[dominio] = f"20{len(self.empresas_creadas)}"
        return self.empresas[dominio]

    def asociar_contacto_con_empresa(self, contact_id, company_id):
        self._toca("asociar_contacto_con_empresa")
        self.asociaciones.append((contact_id, company_id))

    def crear_nota(self, texto, contact_id=None, company_id=None):
        self._toca("crear_nota")
        if self.falla_desde_nota is not None and len(self.notas) + 1 >= self.falla_desde_nota:
            raise cliente_real.HubSpotError("HubSpot respondió HTTP 502 en /crm/v3/objects/notes")
        self.notas.append({"texto": texto, "contact_id": contact_id, "company_id": company_id})
        return f"30{len(self.notas)}"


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


def asistente(lista, uid="UADA", nombre="Ada Ruiz", hablado=True, minutos=0):
    db.execute(
        "insert into lista_asistentes (lista_id, slack_user_id, nombre, hablado_at, hablado_por) "
        "values (%s, %s, %s, case when %s then timestamptz '2026-12-05 15:00+00' "
        "+ make_interval(mins => %s) end, case when %s then %s end)",
        (lista, uid, nombre, hablado, minutos, hablado, ANTHONY),
    )


def nota(lista, texto, uid="UADA", autor=ANTHONY):
    return db.fetch_one(
        "insert into lista_notas (lista_id, slack_user_id, texto, autor, created_at) "
        "values (%s, %s, %s, %s, timestamptz '2026-12-05 16:30+00' "
        "+ (select count(*) from lista_notas) * interval '1 minute') returning id",
        (lista, uid, texto, autor),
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
            "texto": f"Cap Cana retreat — note by {ANTHONY}, Dec 5, 2026:<br>"
            "Hiring two SDRs in January.<br>Call her after the retreat",
            "contact_id": "101",
            "company_id": None,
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
    assert [n["texto"].split("<br>")[1] for n in hubspot.notas] == ["first", "second"]
    assert "note by david@yourhandoff.com" in hubspot.notas[1]["texto"]
    assert hubspot.notas[1]["contact_id"] == "101"
    assert [n["hubspot_note_id"] for n in notas_guardadas()] == ["301", "302"]


def test_talked_with_no_note_still_becomes_a_contact_with_a_met_note(hubspot, lista):
    persona()
    asistente(lista)

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert len(hubspot.contactos_creados) == 1
    assert [n["texto"] for n in hubspot.notas] == [
        (
            "Cap Cana retreat — met in person on Dec 5, 2026 "
            f"(marked as talked by {ANTHONY}). No note was taken."
        )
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
    assert hubspot.notas[0]["texto"].endswith(
        "<br>budget &lt;$5k&gt; &amp; wants &lt;b&gt;speed&lt;/b&gt;"
    )


def test_someone_not_marked_as_talked_never_reaches_hubspot(hubspot, lista):
    persona()
    asistente(lista, hablado=False)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    assert fila()["hubspot_estado"] is None


def test_a_contact_the_team_already_has_is_used_and_not_modified(hubspot, lista):
    """Puede ser un cliente con su nombre y su `source` puestos por el equipo."""
    hubspot.contactos["ada@acme.com"] = "777"
    persona()
    asistente(lista)
    nota(lista, "said hi")

    assert hubspot_evento.sincronizar_pendientes() == 1

    assert hubspot.contactos_creados == []
    assert hubspot.esquema == 0  # ni se miró su esquema: no había nada que crear
    assert hubspot.notas[0]["contact_id"] == "777"
    assert fila()["hubspot_contact_id"] == "777"


def test_a_new_contact_goes_without_source_if_their_portal_has_no_such_property(hubspot, lista):
    hubspot.source = "no existe en su portal"
    persona()
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert "source" not in hubspot.contactos_creados[0][1]


def test_the_schema_is_checked_once_per_process_not_once_per_person(hubspot, lista):
    for uid in ("U1", "U2"):
        persona(uid, email=f"{uid.lower()}@acme.com")
        asistente(lista, uid)
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert hubspot.esquema == 1


def test_the_name_falls_back_to_the_slack_profile_name(hubspot, lista):
    persona(nombre=None)
    asistente(lista, nombre="Ada R. Ruiz")
    hubspot_evento.sincronizar_pendientes()
    propiedades = hubspot.contactos_creados[0][1]
    assert (propiedades["firstname"], propiedades["lastname"]) == ("Ada", "R. Ruiz")


# --- nunca se inventa un correo ----------------------------------------------


def test_without_a_dossier_or_a_profile_there_is_no_email_and_no_contact(hubspot, lista):
    asistente(lista)  # ni siquiera tiene ficha en `prospects`
    nota(lista, "great chat")

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert hubspot.llamadas == []
    a = fila()
    assert a["hubspot_estado"] == "sin_email" and a["hubspot_contact_id"] is None
    assert notas_guardadas()[0]["hubspot_at"] is None


def test_a_profile_without_an_email_is_recorded_and_no_contact_is_created(hubspot, lista):
    persona(email=None)
    asistente(lista)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    assert fila()["hubspot_estado"] == "sin_email"


@pytest.mark.parametrize("email", ["ada@gmail.com", "ada@yahoo.com"])
def test_a_personal_address_never_creates_a_contact(hubspot, lista, email):
    """La misma regla que la sincronización general (0035)."""
    persona(email=email)
    asistente(lista)
    nota(lista, "great chat")
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == []
    assert fila()["hubspot_estado"] == "correo_personal"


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


# --- la empresa, solo cuando se sabe cuál es ---------------------------------


def test_a_confirmed_company_is_created_and_associated(hubspot, lista):
    persona(dossier=DOSSIER_OK)
    asistente(lista)

    hubspot_evento.sincronizar_pendientes()

    assert hubspot.empresas_creadas == [("acme.com", {"name": "Acme"})]
    assert hubspot.asociaciones == [("101", "201")]
    assert fila()["hubspot_company_id"] == "201"
    # La nota cuelga del contacto, que es a quien hay que llamar.
    assert hubspot.notas[0]["contact_id"] == "101"


def test_a_company_the_team_already_has_is_associated_and_not_modified(hubspot, lista):
    hubspot.empresas["acme.com"] = "888"
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    hubspot_evento.sincronizar_pendientes()
    assert hubspot.empresas_creadas == []
    assert hubspot.asociaciones == [("101", "888")]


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


# --- interruptores, pausas y topes -------------------------------------------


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


def test_the_events_switch_is_born_on_and_the_main_one_still_rules(conn):
    assert db.fetch_one("select value from config where key = 'hubspot_evento_activo'")["value"]
    assert db.fetch_one("select value from config where key = 'hubspot_activo'")["value"] is False


@pytest.mark.parametrize(
    ("parada", "texto"),
    [
        (cliente_real.HubSpotPausado("apagado"), "HubSpot sync is turned off in Settings"),
        (
            cliente_real.HubSpotTopeDiario("25 llamadas"),
            "Daily HubSpot call limit reached; it continues tomorrow",
        ),
        (cliente_real.HubSpotNoConfigurado("sin llave"), "No HubSpot key in Settings"),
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
    # Encendido otra vez, entra en la vuelta siguiente sin esperar.
    hubspot.fallos.clear()
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert fila("U1")["hubspot_error"] is None


def test_the_real_client_daily_cap_stops_it_before_any_request(conn, restore_config, monkeypatch):
    """Con el cliente de verdad: el tope diario corta antes de llamar a HubSpot."""
    config("hubspot_activo", True)
    config("hubspot_por_dia", 0)
    peticiones = []
    monkeypatch.setattr(cliente_real, "_cliente", lambda token: peticiones.append(token))
    monkeypatch.setattr(
        hubspot_evento, "_cliente", lambda: cliente_real.HubSpot(token="no-es-una-llave")
    )
    lista = db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Cap Cana', 'C0RETIRO') "
        "returning id"
    )["id"]
    persona()
    asistente(lista)

    assert hubspot_evento.sincronizar_pendientes() == 0

    assert peticiones == []
    a = fila()
    assert a["hubspot_estado"] is None and a["hubspot_intentos"] == 0
    assert a["hubspot_error"] == "Daily HubSpot call limit reached; it continues tomorrow"


def test_a_pass_touches_only_a_few_people(hubspot, lista):
    for i in range(5):
        persona(f"U{i}", email=f"u{i}@acme.com")
        asistente(lista, f"U{i}", minutos=i)

    assert hubspot_evento.sincronizar_pendientes() == hubspot_evento.PERSONAS_POR_PASADA == 3
    # En el orden en que se habló con ellos.
    assert [email for email, _ in hubspot.contactos_creados] == [f"u{i}@acme.com" for i in range(3)]
    assert hubspot_evento.sincronizar_pendientes() == 2
    assert len(hubspot.contactos_creados) == 5


# --- cuando HubSpot falla a medias -------------------------------------------


def test_a_failure_midway_keeps_what_was_done_and_never_repeats_a_note(hubspot, lista):
    persona(dossier=DOSSIER_OK)
    asistente(lista)
    nota(lista, "one")
    nota(lista, "two")
    nota(lista, "three")
    hubspot.falla_desde_nota = 2

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "error" and a["hubspot_intentos"] == 1
    assert a["hubspot_error"] == "Couldn't write the note (HTTP 502); retrying automatically"
    # Lo hecho se queda: contacto, empresa y la primera nota.
    assert a["hubspot_contact_id"] == "101" and a["hubspot_company_id"] == "201"
    guardadas = notas_guardadas()
    assert [n["hubspot_note_id"] for n in guardadas] == ["301", None, None]
    # La nota que falló queda libre para el reintento, no reservada para siempre.
    assert guardadas[1]["hubspot_at"] is None

    # No se insiste enseguida: una persona que falla no gasta el tope del día.
    hubspot.falla_desde_nota = None
    antes = len(hubspot.llamadas)
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert len(hubspot.llamadas) == antes

    pasar_tiempo(hubspot_evento.MINUTOS_REINTENTO + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1

    # Solo las dos que faltaban: ni otro contacto, ni otra empresa, ni "one" otra vez.
    assert hubspot.llamadas[antes:] == ["crear_nota", "crear_nota"]
    assert [n["texto"].split("<br>")[1] for n in hubspot.notas] == ["one", "two", "three"]
    a = fila()
    assert a["hubspot_estado"] == "sincronizada" and a["hubspot_intentos"] == 0
    assert a["hubspot_error"] is None


def test_a_failure_creating_the_contact_is_recorded_and_retried_later(hubspot, lista):
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot.fallos["crear_o_actualizar_contacto"] = cliente_real.HubSpotError(
        "HubSpot respondió HTTP 400 en /crm/v3/objects/contacts"
    )

    assert hubspot_evento.sincronizar_pendientes() == 0

    a = fila()
    assert a["hubspot_estado"] == "error" and a["hubspot_contact_id"] is None
    assert a["hubspot_error"] == "Couldn't create the contact (HTTP 400); retrying automatically"
    assert hubspot.notas == []
    accion = db.fetch_one(
        "select payload from agent_actions where action = 'hubspot_evento_fallida'"
    )
    assert "HTTP 400" in accion["payload"]["motivo"]

    hubspot.fallos.clear()
    pasar_tiempo(hubspot_evento.MINUTOS_REINTENTO + 1)
    assert hubspot_evento.sincronizar_pendientes() == 1
    assert len(hubspot.notas) == 1


def test_the_wait_between_retries_grows_with_each_failure(hubspot, lista):
    persona()
    asistente(lista)
    hubspot.fallos["buscar_contacto_por_email"] = cliente_real.HubSpotError("HTTP 500")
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
    hubspot.fallos["buscar_contacto_por_email"] = cliente_real.HubSpotError("HTTP 500")
    assert hubspot_evento.sincronizar_pendientes() == 0
    assert hubspot.llamadas == ["buscar_contacto_por_email"]
    assert fila("U2")["hubspot_estado"] is None


def test_a_note_another_worker_already_took_is_not_written_again(hubspot, lista):
    persona()
    asistente(lista)
    tomada = nota(lista, "taken")
    nota(lista, "free")
    db.execute("update lista_notas set hubspot_at = now() where id = %s", (tomada,))

    hubspot_evento.sincronizar_pendientes()

    assert [n["texto"].split("<br>")[1] for n in hubspot.notas] == ["free"]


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
    assert hubspot.notas[0]["texto"].endswith("<br>needs two closers")


# --- lo que ve y lo que no puede tocar el panel ------------------------------


def test_the_panel_reads_the_status_and_cannot_write_it(hubspot, lista):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    persona()
    asistente(lista)
    nota(lista, "one")
    hubspot_evento.sincronizar_pendientes()

    leido = as_user(
        ALLOWED,
        "select slack_user_id, hubspot_estado, hubspot_at, hubspot_error, hubspot_contact_id "
        "from lista_asistentes",
    )
    assert leido[0]["hubspot_estado"] == "sincronizada"
    assert as_user(ALLOWED, "select hubspot_note_id from lista_notas")[0]["hubspot_note_id"]
    for sql in (
        "update lista_asistentes set hubspot_estado = null",
        "update lista_notas set hubspot_at = null",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(ALLOWED, sql)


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
