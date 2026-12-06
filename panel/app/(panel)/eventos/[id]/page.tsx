import Link from "next/link";
import { notFound } from "next/navigation";
import { acceso } from "@/lib/acceso";
import {
  type Asistente, type Nota, dmsPorPersona, fotoSegura, publicacionesPorPersona,
} from "@/lib/evento";
import { canalLabel, hace } from "@/lib/format";
import { SinAcceso } from "../../SinAcceso";
import { ListaEvento } from "./ListaEvento";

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
      />
    </>
  );
}
