-- La respuesta sugerida de cada aviso rojo (punto 7) y cada cuánto puede volver alguien
-- ya contactado (punto 10).
--
-- 0055 dejó los dos interruptores (`rojos_sugerencia_activa`, `rojos_reaviso_activo`,
-- los dos apagados) y la columna `avisos_rojos.reaviso`. Aquí va lo que les faltaba para
-- funcionar sin poder repetirse:
--
-- 1. `sugerencias_rojo`: la reserva de la sugerencia de un aviso. La sugerencia cuesta
--    una llamada al modelo y se publica en el hilo del aviso; sin una fila que se
--    escriba ANTES de las dos cosas, dos workers pagarían y publicarían la misma. Es el
--    mismo "reservar y luego publicar" de `resumenes_prioridad` (0039).
-- 2. `rojos_reaviso_dias`: la ventana en la que una misma persona ya contactada puede
--    volver como aviso rojo UNA vez.
--
-- 0001 a 0055 no se tocan (0054 está reservada, y 0056 y 0057 son de otros). Esto solo
-- añade. Nada publica más por aplicar esta migración: los dos interruptores siguen
-- apagados.

-- 1. La reserva de la sugerencia ---------------------------------------------------------
--
-- Una fila por aviso rojo al que se le intentó dar una sugerencia, y nunca una segunda:
-- el intento es uno, salga bien o mal. Si el modelo falla, la salida no pasa la
-- validación o Slack no la admite, el aviso se queda sin sugerencia y no se vuelve a
-- pagar por él.
--
-- Aquí NO se guarda el texto de la sugerencia ni el de ningún mensaje: solo que se
-- intentó y cómo acabó. La sugerencia vive en Slack, en el hilo de su aviso.
create table public.sugerencias_rojo (
    aviso_id uuid primary key references public.avisos_rojos (id) on delete cascade,
    -- `reservado`: se está generando o publicando (o el worker murió a medias: se queda
    -- así y no se reintenta). `publicado`: está en el hilo (`hilo_ts`).
    -- `sin_sugerencia`: no tocaba o no se pudo enseñar (`motivo`). `fallido`: el modelo
    -- o Slack fallaron (`motivo`).
    estado   text not null default 'reservado'
             check (estado in ('reservado', 'publicado', 'sin_sugerencia', 'fallido')),
    -- Por qué no hay sugerencia. Una palabra nuestra, nunca texto de nadie.
    motivo   text check (motivo is null or char_length(motivo) <= 40),
    -- El `ts` de la respuesta en el hilo del aviso, en el Slack de HANDOFF.
    hilo_ts  text,
    created_at     timestamptz not null default now(),
    actualizado_at timestamptz not null default now()
);
alter table public.sugerencias_rojo enable row level security;
-- Contabilidad interna del worker, como `avisos_rojos` (0055): ni el panel ni la API la
-- leen.
revoke all on public.sugerencias_rojo from anon, authenticated;

-- 2. La ventana del reaviso --------------------------------------------------------------
insert into public.config (key, value) values
    -- Cuántos días tienen que pasar para que la misma persona ya contactada pueda
    -- volver otra vez como aviso rojo. Dentro de la ventana vuelve una sola vez.
    ('rojos_reaviso_dias', '7'::jsonb)
on conflict (key) do nothing;

-- Política propia para esta clave y ninguna más, como cada grupo desde 0012: un entero
-- entre 1 y 90. El `case` protege su cast: solo se evalúa si es un número (0023).
create policy panel_ajusta_reaviso on public.config for update to authenticated
    using (public.is_panel_user() and key = 'rojos_reaviso_dias')
    with check (
        public.is_panel_user()
        and key = 'rojos_reaviso_dias'
        and case when jsonb_typeof(value) = 'number'
                 then (value #>> '{}')::numeric = trunc((value #>> '{}')::numeric)
                      and (value #>> '{}')::numeric between 1 and 90
                 else false
            end
    );
