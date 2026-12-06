"""El resumen de cada noche durante un evento (0049).

Lo que cuidan estos tests:

1. Que diga lo que AG aprobó: con quién se habló hoy, qué se apuntó y quién queda del
   Top 20, con el mismo Top 20 que enseña el panel.
2. Que sea UN mensaje por lista y noche, reservando antes, y ninguno sin movimiento:
   antes y después del retiro se queda callado.
3. Que "hoy" sea el día de `zona_horaria`, y que lo hablado después del resumen no se
   pierda: sale en el de mañana.
4. Que lo que teclea el equipo y lo que viene de perfiles ajenos no haga daño, y que
   nada pase de los topes de Slack.
5. Que respete el interruptor y los frenos, y que nada de esto lance.
"""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from handoff_agent import db, llm
from handoff_agent.delivery import resumen_evento, slack_writer
from tests.test_panel_rls import ALLOWED, STRANGER, as_user

NY = ZoneInfo("America/New_York")
# Sábado 5 de diciembre de 2026, las 20:30 en Nueva York: ya es domingo 6 en UTC.
NOCHE = datetime(2026, 12, 5, 20, 30, tzinfo=NY)
HOY = NOCHE.date()


def a_las(hora, minuto=0, dia=5):
    return datetime(2026, 12, dia, hora, minuto, tzinfo=NY)


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """Bot configurado y `post_card` sustituido: lo publicado queda en la lista."""
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "CHANDOFF")
    monkeypatch.setenv("PANEL_URL", "https://panel.example")
    posted = []

    def post_card(blocks, text):
        posted.append(
            {"blocks": blocks, "text": text, "json": json.dumps(blocks, ensure_ascii=False)}
        )
        return "CHANDOFF", f"1700000000.{len(posted):06d}"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    return posted


@pytest.fixture
def listo(conn, restore_config):
    return conn


@pytest.fixture
def lista(listo):
    return crear_lista()


def ajuste(clave, valor):
    db.execute("update config set value = %s::jsonb where key = %s", (json.dumps(valor), clave))


def valor(clave):
    return db.fetch_one("select value from config where key = %s", (clave,))["value"]


def crear_lista(nombre="Cap Cana Retreat", canal="C0RETIRO", activa=True):
    return db.fetch_one(
        "insert into listas_evento (nombre, slack_channel_id, activa) values (%s, %s, %s) "
        "returning id::text as id",
        (nombre, canal, activa),
    )["id"]


def asistente(
    lista_id,
    uid,
    nombre,
    empresa=None,
    *,
    cargo=None,
    encaje=None,
    estado="investigado",
    marca=None,
    hablado=None,
):
    """Alguien del canal. Con `empresa` o `encaje` tiene además ficha, y con `encaje`
    (0 a 3) un dossier: la vista le da 10 puntos por cada punto de encaje."""
    db.execute(
        "insert into lista_asistentes (lista_id, slack_user_id, nombre, cargo, marca, "
        "hablado_at, hablado_por) values (%s, %s, %s, %s, %s, %s, %s)",
        (lista_id, uid, nombre, cargo, marca, hablado, ALLOWED if hablado else None),
    )
    if empresa is None and encaje is None:
        return
    pid = db.fetch_one(
        "insert into prospects (slack_user_id, full_name, company_name, state) "
        "values (%s, %s, %s, %s) returning id",
        (uid, nombre, empresa, estado),
    )["id"]
    if encaje is not None:
        contenido = {"encaje_handoff": {"puntuacion": encaje, "evidencia": "x", "razon": "r"}}
        db.execute(
            "insert into dossiers (prospect_id, version, content, sources) "
            "values (%s, 1, %s, '[]'::jsonb)",
            (pid, json.dumps(contenido)),
        )


def nota(lista_id, uid, texto, cuando):
    db.execute(
        "insert into lista_notas (lista_id, slack_user_id, texto, autor, created_at) "
        "values (%s, %s, %s, %s, %s)",
        (lista_id, uid, texto, ALLOWED, cuando),
    )


def hablar(lista_id, uid, cuando):
    db.execute(
        "update lista_asistentes set hablado_at = %s, hablado_por = %s "
        "where lista_id = %s and slack_user_id = %s",
        (cuando, ALLOWED, lista_id, uid),
    )


def filas():
    return db.fetch_all("select * from resumenes_evento order by dia, created_at")


def fila():
    todas = filas()
    return todas[-1] if todas else None


def acciones(action):
    return db.fetch_all("select payload from agent_actions where action = %s", (action,))


def textos(publicado) -> list[str]:
    return [b["text"]["text"] for b in publicado["blocks"] if b["type"] == "section"]


def seccion(publicado, titulo) -> list[str]:
    """Las líneas que van detrás de un título, hasta el título siguiente."""
    lineas = "\n".join(textos(publicado)).splitlines()
    inicio = next(i for i, linea in enumerate(lineas) if linea.startswith(titulo))
    salida = []
    for linea in lineas[inicio + 1 :]:
        if linea.startswith("*"):
            break
        salida.append(linea)
    return salida


def pie(publicado) -> str:
    return publicado["blocks"][-1]["elements"][0]["text"]


# ---------------------------------------------------------------------------------
# Qué dice
# ---------------------------------------------------------------------------------


def test_the_defaults_of_the_migration(conn):
    assert valor("resumen_evento_activo") is True
    assert valor("resumen_evento_hora") == 20
    assert resumen_evento.HORA == 20


def test_the_recap_as_he_sees_it(lista, slack):
    asistente(lista, "UADA", "Ada Ruiz", "Acme", cargo="COO", encaje=3, hablado=a_las(11))
    asistente(lista, "UBEN", "Ben Soto", "Beta", encaje=2, hablado=a_las(15))
    asistente(lista, "UCOR", "Cora Díaz", "Gamma", encaje=3)
    asistente(lista, "UDAN", "Dan Paz")
    nota(lista, "UADA", "Needs two SDRs by January", a_las(11, 5))

    assert resumen_evento.publicar(NOCHE) == 1
    (publicado,) = slack
    assert textos(publicado) == [
        (
            "⚪ *FYI* · 🤝 *EVENT RECAP · Cap Cana Retreat* · Sat, Dec 5\n"
            "\n"
            "*Talked to today (2)*\n"
            "• *Ada Ruiz* — Acme (COO)\n"
            "> Needs two SDRs by January\n"
            "• *Ben Soto* — Beta"
        ),
        ("*Still to find from your Top 20 (2)*\n• *Cora Díaz* — Gamma · score 30\n• *Dan Paz*"),
    ]
    assert pie(publicado) == (
        "Talked to 2 of 4 so far · 2 of your Top 20 · "
        f"<https://panel.example/eventos/{lista}|Open the list>"
    )
    assert publicado["blocks"][-1]["type"] == "context"
    assert publicado["text"] == (
        "⚪ FYI · Event recap · Cap Cana Retreat: talked to 2 today, 2 of your Top 20 still to find"
    )


def test_people_come_in_the_order_he_talked_to_them(lista, slack):
    asistente(lista, "U1", "Zoe", hablado=a_las(9))
    asistente(lista, "U2", "Abe", hablado=a_las(16))
    asistente(lista, "U3", "Mia", hablado=a_las(12))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today") == ["• *Zoe*", "• *Mia*", "• *Abe*"]


def test_only_the_notes_of_today_are_quoted(lista, slack):
    asistente(lista, "UADA", "Ada", hablado=a_las(10, dia=3))
    nota(lista, "UADA", "old note from Thursday", a_las(10, dia=3))
    nota(lista, "UADA", "today she asked for a quote", a_las(14))
    assert resumen_evento.publicar(NOCHE) == 1
    # Se habló con ella el jueves, pero hoy se apuntó algo: sale, con la nota de hoy.
    assert seccion(slack[0], "*Talked to today (1)") == [
        "• *Ada*",
        "> today she asked for a quote",
    ]
    assert "old note" not in slack[0]["json"]


def test_someone_whose_mark_was_undone_is_not_listed(lista, slack):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    asistente(lista, "UBEN", "Ben")
    # A Ben se le apuntó una nota y luego se pulsó "Undo talked".
    nota(lista, "UBEN", "wrong person", a_las(11))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today (1)") == ["• *Ada*"]
    assert "wrong person" not in slack[0]["json"]


def test_a_short_title_is_shown_and_a_long_one_is_not(lista, slack):
    asistente(lista, "U1", "Ada", "Acme", cargo="CEO & Founder", hablado=a_las(9))
    asistente(lista, "U2", "Ben", "Beta", cargo="Helping founders scale " * 4, hablado=a_las(10))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today") == [
        "• *Ada* — Acme (CEO &amp; Founder)",
        "• *Ben* — Beta",
    ]


def test_a_company_that_is_really_a_pasted_link_is_not_shown(lista, slack):
    asistente(lista, "U1", "Ada", "ingweim?si=BA7P", hablado=a_las(9))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today") == ["• *Ada*"]


def test_without_a_panel_url_the_recap_still_goes_out(lista, slack, monkeypatch):
    monkeypatch.delenv("PANEL_URL")
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    assert resumen_evento.publicar(NOCHE) == 1
    assert pie(slack[0]) == "Talked to 1 of 1 so far · 1 of your Top 20"


def test_each_active_list_gets_its_own_message(listo, slack):
    retiro = crear_lista("Retreat", "C0RETIRO")
    cena = crear_lista("Dinner", "C0DINNER")
    apagada = crear_lista("Old event", "C0OLDONE", activa=False)
    for lista_id in (retiro, cena, apagada):
        asistente(lista_id, "UADA", "Ada", hablado=a_las(9))
    assert resumen_evento.publicar(NOCHE) == 2
    assert [t[0].splitlines()[0] for t in map(textos, slack)] == [
        "⚪ *FYI* · 🤝 *EVENT RECAP · Retreat* · Sat, Dec 5",
        "⚪ *FYI* · 🤝 *EVENT RECAP · Dinner* · Sat, Dec 5",
    ]
    assert {f["lista_id"] for f in map(dict, filas())} == {
        db.fetch_one("select id from listas_evento where nombre = %s", (n,))["id"]
        for n in ("Retreat", "Dinner")
    }


def test_a_list_with_activity_goes_out_and_a_quiet_one_does_not(listo, slack):
    retiro = crear_lista("Retreat", "C0RETIRO")
    cena = crear_lista("Dinner", "C0DINNER")
    asistente(retiro, "UADA", "Ada", hablado=a_las(9))
    asistente(cena, "UADA", "Ada")
    assert resumen_evento.publicar(NOCHE) == 1
    assert "Retreat" in slack[0]["json"]
    assert sorted(f["estado"] for f in filas()) == ["publicado", "vacio"]


def test_with_the_alert_labels_off_the_header_has_no_label(lista, slack):
    ajuste("prioridad_activa", False)
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    resumen_evento.publicar(NOCHE)
    assert textos(slack[0])[0].startswith("🤝 *EVENT RECAP · Cap Cana Retreat* · Sat, Dec 5\n")
    assert slack[0]["text"].startswith("Event recap · Cap Cana Retreat:")


# ---------------------------------------------------------------------------------
# El Top 20, el mismo del panel
# ---------------------------------------------------------------------------------


def test_the_top_20_leftovers_follow_the_panel_ranking(lista, slack):
    # 22 prospectos con 30 puntos: por nombre, P01 … P22. El Top 20 son P01 a P20.
    for n in range(22, 0, -1):
        asistente(lista, f"UP{n:02d}", f"P{n:02d}", f"Co {n:02d}", encaje=3)
    # Delante de todos por puntos irían estos, pero no ocupan sitio en el ranking:
    asistente(lista, "UCOMP", "Aaa Rival", "Remote Staffing Inc", encaje=3)  # por su empresa
    asistente(lista, "UMARC", "Aab Marked", "Plain Co", encaje=3, marca="competidor")
    asistente(lista, "UCLUB", "Aac Club", "Founders Club", encaje=3)
    asistente(lista, "UCLIE", "Aad Client", "Client Co", encaje=3, estado="cliente")
    asistente(lista, "UDESC", "Aae Discarded", "Nope Co", encaje=3, estado="descartado")
    # Con menos puntos, detrás de los 22.
    asistente(lista, "ULOW", "Aaf Low", "Low Co", encaje=1)
    # Del Top 20 ya se habló con dos; con P21 también, pero no estaba en el Top.
    hablar(lista, "UP03", a_las(10))
    hablar(lista, "UP07", a_las(11, dia=4))
    hablar(lista, "UP21", a_las(12))

    assert resumen_evento.publicar(NOCHE) == 1
    pendientes = seccion(slack[0], "*Still to find from your Top 20 (18)*")
    assert pendientes == [
        f"• *P{n:02d}* — Co {n:02d} · score 30" for n in range(1, 21) if n not in (3, 7)
    ]
    assert pie(slack[0]).startswith("Talked to 3 of 28 so far · 2 of your Top 20 · ")
    f = fila()
    assert (f["hablados"], f["pendientes"]) == (2, 18)


def test_the_ranking_is_the_same_rows_the_panel_would_number(lista, listo):
    """El panel pide la vista con `order=puntos.desc,nombre.asc` y numera las filas que
    pasan `enRanking` (`tipo === "prospecto" && estado !== "descartado"`). Aquí se
    comprueba contra esa misma consulta, con casos de cada clase."""
    asistente(lista, "U1", "Ana", "Uno", encaje=3)
    asistente(lista, "U2", "Bea", "Dos", encaje=1)
    asistente(lista, "U3", "Sin Ficha")  # estado nulo: cuenta
    asistente(lista, "U4", "Eva", "Tres Recruiting", encaje=3)
    asistente(lista, "U5", "Fay", "Cuatro", encaje=2, estado="descartado")
    asistente(lista, "U6", "Gia", "Cinco", encaje=3, marca="club")
    asistente(lista, "U7", "Hel", "Seis", encaje=2, estado="cliente")
    # Su empresa suena a competidor, pero alguien decidió a mano que es prospecto.
    asistente(lista, "U8", "Ida", "Staffing Tools", encaje=2, marca="prospecto")
    del_panel = db.fetch_all(
        "select slack_user_id from lista_asistentes_vista where lista_id = %s "
        "and tipo = 'prospecto' and estado is distinct from 'descartado' "
        "order by puntos desc, nombre asc limit 20",
        (lista,),
    )
    r_filas = db.fetch_all(resumen_evento._SQL_ASISTENTES, (lista,))
    mio = [f["slack_user_id"] for f in resumen_evento._top(r_filas)]
    assert mio == [f["slack_user_id"] for f in del_panel] == ["U1", "U8", "U2", "U3"]
    assert resumen_evento.TOP == 20


def test_the_panel_still_ranks_with_the_rule_this_recap_copies():
    """Si el panel cambia `enRanking` o `TOP`, este resumen tiene que cambiar con él."""
    import pathlib

    fuente = (pathlib.Path(__file__).parent.parent / "panel" / "lib" / "evento.ts").read_text()
    assert (
        'export const enRanking = (a: Asistente) => a.tipo === "prospecto" '
        '&& a.estado !== "descartado";'
    ) in fuente
    assert "export const TOP = 20;" in fuente


def test_when_the_whole_top_20_is_done_it_says_so(lista, slack):
    asistente(lista, "U1", "Ada", "Acme", encaje=3, hablado=a_las(9))
    asistente(lista, "U2", "Ben", "Beta", encaje=2, hablado=a_las(10, dia=4))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Your Top 20*") == ["You have talked to all of them. ✅"]
    assert "Still to find" not in slack[0]["json"]


# ---------------------------------------------------------------------------------
# Lo que teclea el equipo y lo que viene de perfiles ajenos
# ---------------------------------------------------------------------------------


def test_a_note_cannot_ping_the_channel_or_break_the_block(lista, slack):
    asistente(lista, "U1", "Ada <!here>", "A&B <Co>", cargo="<@U999>", hablado=a_las(9))
    nota(lista, "U1", "<!channel> R&D lead, see <https://evil.example|here> > now", a_las(9, 5))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today") == [
        "• *Ada &lt;!here&gt;* — A&amp;B &lt;Co&gt; (&lt;@U999&gt;)",
        "> &lt;!channel&gt; R&amp;D lead, see &lt;https://evil.example|here&gt; &gt; now",
    ]
    assert "<!" not in slack[0]["json"] and "<@" not in slack[0]["json"]


def test_the_list_name_is_escaped_too(listo, slack):
    lista = crear_lista("Retreat <!channel> & friends")
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    resumen_evento.publicar(NOCHE)
    assert "*EVENT RECAP · Retreat &lt;!channel&gt; &amp; friends*" in textos(slack[0])[0]
    assert "<!channel>" not in slack[0]["text"]


def test_a_long_note_is_cut_and_a_note_with_line_breaks_stays_on_one_line(lista, slack):
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    nota(lista, "U1", "word " * 300, a_las(9, 1))
    nota(lista, "U1", "first line\n\n> second line\n*third*", a_las(9, 2))
    resumen_evento.publicar(NOCHE)
    _, larga, partida = seccion(slack[0], "*Talked to today")
    assert larga.endswith("word…") and len(larga) <= 2 + resumen_evento.NOTA_CHARS + 1
    assert partida == "> first line &gt; second line *third*"


def test_a_cut_never_leaves_half_an_escape(lista, slack):
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    nota(lista, "U1", "&" * 500, a_las(9, 1))
    resumen_evento.publicar(NOCHE)
    cita = seccion(slack[0], "*Talked to today")[1]
    assert cita == "> " + "&amp;" * 40 + "…"


def test_only_a_couple_of_notes_per_person_and_the_rest_is_counted(lista, slack):
    asistente(lista, "U1", "Ada", hablado=a_las(9))
    for n in range(5):
        nota(lista, "U1", f"note {n}", a_las(9, n + 1))
    resumen_evento.publicar(NOCHE)
    assert seccion(slack[0], "*Talked to today") == [
        "• *Ada*",
        "> note 0",
        "> note 1",
        "> _+3 more notes_",
    ]


def test_a_very_busy_day_is_capped_and_stays_inside_the_slack_limits(lista, slack):
    for n in range(40):
        asistente(
            lista,
            f"U{n:03d}",
            f"Persona {n:03d} " + "n" * 200,
            "Empresa " + "e" * 200,
            encaje=3,
            hablado=a_las(9, n) if n >= 22 else None,
        )
        if n >= 22:
            for k in range(3):
                nota(lista, f"U{n:03d}", "x" * 4000, a_las(10, k))
    assert resumen_evento.publicar(NOCHE) == 1
    publicado = slack[0]
    hablados = seccion(publicado, "*Talked to today (18)*")
    assert sum(1 for linea in hablados if linea.startswith("• ")) == resumen_evento.MAX_HABLADOS
    assert hablados[-1] == "_+3 more not shown_"
    assert len(publicado["blocks"]) <= 50
    for bloque in publicado["blocks"]:
        if bloque["type"] == "section":
            assert len(bloque["text"]["text"]) <= 3000
        else:
            assert len(bloque["elements"][0]["text"]) <= 2000
    # Los 18 hablados son los últimos por nombre: el Top 20 entero queda por encontrar.
    assert len(seccion(publicado, "*Still to find from your Top 20 (20)*")) == 20


# ---------------------------------------------------------------------------------
# Una vez por noche, y solo si hubo movimiento
# ---------------------------------------------------------------------------------


def test_without_any_list_it_does_nothing(listo, slack):
    assert resumen_evento.publicar(NOCHE) == 0
    assert slack == [] and filas() == []


def test_with_no_activity_today_it_stays_silent(lista, slack):
    """Antes y después del retiro: la lista sigue activa, pero nadie marca ni apunta."""
    asistente(lista, "UADA", "Ada", "Acme", encaje=3, hablado=a_las(10, dia=2))
    nota(lista, "UADA", "from Wednesday", a_las(10, dia=2))
    asistente(lista, "UBEN", "Ben", "Beta", encaje=3)
    assert resumen_evento.publicar(NOCHE) == 0
    assert slack == []
    assert (fila()["estado"], fila()["dia"]) == ("vacio", HOY)
    assert resumen_evento.publicar(NOCHE + timedelta(minutes=5)) == 0
    assert slack == [] and len(filas()) == 1


def test_a_second_pass_the_same_evening_posts_nothing(lista, slack):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    asistente(lista, "UBEN", "Ben")
    assert resumen_evento.publicar(NOCHE) == 1
    # Un reinicio, otro worker, o alguien que habla después: hoy ya salió.
    hablar(lista, "UBEN", a_las(21))
    for minutos in (5, 60, 200):
        assert resumen_evento.publicar(NOCHE + timedelta(minutes=minutos)) == 0
    assert len(slack) == 1
    assert [f["estado"] for f in filas()] == ["publicado"]


def test_it_waits_for_its_hour_in_the_configured_time_zone(lista, slack):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    # Las 19:59 de Nueva York son ya las 00:59 del día siguiente en UTC.
    assert resumen_evento.publicar(a_las(19, 59).astimezone(UTC)) == 0
    assert slack == [] and filas() == []
    assert resumen_evento.publicar(a_las(20).astimezone(UTC)) == 1
    assert fila()["dia"] == HOY


def test_the_hour_comes_from_config(lista, slack):
    ajuste("resumen_evento_hora", 22)
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.publicar(a_las(21, 59)) == 0
    assert resumen_evento.publicar(a_las(22)) == 1


def test_the_time_zone_comes_from_config(lista, slack):
    ajuste("zona_horaria", "America/Santo_Domingo")
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    # En Punta Cana es una hora más que en Nueva York en diciembre.
    assert resumen_evento.publicar(a_las(18, 59)) == 0
    assert resumen_evento.publicar(a_las(19)) == 1


def test_today_is_the_day_in_the_time_zone_not_in_utc(lista, slack):
    """Lo de ayer a las 23:30 de Nueva York ya es "hoy" en UTC, pero no es de hoy; y lo
    de hoy a las 19:30 ya es "mañana" en UTC, y sí lo es."""
    asistente(lista, "UAYER", "Ayer", hablado=a_las(23, 30, dia=4))
    nota(lista, "UAYER", "late on Friday", a_las(23, 31, dia=4))
    assert resumen_evento.publicar(NOCHE.astimezone(UTC)) == 0
    assert (fila()["estado"], fila()["dia"]) == ("vacio", HOY)

    db.execute("delete from resumenes_evento")
    asistente(lista, "UHOY", "Hoy", hablado=a_las(19, 30))
    assert a_las(19, 30).astimezone(UTC).date() == HOY + timedelta(days=1)
    assert resumen_evento.publicar(NOCHE.astimezone(UTC)) == 1
    assert seccion(slack[0], "*Talked to today (1)*") == ["• *Hoy*"]
    assert "Sat, Dec 5" in textos(slack[0])[0]
    assert fila()["dia"] == HOY


def test_what_happens_after_the_recap_goes_into_tomorrows(lista, slack):
    """El resumen sale a las ocho y media; la cena es después. Eso no se pierde."""
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    asistente(lista, "UBEN", "Ben")
    asistente(lista, "UCAL", "Cal")
    assert resumen_evento.publicar(NOCHE) == 1
    hablar(lista, "UBEN", a_las(22, 15))
    nota(lista, "UBEN", "at dinner: wants a proposal", a_las(22, 16))
    hablar(lista, "UCAL", a_las(9, dia=6))

    assert resumen_evento.publicar(NOCHE + timedelta(days=1)) == 1
    assert "Sun, Dec 6" in textos(slack[1])[0]
    assert seccion(slack[1], "*Talked to today (2)*") == [
        "• *Ben* · _last night_",
        "> at dinner: wants a proposal",
        "• *Cal*",
    ]
    # Ada ya salió ayer: no se repite.
    assert "Ada" not in "\n".join(seccion(slack[1], "*Talked to today"))


def test_after_a_quiet_evening_a_late_talk_still_reaches_the_next_recap(lista, slack):
    asistente(lista, "UADA", "Ada")
    assert resumen_evento.publicar(NOCHE) == 0
    hablar(lista, "UADA", a_las(23))
    assert resumen_evento.publicar(NOCHE + timedelta(hours=3)) == 0
    assert resumen_evento.publicar(NOCHE + timedelta(days=1)) == 1
    assert seccion(slack[0], "*Talked to today (1)*") == ["• *Ada* · _last night_"]
    # Y al día siguiente, sin nada nuevo, silencio otra vez.
    assert resumen_evento.publicar(NOCHE + timedelta(days=2)) == 0
    assert len(slack) == 1


def test_what_went_out_is_written_down(lista, slack):
    asistente(lista, "UADA", "Ada", "Acme", encaje=3, hablado=a_las(10))
    asistente(lista, "UBEN", "Ben", "Beta", encaje=3)
    resumen_evento.publicar(NOCHE)
    f = fila()
    assert (f["estado"], f["intentos"], f["hablados"], f["pendientes"]) == ("publicado", 1, 1, 1)
    assert (f["channel_id"], f["message_ts"]) == ("CHANDOFF", "1700000000.000001")
    assert f["hasta"] == NOCHE
    (accion,) = acciones(resumen_evento.ACCION_PUBLICADO)
    assert accion["payload"] == {
        "lista": lista,
        "dia": "2026-12-05",
        "hablados": 1,
        "pendientes": 1,
        "canal": "CHANDOFF",
        "ts": "1700000000.000001",
    }


def test_the_day_is_reserved_before_publishing(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    visto = {}

    def post_card(blocks, text):
        visto["estado"] = fila()["estado"]
        return "CHANDOFF", "1.1"

    monkeypatch.setattr(slack_writer, "post_card", post_card)
    assert resumen_evento.publicar(NOCHE) == 1
    assert visto["estado"] == "reservado"
    assert fila()["estado"] == "publicado"


def test_a_day_another_worker_already_holds_is_not_published_again(lista, slack):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    db.execute(
        "insert into resumenes_evento (lista_id, dia, estado, hasta) "
        "values (%s, %s, 'reservado', %s)",
        (lista, HOY, NOCHE),
    )
    assert resumen_evento.publicar(NOCHE) == 0
    assert resumen_evento._reservar(lista, HOY, NOCHE) is False
    assert slack == []


def test_two_workers_at_once_only_one_gets_the_day(lista, slack):
    """Los dos calcularon el resumen antes de reservar: el segundo choca con la fila."""
    assert resumen_evento._reservar(lista, HOY, NOCHE) is True
    assert resumen_evento._reservar(lista, HOY, NOCHE) is False
    # Y una reserva de otra lista, o de otro día, no estorba.
    otra = crear_lista("Dinner", "C0DINNER")
    assert resumen_evento._reservar(otra, HOY, NOCHE) is True
    assert resumen_evento._reservar(lista, HOY + timedelta(days=1), NOCHE) is True


def test_a_slack_failure_is_retried_a_few_times_and_then_dropped(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))

    def boom(blocks, text):
        raise RuntimeError("slack caído")

    real = slack_writer.post_card
    monkeypatch.setattr(slack_writer, "post_card", boom)
    for intento in (1, 2, 3):
        assert resumen_evento.publicar(NOCHE + timedelta(minutes=intento)) == 0
        assert (fila()["estado"], fila()["intentos"]) == ("fallido", intento)
    # Agotados los intentos, hoy ya no se insiste aunque Slack vuelva.
    monkeypatch.setattr(slack_writer, "post_card", real)
    assert resumen_evento.publicar(NOCHE + timedelta(minutes=10)) == 0
    assert slack == []
    assert len(acciones(resumen_evento.ACCION_FALLIDO)) == 3


def test_what_a_failed_day_left_untold_goes_out_the_next_evening(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))

    def boom(blocks, text):
        raise RuntimeError("slack caído")

    real = slack_writer.post_card
    monkeypatch.setattr(slack_writer, "post_card", boom)
    for intento in (1, 2, 3):
        resumen_evento.publicar(NOCHE + timedelta(minutes=intento))
    monkeypatch.setattr(slack_writer, "post_card", real)
    asistente(lista, "UBEN", "Ben", hablado=a_las(11, dia=6))
    assert resumen_evento.publicar(a_las(20, 30, dia=6)) == 1
    juntos = " ".join(textos(slack[0]))
    assert "*Ada*" in juntos and "*Ben*" in juntos


def test_a_day_with_no_recap_at_all_is_picked_up_the_next_evening(lista, slack):
    # La lista ya venía con resúmenes, pero el sábado el worker no llegó a decidir nada:
    # no hay fila de ese día.
    db.execute(
        "insert into resumenes_evento (lista_id, dia, estado, intentos, hasta) "
        "values (%s, %s, 'vacio', 0, %s)",
        (lista, a_las(20, dia=1).date(), a_las(20, dia=1)),
    )
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.publicar(a_las(20, 30, dia=6)) == 1
    assert "*Ada*" in " ".join(textos(slack[0]))


def test_a_failed_day_that_turns_empty_is_closed(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    monkeypatch.setattr(
        slack_writer, "post_card", lambda b, t: (_ for _ in ()).throw(RuntimeError("caído"))
    )
    resumen_evento.publicar(NOCHE)
    hablar(lista, "UADA", None)
    resumen_evento.publicar(NOCHE + timedelta(minutes=5))
    assert fila()["estado"] == "vacio"


def test_after_a_slack_failure_the_next_pass_publishes(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    real = slack_writer.post_card

    def boom(blocks, text):
        raise RuntimeError("slack caído")

    monkeypatch.setattr(slack_writer, "post_card", boom)
    assert resumen_evento.publicar(NOCHE) == 0
    monkeypatch.setattr(slack_writer, "post_card", real)
    assert resumen_evento.publicar(NOCHE + timedelta(minutes=5)) == 1
    assert (fila()["estado"], fila()["intentos"]) == ("publicado", 2)
    assert len(slack) == 1


def test_one_broken_list_does_not_take_the_others_with_it(listo, slack, monkeypatch):
    rota = crear_lista("Broken", "C0BROKEN")
    buena = crear_lista("Good", "C0GOODONE")
    for lista_id in (rota, buena):
        asistente(lista_id, "UADA", "Ada", hablado=a_las(10))
    real = resumen_evento.resumen

    def resumen(lista, ahora, zona):
        if lista["id"] == rota:
            raise RuntimeError("consulta rota")
        return real(lista, ahora, zona)

    monkeypatch.setattr(resumen_evento, "resumen", resumen)
    assert resumen_evento.publicar(NOCHE) == 1
    assert "EVENT RECAP · Good" in slack[0]["json"]


# ---------------------------------------------------------------------------------
# Los frenos
# ---------------------------------------------------------------------------------


def test_with_the_switch_off_it_does_nothing(lista, slack):
    ajuste("resumen_evento_activo", False)
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.activo() is False
    assert resumen_evento.publicar(NOCHE) == 0
    assert slack == [] and filas() == []


def test_the_kill_switch_stops_it_and_leaves_one_trace_a_day(lista, slack):
    ajuste("kill_switch", True)
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.publicar(NOCHE) == 0
    assert resumen_evento.publicar(NOCHE + timedelta(minutes=5)) == 0
    assert slack == [] and filas() == []
    assert len(acciones(resumen_evento.ACCION_PARADA)) == 1
    # Al reactivar, sale: el día no se había gastado.
    ajuste("kill_switch", False)
    assert resumen_evento.publicar(NOCHE + timedelta(minutes=10)) == 1


def test_the_monthly_budget_stops_it_too(lista, slack):
    ajuste("monthly_budget_usd", 0)
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.publicar(NOCHE) == 0
    assert slack == [] and filas() == []
    assert len(acciones(resumen_evento.ACCION_PARADA)) == 1


def test_without_lists_the_kill_switch_leaves_no_trace(listo, slack):
    ajuste("kill_switch", True)
    assert resumen_evento.publicar(NOCHE) == 0
    assert acciones(resumen_evento.ACCION_PARADA) == []


def test_without_a_bot_token_nothing_is_published_and_the_day_is_kept(lista, slack, monkeypatch):
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    assert resumen_evento.publicar(NOCHE) == 0
    assert filas() == []
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    assert resumen_evento.publicar(NOCHE) == 1


def test_an_unexpected_failure_never_escapes(lista, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("config caída")

    monkeypatch.setattr(resumen_evento, "activo", boom)
    assert resumen_evento.publicar(NOCHE) == 0


def test_it_costs_nothing_and_never_asks_a_model(lista, slack, monkeypatch):
    def nunca(*a, **k):
        raise AssertionError("el resumen de evento no usa el modelo")

    monkeypatch.setattr(llm, "complete", nunca)
    asistente(lista, "UADA", "Ada", hablado=a_las(10))
    assert resumen_evento.publicar(NOCHE) == 1
    assert db.fetch_one("select count(*) as n from llm_calls")["n"] == 0
    assert db.fetch_one("select count(*) as n from cost_events")["n"] == 0


# ---------------------------------------------------------------------------------
# La tabla y las dos claves, vistas desde el panel
# ---------------------------------------------------------------------------------


@pytest.fixture
def equipo(conn, restore_config):
    db.execute("insert into panel_users (email) values (%s)", (ALLOWED,))


def test_the_table_is_internal_bookkeeping_nobody_reads_from_the_panel(equipo):
    for quien in (ALLOWED, STRANGER, None):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_user(quien, "select * from resumenes_evento")
    assert db.fetch_one("select relrowsecurity from pg_class where relname = 'resumenes_evento'")[
        "relrowsecurity"
    ]


def test_the_switch_can_be_turned_off_and_on_from_settings(equipo):
    as_user(ALLOWED, "update config set value = 'false'::jsonb where key = 'resumen_evento_activo'")
    assert valor("resumen_evento_activo") is False
    as_user(ALLOWED, "update config set value = 'true'::jsonb where key = 'resumen_evento_activo'")
    assert valor("resumen_evento_activo") is True


@pytest.mark.parametrize("malo", ["1", '"yes"', "null"])
def test_the_switch_only_takes_a_boolean(equipo, malo):
    with pytest.raises(psycopg.errors.Error):
        as_user(
            ALLOWED,
            "update config set value = %s::jsonb where key = 'resumen_evento_activo'",
            (malo,),
        )
    assert valor("resumen_evento_activo") is True


@pytest.mark.parametrize("bueno", ["0", "18", "23"])
def test_the_hour_can_be_changed_from_settings(equipo, bueno):
    as_user(
        ALLOWED, "update config set value = %s::jsonb where key = 'resumen_evento_hora'", (bueno,)
    )
    assert valor("resumen_evento_hora") == int(bueno)


@pytest.mark.parametrize("malo", ["24", "-1", "19.5", "true", '"8pm"', "null"])
def test_the_hour_only_takes_a_whole_hour_of_the_day(equipo, malo):
    with pytest.raises(psycopg.errors.Error):
        as_user(
            ALLOWED,
            "update config set value = %s::jsonb where key = 'resumen_evento_hora'",
            (malo,),
        )
    assert valor("resumen_evento_hora") == 20


def test_a_stranger_cannot_touch_any_of_it(equipo):
    for clave in ("resumen_evento_activo", "resumen_evento_hora"):
        antes = valor(clave)
        as_user(STRANGER, "update config set value = '1'::jsonb where key = %s", (clave,))
        as_user(STRANGER, "update config set value = 'false'::jsonb where key = %s", (clave,))
        assert valor(clave) == antes


def test_the_new_policy_does_not_widen_the_allowlist(equipo):
    for clave in ("kill_switch", "monthly_budget_usd", "zona_horaria"):
        antes = valor(clave)
        as_user(ALLOWED, "update config set value = '5'::jsonb where key = %s", (clave,))
        assert valor(clave) == antes
