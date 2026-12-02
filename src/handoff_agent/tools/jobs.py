"""Open job postings for a company, via JobSpy.

Hiring is Handoff's buying signal, so this is the highest-value corroboration
in the dossier. JobSpy reads LinkedIn's public guest surface, so no LinkedIn
account is involved and nothing here risks an account ban.

Job boards block scrapers routinely. A failure here degrades the dossier; it
must never take down a research run.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

import httpx
from jobspy import scrape_jobs

from .. import ledger


@dataclass(frozen=True)
class JobPosting:
    title: str
    company: str
    location: str
    url: str
    site: str


def _scrape(**kwargs):
    """Indirection so tests can substitute the scraper without network access."""
    return scrape_jobs(**kwargs)


LEGAL_SUFFIXES = (
    "inc",
    "inc.",
    "llc",
    "l.l.c.",
    "ltd",
    "ltd.",
    "limited",
    "corp",
    "corp.",
    "corporation",
    "co",
    "co.",
    "company",
    "gmbh",
    "sa",
    "s.a.",
    "sas",
    "bv",
    "plc",
    "ag",
    "oy",
    "ab",
    "pte",
    "pty",
)


def _normalise_company(name: str) -> str:
    """Lowercase, strip punctuation noise and drop a trailing legal suffix, so
    that "Acme, Inc." and "Acme" are the same employer."""
    cleaned = name.strip().casefold().replace(",", " ").replace("&", " and ")
    words = cleaned.split()
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


def _matches_company(row_company: str, wanted: str) -> bool:
    """JobSpy searches by keyword, not by employer, so a search for "Acme"
    happily returns jobs at other companies whose text mentions Acme. Without
    this filter the dossier fills with other employers' vacancies and each one
    adds a spurious +2 of corroboration to the score.

    Matching is exact after normalising: prefix matching let "Metabase" pass
    for "Meta" and "Handoff Logistics" for "Handoff", which is the same bug
    wearing a different hat.
    """
    a = _normalise_company(row_company)
    return bool(a) and a == _normalise_company(wanted)


def _text_or_empty(value) -> str:
    """pandas deja NaN en las celdas vacías y str(NaN) es "nan": una URL así
    entraría en el dossier como si fuera una fuente."""
    return value if isinstance(value, str) else ""


def buscar_ofertas(
    company: str, limit: int = 20, prospect_id: str | None = None
) -> list[JobPosting]:
    """Return open postings whose employer is `company`.

    Empty list if the boards block us or nothing matches the employer.
    """
    try:
        frame = _scrape(
            site_name=["linkedin", "indeed"],
            search_term=company,
            # Ask for more than we need: the employer filter below discards
            # most keyword matches.
            results_wanted=limit * 4,
        )
    except Exception as exc:  # noqa: BLE001 - degrading is the policy here
        ledger.record_action(
            action="buscar_ofertas",
            payload={"company": company},
            result={"error": str(exc), "count": 0},
            prospect_id=prospect_id,
        )
        return []

    postings = [
        JobPosting(
            title=str(row.get("title", "")),
            company=str(row.get("company", "")),
            location=str(row.get("location", "")),
            url=_text_or_empty(row.get("job_url")),
            site=str(row.get("site", "")),
        )
        for _, row in frame.iterrows()
        if _matches_company(str(row.get("company", "")), company)
    ][:limit]

    ledger.record_action(
        action="buscar_ofertas",
        payload={"company": company, "limit": limit},
        result={"count": len(postings), "scanned": len(frame)},
        prospect_id=prospect_id,
    )
    return postings


@dataclass(frozen=True)
class OfertasCuenta:
    """Lo que devolvieron los boards para una cuenta del radar. A diferencia de
    buscar_ofertas, los fallos no se tragan: el radar necesita saber qué board
    falló para no dar por cerradas las vacantes que solo ese board veía."""

    postings: list[JobPosting]
    errores: list[str]


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))


def _coincide_empleador(row_company: str, wanted: str) -> bool:
    """El filtro de empleador del radar. Igual de exacto que _matches_company,
    pero acepta también la parte antes de " – ", " | " o "(" y no distingue
    acentos: LinkedIn llama "CODELCO – Corporación Nacional del Cobre de Chile"
    a Codelco, y con el filtro exacto el radar veía cero vacantes. "Codelco
    Tech" sigue sin pasar por "Codelco"."""
    variantes = {row_company, re.split(r"\s+[-–—|]\s+|\s*\(", row_company, maxsplit=1)[0]}
    return any(_matches_company(_sin_acentos(v), _sin_acentos(wanted)) for v in variantes)


def ofertas_de_cuenta(
    company: str, linkedin_company_id: str | None = None, limit: int = 50
) -> OfertasCuenta:
    """Vacantes abiertas de una cuenta objetivo, una consulta por board.

    LinkedIn por id de empresa cuando se conoce (`linkedin_company_ids` de
    JobSpy, la superficie pública, sin cuenta): es preciso y no necesita el
    filtro de empleador, que descartaría "CODELCO - Corporación Nacional del
    Cobre" al buscar "Codelco". Sin id, y siempre en Indeed, por nombre con el
    filtro de empleador de buscar_ofertas.
    """
    consultas: list[tuple[str, dict, bool]] = []
    if linkedin_company_id:
        consultas.append(
            (
                "linkedin",
                {
                    "linkedin_company_ids": [int(linkedin_company_id)],
                    # Sin ubicación, la búsqueda pública de LinkedIn se limita
                    # a EE. UU.: una empresa chilena volvía vacía (visto en vivo
                    # con Codelco el 2026-09-22).
                    "location": "Worldwide",
                    "results_wanted": limit,
                },
                False,
            )
        )
    else:
        consultas.append(
            (
                "linkedin",
                {"search_term": company, "location": "Worldwide", "results_wanted": limit * 4},
                True,
            )
        )
    consultas.append(("indeed", {"search_term": company, "results_wanted": limit * 4}, True))

    postings: list[JobPosting] = []
    errores: list[str] = []
    escaneadas = 0
    for site, kwargs, filtrar in consultas:
        try:
            frame = _scrape(site_name=[site], **kwargs)
        except Exception as exc:  # noqa: BLE001 - un board caído no tumba la cuenta
            errores.append(f"{site}: {type(exc).__name__}: {exc}"[:300])
            continue
        escaneadas += len(frame)
        encontradas = [
            JobPosting(
                title=str(row.get("title", "")),
                company=str(row.get("company", "")),
                location=_text_or_empty(row.get("location")),
                url=_text_or_empty(row.get("job_url")),
                # El board es el que se consultó: el radar guarda la fuente en
                # una columna con valores cerrados.
                site=site,
            )
            for _, row in frame.iterrows()
            if not filtrar or _coincide_empleador(str(row.get("company", "")), company)
        ]
        postings.extend(encontradas[:limit])

    ledger.record_action(
        action="ofertas_cuenta",
        payload={"company": company, "linkedin_company_id": linkedin_company_id},
        result={"count": len(postings), "scanned": escaneadas, "errores": errores},
    )
    return OfertasCuenta(postings=postings, errores=errores)


# --- comprobar que una vacante sigue abierta (listas de evento, 0046) ---------------

_ID_LINKEDIN_RE = re.compile(r"linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d{6,})", re.IGNORECASE)
_JK_INDEED_RE = re.compile(r"indeed\.[a-z.]+/.*[?&]jk=([0-9a-f]{8,})", re.IGNORECASE)
_CERRADA_LINKEDIN = "no longer accepting applications"
_NAVEGADOR = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def id_linkedin(url: str) -> str | None:
    """El número de una publicación de LinkedIn, si la URL es de una vacante."""
    hallado = _ID_LINKEDIN_RE.search(url or "")
    return hallado.group(1) if hallado else None


def jk_indeed(url: str) -> str | None:
    """La clave de una publicación de Indeed (`jk=`), si la URL es de una vacante."""
    hallado = _JK_INDEED_RE.search(url or "")
    return hallado.group(1).lower() if hallado else None


def _pedir(url: str) -> httpx.Response:
    """Indirección para que los tests no salgan a la red."""
    return httpx.get(url, headers=_NAVEGADOR, timeout=20, follow_redirects=True)


def linkedin_abierta(job_id: str) -> bool | None:
    """¿Sigue abierta esta publicación de LinkedIn? True, False, o None si no se pudo
    saber (LinkedIn limita o cambió la página).

    Lee la ficha pública de la vacante, la misma superficie sin cuenta que usa JobSpy.
    Una vacante cerrada sigue teniendo ficha, pero dice "No longer accepting
    applications"; una retirada responde 404."""
    try:
        respuesta = _pedir(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}")
    except httpx.HTTPError:
        return None
    if respuesta.status_code in (404, 410):
        return False
    if respuesta.status_code != 200:
        return None
    texto = respuesta.text
    if _CERRADA_LINKEDIN in texto.casefold():
        return False
    return True if "top-card-layout" in texto else None


def ofertas_actuales(company: str, limit: int = 10) -> OfertasCuenta:
    """Lo que LinkedIn e Indeed enseñan HOY como vacantes abiertas de `company`.

    Es una búsqueda nueva, no la del dossier: una vacante que el research vio hace un
    mes puede llevar semanas cerrada. Como `ofertas_de_cuenta`, dice qué board falló,
    porque "no encontré nada" y "no pude mirar" no son lo mismo.

    LinkedIn se busca en todo el mundo y, si JobSpy tropieza con el país de algún
    resultado (lanza "Invalid country string"), otra vez solo en Estados Unidos."""
    consultas = (
        ("linkedin", ({"location": "Worldwide"}, {"location": "United States"})),
        ("indeed", ({},)),
    )
    postings: list[JobPosting] = []
    errores: list[str] = []
    for site, intentos in consultas:
        frame, fallo = None, None
        for extra in intentos:
            try:
                frame = _scrape(
                    site_name=[site], search_term=company, results_wanted=limit * 4, **extra
                )
                fallo = None
                break
            except Exception as exc:  # noqa: BLE001 - un board caído no tumba la comprobación
                fallo = f"{site}: {type(exc).__name__}: {exc}"[:300]
                if "Invalid country string" not in str(exc):
                    break
        if frame is None:
            errores.append(fallo or f"{site}: sin respuesta")
            continue
        encontradas = [
            JobPosting(
                title=_text_or_empty(row.get("title")),
                company=_text_or_empty(row.get("company")),
                location=_text_or_empty(row.get("location")),
                url=_text_or_empty(row.get("job_url")),
                site=site,
            )
            for _, row in frame.iterrows()
            if _coincide_empleador(_text_or_empty(row.get("company")), company)
        ]
        postings.extend(p for p in encontradas[:limit] if p.title and p.url)
    ledger.record_action(
        action="ofertas_actuales",
        payload={"company": company},
        result={"count": len(postings), "errores": errores},
    )
    return OfertasCuenta(postings=postings, errores=errores)
