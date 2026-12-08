-- A quién se etiqueta en los avisos que corren (ACT NOW).
--
-- AG lo pidió: "las alertas rojas, que siempre me etiqueten". Con el canal en silencio
-- un aviso rojo se quedaba sin ver; una etiqueta (`<@U…>`) sí le llega al móvil. La
-- regla vive en `delivery/prioridad.py` (`mencion`): solo el nivel ACT NOW la lleva, en
-- la cabecera de cada aviso y en la sección roja del resumen del día.
--
-- `avisar_a` es el id de esa persona en el Slack de HANDOFF (U… o W…), que no es su id
-- en el Founders Club. Nace vacía, y vacía todo sale exactamente como antes; el valor
-- real se pone en producción, no aquí. El agente sigue sin escribir nunca en el Founders
-- Club: esto solo cambia el texto de lo que ya publicaba en el Slack de Handoff.
--
-- 0001 a 0052 ya están aplicadas o por aplicar tal cual: nunca se tocan. Esto solo añade.

insert into public.config (key, value) values ('avisar_a', '""'::jsonb)
on conflict (key) do nothing;

-- Política propia para esta clave, como cada grupo desde 0012: una cadena vacía o con
-- forma de id de usuario de Slack (la misma expresión que `prioridad.USUARIO_SLACK`).
create policy panel_ajusta_avisar_a on public.config for update to authenticated
    using (public.is_panel_user() and key = 'avisar_a')
    with check (
        public.is_panel_user()
        and key = 'avisar_a'
        and case when jsonb_typeof(value) = 'string'
                 then (value #>> '{}') ~ '^([UW][A-Z0-9]{8,})?$'
                 else false end
    );
