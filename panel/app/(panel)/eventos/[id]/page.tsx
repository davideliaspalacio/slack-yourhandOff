import Link from "next/link";
import { notFound } from "next/navigation";
import { acceso } from "@/lib/acceso";
import {
  type Asistente, type Nota, dmsPorPersona, fotoSegura, publicacionesPorPersona,
} from "@/lib/evento";
import { canalLabel, hace } from "@/lib/format";
import { SinAcceso } from "../../SinAcceso";
import type { EstadoHubspot, Hubspot } from "./EnHubspot";
import { ListaEvento } from "./ListaEvento";

type FilaHubspot = {
  slack_user_id: string; hubspot_estado: EstadoHubspot["estado"]; hubspot_at: string | null;
  hubspot_error: string | null; hubspot_contact_id: string | null;
  hubspot_encuentro_at: string | null; hubspot_encuentro_note_id: string | null;
};
type NotaSinEscribir = { id: string; slack_user_id: string; hubspot_at: string | null };

// El mismo rato que espera el worker (crm/hubspot_evento.py) antes de dar por perdida
// una reserva: una nota reservada hace más y sin id ya no se va a escribir sola.
const MINUTOS_SIN_CONFIRMAR = 15;
const reservadaHaceRato = (iso: string | null) =>
  iso != null && Date.now() - new Date(iso).getTime() > MINUTOS_SIN_CONFIRMAR * 60000;

// PostgREST corta cada respuesta en 1000 filas: se pide por páginas hasta que una viene
// corta. null si alguna página falla.
async function todas<T>(
  pagina: (desde: number, hasta: number) => PromiseLike<{ data: unknown; error: unknown }>,
): Promise<T[] | null> {
  const filas: T[] = [];
  for (let desde = 0; ; desde += 1000) {
    const { data, error } = await pagina(desde, desde + 999);
    if (error || !Array.isArray(data)) return null;
    filas.push(...(data as T[]));
    if (data.length < 1000) return filas;
  }
}

export default async function Evento(props: PageProps<"/eventos/[id]">) {
  const { id } = await props.params;
  const { supabase, user, allowed } = await acceso();
  // Sin permiso RLS también devuelve vacío: eso no es un 404.
  if (!allowed) return <SinAcceso email={user?.email} />;
  if (!/^[0-9a-f-]{36}$/i.test(id)) notFound();
  const { data: lista } = await supabase.from("listas_evento")
    .select("id, nombre, slack_channel_id, sincronizada_at, error").eq("id", id).maybeSingle();
  if (!lista) notFound();

  const { data: filas, error } = await supabase.from("lista_asistentes_vista")
    .select("*").eq("lista_id", id)
    .order("puntos", { ascending: false })
    .order("nombre", { ascending: true })
    // El desempate, igual que en el resumen de la noche: el Top 20 es el mismo en los dos.
    .order("slack_user_id", { ascending: true })
    .limit(2000);
  const { data: notas } = await supabase.from("lista_notas")
    .select("id, slack_user_id, texto, autor, created_at").eq("lista_id", id)
    .order("created_at", { ascending: true }).limit(5000);
  // La foto vive en la tabla, no en la vista: se pide aparte y se junta por persona.
  const { data: fotosData } = await supabase.from("lista_asistentes")
    .select("slack_user_id, foto_url").eq("lista_id", id).not("foto_url", "is", null).limit(5000);
  const fotos: Record<string, string> = {};
  for (const f of (fotosData ?? []) as { slack_user_id: string; foto_url: string }[]) {
    const segura = fotoSegura(f.foto_url);
    if (segura) fotos[f.slack_user_id] = segura;
  }
  // La historia de DMs con cada persona (0048), de una vez para toda la lista. La base
  // decide quién la ve (`panel_ve_dms`); a los demás, o si la migración aún no está,
  // les llega vacío y la lista se pinta sin esa parte.
  const [{ data: veDms }, { data: dmsData, error: dmsError }] = await Promise.all([
    supabase.rpc("panel_ve_dms"),
    supabase.rpc("panel_lista_dms", { p_lista: id }),
  ]);
  // Si la lectura falla no se pinta nada: mejor callar que decir "no hay DMs" de todos.
  const dms = veDms === true && !dmsError ? dmsPorPersona(dmsData) : null;
  // Lo que cada uno escribió en el club (0047): ya recortado a su presentación y sus
  // tres últimos mensajes. La API entrega como mucho mil filas por llamada, así que se
  // pide por páginas: con una lista grande no se queda nadie sin lo suyo. Si falla, la
  // lista sale sin esa parte.
  const PAGINA = 1000;
  let posts: unknown[] | null = [];
  for (let desde = 0; posts && desde < 10 * PAGINA; desde += PAGINA) {
    const { data, error: errorPosts } = await supabase
      .rpc("panel_lista_publicaciones", { p_lista: id }).range(desde, desde + PAGINA - 1);
    if (errorPosts || !Array.isArray(data)) { posts = null; break; }
    posts.push(...data);
    if (data.length < PAGINA) break;
  }
  // El código del workspace y el interruptor del enlace "Open in app" (0041).
  const { data: ajustes } = await supabase.from("config")
    .select("key, value").in("key", ["founders_club_team_id", "enlace_app_activo"]);
  const ajuste = new Map((ajustes ?? []).map((c) => [c.key as string, c.value as unknown]));
  const equipo = ajuste.get("founders_club_team_id");
  const teamId = ajuste.get("enlace_app_activo") !== false && typeof equipo === "string"
    ? equipo : null;
  // El estado en HubSpot (0050) también vive en las tablas, no en la vista. Si alguna
  // de estas lecturas falla, la línea de HubSpot no sale: mejor nada que algo falso.
  const enHubspot = await todas<FilaHubspot>((desde, hasta) => supabase.from("lista_asistentes")
    .select("slack_user_id, hubspot_estado, hubspot_at, hubspot_error, hubspot_contact_id, "
      + "hubspot_encuentro_at, hubspot_encuentro_note_id")
    .eq("lista_id", id)
    .or("hubspot_estado.not.is.null,hubspot_error.not.is.null,hubspot_encuentro_at.not.is.null")
    .order("slack_user_id").range(desde, hasta));
  // Las notas que AÚN no están en HubSpot, que son pocas; las ya escritas no se piden.
  const sinEscribir = await todas<NotaSinEscribir>((desde, hasta) => supabase.from("lista_notas")
    .select("id, slack_user_id, hubspot_at").eq("lista_id", id).is("hubspot_note_id", null)
    .order("id").range(desde, hasta));
  const { data: interruptores } = await supabase.from("config")
    .select("key, value").in("key", ["hubspot_activo", "hubspot_evento_activo", "kill_switch"]);
  let hubspot: Hubspot | null = null;
  if (enHubspot && sinEscribir && interruptores) {
    const valor = (clave: string) => interruptores.find((c) => c.key === clave)?.value;
    // Reservada hace rato y sin id: se mandó (o el worker murió a medias) y no se sabe
    // si llegó. El worker no la reintenta, así que hay que decirlo.
    const dudosas = new Set(
      sinEscribir.filter((n) => reservadaHaceRato(n.hubspot_at)).map((n) => n.slack_user_id),
    );
    hubspot = {
      apagado: valor("hubspot_activo") !== true ? "hubspot"
        : valor("hubspot_evento_activo") === false ? "evento"
        : valor("kill_switch") === true ? "pausa" : null,
      personas: {},
      pendientes: sinEscribir.map((n) => n.id),
    };
    for (const f of enHubspot) {
      hubspot.personas[f.slack_user_id] = {
        estado: f.hubspot_estado, at: f.hubspot_at, error: f.hubspot_error,
        contacto: Boolean(f.hubspot_contact_id),
        encuentro: Boolean(f.hubspot_encuentro_note_id),
        sinConfirmar: f.hubspot_estado === "sin_confirmar" || dudosas.has(f.slack_user_id)
          || (!f.hubspot_encuentro_note_id && reservadaHaceRato(f.hubspot_encuentro_at)),
      };
    }
    // Una nota dudosa de alguien que aún no tiene fila de estado también se enseña.
    for (const usuario of dudosas) {
      hubspot.personas[usuario] ??= {
        estado: null, at: null, error: null, contacto: false, encuentro: false,
        sinConfirmar: true,
      };
    }
  }
  const { data: canal } = await supabase.from("canales")
    .select("nombre").eq("channel_id", lista.slack_channel_id).maybeSingle();

  return (
    <>
      <p className="muted" style={{ marginBottom: 4 }}><Link href="/eventos">← Events</Link></p>
      <h1 style={{ marginTop: 0 }}>{lista.nombre}</h1>
      <p className="muted">
        {canalLabel(lista.slack_channel_id, canal?.nombre)} ·{" "}
        {lista.error
          ? `couldn't read the channel: ${lista.error}`
          : lista.sincronizada_at
            ? `channel read ${hace(lista.sincronizada_at)}`
            : "waiting for the first read of the channel (a few minutes)"}
      </p>
      {error && <p className="notice">Couldn&apos;t load the list: {error.message}</p>}
      <ListaEvento
        listaId={lista.id}
        asistentes={(filas ?? []) as unknown as Asistente[]}
        notas={(notas ?? []) as unknown as Nota[]}
        fotos={fotos}
        dms={dms}
        publicaciones={posts && publicacionesPorPersona(posts)}
        teamId={teamId}
        hubspot={hubspot}
      />
    </>
  );
}
