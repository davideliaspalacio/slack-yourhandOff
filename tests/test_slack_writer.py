import pytest

from handoff_agent import db
from handoff_agent.delivery import slack_writer


class FakeBot:
    def __init__(self):
        self.posted, self.updated, self.modales = [], [], []
        self.post_error: Exception | None = None
        self.permalink = "https://acme.slack.com/archives/CHANDOFF/p1726000001000200"
        self.permalink_error: Exception | None = None

    def chat_postMessage(self, **kwargs):
        if self.post_error:
            raise self.post_error
        self.posted.append(kwargs)
        return {"ok": True, "channel": kwargs["channel"], "ts": "1726000001.000200"}

    def chat_update(self, **kwargs):
        self.updated.append(kwargs)
        return {"ok": True}

    def views_open(self, **kwargs):
        self.modales.append(kwargs)
        return {"ok": True}

    def chat_getPermalink(self, **kwargs):
        if self.permalink_error:
            raise self.permalink_error
        return {"ok": True, "permalink": self.permalink}


@pytest.fixture
def bot(monkeypatch):
    fake = FakeBot()
    monkeypatch.setenv("HANDOFF_SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("HANDOFF_SLACK_CHANNEL_ID", "CHANDOFF")
    monkeypatch.setattr(slack_writer, "_client", lambda: fake)
    return fake


def test_posting_goes_to_the_handoff_channel(bot):
    channel, ts = slack_writer.post_card([{"type": "divider"}], "señal alta")
    assert (channel, ts) == ("CHANDOFF", "1726000001.000200")
    assert bot.posted[0]["channel"] == "CHANDOFF"
    assert bot.posted[0]["text"] == "señal alta"


def test_it_refuses_to_write_in_a_founders_club_channel(bot, monkeypatch):
    """La invariante del proyecto: el agente nunca escribe allí. Un canal mal
    configurado no puede convertirse en un mensaje publicado."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "CHANDOFF,C999")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card([{"type": "divider"}], "señal")
    assert bot.posted == []


def test_it_refuses_a_channel_that_only_exists_in_the_panel_list(bot, restore_config):
    """Un canal añadido desde el panel (sin SLACK_CHANNEL_IDS) también es
    un destino prohibido."""
    db.execute("update config set value = '[\"CHANDOFF\"]'::jsonb where key = 'slack_channel_ids'")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card([{"type": "divider"}], "señal")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.update_card("chandoff", "1.0", [{"type": "divider"}], "test")
    assert bot.posted == [] and bot.updated == []


def test_without_a_bot_token_it_refuses_instead_of_guessing(bot, monkeypatch):
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_card([{"type": "divider"}], "señal")


def test_updating_replaces_the_card_in_place(bot):
    slack_writer.update_card("CHANDOFF", "1.0", [{"type": "divider"}], "actualizada")
    assert bot.updated[0]["ts"] == "1.0"


def test_updating_refuses_to_write_in_a_founders_club_channel(bot, monkeypatch):
    """La invariante del proyecto también protege actualización: un canal
    vigilado no puede ser actualizado, sea cual sea su fuente."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "CLOBBERED,C999")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.update_card("CLOBBERED", "1.0", [{"type": "divider"}], "test")
    assert bot.updated == []


def test_update_normalises_the_channel_by_stripping_and_case(bot, monkeypatch):
    """El canal puede llegar con espacios o en minúsculas de una fuente ajena,
    y la comparación debe seguir siendo segura. Se escapullen dos canales
    vigilados: uno con espacios, otro en minúsculas."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "CLOBBERED,c999")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.update_card("  CLOBBERED  ", "1.0", [{"type": "divider"}], "test")
    assert bot.updated == []
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.update_card("clobbered", "1.0", [{"type": "divider"}], "test")
    assert bot.updated == []


# -- Corrección 1 de la Task 7: el enlace que lleva el SMS tiene que ser el
# permalink real de Slack (chat.getPermalink), no una URL de app.slack.com
# armada a mano -- esa no abre la tarjeta. Es una lectura: no aplica el
# guardarraíl de canal vigilado (nunca escribe nada), pero sigue exigiendo el
# token de bot propio de Handoff como el resto del módulo. --


def test_card_permalink_returns_the_real_link(bot):
    link = slack_writer.card_permalink("CHANDOFF", "1726000001.000200")
    assert link == bot.permalink


def test_card_permalink_is_not_guarded_by_the_watched_channel_list(bot, monkeypatch):
    """A diferencia de post_card/update_card, pedir el permalink es una
    lectura: no puede escribir en el Founders Club, así que el canal vigilado
    no tiene por qué bloquearla."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "CHANDOFF,C999")
    link = slack_writer.card_permalink("CHANDOFF", "1726000001.000200")
    assert link == bot.permalink


def test_card_permalink_returns_none_on_any_failure(bot):
    bot.permalink_error = RuntimeError("slack caído")
    assert slack_writer.card_permalink("CHANDOFF", "1726000001.000200") is None


def test_card_permalink_refuses_without_a_bot_token(bot, monkeypatch):
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.card_permalink("CHANDOFF", "1726000001.000200")


# -- Respuestas en un hilo y ventanas (0055) --

HILO = "1726000000.000100"


def test_a_thread_reply_goes_under_its_message_and_returns_its_ts(bot):
    ts = slack_writer.post_hilo("CHANDOFF", HILO, [{"type": "divider"}], "still open")
    assert ts == "1726000001.000200"
    (publicado,) = bot.posted
    assert (publicado["channel"], publicado["thread_ts"]) == ("CHANDOFF", HILO)
    assert publicado["text"] == "still open" and publicado["blocks"] == [{"type": "divider"}]
    # Nunca se difunde al canal: queda dentro del hilo.
    assert "reply_broadcast" not in publicado


def test_a_thread_reply_can_go_to_another_handoff_channel(bot):
    slack_writer.post_hilo("G0PRIVATE1", HILO, [], "x")
    assert bot.posted[0]["channel"] == "G0PRIVATE1"


def test_a_thread_reply_is_never_written_in_a_founders_club_channel(bot, conn, monkeypatch):
    """La misma invariante que `post_card` y `update_card`, por cualquiera de sus fuentes."""
    monkeypatch.setenv("SLACK_CHANNEL_IDS", "C0WATCHED1")
    db.execute("insert into canales (channel_id, nombre) values ('C0CLUBSEEN1', 'general')")
    for canal in ("C0WATCHED1", "c0watched1", " C0CLUBSEEN1 "):
        with pytest.raises(slack_writer.SlackWriteRefused):
            slack_writer.post_hilo(canal, HILO, [], "x")
    assert bot.posted == []


def test_a_thread_reply_refuses_if_the_club_channels_cannot_be_checked(bot, monkeypatch):
    monkeypatch.setattr(slack_writer, "_del_club", lambda canal: 1 / 0)
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_hilo("CHANDOFF", HILO, [], "x")
    assert bot.posted == []


@pytest.mark.parametrize("canal", ["", None, "general", "D0123456789", "U0123456789"])
def test_a_thread_reply_needs_something_that_looks_like_a_channel(bot, canal):
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_hilo(canal, HILO, [], "x")
    assert bot.posted == []


@pytest.mark.parametrize("hilo", ["", None, "ayer", "1726000000", 1726000000.0001])
def test_a_thread_reply_needs_a_parent_message(bot, hilo):
    """Sin `thread_ts` sería un mensaje suelto en el canal: eso es `post_card`."""
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_hilo("CHANDOFF", hilo, [], "x")
    assert bot.posted == []


def test_a_thread_reply_refuses_without_a_bot_token(bot, monkeypatch):
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.post_hilo("CHANDOFF", HILO, [], "x")
    assert bot.posted == []


def test_a_thread_reply_never_falls_back_to_another_channel(bot, conn, monkeypatch):
    """Si el canal no admite el mensaje, se avisa y no se publica en ningún otro sitio."""
    from slack_sdk.errors import SlackApiError

    avisos = []
    monkeypatch.setattr(slack_writer.ops_alerts, "alert", lambda *a: avisos.append(a))
    slack_writer._ya_anotado.clear()
    bot.post_error = SlackApiError("x", {"ok": False, "error": "not_in_channel"})
    with pytest.raises(slack_writer.DestinoNoDisponible):
        slack_writer.post_hilo("G0PRIVATE1", HILO, [], "x")
    assert bot.posted == [] and len(avisos) == 1
    assert "G0PRIVATE1" in avisos[0][1] and "not posted anywhere else" in avisos[0][1]


def test_any_other_slack_failure_in_a_thread_reaches_the_caller(bot):
    bot.post_error = TimeoutError("lento")
    with pytest.raises(TimeoutError):
        slack_writer.post_hilo("CHANDOFF", HILO, [], "x")


def test_a_modal_opens_for_whoever_clicked(bot):
    vista = {"type": "modal", "title": {"type": "plain_text", "text": "Add a note"}}
    slack_writer.open_modal("12345.98765.abcd", vista)
    assert bot.modales == [{"trigger_id": "12345.98765.abcd", "view": vista}]
    assert bot.posted == []


@pytest.mark.parametrize("trigger", ["", "   ", None])
def test_a_modal_needs_the_trigger_of_a_click(bot, trigger):
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.open_modal(trigger, {"type": "modal"})
    assert bot.modales == []


def test_a_modal_refuses_without_a_bot_token(bot, monkeypatch):
    monkeypatch.delenv("HANDOFF_SLACK_BOT_TOKEN")
    with pytest.raises(slack_writer.SlackWriteRefused):
        slack_writer.open_modal("12345.98765.abcd", {"type": "modal"})
    assert bot.modales == []
