"""Lo rojo etiqueta a AG (0053): `avisar_a` y `prioridad.mencion`.

Lo que cuidan estos tests:

1. Solo ACT NOW lleva la etiqueta, justo detrás de la marca, en cualquier aviso.
2. La etiqueta nunca puede costar un aviso: sin clave, con un valor que no es un id de
   usuario, o con la base rota, el aviso sale como salía antes.
3. Los botones siguen quitando la marca entera, etiqueta incluida.
"""

import json

import pytest

from handoff_agent import db, db_config
from handoff_agent.delivery import aviso_lector, prioridad, slack_writer
from handoff_agent.delivery.prioridad import AHORA, FYI, HOY

AG = "U06GHJPJFED"


def avisar_a(valor) -> None:
    db.execute(
        "insert into config (key, value) values ('avisar_a', %s::jsonb) "
        "on conflict (key) do update set value = excluded.value",
        (json.dumps(valor),),
    )


def test_the_key_is_born_empty_and_nothing_changes(conn):
    assert db_config.value("avisar_a", "x") == ""
    assert prioridad.mencion(AHORA) == ""
    assert prioridad.cabecera("🔥 *HIGH SIGNAL*", AHORA) == "🔴 *ACT NOW* · 🔥 *HIGH SIGNAL*"


def test_only_act_now_tags_him_right_after_the_label(restore_config):
    avisar_a(AG)
    assert prioridad.cabecera("🔥 *HIGH SIGNAL*", AHORA) == (
        f"🔴 *ACT NOW* · <@{AG}> · 🔥 *HIGH SIGNAL*"
    )
    assert prioridad.marca(AHORA) == f"🔴 *ACT NOW* · <@{AG}>"
    assert prioridad.cabecera("👀 *MEDIUM SIGNAL*", HOY) == "🟡 *TODAY* · 👀 *MEDIUM SIGNAL*"
    assert prioridad.cabecera("📣 *What's new*", FYI) == "⚪ *FYI* · 📣 *What's new*"
    # La notificación del móvil no cambia: la etiqueta va en el mensaje.
    assert prioridad.resumen("High signal: Ada", AHORA) == "🔴 Act now · High signal: Ada"


def test_the_id_is_tidied_before_use(restore_config):
    avisar_a(f"  {AG.lower()} ")
    assert prioridad.mencion(AHORA) == f"<@{AG}>"


@pytest.mark.parametrize(
    "malo", ["anthony", "@anthony", "<!channel>", "U06GHJPJFED> <!channel", "C0C68LJQKMK", 7, None]
)
def test_anything_that_is_not_a_user_id_tags_nobody(restore_config, malo):
    avisar_a(malo)
    assert prioridad.mencion(AHORA) == ""
    assert prioridad.cabecera("🔥 *HIGH SIGNAL*", AHORA) == "🔴 *ACT NOW* · 🔥 *HIGH SIGNAL*"


def test_a_broken_database_never_costs_the_alert(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("base caída")

    monkeypatch.setattr(db_config, "value", boom)
    assert prioridad.cabecera("🔥 *HIGH SIGNAL*", AHORA) == "🔴 *ACT NOW* · 🔥 *HIGH SIGNAL*"


def test_the_buttons_take_the_whole_label_off_tag_included(restore_config):
    avisar_a(AG)
    for nivel in prioridad.NIVELES:
        assert prioridad.sin_marca(prioridad.cabecera("🔥 *HIGH SIGNAL*\nAda", nivel)) == (
            "🔥 *HIGH SIGNAL*\nAda"
        )
    # Una etiqueta que no va detrás de la marca es texto del aviso: no se toca.
    assert prioridad.sin_marca(f"<@{AG}> · hola") == f"<@{AG}> · hola"


def test_a_real_red_alert_goes_out_tagged(restore_config, monkeypatch):
    avisar_a(AG)
    enviados = []

    def post(bloques, texto, **kw):
        enviados.append((bloques, texto))
        return "CHANDOFF", "1.0"

    monkeypatch.setattr(slack_writer, "post_card", post)
    assert aviso_lector.avisar_credencial_caducada() is True
    bloques, texto = enviados[0]
    assert bloques[0]["text"]["text"].startswith(f"🔴 *ACT NOW* · <@{AG}> · ⚠️")
    assert f"<@{AG}>" not in texto
