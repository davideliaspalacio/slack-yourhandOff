"""Las listas de evento (0042): el padrón de un canal, investigado sin hacer ruido."""

import json

import psycopg
import pytest

from handoff_agent import db
from handoff_agent.delivery import deliver
from handoff_agent.ingest import lista_evento, queue
from handoff_agent.ingest import research_runner as runner
from handoff_agent.slack_client import SlackAuthFailed
from handoff_agent.tools import prospects
from tests.slack_fakes import FakeReader
from tests.test_card import DOSSIER
from tests.test_panel_rls import ALLOWED, STRANGER, as_user
from tests.test_research_runner import stub_research

CANAL = "C0RETIRO"


@pytest.fixture
def lista(conn):
    return db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id) values ('Cap Cana', %s) returning id",
        (CANAL,),
    )["id"]


@pytest.fixture
def reader():
    fake = FakeReader(owner="UOWNER")
    fake.channel_members[CANAL] = {"UADA", "UBEN", "UBOT", "UOWNER"}
    fake.add_profile("UADA", "Ada Ruiz", title="CEO @ Acme")
    fake.add_profile("UBEN", "Ben Soto", title="Founder, Beta")
    fake.add_profile("UBOT", "Bot", is_bot=True)
    fake.add_profile("UOWNER", "Anthony")
    return fake


def con_dossier(uid, nombre, puntuacion=3, vacantes=None, deslocalizables=()):
    persona = prospects.upsert_prospect(uid, full_name=nombre)
    contenido = {
        **DOSSIER,
        "encaje_handoff": {"puntuacion": puntuacion, "evidencia": "equipo_relevante", "razon": "r"},
        "contratacion": {
            "vacantes_abiertas": vacantes,
            "roles": [],
            "roles_deslocalizables": list(deslocalizables),
            "fuentes": [],
        },
    }
    prospects.save_dossier(
        persona["id"], contenido, [{"url": "https://acme.com", "kind": "home", "title": "Acme"}]
    )
    return persona


def asistentes():
    filas = db.fetch_all("select * from lista_asistentes order by slack_user_id")
    return {f["slack_user_id"]: f for f in filas}


def trabajos():
    return db.fetch_all("select slack_user_id, reason, status from research_jobs order by 1")


# --- la sincronización ---


def test_without_lists_nothing_is_read(conn, reader):
    resultado = lista_evento.sincronizar(reader)
    assert resultado.listas == 0
    assert reader.member_calls == []


def test_the_roster_becomes_the_list_with_names_and_titles(lista, reader):
    resultado = lista_evento.sincronizar(reader)
    assert (resultado.nuevos, resultado.perfiles) == (4, 4)
    filas = asistentes()
    assert (filas["UADA"]["nombre"], filas["UADA"]["cargo"]) == ("Ada Ruiz", "CEO @ Acme")
    assert filas["UADA"]["excluido"] is False


def test_the_profile_photo_is_kept_and_a_strange_address_is_not(lista, reader):
    reader.add_profile("UADA", "Ada Ruiz", image="https://avatars.slack-edge.com/ada_192.jpg")
    reader.add_profile("UBEN", "Ben Soto", image="javascript:alert(1)")
    lista_evento.sincronizar(reader)
    filas = asistentes()
    assert filas["UADA"]["foto_url"] == "https://avatars.slack-edge.com/ada_192.jpg"
    assert filas["UBEN"]["foto_url"] is None


def test_a_list_from_before_the_photos_gets_them_on_the_next_pass(lista, reader):
    lista_evento.sincronizar(reader)
    db.execute("update lista_asistentes set perfil_at = null, foto_url = null")
    reader.add_profile("UADA", "Ada Ruiz", image="https://avatars.slack-edge.com/ada_192.jpg")
    assert lista_evento.sincronizar(reader).perfiles == 4
    assert asistentes()["UADA"]["foto_url"] == "https://avatars.slack-edge.com/ada_192.jpg"
    assert lista_evento.sincronizar(reader).perfiles == 0


def test_bots_and_the_reader_account_are_kept_out(lista, reader):
    lista_evento.sincronizar(reader)
    filas = asistentes()
    assert filas["UBOT"]["excluido"] is True
    assert filas["UOWNER"]["excluido"] is True
    visibles = db.fetch_all("select slack_user_id from lista_asistentes_vista order by 1")
    assert [f["slack_user_id"] for f in visibles] == ["UADA", "UBEN"]


def test_only_people_without_a_dossier_are_queued_and_only_once(lista, reader):
    con_dossier("UADA", "Ada Ruiz")
    assert lista_evento.sincronizar(reader).encolados == 1
    assert trabajos() == [{"slack_user_id": "UBEN", "reason": "evento", "status": "pendiente"}]
    # Termina (aunque sea sin dossier) y la pasada siguiente no la vuelve a pagar.
    db.execute("update research_jobs set status = 'fallido'")
    assert lista_evento.sincronizar(reader).encolados == 0
    assert len(trabajos()) == 1


def test_someone_already_in_the_queue_is_not_queued_twice(lista, reader):
    queue.enqueue("UBEN", "mensaje")
    lista_evento.sincronizar(reader)
    assert [t for t in trabajos() if t["slack_user_id"] == "UBEN"] == [
        {"slack_user_id": "UBEN", "reason": "mensaje", "status": "pendiente"}
    ]


def test_the_roster_is_not_read_again_before_its_time(lista, reader):
    lista_evento.sincronizar(reader)
    lista_evento.sincronizar(reader)
    assert reader.member_calls == [CANAL]


def test_someone_who_leaves_drops_off_but_keeps_their_notes(lista, reader):
    lista_evento.sincronizar(reader)
    db.execute(
        "insert into lista_notas (lista_id, slack_user_id, texto) values (%s, 'UBEN', 'hiring')",
        (lista,),
    )
    reader.channel_members[CANAL].discard("UBEN")
    db.execute("update listas_evento set sincronizada_at = now() - interval '1 hour'")
    lista_evento.sincronizar(reader)
    assert asistentes()["UBEN"]["en_canal"] is False
    assert db.fetch_one("select count(*) as n from lista_notas")["n"] == 1
    assert db.fetch_all("select slack_user_id from lista_asistentes_vista") == [
        {"slack_user_id": "UADA"}
    ]


def test_an_empty_roster_does_not_empty_the_list(lista, reader):
    lista_evento.sincronizar(reader)
    reader.channel_members[CANAL] = set()
    db.execute("update listas_evento set sincronizada_at = now() - interval '1 hour'")
    resultado = lista_evento.sincronizar(reader)
    assert resultado.errores
    assert all(f["en_canal"] for f in asistentes().values())
    assert db.fetch_one("select error from listas_evento")["error"]


def test_profiles_are_read_in_batches(lista, reader, monkeypatch):
    monkeypatch.setattr(lista_evento, "MAX_PERFILES_POR_PASADA", 1)
    assert lista_evento.sincronizar(reader).perfiles == 1
    assert lista_evento.sincronizar(reader).perfiles == 1


def test_an_expired_credential_propagates(lista, reader):
    reader.auth_error = SlackAuthFailed("invalid_auth")
    with pytest.raises(SlackAuthFailed):
        lista_evento.sincronizar(reader)


# --- clientes y gente con la que ya se habló (0044) ---


class FakeHubSpot:
    def __init__(self, clientes=(), con_deal=(), oportunidades=(), contactos=(), error=None):
        self.contactos = list(contactos)
        self.respuestas = {
            ("lifecyclestage", "customer"): list(clientes),
            ("num_associated_deals", "0"): list(con_deal),
            ("lifecyclestage", "opportunity"): list(oportunidades),
        }
        self.error = error
        self.llamadas = 0

    def empresas_donde(self, propiedad, operador, valor, maximo=1000):
        self.llamadas += 1
        if self.error:
            raise self.error
        return self.respuestas[(propiedad, valor)]

    def contactos_con_deal(self, maximo=1000):
        if self.error:
            raise self.error
        return self.contactos


def empresa(nombre, dominio=""):
    return {"nombre": nombre, "dominio": dominio}


def crm_de(uid):
    fila = db.fetch_one(
        "select tipo, crm, crm_empresa, puntos from lista_asistentes_vista "
        "where slack_user_id = %s",
        (uid,),
    )
    return fila["tipo"], fila["crm"], fila["crm_empresa"]


def test_a_client_is_found_by_domain_and_leaves_the_ranking(lista, reader):
    persona = con_dossier("UADA", "Ada Ruiz", puntuacion=3, vacantes=2)
    db.execute(
        "update prospects set company_name = 'Integrated GTM Solutions', "
        "company_domain = 'https://www.igtms.com/' where id = %s",
        (persona["id"],),
    )
    lista_evento.sincronizar(reader)
    hub = FakeHubSpot(clientes=[empresa("Integrated Go-To-Market Solutions", "igtms.com")])
    assert lista_evento.cruzar_crm(hub) == 1
    assert crm_de("UADA") == ("cliente", "cliente", "Integrated Go-To-Market Solutions")
    fila = db.fetch_one("select puntos from lista_asistentes_vista where slack_user_id = 'UADA'")
    assert fila["puntos"] == 0


def test_a_company_with_a_deal_is_known_but_stays_a_prospect(lista, reader):
    persona = con_dossier("UBEN", "Ben Soto", puntuacion=2)
    db.execute("update prospects set company_name = 'Apt 122' where id = %s", (persona["id"],))
    lista_evento.sincronizar(reader)
    hub = FakeHubSpot(con_deal=[empresa("APT-122", "apt-122.com")])
    lista_evento.cruzar_crm(hub)
    assert crm_de("UBEN") == ("prospecto", "conocido", "APT-122")


def test_a_client_wins_over_a_deal_and_the_rest_is_left_alone(lista, reader):
    persona = con_dossier("UADA", "Ada Ruiz")
    db.execute("update prospects set company_domain = 'acme.com' where id = %s", (persona["id"],))
    lista_evento.sincronizar(reader)
    acme = empresa("Acme", "acme.com")
    lista_evento.cruzar_crm(FakeHubSpot(clientes=[acme], con_deal=[acme], oportunidades=[acme]))
    assert crm_de("UADA")[:2] == ("cliente", "cliente")
    assert crm_de("UBEN") == ("prospecto", None, None)


def contacto(nombre, empresa="", etapa="opportunity"):
    return {"nombre": nombre, "empresa": empresa, "etapa": etapa}


def test_a_person_with_a_deal_is_known_even_when_their_company_does_not_match(lista, reader):
    lista_evento.sincronizar(reader)
    nombre = asistentes()["UBEN"]["nombre"]
    hub = FakeHubSpot(contactos=[contacto(nombre.upper(), "The Spa at West Ashley")])
    assert lista_evento.cruzar_crm(hub) == 1
    assert crm_de("UBEN") == ("prospecto", "conocido", "The Spa at West Ashley")
    assert crm_de("UADA") == ("prospecto", None, None)


def test_a_customer_contact_makes_the_person_a_client_and_shows_their_name(lista, reader):
    lista_evento.sincronizar(reader)
    nombre = asistentes()["UBEN"]["nombre"]
    hub = FakeHubSpot(contactos=[contacto(nombre), contacto(nombre, etapa="customer")])
    lista_evento.cruzar_crm(hub)
    assert crm_de("UBEN") == ("cliente", "cliente", nombre)


def test_a_first_name_alone_never_matches_a_contact(lista, reader):
    lista_evento.sincronizar(reader)
    db.execute("update lista_asistentes set nombre = 'Ben' where slack_user_id = 'UBEN'")
    lista_evento.cruzar_crm(FakeHubSpot(contactos=[contacto("Ben"), contacto("Ben Other")]))
    assert crm_de("UBEN") == ("prospecto", None, None)


def test_the_company_match_wins_over_the_person_match(lista, reader):
    persona = con_dossier("UADA", "Ada Ruiz")
    db.execute("update prospects set company_domain = 'acme.com' where id = %s", (persona["id"],))
    lista_evento.sincronizar(reader)
    nombre = asistentes()["UADA"]["nombre"]
    hub = FakeHubSpot(con_deal=[empresa("Acme", "acme.com")], contactos=[contacto(nombre, "Otra")])
    lista_evento.cruzar_crm(hub)
    assert crm_de("UADA") == ("prospecto", "conocido", "Acme")


def test_the_crm_is_not_asked_again_before_its_time(lista, reader):
    lista_evento.sincronizar(reader)
    hub = FakeHubSpot()
    lista_evento.cruzar_crm(hub)
    lista_evento.cruzar_crm(hub)
    assert hub.llamadas == 3


def test_a_crm_failure_keeps_what_was_marked_and_waits(lista, reader):
    lista_evento.sincronizar(reader)
    db.execute("update lista_asistentes set crm = 'cliente' where slack_user_id = 'UADA'")
    roto = FakeHubSpot(error=lista_evento.hubspot.HubSpotPausado("apagado"))
    assert lista_evento.cruzar_crm(roto) == 0
    assert lista_evento.cruzar_crm(roto) == 0
    assert roto.llamadas == 1
    assert asistentes()["UADA"]["crm"] == "cliente"


def test_a_manual_mark_can_say_client(panel):
    as_user(ALLOWED, "select panel_lista_marca(%s, 'UADA', 'cliente')", (panel,))
    assert tipo_y_puntos("UADA")[0] == "cliente"


# --- tamaño de la empresa y enlaces a las vacantes (0045) ---


def con_contenido(uid, cambios):
    persona = con_dossier(uid, "Ada Ruiz")
    db.execute(
        "update dossiers set content = content || %s::jsonb where prospect_id = %s",
        (json.dumps(cambios), persona["id"]),
    )


def tamano(uid):
    fila = db.fetch_one(
        "select empleados, empleados_fuente, empleados_fecha from lista_asistentes_vista "
        "where slack_user_id = %s",
        (uid,),
    )
    return fila["empleados"], fila["empleados_fuente"], fila["empleados_fecha"]


def test_the_linkedin_headcount_wins_and_says_where_it_comes_from(lista, reader):
    con_contenido(
        "UADA",
        {
            "empresa": {"empleados_aprox": 5},
            "datos_proveedor": {
                "empleados_linkedin": 31,
                "consultado": "2026-11-19",
                "rango_empleados": {"min": 2, "max": 10},
                "ingresos_anuales_usd": 29837000,
            },
        },
    )
    lista_evento.sincronizar(reader)
    assert tamano("UADA") == (31, "linkedin", "2026-11-19")


def test_the_last_month_of_the_series_is_the_next_best(lista, reader):
    con_contenido(
        "UADA",
        {
            "datos_proveedor": {
                "consultado": "2026-10-20",
                "evolucion_mensual": [
                    {"mes": "2026-09", "empleados": 27},
                    {"mes": "2026-10", "empleados": 30},
                ],
            }
        },
    )
    lista_evento.sincronizar(reader)
    assert tamano("UADA") == (30, "linkedin", "2026-10-20")


def test_the_researched_number_is_used_and_labelled_as_such(lista, reader):
    con_contenido("UADA", {"empresa": {"empleados_aprox": 12}})
    lista_evento.sincronizar(reader)
    empleados, fuente, fecha = tamano("UADA")
    assert (empleados, fuente) == (12, "research")
    assert fecha is not None


def test_no_number_means_no_size_not_a_guess(lista, reader):
    con_contenido(
        "UADA",
        {
            "empresa": {"empleados_aprox": "about fifty"},
            "datos_proveedor": {
                "empleados_linkedin": "many",
                "rango_empleados": {"min": 11, "max": 50},
                "evolucion_mensual": "x",
            },
        },
    )
    lista_evento.sincronizar(reader)
    assert tamano("UADA") == (None, None, None)
    assert tamano("UBEN") == (None, None, None)


def test_the_job_postings_come_with_the_list(lista, reader):
    con_contenido(
        "UADA",
        {"contratacion": {"vacantes_abiertas": 1, "fuentes": ["https://indeed.com/viewjob?jk=1"]}},
    )
    con_contenido("UBEN", {"contratacion": {"fuentes": "nope"}})
    lista_evento.sincronizar(reader)
    filas = db.fetch_all(
        "select slack_user_id, vacantes_enlaces from lista_asistentes_vista order by 1"
    )
    assert [f["vacantes_enlaces"] for f in filas] == [["https://indeed.com/viewjob?jk=1"], []]


# --- vacantes comprobadas (0046) ---


def oferta(titulo, url, site="indeed"):
    return lista_evento.jobs.JobPosting(titulo, "Acme", "Remote", url, site)


@pytest.fixture
def boards(monkeypatch):
    """Los boards y las páginas, sin red. Cada test dice qué contestan."""
    estado = {"ofertas": [], "errores": [], "linkedin": {}, "paginas": {}, "buscadas": []}

    def actuales(company, limit=10):
        estado["buscadas"].append(company)
        return lista_evento.jobs.OfertasCuenta(list(estado["ofertas"]), list(estado["errores"]))

    def pagina(url, max_chars=0, prospect_id=None):
        if url not in estado["paginas"]:
            raise lista_evento.web.PageUnavailable(url)
        return lista_evento.web.PageContent(url, url, "t", estado["paginas"][url])

    monkeypatch.setattr(lista_evento.jobs, "ofertas_actuales", actuales)
    monkeypatch.setattr(
        lista_evento.jobs, "linkedin_abierta", lambda job_id: estado["linkedin"].get(job_id)
    )
    monkeypatch.setattr(lista_evento.web, "leer_sitio", pagina)
    return estado


def contratando(uid, roles, enlaces, latam=(), empresa="Acme"):
    persona = con_dossier(uid, "Ada Ruiz", puntuacion=1)
    db.execute("update prospects set company_name = %s where id = %s", (empresa, persona["id"]))
    db.execute(
        "update dossiers set content = content || %s::jsonb where prospect_id = %s",
        (
            json.dumps(
                {
                    "contratacion": {
                        "vacantes_abiertas": len(roles),
                        "roles": list(roles),
                        "roles_deslocalizables": list(latam),
                        "fuentes": list(enlaces),
                    }
                }
            ),
            persona["id"],
        ),
    )


def vacantes(uid):
    fila = db.fetch_one(
        "select vacantes_estado, vacantes_ok, puntos from lista_asistentes_vista "
        "where slack_user_id = %s",
        (uid,),
    )
    return fila["vacantes_estado"], fila["vacantes_ok"], fila["puntos"]


def test_before_the_check_the_dossier_still_counts(lista, reader, boards):
    contratando("UADA", ["SDR"], ["https://indeed.com/viewjob?jk=aaaaaaaa1"], latam=["SDR"])
    lista_evento.sincronizar(reader)
    assert vacantes("UADA") == (None, [], 40)


def test_a_role_still_listed_today_is_confirmed_open(lista, reader, boards):
    url = "https://www.indeed.com/viewjob?jk=aaaaaaaa1"
    contratando("UADA", ["Editorial Coordinator"], [url], latam=["Editorial Coordinator"])
    boards["ofertas"] = [oferta("Editorial Coordinator", url)]
    lista_evento.sincronizar(reader)
    assert lista_evento.comprobar_vacantes() == 1
    estado, abiertas, puntos = vacantes("UADA")
    assert (estado, puntos) == ("abiertas", 40)
    assert abiertas == [
        {"titulo": "Editorial Coordinator", "url": url, "sitio": "indeed.com", "latam": True}
    ]
    assert boards["buscadas"] == ["Acme"]


def test_a_role_that_is_gone_is_closed_and_stops_counting(lista, reader, boards):
    contratando(
        "UADA",
        ["Growth Marketer"],
        ["https://www.linkedin.com/jobs/view/growth-at-acme-4316288878"],
    )
    boards["linkedin"] = {"4316288878": False}
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    assert vacantes("UADA") == ("cerradas", [], 10)


def test_a_new_role_replaces_the_old_one(lista, reader, boards):
    contratando(
        "UADA",
        ["Tax Senior"],
        ["https://www.indeed.com/viewjob?jk=bbbbbbbb2"],
        latam=["Tax Senior"],
    )
    nueva = "https://www.indeed.com/viewjob?jk=cccccccc3"
    boards["ofertas"] = [oferta("Receptionist", nueva)]
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    estado, abiertas, puntos = vacantes("UADA")
    assert estado == "abiertas"
    assert [(v["titulo"], v["latam"]) for v in abiertas] == [("Receptionist", False)]
    assert puntos == 30  # contrata (20) + encaje 1 (10); el rol de LATAM ya no está


def test_what_could_not_be_looked_at_is_never_called_closed(lista, reader, boards):
    contratando("UADA", ["SDR"], ["https://www.indeed.com/viewjob?jk=aaaaaaaa1"])
    boards["errores"] = ["indeed: HTTPError: 403"]
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    assert vacantes("UADA") == ("sin_comprobar", [], 30)


def test_a_linkedin_posting_that_cannot_be_opened_follows_the_search(lista, reader, boards):
    url = "https://www.linkedin.com/jobs/view/4288087125"
    contratando("UADA", ["Recruiting Coach"], [url])
    contratando("UBEN", ["Recruiting Coach"], [url], empresa="Beta")
    lista_evento.sincronizar(reader)
    # La búsqueda contestó y la vacante no está: se cerró.
    lista_evento.comprobar_vacantes()
    # La búsqueda de LinkedIn falló: no se sabe.
    boards["errores"] = ["linkedin: HTTPError: 429"]
    lista_evento.comprobar_vacantes()
    assert sorted([vacantes("UADA")[0], vacantes("UBEN")[0]]) == ["cerradas", "sin_comprobar"]


def test_a_linkedin_posting_that_answers_open_counts(lista, reader, boards):
    url = "https://www.linkedin.com/jobs/view/4489979554"
    contratando("UADA", ["Spa Coordinator"], [url])
    boards["linkedin"] = {"4489979554": True}
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    estado, abiertas, _ = vacantes("UADA")
    assert estado == "abiertas" and abiertas[0]["url"] == url
    assert abiertas[0]["titulo"] == "Spa Coordinator"


def test_a_careers_page_must_still_name_the_role(lista, reader, boards):
    url = "https://acme.com/careers"
    contratando("UADA", ["Social Media Manager", "Designer"], [url])
    boards["paginas"] = {url: "We are hiring a Social-Media Manager. Apply now."}
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    estado, abiertas, _ = vacantes("UADA")
    assert estado == "abiertas"
    assert [v["titulo"] for v in abiertas] == ["Social Media Manager"]


def test_an_old_social_post_never_proves_an_open_role(lista, reader, boards):
    url = "https://www.linkedin.com/posts/ada_hiring-contentcreator-activity-7106390571631460352"
    contratando("UADA", ["Content Creator"], [url])
    boards["paginas"] = {url: "We are hiring a Content Creator!"}
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    assert vacantes("UADA")[0] == "sin_comprobar"


def test_a_careers_page_that_does_not_load_is_not_checked(lista, reader, boards):
    contratando("UADA", ["Designer"], ["https://acme.com/careers"])
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    assert vacantes("UADA")[0] == "sin_comprobar"


def test_someone_who_was_not_hiring_and_still_is_not(lista, reader, boards):
    persona = con_dossier("UADA", "Ada Ruiz", puntuacion=2)
    db.execute("update prospects set company_name = 'Acme' where id = %s", (persona["id"],))
    lista_evento.sincronizar(reader)
    lista_evento.comprobar_vacantes()
    assert vacantes("UADA") == ("ninguna", [], 20)


def test_the_check_is_not_repeated_before_its_time_and_goes_one_by_one(lista, reader, boards):
    contratando("UADA", ["SDR"], [])
    contratando("UBEN", ["SDR"], [], empresa="Beta")
    lista_evento.sincronizar(reader)
    assert lista_evento.comprobar_vacantes() == 1
    assert lista_evento.comprobar_vacantes() == 1
    assert lista_evento.comprobar_vacantes() == 0
    assert sorted(boards["buscadas"]) == ["Acme", "Beta"]


def test_a_crash_in_the_check_leaves_it_unchecked(lista, reader, boards, monkeypatch):
    contratando("UADA", ["SDR"], [])

    def roto(company, limit=10):
        raise RuntimeError("boom")

    monkeypatch.setattr(lista_evento.jobs, "ofertas_actuales", roto)
    lista_evento.sincronizar(reader)
    assert lista_evento.comprobar_vacantes() == 1
    assert vacantes("UADA")[0] == "sin_comprobar"


def test_competitors_and_club_staff_are_not_checked(lista, reader, boards):
    contratando("UADA", ["SDR"], [], empresa="The Founders Club")
    lista_evento.sincronizar(reader)
    assert lista_evento.comprobar_vacantes() == 0


# --- la cola y la entrega ---


def test_event_jobs_wait_behind_everything_else(conn):
    queue.enqueue_evento("UEVENTO")
    queue.enqueue("UMSG", "mensaje")
    assert queue.claim_next()["slack_user_id"] == "UMSG"
    assert queue.claim_next(incluir_evento=False) is None
    assert queue.claim_next()["slack_user_id"] == "UEVENTO"


def test_event_jobs_leave_room_in_the_hourly_limit(conn, monkeypatch):
    reader = FakeReader()
    reader.add_profile("UEVENTO", "Eva")
    reader.add_profile("UMSG", "Max")
    stub_research(monkeypatch)
    monkeypatch.setattr(queue, "hourly_limit", lambda: 10)
    monkeypatch.setattr(queue, "reserva_evento", lambda: 5)
    monkeypatch.setattr(queue, "finished_last_hour", lambda: 5)
    queue.enqueue_evento("UEVENTO")
    assert runner.run_next_job(reader) is None
    queue.enqueue("UMSG", "mensaje")
    assert runner.run_next_job(reader).slack_user_id == "UMSG"


def test_an_event_research_never_posts_a_card(conn, monkeypatch):
    def nunca(*args, **kwargs):
        raise AssertionError("no debe publicar")

    monkeypatch.setattr(deliver.slack_writer, "post_card", nunca)
    persona = con_dossier("UADA", "Ada Ruiz", puntuacion=3)
    assert deliver.deliver_for(persona["id"], FakeReader(), reason="evento") is None
    assert db.fetch_one("select count(*) as n from deliveries")["n"] == 0


# --- la vista y lo que el panel puede hacer ---


def test_the_score_puts_the_people_to_look_for_first(lista, reader):
    ada = con_dossier("UADA", "Ada Ruiz", puntuacion=1)
    con_dossier("UBEN", "Ben Soto", puntuacion=3, vacantes=2, deslocalizables=["SDR"])
    db.execute(
        "insert into message_signals (prospect_id, channel_id, ts, detectada, tipo, cita, confianza) "
        "values (%s, 'C1', '1.1', true, 'ventas', 'hiring sales', 'alta')",
        (ada["id"],),
    )
    lista_evento.sincronizar(reader)
    filas = db.fetch_all(
        "select slack_user_id, puntos, encaje, senal_cita, vacantes_abiertas "
        "from lista_asistentes_vista order by puntos desc"
    )
    assert [(f["slack_user_id"], f["puntos"]) for f in filas] == [("UBEN", 60), ("UADA", 50)]
    assert filas[1]["senal_cita"] == "hiring sales"


def test_a_discarded_person_drops_to_the_bottom(lista, reader):
    con_dossier("UADA", "Ada Ruiz", puntuacion=3, vacantes=2)
    db.execute("update prospects set state = 'descartado' where slack_user_id = 'UADA'")
    lista_evento.sincronizar(reader)
    fila = db.fetch_one("select puntos from lista_asistentes_vista where slack_user_id = 'UADA'")
    assert fila["puntos"] == 0


def con_empresa(uid, nombre, empresa, sector="", descripcion=""):
    persona = con_dossier(uid, nombre, puntuacion=3, vacantes=5)
    db.execute("update prospects set company_name = %s where id = %s", (empresa, persona["id"]))
    db.execute(
        "update dossiers set content = jsonb_set(content, '{empresa}', %s::jsonb) "
        "where prospect_id = %s",
        (json.dumps({"sector": sector, "descripcion": descripcion}), persona["id"]),
    )


def tipo_y_puntos(uid):
    fila = db.fetch_one(
        "select tipo, puntos from lista_asistentes_vista where slack_user_id = %s", (uid,)
    )
    return fila["tipo"], fila["puntos"]


@pytest.mark.parametrize(
    ("empresa", "sector", "descripcion", "tipo"),
    [
        ("The Founders Club", "Private network", "", "club"),
        ("Founders Club", "", "", "club"),
        ("Resorsi", "staffing / talent acquisition", "", "competidor"),
        ("TalentPop", "Customer Service Management / Outsourcing", "", "competidor"),
        ("Structure 2 Scale", "", "sourcing and supporting remote Filipino talent", "competidor"),
        (
            "AquiferCFO",
            "Outsourced CFO / Accounting",
            "an outsourced finance department",
            "prospecto",
        ),
        ("Acme", "E-commerce", "Sells shoes. Founders Club member.", "prospecto"),
    ],
)
def test_club_staff_and_competitors_are_told_apart(
    lista, reader, empresa, sector, descripcion, tipo
):
    con_empresa("UADA", "Ada Ruiz", empresa, sector, descripcion)
    lista_evento.sincronizar(reader)
    assert tipo_y_puntos("UADA") == (tipo, 50 if tipo == "prospecto" else 0)


def test_a_manual_mark_beats_the_guess(panel):
    con_empresa("UADA", "Ada Ruiz", "Resorsi", "staffing")
    assert tipo_y_puntos("UADA")[0] == "competidor"
    as_user(ALLOWED, "select panel_lista_marca(%s, 'UADA', 'prospecto')", (panel,))
    assert tipo_y_puntos("UADA") == ("prospecto", 50)
    as_user(ALLOWED, "select panel_lista_marca(%s, 'UADA', null)", (panel,))
    assert tipo_y_puntos("UADA")[0] == "competidor"
    with pytest.raises(psycopg.errors.RaiseException):
        as_user(ALLOWED, "select panel_lista_marca(%s, 'UADA', 'amigo')", (panel,))
    with pytest.raises(psycopg.errors.RaiseException):
        as_user(STRANGER, "select panel_lista_marca(%s, 'UADA', 'club')", (panel,))


def test_a_malformed_dossier_does_not_break_the_list(lista, reader):
    persona = prospects.upsert_prospect("UADA", full_name="Ada Ruiz")
    db.execute(
        "insert into dossiers (prospect_id, version, content, sources) values (%s, 1, %s, '[]')",
        (
            persona["id"],
            json.dumps(
                {
                    "encaje_handoff": {"puntuacion": "alto"},
                    "contratacion": {"vacantes_abiertas": "muchas", "roles_deslocalizables": "x"},
                }
            ),
        ),
    )
    lista_evento.sincronizar(reader)
    fila = db.fetch_one("select puntos from lista_asistentes_vista where slack_user_id = 'UADA'")
    assert fila["puntos"] == 0


@pytest.fixture
def panel(lista, reader):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))
    lista_evento.sincronizar(reader)
    return lista


def test_the_panel_reads_the_list_and_a_stranger_does_not(panel):
    assert len(as_user(ALLOWED, "select * from lista_asistentes_vista")) == 2
    assert as_user(STRANGER, "select * from lista_asistentes_vista") == []
    assert as_user(STRANGER, "select * from listas_evento") == []
    assert as_user(None, "select * from lista_notas") == []


def test_the_panel_cannot_write_the_tables_directly(panel):
    for sql in (
        "update lista_asistentes set hablado_at = now()",
        (
            "insert into lista_notas (lista_id, slack_user_id, texto) "
            "select id, 'UADA', 'x' from listas_evento"
        ),
        "delete from listas_evento",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(ALLOWED, sql)


def test_marking_and_unmarking_someone_as_talked_to(panel):
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', true)", (panel,))
    fila = asistentes()["UADA"]
    assert fila["hablado_at"] is not None and fila["hablado_por"] == ALLOWED
    as_user(ALLOWED, "select panel_lista_hablado(%s, 'UADA', false)", (panel,))
    assert asistentes()["UADA"]["hablado_at"] is None


def test_a_note_is_kept_and_marks_the_person_as_talked_to(panel):
    as_user(
        ALLOWED, "select panel_lista_nota(%s, 'UADA', '  hiring a marketer in January ')", (panel,)
    )
    as_user(ALLOWED, "select panel_lista_nota(%s, 'UADA', 'follow up after the retreat')", (panel,))
    notas = db.fetch_all("select texto, autor from lista_notas order by created_at")
    assert [n["texto"] for n in notas] == [
        "hiring a marketer in January",
        "follow up after the retreat",
    ]
    assert notas[0]["autor"] == ALLOWED
    assert asistentes()["UADA"]["hablado_at"] is not None
    fila = db.fetch_one("select notas from lista_asistentes_vista where slack_user_id = 'UADA'")
    assert fila["notas"] == 2


@pytest.mark.parametrize(
    "sql",
    [
        "select panel_lista_nota(%s, 'UADA', '   ')",
        "select panel_lista_nota(%s, 'UNADIE', 'x')",
        "select panel_lista_hablado(%s, 'UNADIE', true)",
    ],
)
def test_bad_input_is_refused(panel, sql):
    with pytest.raises(psycopg.errors.RaiseException):
        as_user(ALLOWED, sql, (panel,))


def test_a_stranger_cannot_use_the_functions(panel):
    for sql, params in (
        ("select panel_lista_nota(%s, 'UADA', 'x')", (panel,)),
        ("select panel_lista_hablado(%s, 'UADA', true)", (panel,)),
        ("select panel_lista_crear('C0OTRO1', 'Otra')", ()),
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            as_user(STRANGER, sql, params)


def test_the_panel_creates_a_list_from_a_channel(panel):
    creada = as_user(ALLOWED, "select panel_lista_crear(' c0otro1 ', ' Summit ')")[0]
    fila = db.fetch_one("select * from listas_evento where slack_channel_id = 'C0OTRO1'")
    assert fila["nombre"] == "Summit" and fila["creada_por"] == ALLOWED
    assert str(fila["id"]) == str(next(iter(creada.values())))
    with pytest.raises(psycopg.errors.RaiseException):
        as_user(ALLOWED, "select panel_lista_crear('nope', 'x')")
