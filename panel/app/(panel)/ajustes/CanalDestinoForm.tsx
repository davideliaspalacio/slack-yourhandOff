"use client";

import { useActionState } from "react";
import { guardarCanalDestino } from "../acciones";

// Formulario cliente (useActionState, como CanalesForm) para enseñar inline por qué no
// se guardó un canal de destino (0051): no es un id de canal, o es un canal del Founders
// Club. El id no es un secreto: el campo parte de lo guardado para editarlo en sitio.
export function CanalDestinoForm({ clave, etiqueta, ayuda, actual }: {
  clave: string; etiqueta: string; ayuda: string; actual: string;
}) {
  const [state, formAction, pending] = useActionState(guardarCanalDestino, {});

  return (
    <section style={{ marginBottom: 16 }}>
      <form action={formAction} className="inline">
        <input type="hidden" name="key" value={clave} />
        <label>
          {etiqueta}{" "}
          <input name="value" defaultValue={actual} placeholder="C0…"
                 autoComplete="off" style={{ width: 140 }} />
        </label>
        <button type="submit" disabled={pending}>{pending ? "Saving…" : "Save"}</button>
      </form>
      {state.error && <p className="notice">{state.error}</p>}
      {state.ok && !state.error && (
        <p className="muted">Saved. The worker uses it from its next message.</p>
      )}
      <p className="muted" style={{ fontSize: 12 }}>
        {ayuda} Slack channel ID of a channel in the HANDOFF workspace, not a Founders
        Club channel, e.g. C0123456789. Invite the Handoff Agent app to that channel
        first. Leave empty to keep everything in the main channel.
        <span style={{ display: "block" }}>{clave}</span>
      </p>
    </section>
  );
}
