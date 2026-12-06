-- Lo que cada persona de una lista de evento ha escrito en el club: su presentación y
-- sus últimos mensajes, para leerlos en su tarjeta antes de ir a saludarla.
--
-- No se guarda nada nuevo. El texto ya está en `slack_messages` (0004), que el panel
-- puede leer desde 0006; lo que hace falta es no traerse miles de mensajes a la página
-- para enseñar cuatro por persona. PostgREST no sabe pedir "los N últimos de cada uno",
-- así que el corte se hace aquí: una sola llamada devuelve, por asistente, como mucho
-- una presentación y tres mensajes más.
--
-- Qué cuenta como presentación: lo mismo que en `signals/eventos.py`. Un mensaje
-- PRINCIPAL (no una respuesta de un hilo: eso es un "Welcome!") en el canal que el
-- equipo eligió en Settings (`config.canal_presentaciones`). Si alguien escribió varios,
-- vale el primero que leímos; los demás salen entre sus mensajes. Sin canal elegido no
-- hay presentaciones, solo mensajes: el canal no se adivina.
--
-- Fuera quedan los `ignorado` (avisos de sistema como "joined the channel", bots y la
-- cuenta lectora: así los marca ingest/watcher.py) y los mensajes sin texto.
--
-- `security invoker` (el valor por defecto, y aquí a propósito): la función lee con los
-- permisos de quien pregunta, así que las políticas `is_panel_user()` de
-- slack_messages, lista_asistentes, canales y config siguen mandando. La comprobación
-- del principio solo sirve para contestar "not authorized" en vez de una lista vacía,
-- como el resto de `panel_*`.
--
-- El texto se recorta a 4000 caracteres: es lo que Slack deja escribir en un mensaje
-- normal, y evita que un mensaje desmesurado engorde la página que se carga en el
-- teléfono. 0001 a 0046 ya están en producción: esto solo añade.

create function public.panel_lista_publicaciones(p_lista uuid)
    returns table (
        slack_user_id text,
        channel_id    text,
        canal         text,
        ts            text,
        thread_ts     text,
        texto         text,
        es_intro      boolean
    )
    language plpgsql
    stable
    set search_path = ''
as $$
declare
    v_intros text;
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;

    select upper(btrim(c.value #>> '{}')) into v_intros
      from public.config c
     where c.key = 'canal_presentaciones' and jsonb_typeof(c.value) = 'string';

    return query
    with gente as (
        select a.slack_user_id as uid
          from public.lista_asistentes a
         where a.lista_id = p_lista and a.en_canal and a.excluido is not true
    ),
    intro as (
        select g.uid, i.channel_id, i.ts, i.thread_ts, i.text
          from gente g
          join lateral (
                select sm.channel_id, sm.ts, sm.thread_ts, sm.text
                  from public.slack_messages sm
                 where sm.user_id = g.uid
                   and coalesce(v_intros, '') <> ''
                   and upper(sm.channel_id) = v_intros
                   and (sm.thread_ts is null or sm.thread_ts = sm.ts)
                   and sm.status <> 'ignorado'
                   and btrim(coalesce(sm.text, '')) <> ''
                   and sm.ts ~ '^[0-9]+[.][0-9]+$'
                 order by sm.ts::numeric asc
                 limit 1) i on true
    ),
    otros as (
        select g.uid, m.channel_id, m.ts, m.thread_ts, m.text
          from gente g
          join lateral (
                select sm.channel_id, sm.ts, sm.thread_ts, sm.text
                  from public.slack_messages sm
                 where sm.user_id = g.uid
                   and sm.status <> 'ignorado'
                   and btrim(coalesce(sm.text, '')) <> ''
                   and sm.ts ~ '^[0-9]+[.][0-9]+$'
                   and not exists (
                        select 1 from intro i
                         where i.uid = g.uid
                           and i.channel_id = sm.channel_id and i.ts = sm.ts)
                 -- Primero lo que publicó por su cuenta; las respuestas en hilos ("Welcome!")
                 -- solo rellenan si no hay tres mensajes propios.
                 order by (sm.thread_ts is not null and sm.thread_ts <> sm.ts),
                          sm.ts::numeric desc
                 limit 3) m on true
    ),
    todo as (
        select i.uid, i.channel_id, i.ts, i.thread_ts, i.text, true as es_intro from intro i
        union all
        select o.uid, o.channel_id, o.ts, o.thread_ts, o.text, false from otros o
    )
    select t.uid, t.channel_id, nullif(btrim(cn.nombre), ''), t.ts, t.thread_ts,
           left(t.text, 4000), t.es_intro
      from todo t
      left join public.canales cn on cn.channel_id = t.channel_id
     order by t.uid, t.es_intro desc, t.ts::numeric desc;
end;
$$;

revoke all on function public.panel_lista_publicaciones(uuid) from public, anon;
grant execute on function public.panel_lista_publicaciones(uuid) to authenticated;
