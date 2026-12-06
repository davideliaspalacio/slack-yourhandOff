import Link from "next/link";
import { notFound } from "next/navigation";
import { acceso } from "@/lib/acceso";
import {
  ESTADOS_EDITABLES, accionLabel, alertaLabel, bandLabel, canalLabel, empresaVisible,
  enlaceDm, estadoLabel, fecha, fechaDesdeTs, hace, jobStatusLabel, motivoDescarteLabel,
  reasonLabel, tipoSenalLabel, ultimoDeLabel, usd,
} from "@/lib/format";
import { busquedaLinkedin, perfilLinkedin } from "@/lib/linkedin";
import { cambiarEstado, volverAInvestigar } from "../../acciones";
import { SinAcceso } from "../../SinAcceso";
import { AyudarResearchForm } from "./AyudarResearchForm";
import { CopiarSugerencia } from "./CopiarSugerencia";

type Senal = { hecho?: string; fuente?: string };
type Lugar = { ciudad?: string; region?: string; pais?: string };
// Lo que guarda handoff_agent.tools.enrichment.normalise: datos de un
// proveedor externo, sin fuente citable y a veces contradictorios entre sí.
type DatosProveedor = {
  empleados_linkedin?: number;
  empleados_crm?: number;
  rango_empleados?: { min?: number; max?: number };
  empleados_por_area?: Record<string, number>;
  evolucion_mensual?: { mes: string; empleados: number }[];
  // porcentaje ya viene en puntos porcentuales (0.14 = 0,14 %).
  crecimiento?: { meses: number; cambio_neto: number; porcentaje: number }[];
  ingresos_anuales_usd?: number;
  anio_fundacion?: number;
  sede?: Lugar;
  ubicacion_linkedin?: Lugar;
  linkedin_url?: string;
  seguidores_linkedin?: number;
  antiguedad_media?: string;
  consultado?: string;
};
// Crecimiento a 12 meses calculado de la serie mensual: es el dato coherente
// con el recuento de empleados; el `crecimiento` del proveedor usa otra base.
function crecimientoSerie(serie?: { mes: string; empleados: number }[]) {
  if (!serie || serie.length < 13) return null;
  const antes = serie[serie.length - 13];
  const ahora = serie[serie.length - 1];
  if (!antes.empleados) return null;
  const pct = ((ahora.empleados - antes.empleados) * 100) / antes.empleados;
  return { antes, ahora, pct };
}

type Dossier = {
  persona?: { nombre?: string; cargo?: string; fuente?: string };
  empresa?: { nombre?: string; dominio?: string; sector?: string; empleados_aprox?: number;
              ubicacion?: string; descripcion?: string; fuentes?: string[] };
  contratacion?: { vacantes_abiertas?: number; roles?: string[]; roles_deslocalizables?: string[] };
  senales_contexto?: Senal[];
  encaje_handoff?: { puntuacion?: number; razon?: string };
  huecos?: string[];
  resumen?: string;
  datos_proveedor?: DatosProveedor;
  // Puesto por research/worker.py cuando la web se adivinó y no se pudo
  // confirmar (research/gather.py `_confirm_domain`): el modelo nunca escribe
  // esta clave.
  empresa_no_confirmada?: { dominio_adivinado?: string };
};
// Las 6 filas de la primera prueba guardan URLs sueltas; las demás, objetos.
type Fuente = string | { url: string; kind?: string; title?: string };

// El portal de HubSpot de Handoff: lo único que hace falta para construir el
// enlace a una ficha. No es un secreto (está en la migración 0035), pero se
// puede cambiar sin tocar código si algún día el portal es otro.
const HUBSPOT_PORTAL = process.env.HUBSPOT_PORTAL_ID ?? "245974710";
const hubspotUrl = (tipo: "0-1" | "0-2", id: string) =>
  `https://app.hubspot.com/contacts/${HUBSPOT_PORTAL}/record/${tipo}/${id}`;

// prospects.hubspot_estado / hubspot_motivo (migración 0035, crm/hubspot_sync.py).
// Los motivos los escribe el worker en inglés; aquí solo se explican los que
// significan "se hizo, pero dejando algo fuera a propósito".
const MOTIVO_HUBSPOT_LABELS: Record<string, string> = {
  no_dossier: "no dossier yet",
  state_not_syncable: "not contacted yet",
  degraded_dossier: "the research came back degraded",
  no_evidence: "the fit score has no evidence behind it",
  no_company_and_no_contact: "no confirmed website and no work email",
  private_data_blocked: "it would have carried private community data",
  sync_failed: "HubSpot kept failing",
  "company_skipped: domain not confirmed":
    "contact and note only — the website was never confirmed, so no company was created",
  "company_skipped: no domain on file":
    "contact and note only — there is no website on file",
  "contact_skipped: free-mail address":
    "company and note only — the address is a personal one, so the contact is left to you",
  "contact_skipped: no email on file":
    "company and note only — there is no email on file",
};
const motivoHubspot = (motivo: string | null) =>
  motivo ? (MOTIVO_HUBSPOT_LABELS[motivo] ?? motivo) : null;
// Los mismos dos estados que sincroniza el worker (crm/hubspot_sync.py).
const ESTADOS_SINCRONIZABLES_HUBSPOT = ["contactado", "cliente"];

export default async function Persona(props: PageProps<"/personas/[id]">) {
  const { id } = await props.params;
  const { supabase, user, allowed } = await acceso();
  // RLS devuelve vacío tanto si la persona no existe como si quien mira no está
  // en panel_users: solo en el primer caso es un 404.
  if (!allowed) return <SinAcceso email={user?.email} />;
  const { data: p } = await supabase.from("prospects").select("*").eq("id", id).maybeSingle();
  if (!p) notFound();

  const [
    dossier, mensajes, entregas, acciones, cola, llm, otros, pedidos, conversacion,
  ] = await Promise.all([
    supabase.from("dossiers").select("version, content, sources, created_at")
      .eq("prospect_id", id).order("version", { ascending: false }).limit(1).maybeSingle(),
    supabase.from("slack_messages").select("channel_id, ts, text, status, created_at")
      .eq("user_id", p.slack_user_id).order("created_at", { ascending: false }).limit(20),
    // Sin los apuntes `repite_de` (0040): una versión nueva del dossier cubierta por
    // una tarjeta que ya había salido no es otro aviso, y aquí se lista lo que salió.
    supabase.from("deliveries").select("kind, band, created_at")
      .eq("prospect_id", id).is("detail->>repite_de", null)
      .order("created_at", { ascending: false }),
    supabase.from("agent_actions").select("action, created_at")
      .eq("prospect_id", id).order("created_at", { ascending: false }).limit(30),
    supabase.from("research_jobs").select("reason, status, attempts, last_error, created_at")
      .eq("slack_user_id", p.slack_user_id).order("created_at", { ascending: false }).limit(10),
    supabase.from("llm_calls").select("cost_usd").eq("prospect_id", id),
    supabase.from("cost_events").select("cost_usd").eq("prospect_id", id),
    // Lo que la persona pidió en Slack (signals/): solo las detectadas.
    supabase.from("message_signals")
      .select("id, created_at, tipo, cita, alerta_estado, alerta_motivo")
      .eq("prospect_id", id).eq("detectada", true)
      .order("created_at", { ascending: false }).limit(10),
    // El rastro del mensaje directo con esta persona (dm_rastro, 0027): con
    // quién, cuándo fue el último mensaje y quién lo escribió. Nunca el texto:
    // el rastro no lo guarda. Se busca por slack_user_id, que no cambia aunque
    // el enlace con el prospect se haga más tarde.
    supabase.from("dm_rastro")
      .select("dm_id, team_id, ultimo_ts, ultimo_de, avisado_ts")
      .eq("slack_user_id", p.slack_user_id).maybeSingle(),
  ]);
  // Nombres de canal (los pone el worker, con una llamada de solo lectura a Slack): son
  // pocos y se traen todos de una vez.
  // La respuesta sugerida para esa conversación (dm_sugerencias, 0031) y si leer el
  // texto de los DMs está encendido. El panel nunca ve el texto de la conversación
  // (dm_mensajes no tiene permisos para él): solo la sugerencia y su línea de contexto.
  const [{ data: sugerida }, { data: textoActivo }] = await Promise.all([
    conversacion.data
      ? supabase.from("dm_sugerencias").select("ultimo_ts, contexto, sugerencia, created_at")
          .eq("dm_id", conversacion.data.dm_id).maybeSingle()
      : Promise.resolve({ data: null }),
    supabase.from("config").select("value").eq("key", "dm_texto_activo").maybeSingle(),
  ]);
  const leeTexto = textoActivo?.value === true;
  const { data: nombresCanal } = await supabase.from("canales").select("channel_id, nombre");
  const nombrePorCanal = new Map(
    (nombresCanal ?? []).map((c) => [c.channel_id as string, c.nombre as string | null]),
  );

  const d = (dossier.data?.content ?? {}) as Dossier;
  const fuentes = (dossier.data?.sources ?? []) as Fuente[];
  const gasto = [...(llm.data ?? []), ...(otros.data ?? [])]
    .reduce((s, r) => s + Number(r.cost_usd), 0);
  const abierta = (cola.data ?? []).some((j) => j.status === "pendiente" || j.status === "en_curso");
  // El LinkedIn de la persona (lib/linkedin.ts): su perfil si el research o el equipo lo
  // tienen; si no, una búsqueda con su nombre y su empresa, dicha como búsqueda.
  const perfil = perfilLinkedin(d.persona?.fuente, p.research_links);
  const busqueda = perfil ? null : busquedaLinkedin(
    p.full_name ?? d.persona?.nombre,
    p.company_name_override ?? d.empresa?.nombre ?? p.company_name,
  );

  return (
    <>
      <p><Link href="/personas">← People</Link></p>
      <h1>{p.full_name ?? p.slack_user_id}
        {d.persona?.cargo && <span className="muted"> — {d.persona.cargo}</span>}</h1>
      {perfil && (
        <p>LinkedIn: <a href={perfil} target="_blank" rel="noreferrer">{perfil}</a></p>
      )}
      {busqueda && (
        <p className="muted">
          No LinkedIn profile on file —{" "}
          <a href={busqueda} target="_blank" rel="noreferrer">search for them on LinkedIn</a>{" "}
          (a search, not a confirmed profile).
        </p>
      )}

      {(pedidos.data ?? []).length > 0 && (
        <div className="card asked">
          <h2 style={{ marginTop: 0 }}>What they asked</h2>
          <ul className="plain">
            {pedidos.data!.map((s) => (
              <li key={s.id}>
                <span className="pill signal">{tipoSenalLabel(s.tipo)}</span>{" "}
                <span className="muted">{fecha(s.created_at)} · {alertaLabel(s.alerta_estado, s.alerta_motivo)}</span>
                {/* La cita es texto de un tercero: siempre como texto, nunca HTML ni enlace. */}
                <blockquote>“{s.cita}”</blockquote>
              </li>
            ))}
          </ul>
        </div>
      )}

      {conversacion.data && (() => {
        const dm = conversacion.data;
        const cuando = fechaDesdeTs(dm.ultimo_ts as string | null);
        const enlace = enlaceDm(dm.team_id as string | null, dm.dm_id as string | null);
        const esperando = dm.ultimo_de === "otro";
        // Escrita para un mensaje anterior: llegó otro después y la siguiente alerta
        // traerá una nueva. Se enseña igual, avisando.
        const atrasada = sugerida && sugerida.ultimo_ts !== dm.ultimo_ts;
        return (
          <div className="card conversation">
            <h2 style={{ marginTop: 0 }}>Conversation</h2>
            <p>
              {ultimoDeLabel(dm.ultimo_de as string | null)}
              {cuando && <> · {hace(cuando)} <span className="muted">({fecha(cuando)})</span></>}
              {esperando && <> · <span className="pill awaiting">awaiting your reply</span></>}
            </p>
            {sugerida && (
              <>
                <h3 style={{ marginBottom: 4 }}>Suggested reply</h3>
                {/* Escrito por un modelo a partir de un tercero: siempre como texto. */}
                <p style={{ margin: "4px 0" }}><span className="muted">Where it stands:</span>{" "}
                  {sugerida.contexto}</p>
                <CopiarSugerencia texto={sugerida.sugerencia as string} />
                <p className="muted">
                  Written by the agent {hace(sugerida.created_at as string)} — review it before
                  sending. Nothing is ever sent for you.
                  {atrasada && " A newer message arrived after it was written; the next alert will bring a fresh one."}
                </p>
              </>
            )}
            <p className="muted">
              {leeTexto
                ? "The agent reads this conversation only to suggest a reply; the messages themselves are never shown here."
                : "Only the timing is tracked — what was said in a direct message is not read."}
            </p>
            {enlace && (
              <p><a href={enlace} target="_blank" rel="noreferrer">Open the conversation in Slack ↗</a></p>
            )}
          </div>
        );
      })()}

      <div className="two">
        <div className="card">
          {dossier.data ? (
            <>
              <p className={`fit-${d.encaje_handoff?.puntuacion}`}>
                Fit {d.encaje_handoff?.puntuacion ?? "?"}/3</p>
              <p>{d.encaje_handoff?.razon}</p>
              <h2>Summary</h2>
              <p>{d.resumen}</p>
              <h2>Company</h2>
              <p>
                <b>{empresaVisible(d.empresa?.nombre) ?? empresaVisible(p.company_name) ?? "—"}</b>
                {d.empresa?.dominio && <> · {d.empresa.dominio}</>}
                {d.empresa?.sector && <> · {d.empresa.sector}</>}
                {d.empresa?.empleados_aprox && <> · ~{d.empresa.empleados_aprox} people</>}
                {d.empresa?.ubicacion && <> · {d.empresa.ubicacion}</>}
              </p>
              {d.empresa?.descripcion && <p className="muted">{d.empresa.descripcion}</p>}
              <h2>Hiring</h2>
              <p>
                {d.contratacion?.vacantes_abiertas != null
                  ? `${d.contratacion.vacantes_abiertas} open roles` : "Openings: no data"}
                {d.contratacion?.roles_deslocalizables?.length
                  ? ` · coverable from LATAM: ${d.contratacion.roles_deslocalizables.join(", ")}` : ""}
              </p>
              <h2>Context signals</h2>
              {d.senales_contexto?.length ? (
                <ul className="plain">
                  {d.senales_contexto.map((s, i) => (
                    <li key={i}>{s.hecho} {s.fuente && <a href={s.fuente} target="_blank" rel="noreferrer">↗</a>}</li>
                  ))}
                </ul>
              ) : <p className="muted">None.</p>}
              <h2>Gaps</h2>
              {d.huecos?.length ? (
                <ul className="plain">{d.huecos.map((h, i) => <li key={i} className="muted">{h}</li>)}</ul>
              ) : <p className="muted">None.</p>}
              <h2>Sources ({fuentes.length})</h2>
              <ul className="plain">
                {fuentes.map((f, i) => {
                  const url = typeof f === "string" ? f : f.url;
                  const label = typeof f === "string" ? f : `${f.kind ?? ""} · ${f.title || f.url}`;
                  return <li key={i}><a href={url} target="_blank" rel="noreferrer">{label}</a></li>;
                })}
              </ul>
              <p className="muted">Dossier v{dossier.data.version} · {fecha(dossier.data.created_at)}</p>
            </>
          ) : <p className="muted">No dossier yet.</p>}
        </div>

        <div style={{ display: "grid", gap: 16, alignContent: "start" }}>
          <div className="card">
            <h2 style={{ marginTop: 0 }}>Actions</h2>
            <form action={cambiarEstado} className="inline">
              <input type="hidden" name="id" value={p.id} />
              <select key={p.state} name="estado" defaultValue={ESTADOS_EDITABLES.includes(p.state) ? p.state : ""}>
                {!ESTADOS_EDITABLES.includes(p.state) && <option value="" disabled>{estadoLabel(p.state)}</option>}
                {ESTADOS_EDITABLES.map((e) => <option key={e} value={e}>{estadoLabel(e)}</option>)}
              </select>
              <button type="submit">Save</button>
            </form>
            {p.state === "descartado" && motivoDescarteLabel(p.descarte_motivo) && (
              <p className="muted">Reason: {motivoDescarteLabel(p.descarte_motivo)} (marked in Slack)</p>
            )}
            <p />
            <form action={volverAInvestigar}>
              <input type="hidden" name="id" value={p.id} />
              <button type="submit" disabled={abierta}>
                {abierta ? "Already queued" : "Research again"}
              </button>
            </form>
          </div>
          <div className="card">
            <h2 style={{ marginTop: 0 }}>Help the research</h2>
            <p>
              Website:{" "}
              {p.company_domain_override
                ? <>{p.company_domain_override} <span className="muted">(set manually)</span></>
                : p.company_domain ?? <span className="muted">No website on file.</span>}
            </p>
            <p>
              Company:{" "}
              {p.company_name_override
                ? <>{p.company_name_override} <span className="muted">(set manually)</span></>
                : empresaVisible(p.company_name) ?? <span className="muted">No company on file.</span>}
            </p>
            {d.empresa_no_confirmada?.dominio_adivinado && (
              <p className="notice">
                Company not confirmed: the guessed website ({d.empresa_no_confirmada.dominio_adivinado}){" "}
                was discarded. Set the right one below.
              </p>
            )}
            <AyudarResearchForm
              id={p.id}
              discarded={p.state === "descartado"}
              contacted={p.state === "contactado"}
              empresa={p.company_name_override ?? ""}
              dominio={p.company_domain_override ?? ""}
              links={(p.research_links as string[] | null) ?? []}
              notas={p.research_notes ?? ""}
            />
          </div>
          <div className="card">
            <h2 style={{ marginTop: 0 }}>HubSpot</h2>
            {p.hubspot_estado === "sincronizada" ? (
              <>
                <p>
                  In the CRM · <span className="muted">{fecha(p.hubspot_at)}</span>
                </p>
                <ul className="plain">
                  {p.hubspot_contact_id && (
                    <li>
                      <a href={hubspotUrl("0-1", p.hubspot_contact_id)} target="_blank"
                         rel="noreferrer">Open the contact in HubSpot ↗</a>
                    </li>
                  )}
                  {p.hubspot_company_id && (
                    <li>
                      <a href={hubspotUrl("0-2", p.hubspot_company_id)} target="_blank"
                         rel="noreferrer">Open the company in HubSpot ↗</a>
                    </li>
                  )}
                </ul>
                {p.hubspot_motivo && (
                  <p className="notice">Partly: {motivoHubspot(p.hubspot_motivo)}</p>
                )}
              </>
            ) : p.hubspot_estado === "omitida" ? (
              <p className="notice">Not sent to the CRM: {motivoHubspot(p.hubspot_motivo) ?? "unknown reason"}</p>
            ) : p.hubspot_estado === "reservada" ? (
              <p className="muted">Syncing right now…</p>
            ) : ESTADOS_SINCRONIZABLES_HUBSPOT.includes(p.state) ? (
              <p className="muted">Waiting for the next sync.</p>
            ) : (
              <p className="muted">
                People reach the CRM once they are marked as contacted — a card is
                &ldquo;look at this&rdquo;, a CRM record means someone committed to the
                relationship.
              </p>
            )}
          </div>
          <div className="card">
            <h2 style={{ marginTop: 0 }}>Spend on this person</h2>
            <p className="stat"><span className="n">{usd(gasto)}</span></p>
          </div>
          <div className="card">
            <h2 style={{ marginTop: 0 }}>History</h2>
            <ul className="plain">
              {(entregas.data ?? []).map((e, i) => (
                <li key={`e${i}`}>Notice {e.kind} ({bandLabel(e.band)}) · <span className="muted">{fecha(e.created_at)}</span></li>
              ))}
              {(cola.data ?? []).map((j, i) => (
                <li key={`j${i}`}>Research {reasonLabel(j.reason)}: {jobStatusLabel(j.status)}
                  {j.last_error && <span className="muted"> — {j.last_error}</span>} ·{" "}
                  <span className="muted">{fecha(j.created_at)}</span></li>
              ))}
              {(acciones.data ?? []).map((a, i) => (
                <li key={`a${i}`}>{accionLabel(a.action)} · <span className="muted">{fecha(a.created_at)}</span></li>
              ))}
            </ul>
          </div>
        </div>
      </div>

      {d.datos_proveedor && (
        <div className="card">
          <h2 style={{ marginTop: 0 }}>Provider data (unverified)</h2>
          <p className="muted">
            This comes from an external provider, without a citable source, and can contradict
            the rest of the dossier (for example, a different headquarters or employee count).
          </p>
          <p>
            {d.datos_proveedor.empleados_linkedin != null && (
              <>Employees per LinkedIn: {d.datos_proveedor.empleados_linkedin.toLocaleString("en-US")}<br /></>
            )}
            {d.datos_proveedor.empleados_crm != null
              && d.datos_proveedor.empleados_crm !== d.datos_proveedor.empleados_linkedin && (
              <>Employees per the CRM: {d.datos_proveedor.empleados_crm.toLocaleString("en-US")}<br /></>
            )}
            {d.datos_proveedor.rango_empleados
              && (d.datos_proveedor.rango_empleados.min != null
                || d.datos_proveedor.rango_empleados.max != null) && (
              <>Range: {d.datos_proveedor.rango_empleados.min ?? "?"}–{d.datos_proveedor.rango_empleados.max ?? "?"}<br /></>
            )}
            {d.datos_proveedor.ingresos_anuales_usd != null && (
              <>Annual revenue: {usd(d.datos_proveedor.ingresos_anuales_usd, 0)}<br /></>
            )}
            {d.datos_proveedor.anio_fundacion != null && (
              <>Founded in {d.datos_proveedor.anio_fundacion}<br /></>
            )}
            {d.datos_proveedor.sede && (
              <>Headquarters (CRM): {[d.datos_proveedor.sede.ciudad, d.datos_proveedor.sede.region, d.datos_proveedor.sede.pais]
                .filter(Boolean).join(", ")}<br /></>
            )}
            {d.datos_proveedor.ubicacion_linkedin && (
              <>Location per LinkedIn: {[
                d.datos_proveedor.ubicacion_linkedin.ciudad,
                d.datos_proveedor.ubicacion_linkedin.region,
                d.datos_proveedor.ubicacion_linkedin.pais,
              ].filter(Boolean).join(", ")}<br /></>
            )}
            {d.datos_proveedor.linkedin_url?.startsWith("https://www.linkedin.com/company/") && (
              <>LinkedIn: <a href={d.datos_proveedor.linkedin_url} target="_blank" rel="noreferrer">
                {d.datos_proveedor.linkedin_url}</a><br /></>
            )}
            {d.datos_proveedor.seguidores_linkedin != null && (
              <>LinkedIn followers: {d.datos_proveedor.seguidores_linkedin.toLocaleString("en-US")}<br /></>
            )}
            {d.datos_proveedor.antiguedad_media && (
              <>Average team tenure: {d.datos_proveedor.antiguedad_media}<br /></>
            )}
          </p>
          {d.datos_proveedor.empleados_por_area
            && Object.keys(d.datos_proveedor.empleados_por_area).length > 0 && (
            <>
              <h3>Employees by department</h3>
              <table><tbody>
                {Object.entries(d.datos_proveedor.empleados_por_area)
                  .sort((a, b) => b[1] - a[1])
                  .map(([area, n]) => (
                    <tr key={area}>
                      <td>{area.replace(/_/g, " ")}</td>
                      <td>{n.toLocaleString("en-US")}</td>
                    </tr>
                  ))}
              </tbody></table>
            </>
          )}
          {(() => {
            const serie = crecimientoSerie(d.datos_proveedor.evolucion_mensual);
            return serie ? (
              <p>
                Headcount over 12 months: {serie.antes.empleados.toLocaleString("en-US")} ({serie.antes.mes})
                {" → "}{serie.ahora.empleados.toLocaleString("en-US")} ({serie.ahora.mes}),{" "}
                {serie.pct >= 0 ? "+" : ""}{serie.pct.toFixed(0)}%
              </p>
            ) : null;
          })()}
          {d.datos_proveedor.crecimiento?.length ? (
            <>
              <h3>Headcount growth</h3>
              <ul className="plain">
                {d.datos_proveedor.crecimiento.map((c, i) => (
                  <li key={i}>
                    {c.meses} months: {c.cambio_neto >= 0 ? "+" : ""}{c.cambio_neto}
                    {" "}({c.porcentaje.toFixed(2)}% per provider)
                  </li>
                ))}
              </ul>
            </>
          ) : null}
          {d.datos_proveedor.consultado && (
            <p className="muted">Retrieved on {d.datos_proveedor.consultado}</p>
          )}
        </div>
      )}

      <h2>Messages in the Founders Club</h2>
      {(mensajes.data ?? []).length ? (
        <table><tbody>
          {mensajes.data!.map((m) => (
            <tr key={`${m.channel_id}${m.ts}`}>
              <td>{m.text}</td>
              <td className="muted">{canalLabel(m.channel_id, nombrePorCanal.get(m.channel_id))}</td>
              <td className="muted">{fecha(m.created_at)}</td>
            </tr>
          ))}
        </tbody></table>
      ) : <p className="muted">None read yet.</p>}
    </>
  );
}
