-- La historia de mensajes directos con cada persona, en la lista de un evento (0042).
--
-- Cada tarjeta de la lista dice si el dueño de la credencial ya habló por DM con esa
-- persona, cuándo fue el último mensaje y quién debe la respuesta. Sale del rastro
-- (`dm_rastro`, 0027): con quién, cuándo y quién escribió último. Nunca el texto, que el
-- rastro no guarda y que `dm_mensajes` (0031) no deja leer al panel.
--
-- "Solo él lo ve": el panel no tiene roles ni sabe de quién es la credencial de Slack
-- (`panel_users`, 0006, es una lista plana de correos). Así que esto añade lo mínimo:
-- una clave de config con los correos que ven esa historia en las listas de evento,
-- vacía por omisión (nadie), y la comprobación vive en la base, dentro de la función
-- que entrega los datos.
--
-- OJO, para no engañarse: `dm_rastro` ya lo puede leer cualquier persona del panel
-- (política `panel_lee_dm_rastro`, 0027), y Home, la ficha de la persona y el chat lo
-- enseñan. Esta lista blanca decide quién lo ve EN LA LISTA DEL EVENTO; no esconde el
-- rastro del resto del equipo. Para eso habría que cerrar la política de 0027.
--
-- 0001 a 0047 ya están aplicadas en producción: nunca se tocan. Esto solo añade, y no
-- toca la vista `lista_asistentes_vista`.

insert into public.config (key, value) values
    -- Los correos (en minúsculas) que ven la historia de DMs en las listas de evento.
    -- Se cambia a mano en la base, igual que el kill switch: ninguna política de
    -- `config` deja tocar esta clave desde el panel, así que nadie se añade solo.
    ('dm_historial_emails', '[]'::jsonb)
on conflict (key) do nothing;

-- Si quien mira ve la historia de DMs: está en el panel Y su correo está en la lista.
-- Un valor que no sea una lista de textos no deja pasar a nadie.
create function public.panel_ve_dms() returns boolean
    language sql stable
    security definer
    set search_path = ''
as $$
    select public.is_panel_user() and exists (
        select 1
          from public.config c
         cross join lateral jsonb_array_elements(
                   case when jsonb_typeof(c.value) = 'array' then c.value else '[]'::jsonb end
               ) as e(correo)
         where c.key = 'dm_historial_emails'
           and jsonb_typeof(e.correo) = 'string'
           and lower(btrim(e.correo #>> '{}')) = public.panel_email()
    )
$$;

-- El rastro de DMs de quienes están en una lista: una fila por persona con rastro, la
-- conversación más reciente si hubiera más de una. Sin permiso devuelve vacío, igual
-- que hace RLS: la página no distingue "no hay DMs" de "no te toca verlos".
create function public.panel_lista_dms(p_lista uuid)
    returns table (slack_user_id text, ultimo_ts text, ultimo_de text, respondido boolean)
    language sql stable
    security definer
    set search_path = ''
as $$
    select distinct on (r.slack_user_id) r.slack_user_id, r.ultimo_ts, r.ultimo_de,
           -- Quien debía contestar ya reaccionó con un emoji (0033): nadie debe nada.
           r.respondido_con_emoji
      from public.dm_rastro r
      join public.lista_asistentes a
        on a.slack_user_id = r.slack_user_id and a.lista_id = p_lista
     where public.panel_ve_dms()
       -- Los mismos que enseña la vista: quien sigue en el canal y no es un bot.
       and a.en_canal and a.excluido is not true
     order by r.slack_user_id, r.ultimo_ts desc
$$;

revoke all on function public.panel_ve_dms() from public, anon;
revoke all on function public.panel_lista_dms(uuid) from public, anon;
grant execute on function public.panel_ve_dms() to authenticated;
grant execute on function public.panel_lista_dms(uuid) to authenticated;
