-- Las acciones del MCP remoto: lo que hasta ahora solo se podía hacer con un botón de
-- Slack o delante del panel, pedido de viva voz al asistente.
--
-- Seis funciones, una por acción:
--
--   mcp_marcar_contactado   "Contacted" + la respuesta del hilo "how did it go?" + su nota
--   mcp_marcar_respondido   "Already replied" de una línea del resumen del día
--   mcp_descartar           "Discard" y "Not qualified"
--   mcp_posponer_avisos     "Remind me later" de un recordatorio rojo
--   mcp_nota_contacto       "Add a note" del hilo de resultado
--   mcp_evento_hablado      "Talked" y la nota de la lista de un evento (panel)
--
-- Por qué en SQL y no llamando al código de los botones: `mcp_escritura._escribir` exige
-- que el cambio y su auditoría vayan en UNA transacción, y los botones (web/app.py,
-- delivery/rojos.py, delivery/resultado_contacto.py, delivery/recordatorios_rojos.py,
-- delivery/seguimiento_canal.py) hacen lo suyo en varias sentencias sueltas, cada una
-- con su conexión, y además repintan el mensaje de Slack. Aquí está lo mismo, sentencia
-- a sentencia, sin la parte de Slack: ninguna de estas funciones publica nada, ni puede.
-- `tests/test_mcp_escritura.py` compara lo que deja cada una con lo que deja su botón.
--
-- Lo que queda distinto de un botón, a propósito:
--
-- - Quién lo hizo es un correo, no un id de Slack: las columnas `*_por` quedan en null y
--   el ledger lleva {"usuario": correo, "usuario_id": null, "origen": "mcp"}.
-- - No se abre el hilo que pregunta cómo fue: el resultado viene en la misma llamada.
--   La fila de `resultados_contacto` se ancla al aviso que se acaba de cerrar o a la
--   última tarjeta de la persona; si no hay ninguno de los dos, a un ancla propia
--   ('MCP', el instante) con `estado = 'fallido'`, que es lo que hace que la pasada de
--   "Waiting on their reply" no intente publicar nunca en un mensaje que no existe.
-- - HubSpot no se llama: la fila queda `pendiente` y la lleva el worker, igual que tras
--   un botón (crm/hubspot_resultado.py, crm/hubspot_evento.py).
--
-- Lo de los mensajes directos. `p_ve_dms` dice si quien llama está en
-- `dm_historial_emails` (lo calcula `mcp_ingles.ve_dms` en la misma transacción). Quien
-- no lo está no toca ni se entera de nada que salga de un DM: su "ya contesté" no cierra
-- avisos `de_dms` ni marca conversaciones, su pausa no los pospone, y su contacto y su
-- nota no se cuelgan nunca de una fila `de_dms`. Marcar a alguien como contactado o
-- descartarlo sí cierra TODOS sus avisos, como hace el botón: la persona ya está
-- atendida; lo que se le cuenta a quien llama son solo los que puede ver. Y lo que se
-- le cuenta incluye el `cambio` y la fila del contacto: para quien no ve DMs, cerrar un
-- aviso `de_dms` no es "un contacto nuevo" (`v_vistos`), así que la respuesta y lo que
-- queda apuntado son los mismos que si ese aviso no existiera.
--
-- Quién puede ejecutarlas: como las de 0024, reciben el correo como argumento, así que
-- se les quita el execute a public, anon y authenticated. Las llama el servicio web con
-- DATABASE_URL (dueño de la base).
--
-- No hay tablas nuevas. 0001 a 0059 ya están aplicadas: esto solo añade.

-- ---------------------------------------------------------------------------------
-- Lo común: cerrar los avisos rojos abiertos de una persona (el UPDATE de
-- `rojos._SQL_CERRAR`) y apuntar en el ledger.
-- ---------------------------------------------------------------------------------
create function public._mcp_cerrar_avisos(p_prospect uuid, p_motivo text, p_tambien_dms boolean)
    returns jsonb
    language sql
    set search_path = ''
as $$
    with cerrados as (
        update public.avisos_rojos
           set estado = case when p_motivo in ('descartado', 'caducado')
                             then 'caducado' else 'atendido' end,
               cierre_motivo = p_motivo, cerrado_at = now(), cerrado_por = null,
               recordatorio_reservado_at = null, actualizado_at = now()
         where estado = 'abierto' and prospect_id = p_prospect
           and (coalesce(p_tambien_dms, false) or not de_dms)
        returning id, channel_id, message_ts, de_dms, publicado_at
    )
    select jsonb_build_object(
        'total', (select count(*) from cerrados),
        'visibles', (select count(*) from cerrados where not de_dms),
        'de_dms', (select coalesce(bool_or(de_dms), false) from cerrados),
        -- El más reciente: de él cuelga el contacto. Aparte, el más reciente que no
        -- sale de un mensaje directo, para quien no puede ver lo otro.
        'ultimo', (select jsonb_build_object('id', id, 'canal', channel_id,
                                             'ts', message_ts, 'de_dms', de_dms)
                     from cerrados order by publicado_at desc, id limit 1),
        'ultimo_visible', (select jsonb_build_object('id', id, 'canal', channel_id,
                                                     'ts', message_ts, 'de_dms', false)
                             from cerrados where not de_dms
                            order by publicado_at desc, id limit 1)
    )
$$;

create function public._mcp_apuntar(p_prospect uuid, p_accion text, p_email text, p_datos jsonb)
    returns void
    language sql
    set search_path = ''
as $$
    insert into public.agent_actions (prospect_id, action, payload)
    values (p_prospect, p_accion,
            coalesce(p_datos, '{}'::jsonb)
            || jsonb_build_object('usuario', lower(btrim(p_email)), 'usuario_id', null,
                                  'origen', 'mcp'))
$$;

-- Si un interruptor booleano de `config` está encendido. Cualquier otra cosa, no.
create function public._mcp_encendido(p_clave text) returns boolean
    language sql
    stable
    set search_path = ''
as $$
    select coalesce((select value = 'true'::jsonb from public.config where key = p_clave), false)
$$;

-- ---------------------------------------------------------------------------------
-- "Contacted", con su resultado y su nota.
-- ---------------------------------------------------------------------------------
create function public.mcp_marcar_contactado(
    p_email     text,
    p_prospect  uuid,
    p_resultado text,
    p_nota      text,
    p_ve_dms    boolean
) returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_ve        boolean := coalesce(p_ve_dms, false);
    v_nota      text := nullif(left(btrim(coalesce(p_nota, '')), 500), '');
    v_anterior  public.prospect_state;
    v_estado    public.prospect_state;
    v_cierre    jsonb;
    v_cerrados  integer;
    v_vistos    integer;
    v_ancla     jsonb;
    v_canal     text;
    v_ts        text;
    v_aviso     uuid;
    v_canal_dms text;
    v_fila      uuid;
    v_fila_dms  boolean := false;
    v_contacto  boolean;
    v_n         integer;
    v_resultado_cambiado boolean := false;
    v_nota_guardada      boolean := false;
    v_resultado text;
    v_hubspot   text;
begin
    perform public._mcp_exigir_panel(p_email);

    if p_resultado is not null
       and p_resultado not in ('llamada_agendada', 'esperando_respuesta', 'no_encaja') then
        raise exception 'invalid outcome: %', p_resultado;
    end if;

    select state into v_anterior from public.prospects where id = p_prospect for update;
    if not found then
        raise exception 'person % not found', p_prospect;
    end if;

    -- Un "Contacted" tardío no resucita a nadie (web/app.py::_handle_linea): la persona
    -- sigue descartada y, si le quedaba algún aviso rojo abierto, ya no.
    if v_anterior = 'descartado' and p_resultado is distinct from 'no_encaja' then
        v_cierre := public._mcp_cerrar_avisos(p_prospect, 'descartado', true);
        return jsonb_build_object(
            'cambio', false, 'descartada', true,
            'estado_anterior', v_anterior, 'estado', v_anterior,
            'avisos_cerrados', (v_cierre ->> 'total')::int,
            'avisos_cerrados_visibles', (v_cierre ->> 'visibles')::int,
            'resultado', null, 'resultado_cambiado', false, 'nota_guardada', false,
            'hubspot_estado', null, 'de_dms', false, 'hubspot_encendido', false);
    end if;

    if p_resultado = 'no_encaja' then
        -- "Not a fit": un descarte con motivo, como "Not qualified" (0052).
        update public.prospects
           set state = 'descartado', descarte_motivo = 'no_califica', updated_at = now()
         where id = p_prospect
        returning state into v_estado;
        v_cierre := public._mcp_cerrar_avisos(p_prospect, 'no_califica', true);
    else
        -- Un cliente sigue siendo cliente: contactarlo no lo devuelve atrás.
        update public.prospects
           set state = case when state = 'cliente' then state
                            else 'contactado'::public.prospect_state end,
               updated_at = now()
         where id = p_prospect
        returning state into v_estado;
        v_cierre := public._mcp_cerrar_avisos(p_prospect, 'contactado', true);
    end if;
    v_cerrados := (v_cierre ->> 'total')::int;
    -- Los que quien llama puede ver: de ellos depende todo lo que se le devuelve.
    v_vistos := case when v_ve then v_cerrados else (v_cierre ->> 'visibles')::int end;

    -- El ledger, como el botón; solo si de verdad pasó algo, para que repetir la misma
    -- petición no mueva la fecha del último contacto. Si se cerró algo que salía de un
    -- mensaje directo queda `privado`: `rojos.historial` no lo cuenta fuera de ahí.
    if v_estado is distinct from v_anterior or v_cerrados > 0 then
        perform public._mcp_apuntar(
            p_prospect, 'boton_pulsado', p_email,
            jsonb_build_object('accion', case when p_resultado = 'no_encaja'
                                              then 'no_califica' else 'contactado' end)
            || case when (v_cierre ->> 'de_dms')::boolean
                    then jsonb_build_object('privado', true) else '{}'::jsonb end);
    end if;

    -- La fila del contacto. Hace falta si hay un contacto nuevo que apuntar, o un
    -- resultado o una nota que guardar; si no, no se crea nada.
    v_contacto := v_estado is distinct from v_anterior or v_vistos > 0;
    if v_vistos = 0 then
        -- Sin aviso que cerrar se sigue con el contacto que ya había: el último si la
        -- persona ya estaba así (es el mismo contacto, y su resultado final no se pisa),
        -- o el último que sigue sin resultado final.
        select id into v_fila
          from public.resultados_contacto
         where prospect_id = p_prospect
           and contactado_at >= now() - interval '30 days'
           and (v_ve or not de_dms)
           and (v_estado is not distinct from v_anterior
                or resultado is null or resultado = 'esperando_respuesta')
         order by contactado_at desc, id
         limit 1
           for update;
    end if;

    if v_fila is null and (v_contacto or p_resultado is not null or v_nota is not null) then
        select upper(btrim(value #>> '{}')) into v_canal_dms
          from public.config where key = 'canal_dms' and jsonb_typeof(value) = 'string';
        v_canal_dms := nullif(v_canal_dms, '');

        v_ancla := case when v_ve then v_cierre -> 'ultimo' else v_cierre -> 'ultimo_visible' end;
        if v_ancla is not null and jsonb_typeof(v_ancla) = 'object' then
            v_canal := v_ancla ->> 'canal';
            v_ts := v_ancla ->> 'ts';
            v_aviso := (v_ancla ->> 'id')::uuid;
            v_fila_dms := (v_ancla ->> 'de_dms')::boolean;
        else
            select channel_id, message_ts into v_canal, v_ts
              from public.deliveries
             where prospect_id = p_prospect and kind = 'slack'
               and channel_id is not null and message_ts is not null
               and (v_ve or v_canal_dms is null or upper(btrim(channel_id)) <> v_canal_dms)
             order by created_at desc
             limit 1;
        end if;
        if v_canal is not null and v_canal_dms is not null
           and upper(btrim(v_canal)) = v_canal_dms then
            v_fila_dms := true;
        end if;

        if v_canal is not null and v_ts is not null then
            insert into public.resultados_contacto
                   (prospect_id, channel_id, message_ts, estado, de_dms, aviso_rojo_id)
            values (p_prospect, v_canal, v_ts, 'publicado', v_fila_dms, v_aviso)
            on conflict (channel_id, message_ts, prospect_id) do nothing
            returning id into v_fila;
        end if;
        if v_fila is null then
            -- Sin mensaje del que colgar (o ese mensaje ya tiene su fila): un ancla
            -- propia, `fallido` para que nadie intente publicar ahí.
            insert into public.resultados_contacto
                   (prospect_id, channel_id, message_ts, estado, de_dms, aviso_rojo_id)
            values (p_prospect, 'MCP',
                    (extract(epoch from clock_timestamp())::numeric(16, 6))::text,
                    'fallido', v_fila_dms, v_aviso)
            returning id into v_fila;
        end if;
    end if;

    if v_fila is not null and p_resultado is not null then
        -- La regla de `resultado_contacto._guardar_resultado`: se dice uno donde no
        -- había ninguno, o se pasa de "Waiting on their reply" a otro. El final no se pisa.
        update public.resultados_contacto
           set resultado = p_resultado, resultado_at = now(), resultado_por = null,
               hubspot_estado = 'pendiente', hubspot_intentos = 0, hubspot_at = null,
               espera_reservado_at = null, actualizado_at = now()
         where id = v_fila
           and (resultado is null
                or (resultado = 'esperando_respuesta' and p_resultado <> resultado));
        get diagnostics v_n = row_count;
        v_resultado_cambiado := v_n > 0;
    end if;

    if v_fila is not null and v_nota is not null then
        update public.resultados_contacto
           set nota = v_nota, nota_at = now(), nota_por = null,
               hubspot_estado = 'pendiente', hubspot_intentos = 0, hubspot_at = null,
               actualizado_at = now()
         where id = v_fila and nota is distinct from v_nota;
        get diagnostics v_n = row_count;
        v_nota_guardada := v_n > 0;
    end if;

    if v_fila is not null then
        select resultado, hubspot_estado, de_dms into v_resultado, v_hubspot, v_fila_dms
          from public.resultados_contacto where id = v_fila;
    end if;

    if v_resultado_cambiado then
        perform public._mcp_apuntar(
            p_prospect, 'resultado_contacto', p_email,
            jsonb_build_object('resultado', p_resultado)
            || case when v_fila_dms then jsonb_build_object('privado', true)
                    else '{}'::jsonb end);
    end if;

    return jsonb_build_object(
        'cambio', v_contacto or v_resultado_cambiado or v_nota_guardada,
        'descartada', false,
        'estado_anterior', v_anterior, 'estado', v_estado,
        'avisos_cerrados', v_cerrados,
        'avisos_cerrados_visibles', (v_cierre ->> 'visibles')::int,
        'resultado', v_resultado, 'resultado_cambiado', v_resultado_cambiado,
        'nota_guardada', v_nota_guardada,
        'hubspot_estado', v_hubspot, 'de_dms', coalesce(v_fila_dms, false),
        'hubspot_encendido', public._mcp_encendido('hubspot_activo')
                             and public._mcp_encendido('resultado_activo'));
end;
$$;

-- ---------------------------------------------------------------------------------
-- "Already replied": lo que esperaba una respuesta suya deja de esperar hasta que la
-- otra persona vuelva a escribir. No cambia el estado de nadie.
-- ---------------------------------------------------------------------------------
create function public.mcp_marcar_respondido(p_email text, p_prospect uuid, p_ve_dms boolean)
    returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_ve     boolean := coalesce(p_ve_dms, false);
    v_slack  text;
    v_cierre jsonb;
    v_ahora  text := (extract(epoch from clock_timestamp())::numeric(16, 6))::text;
    v_canal  integer := 0;
    v_dms    integer := 0;
    v_cambio boolean;
begin
    perform public._mcp_exigir_panel(p_email);

    select slack_user_id into v_slack from public.prospects where id = p_prospect for update;
    if not found then
        raise exception 'person % not found', p_prospect;
    end if;

    v_cierre := public._mcp_cerrar_avisos(p_prospect, 'respondido', v_ve);

    -- Hilos y menciones del canal donde lo que espera lo escribió esta persona: la marca
    -- de `seguimiento_canal.resolver_a_mano`, puesta en este instante. Nunca retrocede.
    update public.seguimiento_canal s
       set resuelto_ts = case when s.resuelto_ts is not null
                                   and s.resuelto_ts::numeric > v_ahora::numeric
                              then s.resuelto_ts else v_ahora end,
           resuelto_a_mano_at = now(), resuelto_a_mano_por = null, actualizado_at = now()
      from public.slack_messages m
     where m.channel_id = s.channel_id and m.ts = s.pendiente_ts and m.user_id = v_slack
       and (s.resuelto_ts is null or s.resuelto_ts::numeric < s.pendiente_ts::numeric);
    get diagnostics v_canal = row_count;

    -- Su conversación directa, solo para quien puede verla (web/app.py::_marcar_respondido).
    if v_ve then
        update public.dm_rastro
           set respondido_a_mano_at = now(), respondido_a_mano_por = null,
               respondido_a_mano_hasta = greatest(respondido_a_mano_hasta, now())
         where (prospect_id = p_prospect or slack_user_id = v_slack)
           and ultimo_de = 'otro'
           and (respondido_a_mano_hasta is null
                or respondido_a_mano_hasta < to_timestamp(ultimo_ts::numeric));
        get diagnostics v_dms = row_count;
    end if;

    v_cambio := (v_cierre ->> 'total')::int > 0 or v_canal > 0 or v_dms > 0;
    if v_cambio then
        perform public._mcp_apuntar(
            p_prospect, 'boton_pulsado', p_email,
            jsonb_build_object('accion', 'respondido')
            || case when v_dms > 0 or (v_cierre ->> 'de_dms')::boolean
                    then jsonb_build_object('privado', true) else '{}'::jsonb end);
    end if;

    return jsonb_build_object(
        'cambio', v_cambio,
        'avisos_cerrados', (v_cierre ->> 'total')::int,
        'canal_resueltos', v_canal,
        'dm_resuelto', v_dms > 0);
end;
$$;

-- ---------------------------------------------------------------------------------
-- "Discard" y "Not qualified". No borra nada: la ficha se queda, descartada.
-- ---------------------------------------------------------------------------------
create function public.mcp_descartar(p_email text, p_prospect uuid, p_motivo text)
    returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_anterior public.prospect_state;
    v_motivo   text;
    v_cierre   jsonb;
begin
    perform public._mcp_exigir_panel(p_email);

    if p_motivo is null or p_motivo not in ('no_califica', 'descartar') then
        raise exception 'invalid reason: %', coalesce(p_motivo, '');
    end if;

    select state, descarte_motivo into v_anterior, v_motivo
      from public.prospects where id = p_prospect for update;
    if not found then
        raise exception 'person % not found', p_prospect;
    end if;

    if v_anterior = 'descartado' then
        -- Ya lo estaba: no se cambia nada de la ficha. Si le quedaba algún aviso rojo
        -- abierto, se cierra como lo cerraría la pasada del worker.
        v_cierre := public._mcp_cerrar_avisos(p_prospect, 'descartado', true);
        return jsonb_build_object(
            'cambio', false, 'estado_anterior', v_anterior, 'estado', v_anterior,
            'descarte_motivo', v_motivo,
            'avisos_cerrados', (v_cierre ->> 'total')::int,
            'avisos_cerrados_visibles', (v_cierre ->> 'visibles')::int);
    end if;

    v_motivo := case when p_motivo = 'no_califica' then 'no_califica' end;
    update public.prospects
       set state = 'descartado', descarte_motivo = v_motivo, updated_at = now()
     where id = p_prospect;
    v_cierre := public._mcp_cerrar_avisos(p_prospect, p_motivo, true);
    perform public._mcp_apuntar(
        p_prospect, 'boton_pulsado', p_email,
        jsonb_build_object('accion', p_motivo)
        || case when (v_cierre ->> 'de_dms')::boolean
                then jsonb_build_object('privado', true) else '{}'::jsonb end);

    return jsonb_build_object(
        'cambio', true, 'estado_anterior', v_anterior, 'estado', 'descartado',
        'descarte_motivo', v_motivo,
        'avisos_cerrados', (v_cierre ->> 'total')::int,
        'avisos_cerrados_visibles', (v_cierre ->> 'visibles')::int);
end;
$$;

-- ---------------------------------------------------------------------------------
-- "Remind me later": los avisos rojos abiertos de la persona no se recuerdan hasta
-- dentro de un rato. Siguen abiertos.
-- ---------------------------------------------------------------------------------
create function public.mcp_posponer_avisos(
    p_email    text,
    p_prospect uuid,
    p_minutos  integer,
    p_ve_dms   boolean
) returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_ve      boolean := coalesce(p_ve_dms, false);
    v_minutos integer := p_minutos;
    v_valor   jsonb;
    v_hasta   timestamptz;
    v_n       integer;
begin
    perform public._mcp_exigir_panel(p_email);

    if v_minutos is null then
        -- Lo que tarda el botón: `rojos_posponer_minutos`, 120 si no vale.
        select value into v_valor from public.config where key = 'rojos_posponer_minutos';
        v_minutos := case when jsonb_typeof(v_valor) = 'number'
                               and (v_valor #>> '{}') ~ '^[0-9]{1,5}$'
                               and (v_valor #>> '{}')::int between 1 and 4320
                          then (v_valor #>> '{}')::int else 120 end;
    end if;
    if v_minutos not between 1 and 4320 then
        raise exception 'invalid snooze: must be between 1 minute and 72 hours';
    end if;

    perform 1 from public.prospects where id = p_prospect for update;
    if not found then
        raise exception 'person % not found', p_prospect;
    end if;

    v_hasta := now() + make_interval(mins => v_minutos);
    update public.avisos_rojos
       set pospuesto_hasta = v_hasta, actualizado_at = now()
     where prospect_id = p_prospect and estado = 'abierto' and (v_ve or not de_dms);
    get diagnostics v_n = row_count;

    if v_n > 0 then
        perform public._mcp_apuntar(
            p_prospect, 'rojo_pospuesto', p_email,
            jsonb_build_object('avisos', v_n, 'hasta', v_hasta));
    end if;

    return jsonb_build_object('avisos', v_n, 'hasta', v_hasta, 'minutos', v_minutos);
end;
$$;

-- ---------------------------------------------------------------------------------
-- "Add a note": la nota del último contacto. Reemplaza a la que hubiera.
--
-- `p_ve_dms` no estaba en el diseño y hace falta: sin él, quien no puede ver lo de los
-- mensajes directos sabría -- por si la nota se guarda o no -- que existe un contacto
-- nacido de un DM. Para esa persona esos contactos no existen.
-- ---------------------------------------------------------------------------------
create function public.mcp_nota_contacto(
    p_email    text,
    p_prospect uuid,
    p_nota     text,
    p_ve_dms   boolean
) returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_ve       boolean := coalesce(p_ve_dms, false);
    v_nota     text := btrim(coalesce(p_nota, ''));
    v_estado   public.prospect_state;
    v_fila     uuid;
    v_anterior text;
    v_n        integer;
begin
    perform public._mcp_exigir_panel(p_email);

    if char_length(v_nota) not between 1 and 500 then
        raise exception 'invalid note: must be 1 to 500 characters';
    end if;

    select state into v_estado from public.prospects where id = p_prospect for update;
    if not found then
        raise exception 'person % not found', p_prospect;
    end if;

    select id, nota into v_fila, v_anterior
      from public.resultados_contacto
     where prospect_id = p_prospect and (v_ve or not de_dms)
     order by contactado_at desc, id
     limit 1
       for update;

    if v_fila is null then
        if v_estado not in ('contactado', 'cliente') then
            raise exception 'no contact on record';
        end if;
        -- Contactada por un camino que no dejó fila (el panel, una tarjeta vieja): se
        -- crea ahora, con el ancla propia.
        insert into public.resultados_contacto (prospect_id, channel_id, message_ts, estado)
        values (p_prospect, 'MCP',
                (extract(epoch from clock_timestamp())::numeric(16, 6))::text, 'fallido')
        returning id into v_fila;
    end if;

    update public.resultados_contacto
       set nota = v_nota, nota_at = now(), nota_por = null,
           hubspot_estado = 'pendiente', hubspot_intentos = 0, hubspot_at = null,
           actualizado_at = now()
     where id = v_fila and nota is distinct from v_nota;
    get diagnostics v_n = row_count;

    return jsonb_build_object(
        'cambio', v_n > 0,
        'reemplazo', v_n > 0 and v_anterior is not null,
        'hubspot_estado', (select hubspot_estado from public.resultados_contacto
                            where id = v_fila),
        'hubspot_encendido', public._mcp_encendido('hubspot_activo')
                             and public._mcp_encendido('resultado_activo'));
end;
$$;

-- ---------------------------------------------------------------------------------
-- "Talked" y la nota de la lista de un evento: el cuerpo de `panel_lista_hablado` (con
-- p_hablado = true) y, con nota, el de `panel_lista_nota` (0042), con el correo de quien
-- llama donde aquellas usan `panel_email()`.
-- ---------------------------------------------------------------------------------
create function public.mcp_evento_hablado(
    p_email   text,
    p_lista   uuid,
    p_usuario text,
    p_nota    text
) returns jsonb
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_texto  text := btrim(coalesce(p_nota, ''));
    v_antes  timestamptz;
    v_ahora  timestamptz;
    v_nota   uuid;
begin
    perform public._mcp_exigir_panel(p_email);

    if char_length(v_texto) > 4000 then
        raise exception 'invalid note: must be 1 to 4000 characters';
    end if;

    select hablado_at into v_antes
      from public.lista_asistentes
     where lista_id = p_lista and slack_user_id = p_usuario
       for update;
    if not found then
        raise exception 'attendee not found';
    end if;

    update public.lista_asistentes
       set hablado_at  = coalesce(hablado_at, now()),
           hablado_por = coalesce(hablado_por, lower(btrim(p_email)))
     where lista_id = p_lista and slack_user_id = p_usuario
    returning hablado_at into v_ahora;

    if v_texto <> '' then
        insert into public.lista_notas (lista_id, slack_user_id, texto, autor)
        values (p_lista, p_usuario, v_texto, lower(btrim(p_email)))
        returning id into v_nota;
    end if;

    return jsonb_build_object(
        'cambio', v_antes is null or v_nota is not null,
        'ya_hablado', v_antes is not null,
        'hablado_at', v_ahora,
        'nota_id', v_nota,
        'notas', (select count(*) from public.lista_notas
                   where lista_id = p_lista and slack_user_id = p_usuario),
        'hubspot_encendido', public._mcp_encendido('hubspot_activo')
                             and public._mcp_encendido('hubspot_evento_activo'));
end;
$$;

revoke all on function public._mcp_cerrar_avisos(uuid, text, boolean)
    from public, anon, authenticated;
revoke all on function public._mcp_apuntar(uuid, text, text, jsonb)
    from public, anon, authenticated;
revoke all on function public._mcp_encendido(text) from public, anon, authenticated;
revoke all on function public.mcp_marcar_contactado(text, uuid, text, text, boolean)
    from public, anon, authenticated;
revoke all on function public.mcp_marcar_respondido(text, uuid, boolean)
    from public, anon, authenticated;
revoke all on function public.mcp_descartar(text, uuid, text) from public, anon, authenticated;
revoke all on function public.mcp_posponer_avisos(text, uuid, integer, boolean)
    from public, anon, authenticated;
revoke all on function public.mcp_nota_contacto(text, uuid, text, boolean)
    from public, anon, authenticated;
revoke all on function public.mcp_evento_hablado(text, uuid, text, text)
    from public, anon, authenticated;
