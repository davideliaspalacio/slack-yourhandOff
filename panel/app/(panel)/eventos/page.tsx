import Link from "next/link";
import { createClient } from "@/lib/supabase/server";
import { canalLabel, hace } from "@/lib/format";
import { CrearListaForm } from "./CrearListaForm";

type Lista = {
  id: string; nombre: string; slack_channel_id: string; activa: boolean;
  sincronizada_at: string | null; error: string | null;
};
type Conteo = { lista_id: string; hablado_at: string | null; dossier_version: number | null };

export default async function Eventos() {
  const supabase = await createClient();
  const { data: listasData, error } = await supabase.from("listas_evento")
    .select("id, nombre, slack_channel_id, activa, sincronizada_at, error")
    .order("created_at", { ascending: false });
  const listas = (listasData ?? []) as Lista[];

  const { data: conteoData } = listas.length
    ? await supabase.from("lista_asistentes_vista")
      .select("lista_id, hablado_at, dossier_version").limit(5000)
    : { data: [] };
  const conteos = (conteoData ?? []) as Conteo[];

  const { data: canalesData } = await supabase.from("canales")
    .select("channel_id, nombre").order("nombre", { ascending: true }).limit(1000);
  const canales = ((canalesData ?? []) as { channel_id: string; nombre: string | null }[])
    .filter((c) => !listas.some((l) => l.slack_channel_id === c.channel_id));
  const nombres = new Map((canalesData ?? []).map((c) => [c.channel_id as string, c.nombre as string | null]));

  return (
    <>
      <h1>Events</h1>
      <p className="muted">
        Everyone in a Slack channel, researched and ranked, so you know who to look for in
        person. Mark who you talked to and leave notes from your phone.
      </p>
      {error && <p className="notice">Couldn&apos;t load the lists: {error.message}</p>}

      <div className="cards">
        {listas.map((l) => {
          const suyos = conteos.filter((c) => c.lista_id === l.id);
          const investigados = suyos.filter((c) => c.dossier_version != null).length;
          const hablados = suyos.filter((c) => c.hablado_at).length;
          return (
            <Link key={l.id} href={`/eventos/${l.id}`} className="card person tap">
              <div className="head">
                <span className="name">{l.nombre}</span>
                <span className="pill">{suyos.length} people</span>
              </div>
              <div className="muted">
                {canalLabel(l.slack_channel_id, nombres.get(l.slack_channel_id))} ·{" "}
                {investigados} researched · {hablados} talked to
              </div>
              <div className="muted">
                {l.error
                  ? `Couldn't read the channel: ${l.error}`
                  : l.sincronizada_at
                    ? `Channel read ${hace(l.sincronizada_at)}`
                    : "Waiting for the first read of the channel (a few minutes)"}
              </div>
            </Link>
          );
        })}
        {listas.length === 0 && <p className="card muted">No lists yet. Create one below.</p>}
      </div>

      <div className="card" style={{ marginTop: 16 }}>
        <h2 style={{ marginTop: 0 }}>New list</h2>
        <p className="muted">
          Pick the Slack channel where the attendees are. The agent only reads who is in it;
          it never posts there. Research runs in the background and sends no alerts.
        </p>
        <CrearListaForm canales={canales} />
      </div>
    </>
  );
}
