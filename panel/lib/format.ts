export const usd = (n: number | string | null | undefined, digits = 4) =>
  `$${Number(n ?? 0).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;

export const fecha = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short" }) : "—";

// Valores tal cual se guardan en la base (RLS en supabase/migrations/0006_panel.sql).
export const ESTADOS = ["nuevo", "investigado", "incompleto", "contactado", "cliente", "descartado"];
// El panel puede fijar todos menos 'incompleto', que lo decide el research.
export const ESTADOS_EDITABLES = ["nuevo", "investigado", "contactado", "cliente", "descartado"];

// Etiquetas en inglés para lo que se guarda en español. Solo para mostrar:
// nunca se comparan ni se envían a la base, que sigue viendo los valores de arriba.
const ESTADO_LABELS: Record<string, string> = {
  nuevo: "New",
  investigado: "Researched",
  incompleto: "Incomplete",
  contactado: "Contacted",
  cliente: "Client",
  descartado: "Discarded",
};
export const estadoLabel = (estado: string) => ESTADO_LABELS[estado] ?? estado;

// Por qué se descartó a alguien (prospects.descarte_motivo, 0052). Solo hay un motivo:
// "Not qualified", pulsado en el menú del resumen del día en Slack. Un descarte sin
// motivo no dice nada más que "Discarded".
const MOTIVO_DESCARTE_LABELS: Record<string, string> = {
  no_califica: "Not qualified",
};
export const motivoDescarteLabel = (motivo: string | null | undefined) =>
  motivo ? MOTIVO_DESCARTE_LABELS[motivo] ?? null : null;

// research_jobs.reason (check en supabase/migrations/0004_slack_ingest.sql).
const REASON_LABELS: Record<string, string> = {
  mensaje: "Message",
  miembro_nuevo: "New member",
  manual: "Manual",
  // 0013: el decisor de una vacante del radar. Faltaba aquí y salía el valor crudo.
  radar: "Target account radar",
};
export const reasonLabel = (reason: string) => REASON_LABELS[reason] ?? reason;

// research_jobs.status.
const JOB_STATUS_LABELS: Record<string, string> = {
  pendiente: "Pending",
  en_curso: "In progress",
  hecho: "Done",
  fallido: "Failed",
};
export const jobStatusLabel = (status: string) => JOB_STATUS_LABELS[status] ?? status;

// deliveries.band.
const BAND_LABELS: Record<string, string> = {
  alta: "High",
  media: "Medium",
  baja: "Low",
};
export const bandLabel = (band: string) => BAND_LABELS[band] ?? band;

// agent_actions.action: solo se mapean los nombres conocidos (ver
// ledger.record_action en el resto del repo); lo demás se muestra tal cual.
const ACTION_LABELS: Record<string, string> = {
  run_budget: "Budget check",
  research_errores: "Research errors",
  seguimiento_cortado: "Follow-up cut short",
  seguimiento_descartado: "Follow-up discarded",
  research_incompleto: "Incomplete research",
  leer_sitio: "Site read",
  alerta_operativa: "Operational alert",
  buscar_ofertas: "Job search",
  enriquecimiento_fallido: "Enrichment failed",
  buscar_web: "Web search",
  boton_pulsado: "Button pressed",
  digest_detenido: "Digest stopped",
  digest_fallido: "Digest failed",
  digest_enviado: "Digest sent",
  entrega_detenida: "Delivery stopped",
  entrega_reserva_atascada: "Delivery reservation stuck",
  entrega_fallida: "Delivery failed",
  sms_detenido: "SMS stopped",
  sms_fallido: "SMS failed",
  mcp_escritura: "Changed from Claude",
  seguimiento_resumen: "Follow-up summary posted",
  seguimiento_avisado: "Follow-up reminded",
  seguimiento_parada: "Follow-ups stopped",
  seguimiento_fallido: "Follow-up summary failed",
};
export const accionLabel = (action: string) => ACTION_LABELS[action] ?? action;

// Radar de cuentas objetivo (supabase/migrations/0012_radar_cuentas.sql).

// Hace cuánto, en inglés y en palabras ("3 hours ago", "yesterday").
const RELATIVO = new Intl.RelativeTimeFormat("en-US", { numeric: "auto" });
export const hace = (iso: string | null | undefined) => {
  if (!iso) return "—";
  const segundos = (new Date(iso).getTime() - Date.now()) / 1000;
  const pasos: [Intl.RelativeTimeFormatUnit, number][] = [
    ["year", 31536000], ["month", 2592000], ["week", 604800],
    ["day", 86400], ["hour", 3600], ["minute", 60],
  ];
  for (const [unidad, s] of pasos) {
    if (Math.abs(segundos) >= s) return RELATIVO.format(Math.round(segundos / s), unidad);
  }
  return "just now";
};

// Minutos enteros desde una fecha (el latido del lector de Slack, en Ajustes).
export const minutosDesde = (iso: string) =>
  Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000));

// Días enteros desde una fecha: cuánto lleva abierta una vacante.
export const diasDesde = (iso: string) =>
  Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 86400000));

// Mismo umbral que el score del radar ("abierta ≥ 30 días: +2", spec §5):
// a partir de ahí la antigüedad se enseña como señal.
export const DIAS_VACANTE_ANTIGUA = 30;

// target_accounts.source.
const FUENTE_CUENTA_LABELS: Record<string, string> = {
  manual: "Manual",
  csv: "CSV",
  hubspot: "HubSpot",
};
export const fuenteCuentaLabel = (source: string) => FUENTE_CUENTA_LABELS[source] ?? source;

// target_accounts.status.
const ESTADO_CUENTA_LABELS: Record<string, string> = {
  watching: "Watching",
  paused: "Paused",
};
export const estadoCuentaLabel = (status: string) => ESTADO_CUENTA_LABELS[status] ?? status;

// hiring_signals.sources.
const FUENTE_VACANTE_LABELS: Record<string, string> = {
  linkedin: "LinkedIn",
  indeed: "Indeed",
  careers: "Careers page",
};
export const fuenteVacanteLabel = (source: string) => FUENTE_VACANTE_LABELS[source] ?? source;

// hiring_signals.status.
const ESTADO_SENAL_LABELS: Record<string, string> = {
  new: "New",
  pursued: "Pursued",
  dismissed: "Dismissed",
  snoozed: "Snoozed",
  researching: "Researching",
  ready: "Ready",
  task_created: "Task created",
};
export const estadoSenalLabel = (status: string) => ESTADO_SENAL_LABELS[status] ?? status;

// Un snooze vencido vuelve a ser una señal nueva a ojos del panel; la base la
// sigue guardando como 'snoozed' hasta que alguien actúe sobre ella.
export const estadoSenalVisible = (s: { status: string; snoozed_until: string | null }) =>
  s.status === "snoozed" && (!s.snoozed_until || new Date(s.snoozed_until).getTime() <= Date.now())
    ? "new" : s.status;

// Qué botones admite cada estado guardado: lo mismo que comprueba
// panel_accion_senal, para no enseñar botones que la base rechazaría.
export const ACCIONES_SENAL: Record<string, readonly ("pursue" | "dismiss" | "snooze")[]> = {
  new: ["pursue", "dismiss", "snooze"],
  snoozed: ["pursue", "dismiss", "snooze"],
  pursued: ["dismiss", "snooze"],
  dismissed: ["pursue", "snooze"],
};

// Un nombre de empresa que en realidad es un trozo de enlace pegado en el
// título de Slack ("ingweim?si=BA7P…"). Es solo para mostrar: se enseña "—" y
// el dato guardado no se toca. No se rechaza "&" suelto para no esconder
// nombres legítimos como "AT&T"; una query string ya cae por el "=" o el "?".
export const empresaVisible = (nombre: string | null | undefined): string | null => {
  const n = nombre?.trim();
  if (!n) return null;
  if (n.includes("://") || /[?=]/.test(n) || n.toLowerCase().startsWith("www.")) return null;
  if (!/\s/.test(n) && n.length > 40) return null;
  return n;
};

// El motivo del encaje, recortado para una tarjeta: corta en el último espacio
// que cabe y añade "…". Sin romper una palabra por la mitad.
export const recortar = (texto: string | null | undefined, max = 140): string => {
  const t = (texto ?? "").replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  const corte = t.slice(0, max);
  const espacio = corte.lastIndexOf(" ");
  return `${(espacio > max * 0.6 ? corte.slice(0, espacio) : corte).replace(/[\s.,;:]+$/, "")}…`;
};

// Marca de tiempo (ms) de hace N días: el corte de "investigada hace poco".
export const haceDias = (dias: number) => Date.now() - dias * 86400000;

// message_signals.tipo (supabase/migrations/0021_senales_mensaje.sql).
const TIPO_SENAL_LABELS: Record<string, string> = {
  contratacion: "Hiring",
  soporte: "Support",
  operaciones: "Operations",
  asistente: "Assistant",
  back_office: "Back office",
  ventas: "Sales",
  reclutamiento: "Recruiting",
  contabilidad: "Accounting",
  desarrollo: "Development",
};
export const tipoSenalLabel = (tipo: string | null) =>
  tipo ? (TIPO_SENAL_LABELS[tipo] ?? tipo.replace(/_/g, " ")) : "—";

// message_signals.alerta_motivo (signals/alertas.py): por qué no se publicó.
const MOTIVO_ALERTA_LABELS: Record<string, string> = {
  too_old: "message too old",
  discarded: "person was discarded",
  same_person_window: "already alerted for this person recently",
  test_mode: "test person",
  publish_failed: "Slack publish failed",
  thread_low_confidence: "reply in a thread, not a clear enough need",
  thread_same_person: "already alerted for this person in this thread",
};

// message_signals.alerta_estado: null y 'reservada' son "todavía no salió".
export const alertaLabel = (estado: string | null, motivo: string | null) => {
  if (estado === "publicada") return "Alert posted in Slack";
  if (estado === "omitida") {
    return `No alert sent${motivo ? `: ${MOTIVO_ALERTA_LABELS[motivo] ?? motivo}` : ""}`;
  }
  return "Alert pending";
};

// Una señal detectada cuenta como "pidió algo" en Today durante esta ventana.
export const DIAS_SENAL_RECIENTE = 7;

// Cómo se ve un canal de Slack: su nombre (tabla `canales`, migración 0025) cuando el
// worker ya lo sabe, y el código si no, que es lo único que hay. `conCodigo` añade el
// código entre paréntesis donde haga falta para editarlo o buscarlo en Slack.
export const canalLabel = (channelId: string, nombre?: string | null, conCodigo = false) => {
  const limpio = (nombre ?? "").trim().replace(/^#/, "");
  if (!limpio) return channelId;
  return conCodigo ? `#${limpio} (${channelId})` : `#${limpio}`;
};

// Mensajes directos: el rastro (dm_rastro, migración 0027) guarda la marca de
// tiempo de Slack, que es un epoch en segundos con decimales ("1700000000.000100").
export const fechaDesdeTs = (ts: string | null | undefined): string | null => {
  const segundos = Number(ts);
  if (!ts || !Number.isFinite(segundos) || segundos <= 0) return null;
  return new Date(segundos * 1000).toISOString();
};

// dm_rastro.ultimo_de: quién escribió el último mensaje de la conversación.
export const ultimoDeLabel = (de: string | null | undefined) =>
  de === "dueno" ? "You wrote last" : de === "otro" ? "They replied last" : "—";

// El enlace que abre la conversación en Slack. Sin el código del workspace (que
// el worker guarda con el rastro) no hay enlace: se enseña la sección sin él.
export const enlaceDm = (teamId: string | null | undefined, dmId: string | null | undefined) =>
  teamId && dmId ? `https://app.slack.com/client/${teamId}/${dmId}` : null;

// Vista de chat (app/(panel)/chat): la hora de un mensaje y el día al que pertenece,
// las dos a partir de la marca de Slack. La hora va junto al mensaje y el día en el
// separador de cada jornada, como en Slack, para no repetir la fecha en cada línea.
export const horaDesdeTs = (ts: string | null | undefined) => {
  const iso = fechaDesdeTs(ts);
  return iso
    ? new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })
    : "—";
};

export const diaDesdeTs = (ts: string | null | undefined) => {
  const iso = fechaDesdeTs(ts);
  return iso
    ? new Date(iso).toLocaleDateString("en-US",
        { weekday: "short", month: "short", day: "numeric", year: "numeric" })
    : "Unknown date";
};

// Cuántas respuestas tiene un hilo, en inglés y con el singular cuando toca.
export const respuestasLabel = (n: number) => (n === 1 ? "1 reply" : `${n} replies`);
