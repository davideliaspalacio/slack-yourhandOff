-- Un canal para las presentaciones y otro, privado, para los mensajes directos.
--
-- Todo lo que el agente publica caía en un solo canal del Slack de Handoff, y AG lo
-- encontraba demasiado ruidoso. Lo pidió en una reunión, en tres partes:
--
-- 1. **Las presentaciones, a su propio canal** (`canal_introducciones`): los avisos de
--    quien se presenta y de quien entra, salvo los que traen señal de posible cliente,
--    que se quedan en el canal principal (la regla vive en `delivery/destinos.py`).
-- 2. **Un resumen al día de a quién falta saludar**, en ese mismo canal
--    (`delivery/resumen_saludos.py`), en vez de dentro del resumen del día. Sin canal de
--    introducciones, la sección sigue en el resumen del día.
-- 3. **Todo lo de los mensajes directos, a un canal privado** (`canal_dms`): los avisos
--    y recordatorios de conversaciones, las respuestas sugeridas y la parte del resumen
--    del día que habla de ellas. En ese canal solo están él y quien mantiene esto.
--
-- Las dos claves nacen vacías, y vacías todo sigue exactamente como antes: un solo
-- canal. Los dos destinos son canales del Slack de HANDOFF; el agente sigue sin
-- escribir nunca en el Founders Club (el escritor rechaza cualquier canal del club).
-- Un destino de introducciones rechazado cae al canal principal; uno de mensajes
-- directos no: lo privado no se publica en ningún otro sitio y espera.
--
-- 0001 a 0050 ya están aplicadas en producción: nunca se tocan. Esto solo añade.

insert into public.config (key, value) values
    -- El id de un canal del Slack de Handoff (C… o G…). Vacío = el canal principal.
    ('canal_introducciones', '""'::jsonb),
    ('canal_dms', '""'::jsonb)
on conflict (key) do nothing;

-- Si un id se puede usar como destino: no es un canal del Founders Club. Lo es todo
-- canal que el lector haya visto allí (la tabla `canales`, 0025: de ella salen los del
-- modo automático, 0028), el canal de presentaciones del club (`canal_presentaciones`,
-- 0030 -- cuyo nombre en Settings se parece mucho al de `canal_introducciones`) y los de
-- la lista a mano (`slack_channel_ids`, 0016). Es la misma regla que aplica el escritor
-- (`slack_writer._guard_target_channel`), que además mira la lista del entorno; aquí
-- sirve para que Settings rechace el id al pegarlo en vez de dejarlo guardado sin efecto.
-- `security definer` porque la política de `config` no puede leer `config` (recursión),
-- y con `search_path` vacío como todas las de este tipo.
create function public.canal_destino_libre(p_canal text) returns boolean
    language sql stable
    security definer
    set search_path = ''
as $$
    -- Vacío es "sin canal propio": siempre vale (y `canal_presentaciones` nace vacío).
    select btrim(coalesce(p_canal, '')) = '' or (
           not exists (
               select 1 from public.canales c
                where upper(btrim(c.channel_id)) = upper(btrim(p_canal)))
       and not exists (
               select 1 from public.config g
                where g.key = 'canal_presentaciones'
                  and jsonb_typeof(g.value) = 'string'
                  and upper(btrim(g.value #>> '{}')) = upper(btrim(p_canal)))
       and not exists (
               select 1
                 from public.config g
                cross join lateral jsonb_array_elements_text(
                          case when jsonb_typeof(g.value) = 'array' then g.value
                               else '[]'::jsonb end) as v(id)
                where g.key = 'slack_channel_ids'
                  and upper(btrim(v.id)) = upper(btrim(p_canal))));
$$;
revoke all on function public.canal_destino_libre(text) from public, anon;
grant execute on function public.canal_destino_libre(text) to authenticated;

-- Política propia para estas dos claves y ninguna más, como cada grupo desde 0012. Una
-- cadena, y con forma de id de canal o vacía: la misma expresión que valida el escritor
-- (`slack_writer.CANAL_DESTINO`). Y que no sea un canal del Founders Club. El `case`
-- protege el operador: solo se evalúa si el valor es una cadena (ver 0023).
create policy panel_ajusta_canales_destino on public.config for update to authenticated
    using (
        public.is_panel_user()
        and key in ('canal_introducciones', 'canal_dms')
    )
    with check (
        public.is_panel_user()
        and key in ('canal_introducciones', 'canal_dms')
        and case when jsonb_typeof(value) = 'string'
                 then (value #>> '{}') ~ '^([CG][A-Z0-9]{8,})?$'
                      and public.canal_destino_libre(value #>> '{}')
                 else false end
    );

-- En qué canal quedó cada aviso. Hasta ahora bastaba con `aviso_ts` porque el canal
-- era siempre el mismo; ya no. Nulo en las filas anteriores a esta migración: esas
-- salieron en el canal principal.
alter table public.eventos_canal add column aviso_channel_id text;
alter table public.miembros_nuevos add column aviso_channel_id text;

-- La parte del resumen del día que habla de los mensajes directos sale como un mensaje
-- aparte, en el canal privado. `channel_id`/`message_ts` (0039) siguen siendo los del
-- mensaje principal; estos, los del otro. Nulos si ese día no hubo parte de DMs o si
-- `canal_dms` está vacío (entonces todo va en un solo mensaje, como antes).
alter table public.resumenes_prioridad
    add column dms_channel_id text,
    add column dms_message_ts text;

-- El resumen diario de a quién falta saludar: una fila por día, y la reserva que impide
-- publicarlo dos veces. La misma forma y los mismos estados que `resumenes_prioridad`
-- (0039): se escribe ANTES de publicar, y dos workers chocan con la clave primaria.
create table public.resumenes_saludos (
    dia            date primary key,
    estado         text not null
                   check (estado in ('reservado', 'publicado', 'vacio', 'fallido')),
    intentos       integer not null default 1,
    -- Cuántas personas salieron. Solo el número: quiénes eran queda en Slack.
    personas       integer not null default 0,
    channel_id     text,
    message_ts     text,
    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now()
);
alter table public.resumenes_saludos enable row level security;
-- Contabilidad interna del worker, como `resumenes_prioridad`: ni el panel ni la API la
-- leen.
revoke all on public.resumenes_saludos from anon, authenticated;
