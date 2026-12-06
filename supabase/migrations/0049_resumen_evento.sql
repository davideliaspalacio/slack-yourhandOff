-- El resumen de cada noche durante un evento.
--
-- AG lo aprobó con estas palabras: "Daily recap during the retreat. One message each
-- evening: who you talked to, what they said, and who's left from your Top 20."
--
-- Por cada lista de evento activa (0042), un mensaje al día en el canal de tarjetas de
-- Handoff (`delivery/resumen_evento.py`), y solo si ese día hubo movimiento en la lista:
-- alguien marcado como hablado o una nota apuntada. Antes y después del retiro no hay
-- movimiento, así que no sale nada.
--
-- Las migraciones anteriores ya están aplicadas: nunca se tocan. Esto solo añade, y no
-- toca la vista `lista_asistentes_vista`.

-- Un resumen por lista y día, y la reserva que impide publicarlo dos veces. `dia` es el
-- día en `zona_horaria`. La fila se escribe ANTES de publicar, igual que en
-- `resumenes_prioridad` (0039) y `reportes_contratando` (0040): dos workers, o un
-- reintento, chocan con la clave primaria y solo uno publica.
create table public.resumenes_evento (
    lista_id       uuid not null references public.listas_evento (id) on delete cascade,
    dia            date not null,
    -- `reservado`: se está publicando (o se cayó a medias: ese día ya no sale, que es
    -- mejor que salir dos veces). `publicado`: salió. `vacio`: a la hora no había
    -- movimiento, y el día queda cerrado sin mensaje. `fallido`: Slack falló; se
    -- reintenta en la pasada siguiente hasta agotar los intentos.
    estado         text not null
                   check (estado in ('reservado', 'publicado', 'vacio', 'fallido')),
    intentos       integer not null default 1,
    -- Hasta qué instante miró este resumen. El del día siguiente empieza justo aquí:
    -- lo que se habla después de que salga (la cena) no se pierde, sale mañana.
    hasta          timestamptz not null,
    -- Con cuántas personas se habló en ese tramo y cuántas quedaban del Top 20.
    hablados       integer not null default 0,
    pendientes     integer not null default 0,
    channel_id     text,
    message_ts     text,
    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now(),
    primary key (lista_id, dia)
);
alter table public.resumenes_evento enable row level security;
-- Contabilidad interna del worker, como `resumenes_prioridad` y `reportes_contratando`:
-- ni el panel ni la API la leen.
revoke all on public.resumenes_evento from anon, authenticated;

insert into public.config (key, value) values
    -- El interruptor del resumen de cada noche de las listas de evento.
    ('resumen_evento_activo', 'true'::jsonb),
    -- A partir de qué hora sale, de 0 a 23, en `zona_horaria`. Las 8 de la tarde.
    ('resumen_evento_hora', '20'::jsonb)
on conflict (key) do nothing;

-- Política propia, como cada grupo de claves desde 0012: booleano el interruptor,
-- entero de 0 a 23 la hora, y el mismo cast protegido de 0023.
create policy panel_ajusta_resumen_evento on public.config for update to authenticated
    using (
        public.is_panel_user()
        and key in ('resumen_evento_activo', 'resumen_evento_hora')
    )
    with check (
        public.is_panel_user()
        and (
            (key = 'resumen_evento_activo' and jsonb_typeof(value) = 'boolean')
            or (key = 'resumen_evento_hora'
                and jsonb_typeof(value) = 'number'
                -- El cast solo se evalúa si el tipo es número (ver 0023).
                and case when jsonb_typeof(value) = 'number'
                         then (value #>> '{}')::numeric >= 0
                              and (value #>> '{}')::numeric = trunc((value #>> '{}')::numeric)
                              and (value #>> '{}')::numeric <= 23
                         else false end)
        )
    );
