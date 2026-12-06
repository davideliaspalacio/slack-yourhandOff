"""Listas de evento (0042): la gente de un canal de Slack, lista para investigar.

El panel crea la lista eligiendo un canal (p. ej. el del retiro de Cap Cana). En cada
pasada, por cada lista activa a la que le toca:

1. Lee el padrón del canal (`conversations.members`, de solo lectura) y lo reconcilia:
   quien entra se añade, quien se va deja de salir (`en_canal`), y nunca se borra nada
   -- las notas y el "hablé con esta persona" son lo que más vale de la lista.
2. Lee el perfil de quien aún no lo tiene (nombre y cargo), para que la lista se pueda
   leer antes de que termine el research. Con tope por pasada: son cientos de
   `users.info` y Slack limita el ritmo. Los bots, las cuentas borradas y la propia
   cuenta lectora se marcan `excluido` y no vuelven a preguntarse.
3. Encola el research de quien no tiene dossier, con el motivo `evento`: va detrás de
   lo demás en la cola y no publica tarjeta ni SMS (ver `queue.py` y `deliver.py`).

Nada de esto escribe en el Founders Club ni publica en el canal de Handoff. Una lista
que falla (canal archivado, la cuenta ya no está dentro) apunta su error en la fila y
no frena a las demás; la credencial caducada sí se propaga, porque la trata el bucle.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from .. import db
from ..slack_client import SlackAuthFailed, SlackUnavailable, SlackUserNotFound
from ..tools import hubspot, jobs, web
from . import queue

logger = logging.getLogger(__name__)

# Cada cuánto se vuelve a leer el padrón de una lista. El canal de un evento cambia
# poco; lo que corre prisa (perfiles y cola) se completa en cada pasada.
MINUTOS_ENTRE_PADRONES = 30
# Perfiles de Slack por pasada. `users.info` admite bastante más, pero el lector
# comparte el límite con todo lo demás que lee.
MAX_PERFILES_POR_PASADA = 20
MAX_ERROR = 300
# Cada cuánto se le pregunta a HubSpot quién es cliente. Son pocas llamadas, pero un
# cliente no deja de serlo en una hora.
HORAS_ENTRE_CRUCES_CRM = 6
# Cada cuánto se vuelve a comprobar si las vacantes de alguien siguen abiertas: a diario
# para quien tenía o tiene alguna, más despacio para el resto, y pronto si no se pudo
# mirar (un board que limita hoy suele contestar en unas horas).
HORAS_VACANTES_CON = 24
HORAS_VACANTES_SIN = 72
HORAS_VACANTES_REINTENTO = 6
MAX_VACANTES_GUARDADAS = 8
# Sitios donde un rol nombrado no es una vacante viva (ver `_comprobar`).
REDES_SOCIALES = (
    "linkedin.com",
    "instagram.com",
    "facebook.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
    "youtube.com",
    "threads.net",
)
ABIERTAS, CERRADAS, NINGUNA, SIN_COMPROBAR = "abiertas", "cerradas", "ninguna", "sin_comprobar"
MAX_FOTO = 500


@dataclass
class Resultado:
    listas: int = 0
    nuevos: int = 0
    perfiles: int = 0
    encolados: int = 0
    errores: list[str] = field(default_factory=list)


def _padron(lista: dict, reader, resultado: Resultado) -> None:
    miembros = sorted(reader.members(lista["slack_channel_id"]))
    if not miembros:
        # Un padrón vacío es casi siempre una lectura a medias: marcar a todos como
        # "fuera" vaciaría la lista. Se deja como está y se dice.
        raise SlackUnavailable("el padrón llegó vacío")
    resultado.nuevos += db.execute(
        """
        insert into lista_asistentes (lista_id, slack_user_id)
        select %s, unnest(%s::text[])
        on conflict (lista_id, slack_user_id) do nothing
        """,
        (lista["id"], miembros),
    )
    db.execute(
        "update lista_asistentes set en_canal = (slack_user_id = any(%s::text[])) "
        "where lista_id = %s and en_canal is distinct from (slack_user_id = any(%s::text[]))",
        (miembros, lista["id"], miembros),
    )
    db.execute(
        "update listas_evento set sincronizada_at = now(), error = null where id = %s",
        (lista["id"],),
    )


def _foto(url: str | None) -> str | None:
    """La dirección de la foto, si es una dirección https normal. Lo que no lo sea se
    queda fuera: acaba en un `src` del panel, que la vuelve a validar por su cuenta."""
    url = (url or "").strip()
    if not url.startswith("https://") or len(url) > MAX_FOTO or any(c.isspace() for c in url):
        return None
    return url


def _perfiles(reader, resultado: Resultado) -> None:
    pendientes = db.fetch_all(
        """
        select a.lista_id, a.slack_user_id
          from lista_asistentes a join listas_evento l on l.id = a.lista_id
         where l.activa and a.en_canal and (a.excluido is null or a.perfil_at is null)
         order by a.added_at, a.slack_user_id
         limit %s
        """,
        (MAX_PERFILES_POR_PASADA,),
    )
    if not pendientes:
        return
    propio = reader.owner_id()
    for fila in pendientes:
        uid = fila["slack_user_id"]
        try:
            perfil = reader.user_profile(uid)
        except SlackUserNotFound:
            nombre, cargo, foto, excluido = None, None, None, True
        except SlackUnavailable as exc:
            # Slack limita o falla: lo que queda se lee en la pasada siguiente.
            resultado.errores.append(f"perfil {uid}: {exc}")
            return
        else:
            nombre = (perfil.real_name or "").strip()[:200] or None
            cargo = (perfil.title or "").strip()[:200] or None
            foto = _foto(perfil.image)
            excluido = bool(perfil.is_bot or perfil.deleted or uid == propio)
        db.execute(
            "update lista_asistentes set nombre = %s, cargo = %s, foto_url = %s, "
            "excluido = %s, perfil_at = now() where lista_id = %s and slack_user_id = %s",
            (nombre, cargo, foto, excluido, fila["lista_id"], uid),
        )
        resultado.perfiles += 1


def _encolar(resultado: Resultado) -> None:
    """Research para quien ya tiene el perfil leído, no está excluido y no tiene
    dossier. `enqueue_evento` es quien garantiza el "una sola vez"."""
    sin_dossier = db.fetch_all(
        """
        select distinct a.slack_user_id
          from lista_asistentes a join listas_evento l on l.id = a.lista_id
         where l.activa and a.en_canal and a.excluido is false
           and not exists (
                   select 1 from prospects p join dossiers d on d.prospect_id = p.id
                    where p.slack_user_id = a.slack_user_id)
           and not exists (
                   select 1 from research_jobs j
                    where j.slack_user_id = a.slack_user_id
                      and (j.reason = 'evento' or j.status in ('pendiente', 'en_curso')))
        """
    )
    for fila in sin_dossier:
        if queue.enqueue_evento(fila["slack_user_id"]):
            resultado.encolados += 1


def _clave_nombre(nombre: str | None) -> str:
    """El nombre de una empresa reducido a letras y números, para comparar "APT-122"
    con "Apt 122". Muy corto no se compara: "go" o "ai" coincidirían con cualquiera."""
    clave = "".join(c for c in (nombre or "").lower() if c.isalnum())
    return clave if len(clave) >= 4 else ""


def _indice(empresas: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    por_dominio = {e["dominio"]: e["nombre"] for e in empresas if e.get("dominio")}
    por_nombre = {
        _clave_nombre(e["nombre"]): e["nombre"] for e in empresas if _clave_nombre(e["nombre"])
    }
    return por_dominio, por_nombre


def _clave_persona(nombre: str | None) -> str:
    """Nombre y apellido en minúsculas y sin signos, para comparar a una persona de la
    lista con un contacto de HubSpot. Con una sola palabra no se compara: "Mike" sería
    cualquiera."""
    palabras = "".join(c if c.isalnum() else " " for c in (nombre or "").lower()).split()
    return " ".join(palabras) if len(palabras) >= 2 else ""


def _indice_personas(contactos: list[dict]) -> dict[str, tuple[str, str]]:
    """Por nombre completo: (etiqueta, lo que se enseña). Cliente gana a conocido cuando
    hay dos contactos con el mismo nombre."""
    indice: dict[str, tuple[str, str]] = {}
    for contacto in contactos:
        clave = _clave_persona(contacto.get("nombre"))
        if not clave:
            continue
        etiqueta = "cliente" if contacto.get("etapa") == "customer" else "conocido"
        if clave in indice and indice[clave][0] == "cliente":
            continue
        indice[clave] = (etiqueta, contacto.get("empresa") or contacto.get("nombre") or "")
    return indice


def cruzar_crm(cliente=None) -> int:
    """Marca en cada lista quién es cliente y con quién ya hubo un deal (0044).

    Pregunta a HubSpot (solo lee) por las empresas con etapa `customer` y por las que
    tienen algún deal o están en `opportunity`, y las cruza con la empresa de cada
    asistente: primero por dominio, luego por nombre. A quien su empresa no cruza se le
    busca como persona entre los contactos de HubSpot que tienen un deal, por nombre y
    apellido. Devuelve cuántas filas cambió.
    Con HubSpot apagado, sin llave o en su tope diario no hace nada: se reintenta en la
    pasada siguiente. Lo ya marcado se conserva hasta que un cruce diga otra cosa."""
    listas = db.fetch_all(
        "select id from listas_evento where activa and (crm_at is null "
        "or crm_at < now() - make_interval(hours => %s))",
        (HORAS_ENTRE_CRUCES_CRM,),
    )
    if not listas:
        return 0
    cliente = cliente or hubspot.HubSpot()
    try:
        clientes = cliente.empresas_donde("lifecyclestage", "EQ", "customer")
        conocidos = cliente.empresas_donde("num_associated_deals", "GT", "0")
        conocidos += cliente.empresas_donde("lifecyclestage", "EQ", "opportunity")
        personas = _indice_personas(cliente.contactos_con_deal())
    except hubspot.HubSpotError as exc:
        # Apagado, sin llave, en su tope o caído: se reintenta en media hora, no en cada
        # vuelta del bucle.
        logger.info("listas de evento: sin cruce con HubSpot (%s)", exc)
        db.execute(
            "update listas_evento set crm_at = now() - make_interval(hours => %s) "
            "+ interval '30 minutes' where id = any(%s)",
            (HORAS_ENTRE_CRUCES_CRM, [fila["id"] for fila in listas]),
        )
        return 0
    indices = (("cliente", _indice(clientes)), ("conocido", _indice(conocidos)))

    cambios = 0
    for lista in listas:
        filas = db.fetch_all(
            """
            select a.slack_user_id, a.nombre, a.crm, a.crm_empresa,
                   coalesce(nullif(p.company_domain_override, ''), nullif(p.company_domain, ''),
                            d.content -> 'empresa' ->> 'dominio') as dominio,
                   coalesce(nullif(p.company_name_override, ''), nullif(p.company_name, ''),
                            d.content -> 'empresa' ->> 'nombre') as empresa
              from lista_asistentes a
              left join prospects p on p.slack_user_id = a.slack_user_id
              left join lateral (
                    select content from dossiers where prospect_id = p.id
                     order by version desc limit 1) d on true
             where a.lista_id = %s
            """,
            (lista["id"],),
        )
        for fila in filas:
            dominio = hubspot.normalizar_dominio(fila["dominio"] or "")
            nombre = _clave_nombre(fila["empresa"])
            crm, empresa = None, None
            for etiqueta, (por_dominio, por_nombre) in indices:
                hallada = por_dominio.get(dominio) if dominio else None
                hallada = hallada or (por_nombre.get(nombre) if nombre else None)
                if hallada is not None:
                    crm, empresa = etiqueta, (hallada or fila["empresa"] or "")[:200] or None
                    break
            if crm is None:
                # La empresa no cruza: quizá la persona sí, como contacto con un deal.
                persona = personas.get(_clave_persona(fila["nombre"]))
                if persona is not None:
                    crm, empresa = persona[0], persona[1][:200] or None
            if (crm, empresa) != (fila["crm"], fila["crm_empresa"]):
                db.execute(
                    "update lista_asistentes set crm = %s, crm_empresa = %s "
                    "where lista_id = %s and slack_user_id = %s",
                    (crm, empresa, lista["id"], fila["slack_user_id"]),
                )
                cambios += 1
        db.execute("update listas_evento set crm_at = now() where id = %s", (lista["id"],))
    return cambios


def _titulo_clave(texto: str | None) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in (texto or "").lower()).split())


def _es_latam(titulo: str, deslocalizables: list[str]) -> bool:
    """Si el título de una vacante abierta es uno de los roles que el research juzgó
    cubribles desde LATAM (el mismo título, o uno contenido en el otro)."""
    clave = _titulo_clave(titulo)
    if not clave:
        return False
    for rol in deslocalizables:
        otra = _titulo_clave(rol)
        if otra and (otra in clave or clave in otra):
            return True
    return False


def _sitio(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0].lower().removeprefix("www.")


def _comprobar(empresa: str, dossier: dict) -> tuple[str, list[dict]]:
    """El estado de las vacantes de una empresa hoy, y las que se confirmaron abiertas.

    Dos comprobaciones, y solo cuenta lo que alguna confirma:
    1. Una búsqueda nueva en LinkedIn e Indeed (`jobs.ofertas_actuales`).
    2. Cada enlace que guardó el research: una publicación de LinkedIn se abre y se lee
       si sigue aceptando candidatos (y si LinkedIn no deja abrirla, tiene que seguir en
       la búsqueda); una de Indeed tiene que seguir en la búsqueda; la página de empleo
       de la empresa tiene que seguir nombrando el rol.
    Sin ninguna abierta: `cerradas` si todo lo que había se pudo mirar, `sin_comprobar`
    si algo no se dejó mirar (nunca se da por cerrado lo que no se vio)."""
    contratacion = dossier.get("contratacion") if isinstance(dossier, dict) else None
    contratacion = contratacion if isinstance(contratacion, dict) else {}
    enlaces = [u for u in contratacion.get("fuentes") or [] if isinstance(u, str)][:8]
    roles = [r for r in contratacion.get("roles") or [] if isinstance(r, str) and r.strip()]
    latam = [r for r in contratacion.get("roles_deslocalizables") or [] if isinstance(r, str)]
    vacantes = contratacion.get("vacantes_abiertas")
    habia = (isinstance(vacantes, int) and not isinstance(vacantes, bool) and vacantes > 0) or bool(
        roles
    )

    actuales = jobs.ofertas_actuales(empresa)
    fallaron = {e.split(":", 1)[0] for e in actuales.errores}
    abiertas: dict[str, dict] = {}

    def anotar(titulo: str, url: str) -> None:
        if url and url not in abiertas and len(abiertas) < MAX_VACANTES_GUARDADAS:
            abiertas[url] = {
                "titulo": " ".join(titulo.split())[:160] or "Open role",
                "url": url[:600],
                "sitio": _sitio(url)[:80],
                "latam": _es_latam(titulo, latam),
            }

    for oferta in actuales.postings:
        anotar(oferta.title, oferta.url)
    en_busqueda = {jobs.jk_indeed(u) for u in abiertas} | {jobs.id_linkedin(u) for u in abiertas}

    sin_mirar = False
    for url in enlaces:
        li, jk = jobs.id_linkedin(url), jobs.jk_indeed(url)
        if li:
            if li in en_busqueda:
                continue
            estado = jobs.linkedin_abierta(li)
            if estado is None:
                # LinkedIn no dejó abrir la ficha (pasa desde un servidor). Entonces
                # manda la búsqueda, igual que con Indeed: si contestó y la vacante no
                # está entre las abiertas, se cerró; si no contestó, no se sabe.
                if "linkedin" in fallaron:
                    sin_mirar = True
            elif estado:
                anotar(roles[0] if len(roles) == 1 else "Open role", url)
        elif jk:
            # Indeed no deja abrir la ficha: vale la búsqueda, si es que contestó.
            if jk not in en_busqueda and "indeed" in fallaron:
                sin_mirar = True
        elif _sitio(url).endswith(REDES_SOCIALES):
            # Un post en una red social no prueba nada hoy: el texto "we're hiring" sigue
            # ahí años después de cubrirse el puesto.
            sin_mirar = True
        elif roles:
            # La página de empleo de la empresa: el rol tiene que seguir nombrado en ella.
            try:
                texto = _titulo_clave(web.leer_sitio(url, max_chars=40_000).text)
            except Exception:  # noqa: BLE001 - una página que no se deja leer no dice nada
                sin_mirar = True
                continue
            for rol in roles:
                if _titulo_clave(rol) and _titulo_clave(rol) in texto:
                    anotar(rol, f"{url}#{len(abiertas)}" if url in abiertas else url)
        else:
            sin_mirar = True  # una página sin roles con nombre: no hay qué buscar en ella

    if abiertas:
        return ABIERTAS, list(abiertas.values())
    if sin_mirar or (fallaron and habia) or len(fallaron) >= 2:
        return SIN_COMPROBAR, []
    return (CERRADAS if habia else NINGUNA), []


def comprobar_vacantes(maximo: int = 1) -> int:
    """Comprueba las vacantes de los asistentes a los que les toca. Devuelve cuántos.

    Primero quien nunca se comprobó y tenía vacantes en su dossier, luego por puntos:
    lo que más pesa en el ranking es lo primero que tiene que ser verdad. Pocos por
    pasada (cada uno son dos búsquedas en boards que limitan). No usa el modelo ni
    cuesta dinero, y nunca lanza: un fallo deja a la persona para la pasada siguiente."""
    candidatos = db.fetch_all(
        """
        select v.lista_id, v.slack_user_id, v.empresa, d.content
          from lista_asistentes_vista v
          join listas_evento l on l.id = v.lista_id and l.activa
          join lateral (
                select content from dossiers where prospect_id = v.prospect_id
                 order by version desc limit 1) d on true
         where v.empresa is not null and btrim(v.empresa) <> ''
           and v.tipo in ('prospecto', 'cliente')
           and (v.vacantes_at is null or v.vacantes_at < now() - make_interval(hours =>
                case when v.vacantes_estado = 'sin_comprobar' then %s
                     when v.vacantes_estado = 'abiertas' or coalesce(v.vacantes_abiertas, 0) > 0
                     then %s else %s end))
         order by (v.vacantes_at is null and coalesce(v.vacantes_abiertas, 0) > 0) desc,
                  (v.vacantes_at is null) desc, v.puntos desc, v.vacantes_at nulls first
         limit %s
        """,
        (HORAS_VACANTES_REINTENTO, HORAS_VACANTES_CON, HORAS_VACANTES_SIN, maximo),
    )
    hechos = 0
    for fila in candidatos:
        try:
            estado, abiertas = _comprobar(fila["empresa"], fila["content"])
        except Exception:
            logger.exception("listas de evento: no se pudieron comprobar las vacantes")
            estado, abiertas = SIN_COMPROBAR, []
        db.execute(
            "update lista_asistentes set vacantes_estado = %s, vacantes_ok = %s, "
            "vacantes_at = now() where lista_id = %s and slack_user_id = %s",
            (estado, json.dumps(abiertas), fila["lista_id"], fila["slack_user_id"]),
        )
        hechos += 1
    return hechos


def sincronizar(reader) -> Resultado:
    """Una pasada sobre todas las listas activas. Lanza solo `SlackAuthFailed`."""
    resultado = Resultado()
    listas = db.fetch_all(
        "select id, nombre, slack_channel_id, "
        "       (sincronizada_at is null "
        "        or sincronizada_at < now() - make_interval(mins => %s)) as toca "
        "from listas_evento where activa order by created_at",
        (MINUTOS_ENTRE_PADRONES,),
    )
    if not listas:
        return resultado
    resultado.listas = len(listas)
    for lista in listas:
        if not lista["toca"]:
            continue
        try:
            _padron(lista, reader, resultado)
        except SlackAuthFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - una lista rota no frena a las demás
            mensaje = f"{type(exc).__name__}: {exc}"[:MAX_ERROR]
            resultado.errores.append(f"{lista['nombre']}: {mensaje}")
            # Se apunta también la hora: una lista rota se reintenta a su ritmo, no en
            # cada vuelta del bucle.
            db.execute(
                "update listas_evento set error = %s, sincronizada_at = now() where id = %s",
                (mensaje, lista["id"]),
            )
    _perfiles(reader, resultado)
    _encolar(resultado)
    return resultado
