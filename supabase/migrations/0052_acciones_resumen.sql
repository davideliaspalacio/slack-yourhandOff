-- Las acciones de cada línea del resumen del día: "Contacted", "Already replied",
-- "Not qualified" y "Discard", sin salir de Slack.
--
-- AG lo pidió en la reunión, dos cosas:
--
-- 1. "A way to discard people right from the Daily Brief with buttons in Slack",
--    incluido marcar a alguien como que no encaja.
-- 2. "Be able to mark by hand that I already replied, with a button, so it stops
--    flagging that I haven't replied." La detección automática solo ve lo que pasa en
--    Slack: una respuesta por teléfono, por correo, por LinkedIn o en persona no existe
--    para ella, y la misma conversación le volvía cada mañana.
--
-- Hasta ahora el resumen era texto: para quitar a alguien había que abrir su tarjeta o
-- el panel. Desde aquí cada línea lleva su menú (`delivery/acciones_linea.py`), y el
-- clic lo atiende la misma puerta que los botones de las tarjetas (`web/app.py`).
--
-- Tres cosas que guardar, y ninguna es un estado nuevo.
--
-- 0001 a 0050 ya están aplicadas: nunca se tocan. Esto solo añade.

-- 1. "Not qualified" ---------------------------------------------------------------
--
-- Es un descarte con motivo, no un estado nuevo. `prospects.state = 'descartado'` es lo
-- que miran, una por una, todas las reglas de "a esta persona ya no": el watcher, el
-- research, las alertas, los eventos, el seguimiento, el resumen, el reporte semanal, el
-- ranking de las listas de evento, la sincronización con HubSpot, los filtros del panel
-- y las funciones del MCP -- más de veinte sitios, varios dentro de migraciones ya
-- aplicadas. Un valor nuevo en el enum obligaría a enseñárselo a todos, y el que se
-- olvidara seguiría avisando de alguien a quien se dijo que no. Con el motivo aparte,
-- "no encaja" se comporta exactamente igual que un descarte en todos ellos sin tocar
-- ninguno, y se puede contar:
--
--     select count(*) from prospects
--      where state = 'descartado' and descarte_motivo = 'no_califica';
--
-- NULL es un descarte sin más. La lista de motivos es cerrada para que nadie pueda
-- escribir aquí texto libre; si un día hace falta otro, se amplía el CHECK.
alter table public.prospects
    add column descarte_motivo text
    check (descarte_motivo is null or descarte_motivo in ('no_califica'));

-- El motivo es del descarte: si la persona deja de estar descartada (alguien la
-- recupera desde el panel, desde Claude o con "Contacted"), el motivo se va con él. Va
-- en un trigger y no en cada sitio que cambia el estado porque esos sitios son muchos y
-- algunos son funciones de migraciones ya aplicadas.
create function public.limpiar_descarte_motivo() returns trigger
language plpgsql as $$
begin
    if new.state <> 'descartado' then
        new.descarte_motivo := null;
    end if;
    return new;
end;
$$;
revoke all on function public.limpiar_descarte_motivo() from public, anon, authenticated;

create trigger prospects_limpia_descarte_motivo
    before update on public.prospects
    for each row
    when (new.descarte_motivo is not null)
    execute function public.limpiar_descarte_motivo();

-- 2. "Already replied" ---------------------------------------------------------------
--
-- En un mensaje directo. No vale reutilizar `respondido_con_emoji` (0033): el rastro lo
-- recalcula en cada pasada a partir de las reacciones que ve en Slack, así que una marca
-- puesta a mano duraría quince minutos. Tampoco se finge un mensaje suyo. Se guarda lo
-- que pasó: cuándo dijo que ya había contestado, y quién lo dijo.
--
--
-- Y hasta dónde cubre, que no es lo mismo que cuándo pulsó: `respondido_a_mano_hasta` es
-- el momento en que se publicó el resumen donde estaba la línea. Lo que él dice haber
-- contestado es lo que tenía delante; un mensaje que llegó después de publicarse el
-- resumen y antes del clic no lo vio ahí, y no puede quedar callado por ese clic.
--
-- La conversación deja de estar pendiente mientras su último mensaje sea ANTERIOR a ese
-- corte. Si la otra persona vuelve a escribir, el `ultimo_ts` nuevo es posterior y el
-- caso vuelve a estar vivo solo, sin que nadie tenga que borrar nada.
alter table public.dm_rastro
    add column respondido_a_mano_at    timestamptz,
    -- El id de Slack (el del Slack de Handoff) de quien pulsó.
    add column respondido_a_mano_por   text,
    add column respondido_a_mano_hasta timestamptz;

-- En un hilo o una mención de un canal ya existe el mecanismo que hace falta:
-- `seguimiento_canal.resuelto_ts` (0038), "hasta dónde se sabe que ya contestó". Lo
-- escribe la comprobación en vivo contra Slack, y lo posterior a esa marca vuelve a
-- contar. La marca a mano escribe ahí mismo su corte (el `ts` del resumen donde se
-- pulsó, por lo mismo que arriba); estas dos columnas solo dejan dicho que fue una
-- persona y no Slack quien lo dijo, y cuándo.
alter table public.seguimiento_canal
    add column resuelto_a_mano_at  timestamptz,
    add column resuelto_a_mano_por text;

-- 3. Qué líneas de qué mensaje ya están atendidas -----------------------------------
--
-- Al pulsar, solo se repinta esa línea: pierde el menú y gana una nota ("Discarded · by
-- @ag"). El mensaje se reconstruye a partir de lo que hay aquí y no de lo que traiga el
-- clic, por dos razones: dos personas pulsando a la vez en líneas distintas llegan cada
-- una con una foto vieja del mensaje, y la segunda le devolvería el menú a la primera; y
-- la nota no puede salir de un texto que viene en la petición.
--
-- Una fila por línea de un mensaje concreto (canal y `ts` del Slack de Handoff): el
-- resumen puede ir partido en varios mensajes o en varios canales, y cada línea se
-- encuentra por su propio `block_id` en el mensaje del que vino el clic. Sin texto de
-- nadie: la acción, y quién la pulsó. La primera que se apunta se queda. `ya_descartado`
-- no es una acción del menú: es un "Contacted" que llegó cuando la persona ya estaba
-- descartada y no cambió nada. Las filas de más de 30 días se borran solas
-- (`acciones_linea.limpiar`).
create table public.resumen_lineas_cerradas (
    channel_id text not null,
    message_ts text not null,
    block_id   text not null check (char_length(block_id) <= 255),
    accion     text not null
               check (accion in ('contactado', 'respondido', 'no_califica', 'descartar',
                                 'ya_descartado')),
    usuario_id text,
    usuario    text,
    created_at timestamptz not null default now(),
    primary key (channel_id, message_ts, block_id)
);
alter table public.resumen_lineas_cerradas enable row level security;
-- Contabilidad interna de la puerta de Slack, como `resumenes_prioridad` (0039): ni el
-- panel ni la API la leen. Lo que se hizo y quién lo hizo ya queda en `agent_actions`.
revoke all on public.resumen_lineas_cerradas from anon, authenticated;
