"use client";

import Link from "next/link";
import { useMemo, useState, useTransition } from "react";
import {
  type Asistente, type Campo, type Dm, type Dms, type Nota, type Publicacion, type Tipo, TIPO_LABELS, TOP, buscable,
  coincide, deboRespuesta, dmDetalle, dmLinea, enRanking, estadoResearch, fragmento, terminosDe,
  SIN_FOTO, enlaceMensaje, enlacesVacantes, motivos, nivelPuntos, tamanoCorto, tamanoFuente, textos,
  vacanteCerrada, vacantesAbiertas, vacantesSinComprobar, yaConocido,
} from "@/lib/evento";
import {
  canalLabel, empresaVisible, estadoLabel, fechaDesdeTs, hace, recortar,
} from "@/lib/format";
import { busquedaLinkedin, perfilLinkedin } from "@/lib/linkedin";
import { agregarNota, marcarHablado, marcarTipo } from "../../acciones";
import { EnHubspot, type Hubspot } from "./EnHubspot";

type Filtro = "top" | "clientes" | "conocidos" | "todos" | "pendientes" | "hablados" | "aparte"
  | "debo";
const FILTROS: [Filtro, string][] = [
  ["top", `Top ${TOP}`], ["clientes", "Clients"], ["conocidos", "Met before"],
  ["todos", "Everyone"], ["pendientes", "Not yet"], ["hablados", "Talked to"],
  ["aparte", "Competitors & club"],
];
// Solo para quien ve la historia de DMs (0048): a quién le debe una respuesta.
const FILTRO_DEBO: [Filtro, string] = ["debo", "I owe a reply"];

// La lista entera vive en el navegador: son unos cientos de personas y en un evento
// la cobertura es mala, así que buscar y filtrar no puede depender de la red. Marcar y
// apuntar se pintan al momento y se confirman después; si el servidor dice que no, se
// deshace y se enseña el error.
export function ListaEvento(
  { listaId, asistentes, notas, fotos, dms, publicaciones, teamId, hubspot = null }: {
    hubspot?: Hubspot | null;
    listaId: string; asistentes: Asistente[]; notas: Nota[]; fotos: Record<string, string>;
    // Lo que cada uno escribió en el club, por persona. null: no se pudo leer.
    publicaciones: Record<string, Publicacion[]> | null; teamId: string | null;
    // null: quien mira no ve la historia de DMs, y entonces no se pinta nada de ella.
    dms: Dms | null;
  },
) {
  const [busqueda, setBusqueda] = useState("");
  const [filtro, setFiltro] = useState<Filtro>("top");
  const [hablados, setHablados] = useState<Record<string, boolean>>({});
  const [tipos, setTipos] = useState<Record<string, Tipo>>({});
  const [nuevas, setNuevas] = useState<Nota[]>([]);
  const [abierto, setAbierto] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [, startTransition] = useTransition();

  const notasDe = useMemo(() => {
    const mapa = new Map<string, Nota[]>();
    const vistas = new Set(notas.map((n) => n.id));
    // Una nota recién apuntada sale ya; cuando el servidor la devuelve, no se repite.
    const pendientes = nuevas.filter((n) => !vistas.has(n.id)
      && !notas.some((s) => s.slack_user_id === n.slack_user_id && s.texto === n.texto));
    for (const n of [...notas, ...pendientes]) {
      mapa.set(n.slack_user_id, [...(mapa.get(n.slack_user_id) ?? []), n]);
    }
    return mapa;
  }, [notas, nuevas]);

  // El puesto se cuenta solo entre quienes pueden ser clientes: un competidor o alguien
  // del club no ocupa sitio en el Top, aunque su empresa contrate mucho. Llegan ya
  // ordenados por puntos; quien se marca a mano aquí cambia de grupo al momento.
  const indice = useMemo(() => {
    const marcados = asistentes.map((original) => {
      const tipo = tipos[original.slack_user_id] ?? original.tipo;
      return tipo === original.tipo ? original : { ...original, tipo };
    });
    const puestos = new Map(
      marcados.filter(enRanking).map((a, i) => [a.slack_user_id, i + 1] as const),
    );
    return marcados.map((a) => ({
      a, puesto: puestos.get(a.slack_user_id) ?? null,
      // Las notas del equipo también se buscan: "follow up", "wants a VA".
      // Y lo que escribió en el club (0047): "hiring", "fintech", una ciudad.
      texto: buscable(a, [
        ...(notasDe.get(a.slack_user_id) ?? [])
          .map((n): Campo => ({ etiqueta: "Note", texto: n.texto })),
        ...(publicaciones?.[a.slack_user_id] ?? [])
          .map((p): Campo => ({ etiqueta: p.es_intro ? "Intro" : "Posted", texto: p.texto })),
      ]),
    }));
  }, [asistentes, tipos, notasDe, publicaciones]);

  const hablado = (a: Asistente) => hablados[a.slack_user_id] ?? Boolean(a.hablado_at);
  const terminos = terminosDe(busqueda);
  const visibles = indice.filter(({ a, puesto, texto }) => {
    // Buscar manda sobre el filtro: quien teclea algo quiere a todos los que lo tienen.
    if (terminos.length) return coincide(texto, terminos);
    if (filtro === "top") return puesto != null && puesto <= TOP;
    if (filtro === "clientes") return a.tipo === "cliente";
    if (filtro === "conocidos") return yaConocido(a);
    if (filtro === "aparte") return a.tipo === "competidor" || a.tipo === "club";
    if (filtro === "pendientes") return puesto != null && !hablado(a);
    if (filtro === "hablados") return hablado(a);
    if (filtro === "debo") return deboRespuesta(dms?.[a.slack_user_id]);
    return true;
  });
  const totalHablados = asistentes.filter(hablado).length;
  const investigados = asistentes.filter((a) => a.dossier_version != null).length;

  const marcar = (a: Asistente, valor: boolean) => {
    setError(null);
    setHablados((previo) => ({ ...previo, [a.slack_user_id]: valor }));
    startTransition(async () => {
      const resultado = await marcarHablado(listaId, a.slack_user_id, valor);
      if (resultado.error) {
        setHablados((previo) => ({ ...previo, [a.slack_user_id]: !valor }));
        setError(`Couldn't save: ${resultado.error}`);
      }
    });
  };

  const cambiarTipo = (a: Asistente, tipo: Tipo) => {
    setError(null);
    const anterior = a.tipo;
    setTipos((previo) => ({ ...previo, [a.slack_user_id]: tipo }));
    startTransition(async () => {
      const resultado = await marcarTipo(listaId, a.slack_user_id, tipo);
      if (resultado.error) {
        setTipos((previo) => ({ ...previo, [a.slack_user_id]: anterior }));
        setError(`Couldn't save: ${resultado.error}`);
      }
    });
  };

  const apuntar = (a: Asistente, texto: string, limpiar: () => void) => {
    const limpio = texto.trim();
    if (!limpio) return;
    setError(null);
    const provisional: Nota = {
      id: `local-${a.slack_user_id}-${nuevas.length}`, slack_user_id: a.slack_user_id, texto: limpio,
      autor: null, created_at: new Date().toISOString(),
    };
    setNuevas((previo) => [...previo, provisional]);
    setHablados((previo) => ({ ...previo, [a.slack_user_id]: true }));
    limpiar();
    startTransition(async () => {
      const resultado = await agregarNota(listaId, a.slack_user_id, limpio);
      if (resultado.error) {
        setNuevas((previo) => previo.filter((n) => n.id !== provisional.id));
        setError(`Couldn't save the note: ${resultado.error}. Your text: "${limpio}"`);
      }
    });
  };

  return (
    <div className="evento">
      <p className="muted">
        {asistentes.length} people · {investigados} researched · {totalHablados} talked to
      </p>
      <input
        type="search" className="buscar" placeholder="Search anything: name, company, “med spa”, “agency”…"
        value={busqueda} onChange={(e) => setBusqueda(e.target.value)}
        autoComplete="off" autoCorrect="off" spellCheck={false} aria-label="Search people"
      />
      <div className="filters scroll">
        {(dms ? [...FILTROS, FILTRO_DEBO] : FILTROS).map(([valor, texto]) => (
          <button key={valor} type="button"
            className={!terminos.length && filtro === valor ? "on" : ""}
            onClick={() => { setFiltro(valor); setBusqueda(""); }}>
            {texto}
          </button>
        ))}
      </div>
      {error && <p className="notice error" role="alert">{error}</p>}
      {terminos.length > 0 && visibles.length > 0 && (
        <p className="muted">
          {visibles.length} {visibles.length === 1 ? "person matches" : "people match"}
        </p>
      )}

      <div className="cards">
        {visibles.map(({ a, puesto, texto }) => (
          <Persona
            acierto={terminos.length ? fragmento(texto, terminos) : null}
            key={a.slack_user_id} a={a} puesto={puesto} hablado={hablado(a)}
            foto={fotos[a.slack_user_id] ?? null} hubspot={hubspot}
            publicaciones={publicaciones && (publicaciones[a.slack_user_id] ?? [])}
            teamId={teamId}
            verDms={dms != null} dm={dms?.[a.slack_user_id] ?? null}
            notas={notasDe.get(a.slack_user_id) ?? []}
            abierto={abierto === a.slack_user_id}
            alAbrir={() => setAbierto(abierto === a.slack_user_id ? null : a.slack_user_id)}
            alMarcar={(valor) => marcar(a, valor)}
            alCambiarTipo={(tipo) => cambiarTipo(a, tipo)}
            alApuntar={(texto, limpiar) => apuntar(a, texto, limpiar)}
          />
        ))}
        {visibles.length === 0 && (
          <p className="card muted">
            {terminos.length ? "No one matches that search." : "No one here yet."}
          </p>
        )}
      </div>
    </div>
  );
}

// La foto es de Slack y se pide tal cual a su servidor de imágenes: un <img> normal, sin
// pasar por el optimizador de Next (que exigiría dar de alta esos dominios). Sin foto, o
// si no carga, "NO PFP".
function Foto({ url, nombre, grande }: { url: string | null; nombre: string | null; grande: boolean }) {
  const [rota, setRota] = useState(false);
  const clase = `foto${grande ? " grande" : ""}`;
  if (!url || rota) return <span className={`${clase} sin`}>{SIN_FOTO}</span>;
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img className={clase} src={url} alt={nombre ? `Photo of ${nombre}` : ""} loading="lazy"
      referrerPolicy="no-referrer" onError={() => setRota(true)} />
  );
}

// Un mensaje del club. Lo escribió un tercero: va como texto, sin HTML y sin convertir
// nada en enlace. Recortado para que quepa en el teléfono; entero a un toque.
const LARGO_PUBLICACION = 220;
function Mensaje({ p, teamId }: { p: Publicacion; teamId: string | null }) {
  const [entero, setEntero] = useState(false);
  const largo = p.texto.replace(/\s+/g, " ").trim().length > LARGO_PUBLICACION;
  const enlace = enlaceMensaje(teamId, p);
  const respuesta = p.thread_ts != null && p.thread_ts !== p.ts;
  return (
    <li>
      <span className="muted">
        {p.es_intro ? "Intro · " : respuesta ? "Reply · " : ""}
        {canalLabel(p.channel_id, p.canal)} · {hace(fechaDesdeTs(p.ts))}
      </span>
      <span className={entero || !largo ? "texto entero" : "texto"}>
        {entero || !largo ? p.texto : recortar(p.texto, LARGO_PUBLICACION)}
      </span>
      {(largo || enlace) && (
        <span className="enlaces">
          {largo && (
            <button type="button" className="link" aria-expanded={entero}
              onClick={() => setEntero(!entero)}>
              {entero ? "Show less" : "Show more"}
            </button>
          )}
          {enlace && <a href={enlace}>Open in Slack app</a>}
        </span>
      )}
    </li>
  );
}

function Persona({
  a, puesto, hablado, foto, hubspot, verDms, dm, publicaciones, teamId, notas, abierto, acierto, alAbrir, alMarcar, alCambiarTipo,
  alApuntar,
}: {
  acierto: Campo | null;
  a: Asistente; puesto: number | null; hablado: boolean; foto: string | null; notas: Nota[];
  verDms: boolean; dm: Dm | null; hubspot: Hubspot | null;
  publicaciones: Publicacion[] | null; teamId: string | null;
  abierto: boolean;
  alAbrir: () => void; alMarcar: (valor: boolean) => void;
  alCambiarTipo: (tipo: Tipo) => void;
  alApuntar: (texto: string, limpiar: () => void) => void;
}) {
  const [texto, setTexto] = useState("");
  const empresa = empresaVisible(a.empresa);
  const cargo = a.cargo || a.cargo_slack;
  const perfil = perfilLinkedin(a.persona_fuente, a.enlaces_equipo);
  const linkedin = perfil ?? busquedaLinkedin(a.nombre, empresa);
  const razones = motivos(a);
  const pendiente = estadoResearch(a);
  const tamano = tamanoCorto(a);
  const fuenteTamano = tamanoFuente(a);
  // Las vacantes, a un toque y sin tener que abrir la tarjeta: es lo primero que se
  // quiere leer antes de hablar con alguien que está contratando.
  // Primero las que se confirmaron abiertas hoy. Las del dossier solo salen mientras no
  // se hayan podido comprobar, y dicen que no están comprobadas.
  const abiertas = vacantesAbiertas(a);
  const sinComprobar = vacantesSinComprobar(a) ? enlacesVacantes(a) : [];
  const cerrada = vacanteCerrada(a);
  const roles = textos(a.roles, 3).join(", ");

  return (
    <div className={`card person${hablado ? " hablado" : ""}`}>
      <button type="button" className="resumen" onClick={alAbrir} aria-expanded={abierto}>
        <Foto url={foto} nombre={a.nombre} grande={abierto} />
        <span className="head">
          <span className="name">
            {puesto != null && <span className="muted puesto">{puesto}. </span>}
            {a.nombre ?? a.slack_user_id}
          </span>
          {hablado
            ? <span className="pill contactado">Talked</span>
            : a.tipo === "cliente"
              ? <span className="pill cliente">Client</span>
            : a.tipo !== "prospecto"
              ? <span className="pill aparte">{TIPO_LABELS[a.tipo]}</span>
            : a.dossier_version != null || a.puntos > 0
              ? <span className={`pill puntos ${nivelPuntos(a.puntos)}`}>Score {a.puntos}</span>
              : <span className="pill">No dossier</span>}
        </span>
        <span className="muted">
          {[cargo, empresa].filter(Boolean).join(" · ") || "—"}
        </span>
        {tamano && <span className="tamano">{tamano}</span>}
        {acierto && !abierto && (
          <span className="acierto"><b>{acierto.etiqueta}:</b> {acierto.texto}</span>
        )}
        {yaConocido(a) && (
          <span className="conocido">
            Met before{a.crm_empresa ? `: ${a.crm_empresa} has a deal in HubSpot` : ""}
          </span>
        )}
        {a.tipo === "cliente" && (
          <span className="conocido">
            Client{a.crm_empresa ? `: ${a.crm_empresa}` : ""}
          </span>
        )}
        {a.tipo === "prospecto" && razones.map((r) => <span key={r} className="razon">{r}</span>)}
        {dm && !abierto && (
          <span className={`dm${deboRespuesta(dm) ? " debo" : ""}`}>{dmLinea(dm)}</span>
        )}
        {a.estado === "descartado" && <span className="muted">Discarded in the panel</span>}
        {notas.length > 0 && !abierto && (
          <span className="muted">📝 {notas[notas.length - 1].texto}</span>
        )}
      </button>

      {abiertas.length > 0 && (
        <div className="vacantes">
          {abiertas.map((v) => (
            <a key={v.url} href={v.url} target="_blank" rel="noreferrer" className="vacante">
              <span className="titulo">Open role: {v.titulo}</span>
              <span className="sitio">View on {v.sitio} ↗</span>
            </a>
          ))}
          <span className="muted comprobado">
            ✓ Confirmed open {a.vacantes_at ? hace(a.vacantes_at) : "today"}
          </span>
        </div>
      )}
      {sinComprobar.length > 0 && (
        <div className="vacantes">
          {sinComprobar.map((v, i) => (
            <a key={v.url} href={v.url} target="_blank" rel="noreferrer"
              className="vacante dudosa">
              <span className="titulo">
                {i === 0 && roles ? `Not verified: ${roles}` : "Not verified: another posting"}
              </span>
              <span className="sitio">View on {v.sitio} ↗</span>
            </a>
          ))}
          <span className="muted comprobado">Seen when we researched them. It may be closed.</span>
        </div>
      )}
      {cerrada && (
        <div className="vacantes">
          <span className="muted comprobado">
            {cerrada} (checked {a.vacantes_at ? hace(a.vacantes_at) : "today"})
          </span>
        </div>
      )}

      {abierto && (
        <div className="detalle">
          {a.senal_cita && (
            <blockquote>
              “{a.senal_cita}” <span className="muted">— in the club, {hace(a.senal_at)}</span>
            </blockquote>
          )}
          {verDms && (
            <p className={dm ? `dm${deboRespuesta(dm) ? " debo" : ""}` : "muted"}>
              {dm ? dmDetalle(dm) : "No recent DMs with them."}
              <span className="muted"> Private: not shown to the rest of the team here.</span>
            </p>
          )}
          {a.resumen && <p>{a.resumen}</p>}
          {a.tipo === "prospecto" && (
            <p className="muted">
              Score {a.puntos} of 100 (higher is better)
              {a.encaje != null && <> · Fit {a.encaje} of 3</>}
            </p>
          )}
          {a.razon && <p className="muted">Fit: {a.razon}</p>}
          <p className="muted">
            {[a.sector, a.ubicacion, a.estado ? estadoLabel(a.estado) : null]
              .filter(Boolean).join(" · ")}
            {pendiente && <> {pendiente}.</>}
          </p>
          <p className="muted">
            {tamano
              ? <>Company size: <strong>{tamano}</strong> (source: {fuenteTamano})</>
              : "Company size: no reliable number found"}
          </p>
          <p className="enlaces">
            {linkedin && (
              <a href={linkedin} target="_blank" rel="noreferrer">
                {perfil ? "LinkedIn profile" : "Find on LinkedIn"}
              </a>
            )}
            {a.prospect_id && <Link href={`/personas/${a.prospect_id}`}>Full dossier</Link>}
          </p>

          {publicaciones && (
            publicaciones.length > 0 ? (
              <>
                <p className="muted">What they&apos;ve posted</p>
                <ul className="publicaciones">
                  {publicaciones.map((p) => (
                    <Mensaje key={`${p.channel_id}${p.ts}`} p={p} teamId={teamId} />
                  ))}
                </ul>
              </>
            ) : <p className="muted">No posts read yet.</p>
          )}

          {notas.length > 0 && (
            <ul className="notas">
              {notas.map((n) => (
                <li key={n.id}>
                  {n.texto} <span className="muted">— {hace(n.created_at)}</span>
                </li>
              ))}
            </ul>
          )}
          <textarea
            value={texto} onChange={(e) => setTexto(e.target.value)} rows={3} maxLength={4000}
            placeholder="Note (tap the mic on your keyboard to dictate)"
            aria-label={`Note about ${a.nombre ?? "this person"}`}
          />
          <div className="actions">
            <button type="button" className="primary" disabled={!texto.trim()}
              onClick={() => alApuntar(texto, () => setTexto(""))}>
              Save note
            </button>
            <button type="button" onClick={() => alMarcar(!hablado)}>
              {hablado ? "Undo talked" : "Mark as talked"}
            </button>
          </div>
          {hubspot && (
            <EnHubspot hubspot={hubspot} usuario={a.slack_user_id} hablado={hablado} notas={notas} />
          )}
          <p className="muted tipo">
            {a.tipo === "prospecto"
              ? <>Not a prospect?{" "}
                <button type="button" className="link" onClick={() => alCambiarTipo("competidor")}>
                  Mark as competitor
                </button>{" · "}
                <button type="button" className="link" onClick={() => alCambiarTipo("club")}>
                  Mark as club staff
                </button>{" · "}
                <button type="button" className="link" onClick={() => alCambiarTipo("cliente")}>
                  Mark as client
                </button></>
              : <>{TIPO_LABELS[a.tipo]}: left out of the prospect ranking.{" "}
                <button type="button" className="link" onClick={() => alCambiarTipo("prospecto")}>
                  This is a prospect
                </button></>}
          </p>
        </div>
      )}
    </div>
  );
}
