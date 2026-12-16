-- El seguimiento de lo rojo: qué aviso ACT NOW sigue abierto, y cómo acabó cada contacto.
--
-- Hasta ahora un aviso rojo salía, etiquetaba a AG (0053) y ahí se acababa: si no hacía
-- nada con él, nadie se lo recordaba, y cuando pulsaba "Contacted" nadie sabía si de
-- ahí salió una llamada. El equipo acordó diez cosas sobre eso (recordatorios en el
-- hilo del aviso, horario, "Remind me later", el resultado tras "Contacted", el
-- seguimiento de "Waiting on their reply", escalado, respuesta sugerida, cierre del
-- día, marcador semanal y volver a avisar de alguien ya contactado). Esta migración
-- solo pone lo COMÚN a todas: las tablas, las reservas y los interruptores. Cada
-- función llega aparte y nace apagada.
--
-- Lo único que se enciende aquí es el registro (`delivery/rojos.py`): cada aviso rojo
-- sobre una persona deja una fila al publicarse y se cierra cuando alguien pulsa un
-- botón o el sistema ve que ya contestó. Son escrituras en la base y nada más: ningún
-- aviso sale más, ni menos, ni distinto por esta migración.
--
-- Dos reglas que estas tablas respetan y que nadie que las use puede saltarse:
--
-- - El agente nunca escribe en el Founders Club. `channel_id`/`message_ts` son siempre
--   de un mensaje del Slack de HANDOFF (lo que devolvió `slack_writer`).
-- - Lo que sale de los mensajes directos de AG es privado. `de_dms` lo deja dicho en
--   cada fila: sus recordatorios y todo lo que nombre a esa persona solo pueden ir al
--   canal privado (`canal_dms`) o a un hilo bajo un mensaje que ya vive allí. Aquí no
--   se guarda texto de ningún mensaje, de nadie.
--
-- 0001 a 0053 ya están aplicadas en producción y 0054 está reservada: nunca se tocan.
-- Esto solo añade.

-- 1. El registro de avisos rojos --------------------------------------------------------
--
-- Una fila por aviso rojo y PERSONA. Casi siempre es una fila por mensaje, pero dos
-- avisos juntan a varias personas en un solo mensaje (la alerta de un hilo y el aviso
-- de conversaciones que esperan): ahí cada persona tiene su fila, porque cada una se
-- atiende por separado -- pulsar "Contacted" en una no cierra a las demás.
create table public.avisos_rojos (
    id          uuid primary key default gen_random_uuid(),
    -- Dónde vive el mensaje, en el Slack de Handoff: sus recordatorios van a ese canal,
    -- en el hilo de ese `ts`.
    channel_id  text not null,
    message_ts  text not null,
    -- De quién habla. Nulo solo si el aviso salió sin ficha (un "They asked" de alguien
    -- a quien no se pudo crear): ese no se puede cerrar por persona, solo por mensaje.
    prospect_id uuid references public.prospects (id) on delete cascade,
    -- El tipo de aviso, con las constantes de `delivery/prioridad.py` (`research`,
    -- `pidieron`, `mencion`, `hilo`, `no_leido`, `responder`). Sin lista cerrada aquí:
    -- la lista vive en `prioridad.TIPOS` y la comprueba `rojos.registrar`.
    tipo        text not null check (char_length(tipo) between 1 and 40),
    -- Si sale de los mensajes directos de AG: todo lo suyo es privado (ver arriba).
    de_dms      boolean not null default false,
    -- Si es alguien ya contactado que vuelve con una necesidad nueva (punto 10).
    reaviso     boolean not null default false,
    publicado_at timestamptz not null default now(),

    -- `abierto`: nadie ha hecho nada con él. `atendido`: alguien pulsó un botón o el
    -- sistema vio que ya contestó. `caducado`: pasó `rojos_caducan_dias` abierto, o la
    -- persona fue descartada por otro camino; deja de recordarse y de listarse.
    estado      text not null default 'abierto'
                check (estado in ('abierto', 'atendido', 'caducado')),
    -- Qué lo cerró. Los cuatro botones (`contactado`, `respondido`, `no_califica`,
    -- `descartar`, los mismos valores que `acciones_linea.py`), lo que el sistema vio
    -- solo (`respuesta_detectada`: contestó en Slack; `descartado`: la persona pasó a
    -- descartada por otro camino) y el paso del tiempo (`caducado`).
    cierre_motivo text
                check (cierre_motivo is null or cierre_motivo in
                       ('contactado', 'respondido', 'no_califica', 'descartar',
                        'respuesta_detectada', 'descartado', 'caducado')),
    cerrado_at  timestamptz,
    -- El id de Slack (el del Slack de Handoff) de quien pulsó. Nulo si fue el sistema.
    cerrado_por text,
    check ((estado = 'abierto') = (cerrado_at is null)),
    check ((estado = 'abierto') = (cierre_motivo is null)),

    -- Los recordatorios (puntos 1 a 3). `recordatorios` cuenta los que ya salieron;
    -- el siguiente es el número `recordatorios + 1` del calendario.
    recordatorios          integer not null default 0 check (recordatorios >= 0),
    ultimo_recordatorio_at timestamptz,
    -- El `ts` del último recordatorio, en el hilo del aviso: para poder repintarlo.
    ultimo_recordatorio_ts text,
    -- "Remind me later": hasta cuándo no se le recuerda. El aviso sigue abierto.
    pospuesto_hasta        timestamptz,
    -- La reserva del recordatorio que se está publicando AHORA (ver
    -- `rojos.reservar_recordatorio`): se escribe antes de publicar y se quita al
    -- confirmar o al liberar. Dos workers no pueden tenerla a la vez. Una reserva vieja
    -- (el worker murió a medias) se da por perdida a los `rojos.RESERVA_MINUTOS`.
    recordatorio_reservado_at timestamptz,
    -- Cuántas veces se intentó publicar un recordatorio sin conseguirlo, seguidas.
    recordatorio_intentos  integer not null default 0 check (recordatorio_intentos >= 0),

    -- El escalado (punto 6). Las dos se escriben ANTES de publicar o de mandar, y no se
    -- deshacen: si Slack o el SMS fallan, se pierde ese escalado antes que repetirlo.
    escalado_at timestamptz,
    sms_at      timestamptz,

    -- El día (en `zona_horaria`) del último cierre del día que lo listó (punto 8).
    fin_de_dia  date,

    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now()
);
-- Una fila por mensaje y persona; y una sola sin persona por mensaje. Registrar dos
-- veces el mismo aviso choca aquí y no hace nada.
create unique index avisos_rojos_mensaje_persona on public.avisos_rojos
    (channel_id, message_ts,
     coalesce(prospect_id, '00000000-0000-0000-0000-000000000000'::uuid));
-- Lo que miran todas las pasadas: lo que sigue abierto, de lo más viejo a lo más nuevo.
create index avisos_rojos_abiertos_idx on public.avisos_rojos (publicado_at)
    where estado = 'abierto';
-- Cerrar por persona, y el historial de una persona.
create index avisos_rojos_persona_idx on public.avisos_rojos (prospect_id, publicado_at desc);
alter table public.avisos_rojos enable row level security;
-- Contabilidad interna del worker y de la puerta de Slack, como `resumenes_prioridad`
-- (0039) y `resumen_lineas_cerradas` (0052): ni el panel ni la API la leen.
revoke all on public.avisos_rojos from anon, authenticated;

-- 2. Cómo acabó cada contacto -----------------------------------------------------------
--
-- Una fila por cada "Contacted" que abrió un hilo preguntando cómo fue (punto 4): en una
-- tarjeta o en una línea del resumen del día. La fila se escribe ANTES de publicar el
-- hilo (`estado = 'reservado'`): dos clics, o dos procesos, chocan con la clave única y
-- solo uno pregunta.
create table public.resultados_contacto (
    id          uuid primary key default gen_random_uuid(),
    prospect_id uuid not null references public.prospects (id) on delete cascade,
    -- El mensaje donde se pulsó "Contacted" (del Slack de Handoff): el hilo cuelga de él.
    channel_id  text not null,
    message_ts  text not null,
    -- El mensaje del hilo que pregunta cómo fue, con sus botones. Nulo hasta publicarlo.
    hilo_ts     text,
    -- `reservado`: se está publicando la pregunta (o se cayó a medias: ya no se
    -- pregunta, mejor que preguntar dos veces). `publicado`: la pregunta salió.
    -- `fallido`: Slack falló y no se reintenta solo.
    estado      text not null default 'reservado'
                check (estado in ('reservado', 'publicado', 'fallido')),
    -- Si el mensaje vive en el canal privado de los mensajes directos: lo que se diga de
    -- este contacto fuera de su hilo solo puede ir a ese canal.
    de_dms      boolean not null default false,
    -- El aviso rojo que este "Contacted" cerró, si había uno. Para el marcador.
    aviso_rojo_id uuid references public.avisos_rojos (id) on delete set null,
    -- Quién pulsó "Contacted" (id del Slack de Handoff).
    contactado_por text,
    contactado_at  timestamptz not null default now(),

    -- El resultado. Nulo = todavía no ha dicho nada. Lista cerrada, como los motivos de
    -- descarte (0052): "Call booked", "Waiting on their reply", "Not a fit".
    resultado     text
                  check (resultado is null or resultado in
                         ('llamada_agendada', 'esperando_respuesta', 'no_encaja')),
    resultado_at  timestamptz,
    resultado_por text,
    -- "Add a note": lo único de texto libre, y lo escribe alguien de Handoff. Corta.
    nota          text check (nota is null or char_length(nota) <= 500),
    nota_at       timestamptz,
    nota_por      text,

    -- El seguimiento de "Waiting on their reply" (punto 5). `espera_avisos` cuenta los
    -- recordatorios que ya salieron; `espera_reservado_at` es la reserva del que se está
    -- publicando, igual que en `avisos_rojos`.
    espera_avisos       integer not null default 0 check (espera_avisos >= 0),
    espera_avisado_at   timestamptz,
    espera_reservado_at timestamptz,

    -- La escritura en HubSpot. Nulo = no hay nada que escribir todavía. `pendiente`: hay
    -- un resultado o una nota por llevar. `hecho`: está allí. `fallido`: se agotaron los
    -- intentos. `omitido`: HubSpot está apagado o la persona no está allí.
    hubspot_estado   text
                     check (hubspot_estado is null or hubspot_estado in
                            ('pendiente', 'hecho', 'fallido', 'omitido')),
    hubspot_intentos integer not null default 0 check (hubspot_intentos >= 0),
    hubspot_at       timestamptz,
    -- El id de lo que se creó en HubSpot (la nota), para no crearlo dos veces.
    hubspot_id       text,

    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now(),
    unique (channel_id, message_ts, prospect_id)
);
create index resultados_contacto_persona_idx
    on public.resultados_contacto (prospect_id, contactado_at desc);
-- Lo que mira la pasada de "Waiting on their reply".
create index resultados_contacto_espera_idx
    on public.resultados_contacto (resultado_at) where resultado = 'esperando_respuesta';
create index resultados_contacto_hubspot_idx
    on public.resultados_contacto (actualizado_at) where hubspot_estado = 'pendiente';
alter table public.resultados_contacto enable row level security;
revoke all on public.resultados_contacto from anon, authenticated;

-- 3. El cierre del día y el marcador semanal ---------------------------------------------
--
-- Las dos con la forma de `resumenes_prioridad` (0039) y los mismos estados: la fila se
-- escribe ANTES de publicar, y dos workers chocan con la clave primaria.
--
-- El cierre del día (punto 8): un mensaje con cada aviso rojo que sigue sin resultado.
-- `dia` es la fecha en `zona_horaria`. Lo que sale de los mensajes directos va en un
-- mensaje aparte, en el canal privado (`dms_*`), como en el resumen del día desde 0051.
create table public.cierres_dia_rojos (
    dia            date primary key,
    estado         text not null
                   check (estado in ('reservado', 'publicado', 'vacio', 'fallido')),
    intentos       integer not null default 1,
    -- Cuántas líneas salieron, en total y en el mensaje privado. Solo números.
    lineas         integer not null default 0,
    lineas_dms     integer not null default 0,
    channel_id     text,
    message_ts     text,
    dms_channel_id text,
    dms_message_ts text,
    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now()
);
alter table public.cierres_dia_rojos enable row level security;
revoke all on public.cierres_dia_rojos from anon, authenticated;

-- El marcador semanal (punto 9). `semana` es el lunes de la semana que se cuenta, en
-- `zona_horaria`, como en `reportes_contratando` (0040). Los números que salieron se
-- guardan para poder comparar una semana con otra sin recalcular; nombres, ninguno.
create table public.marcadores_rojos (
    semana         date primary key,
    estado         text not null
                   check (estado in ('reservado', 'publicado', 'vacio', 'fallido')),
    intentos       integer not null default 1,
    -- Avisos rojos que salieron esa semana.
    rojos          integer not null default 0,
    -- De esos, cuántos se atendieron (cualquier cierre que no sea `caducado` o
    -- `descartado`), cuántos se marcaron "Contacted", cuántos acabaron en llamada
    -- agendada y cuántos siguen abiertos.
    atendidos      integer not null default 0,
    contactados    integer not null default 0,
    llamadas       integer not null default 0,
    abiertos       integer not null default 0,
    -- Cuánto tardó en atenderlos, en minutos: la mediana. Nulo si no atendió ninguno.
    minutos_mediana integer,
    channel_id     text,
    message_ts     text,
    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now()
);
alter table public.marcadores_rojos enable row level security;
revoke all on public.marcadores_rojos from anon, authenticated;

-- 4. Los interruptores --------------------------------------------------------------------
--
-- Todo lo que publica algo nace APAGADO: se enciende en producción a mano, función por
-- función, después de desplegar. Lo único encendido es el registro, que solo escribe en
-- la base.
insert into public.config (key, value) values
    -- El registro de avisos rojos. Apagado, no se apunta ni se cierra nada, y todo lo
    -- demás de esta lista se queda sin nada que mirar.
    ('rojos_registro_activo', 'true'::jsonb),
    -- Cuántos días sigue abierto un aviso rojo que nadie atendió. Pasados, caduca.
    ('rojos_caducan_dias', '7'::jsonb),

    -- Los recordatorios en el hilo del aviso (punto 1). El interruptor general.
    ('rojos_recordatorios_activos', 'false'::jsonb),
    -- El calendario: a los cuántos minutos de publicarse el aviso sale cada
    -- recordatorio. 30 minutos y 2 horas.
    ('rojos_recordatorios_minutos', '[30, 120]'::jsonb),
    -- Y uno más, el último, a la mañana siguiente (a la hora de inicio del horario).
    ('rojos_recordatorio_manana', 'true'::jsonb),
    -- El horario (punto 2): los recordatorios solo salen entre estas horas, de 0 a 24,
    -- en `zona_horaria`. La misma convención que `sms_hora_inicio`/`sms_hora_fin`:
    -- desde `inicio` incluida hasta `fin` sin incluir.
    ('rojos_hora_inicio', '8'::jsonb),
    ('rojos_hora_fin', '18'::jsonb),
    -- "Remind me later" (punto 3): cuántos minutos pospone.
    ('rojos_posponer_minutos', '120'::jsonb),

    -- El escalado (punto 6). A las cuántas horas de un aviso rojo sin tocar.
    ('rojos_escalar_horas', '4'::jsonb),
    -- A quién más se etiqueta entonces: su id en el Slack de HANDOFF (U… o W…). Vacío =
    -- no se etiqueta a nadie más.
    ('rojos_escalar_a', '""'::jsonb),
    -- Si además se le manda un SMS a AG (`delivery/sms.py`, con sus topes y su horario).
    ('rojos_escalar_sms', 'false'::jsonb),

    -- El hilo que pregunta cómo fue tras "Contacted" (punto 4).
    ('resultado_activo', 'false'::jsonb),
    -- Cuántos días con "Waiting on their reply" sin cambios antes de recordárselo
    -- (punto 5).
    ('resultado_espera_dias', '3'::jsonb),

    -- La respuesta sugerida en cada aviso rojo (punto 7).
    ('rojos_sugerencia_activa', 'false'::jsonb),
    -- Volver a avisar de alguien ya contactado que muestra una necesidad nueva
    -- (punto 10).
    ('rojos_reaviso_activo', 'false'::jsonb),

    -- El cierre del día (punto 8), y a partir de qué hora sale, de 0 a 23.
    ('rojos_cierre_dia_activo', 'false'::jsonb),
    ('rojos_cierre_dia_hora', '17'::jsonb),

    -- El marcador semanal (punto 9): qué día sale (1 es lunes y 7 domingo, ISO) y a
    -- partir de qué hora, de 0 a 23. Todo en `zona_horaria`.
    ('rojos_marcador_activo', 'false'::jsonb),
    ('rojos_marcador_dia', '1'::jsonb),
    ('rojos_marcador_hora', '9'::jsonb)
on conflict (key) do nothing;

-- Política propia para estas claves y ninguna más, como cada grupo desde 0012:
-- booleanos los interruptores, enteros acotados los numéricos, una lista corta de
-- enteros el calendario y un id de usuario de Slack (o vacío) la persona a quien se
-- escala. Cada `case` protege su cast: solo se evalúa si el tipo es el que toca (0023).
create policy panel_ajusta_rojos on public.config for update to authenticated
    using (
        public.is_panel_user()
        and key in ('rojos_registro_activo', 'rojos_caducan_dias',
                    'rojos_recordatorios_activos', 'rojos_recordatorios_minutos',
                    'rojos_recordatorio_manana', 'rojos_hora_inicio', 'rojos_hora_fin',
                    'rojos_posponer_minutos', 'rojos_escalar_horas', 'rojos_escalar_a',
                    'rojos_escalar_sms', 'resultado_activo', 'resultado_espera_dias',
                    'rojos_sugerencia_activa', 'rojos_reaviso_activo',
                    'rojos_cierre_dia_activo', 'rojos_cierre_dia_hora',
                    'rojos_marcador_activo', 'rojos_marcador_dia', 'rojos_marcador_hora')
    )
    with check (
        public.is_panel_user()
        and (
            (key in ('rojos_registro_activo', 'rojos_recordatorios_activos',
                     'rojos_recordatorio_manana', 'rojos_escalar_sms', 'resultado_activo',
                     'rojos_sugerencia_activa', 'rojos_reaviso_activo',
                     'rojos_cierre_dia_activo', 'rojos_marcador_activo')
                and jsonb_typeof(value) = 'boolean')
            or (key in ('rojos_caducan_dias', 'rojos_hora_inicio', 'rojos_hora_fin',
                        'rojos_posponer_minutos', 'rojos_escalar_horas',
                        'resultado_espera_dias', 'rojos_cierre_dia_hora',
                        'rojos_marcador_dia', 'rojos_marcador_hora')
                and case when jsonb_typeof(value) = 'number'
                         then (value #>> '{}')::numeric = trunc((value #>> '{}')::numeric)
                              and (value #>> '{}')::numeric >= case key
                                  when 'rojos_hora_inicio' then 0
                                  when 'rojos_hora_fin' then 0
                                  when 'rojos_cierre_dia_hora' then 0
                                  when 'rojos_marcador_hora' then 0
                                  else 1
                              end
                              and (value #>> '{}')::numeric <= case key
                                  when 'rojos_caducan_dias' then 60
                                  when 'rojos_hora_inicio' then 24
                                  when 'rojos_hora_fin' then 24
                                  when 'rojos_posponer_minutos' then 1440
                                  when 'rojos_escalar_horas' then 168
                                  when 'resultado_espera_dias' then 60
                                  when 'rojos_marcador_dia' then 7
                                  else 23
                              end
                         else false end)
            or (key = 'rojos_recordatorios_minutos'
                -- De uno a seis recordatorios, cada uno un entero de minutos entre 1 y
                -- una semana.
                and case when jsonb_typeof(value) = 'array'
                         then jsonb_array_length(value) between 1 and 6
                              and not jsonb_path_exists(
                                  value, '$[*] ? (@.type() != "number")')
                              and not jsonb_path_exists(
                                  value,
                                  '$[*] ? (@ < 1 || @ > 10080 || @ != @.floor())')
                         else false end)
            or (key = 'rojos_escalar_a'
                and case when jsonb_typeof(value) = 'string'
                         then (value #>> '{}') ~ '^([UW][A-Z0-9]{8,})?$'
                         else false end)
        )
    );

-- Ninguna de estas claves entra en `mcp_ajustar_umbral`, igual que las de 0037, 0039 y
-- 0040: se cambian desde Settings o directamente en la tabla.
