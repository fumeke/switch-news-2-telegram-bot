import sqlite3
import json
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import switch_news_bot as bot


def test_spanish_feed_urls_use_current_rss_endpoints():
    urls = {config.name: config.url for config in bot.RSS_FEEDS}
    assert urls["Hobby Consolas"] == "https://www.hobbyconsolas.com/rss/"
    assert urls["VidaExtra"] == "https://www.vidaextra.com/index.xml"
    assert urls["MeriStation"] == "https://as.com/rss/meristation/portada.xml"


def test_fetch_feed_rejects_http_errors(monkeypatch):
    response = bot.feedparser.FeedParserDict(status=404, bozo=1, entries=[])
    response.bozo_exception = ValueError("not a feed")
    monkeypatch.setattr(bot.feedparser, "parse", lambda *args, **kwargs: response)

    config = bot.FeedConfig("https://example.com/old-feed", name="Example")
    try:
        bot.fetch_feed(config)
    except RuntimeError as exc:
        assert str(exc) == "HTTP 404 al leer https://example.com/old-feed"
    else:
        raise AssertionError("Un error HTTP no debe considerarse un feed vacío")


def test_fetch_feed_rejects_unparseable_empty_response(monkeypatch):
    response = bot.feedparser.FeedParserDict(bozo=1, entries=[])
    response.bozo_exception = ValueError("invalid XML")
    monkeypatch.setattr(bot.feedparser, "parse", lambda *args, **kwargs: response)

    config = bot.FeedConfig("https://example.com/broken.xml", name="Example")
    try:
        bot.fetch_feed(config)
    except RuntimeError as exc:
        assert "RSS inválido o inaccesible" in str(exc)
    else:
        raise AssertionError("Una respuesta inválida no debe considerarse un feed vacío")


def test_new_subscriber_notification_filters_and_escapes(monkeypatch):
    monkeypatch.setattr(bot, "ADMIN_CHAT_ID", " admin ")
    monkeypatch.setattr(bot, "TELEGRAM_CHAT_ID", "@channel")
    calls = []
    monkeypatch.setattr(bot, "telegram_request", lambda token, method, payload: calls.append(payload) or True)
    change = {
        "chat": {"id": -100123, "username": "Channel"},
        "old_chat_member": {"status": "left"},
        "new_chat_member": {"status": "member", "user": {"first_name": "Ana & Luis", "username": "ana"}},
    }
    assert bot.notify_new_subscriber(change)
    assert calls[0]["chat_id"] == "admin"
    assert "Ana &amp; Luis (@ana)" in calls[0]["text"]
    calls.clear()
    for old, new in [("member", "administrator"), ("member", "left"), ("left", "kicked")]:
        change["old_chat_member"]["status"] = old
        change["new_chat_member"]["status"] = new
        assert bot.notify_new_subscriber(change)
    change["old_chat_member"]["status"] = "left"
    change["new_chat_member"]["status"] = "member"
    change["chat"]["username"] = "other"
    assert bot.notify_new_subscriber(change)
    assert not calls


def test_subscriber_update_retries_failed_delivery(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "updates.db"))
    updates = [{"update_id": 10, "chat_member": {}}, {"update_id": 11, "chat_member": {}}]

    class Response:
        status_code = 200

        def json(self):
            return {"ok": True, "result": updates}

    def get(url, params, timeout):
        assert "chat_member" in json.loads(params["allowed_updates"])
        return Response()

    monkeypatch.setattr(bot.requests, "get", get)
    outcomes = iter([True, False, True])
    monkeypatch.setattr(bot, "notify_new_subscriber", lambda change: next(outcomes))
    bot.process_pending_feedback(conn)
    assert bot.get_state(conn, "telegram_update_offset") == "11"
    bot.process_pending_feedback(conn)
    assert bot.get_state(conn, "telegram_update_offset") == "12"
    conn.close()


def story(title, summary="", language="es"):
    return bot.Story("id", title, "https://example.com/?a=1&b=2", summary, "hoy", "Fuente & Co", language)


def test_relevance_prioritizes_title_and_rejects_noise():
    direct = story("Nintendo confirma una actualización de Switch 2")
    indirect = story("Nuevo hardware", "Nintendo Switch 2 tendrá una actualización")
    noise = story("Nintendo podcast y sorteo semanal")
    assert bot.relevance_score(direct) > bot.relevance_score(indirect)
    assert bot.relevance_score(noise) == 0


def test_status_prefers_rumor_over_confirmation_words():
    item = story("Rumor: Nintendo anunciaría oficialmente Switch 2")
    assert bot.classify_story(item) == "rumor"


def test_message_uses_safe_html():
    item = story("Switch 2 <Pro> & novedades", "Precio > 400")
    item.relevance_score = 8
    message = bot.build_message(item)
    assert "&lt;Pro&gt; &amp; novedades" in message
    assert "Fuente &amp; Co" in message
    assert "Leer noticia completa" not in message
    assert item.link not in message


def test_database_migrates_old_schema(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE sent_articles (id TEXT PRIMARY KEY, title TEXT, link TEXT, "
        "published TEXT, source TEXT, created_at INTEGER)"
    )
    old.close()
    conn = bot.create_database(str(path))
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sent_articles)")}
    assert {
        "summary", "language", "image_url", "relevance_score", "status", "original_title",
        "published_timestamp", "other_sources", "reliability", "feedback_key",
        "translation_status",
    } <= columns
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"sent_articles", "bot_state", "article_feedback", "translation_cache", "releases"} <= tables


def test_daily_promo_is_only_due_once_at_configured_hour(tmp_path):
    conn = bot.create_database(str(tmp_path / "state.db"))
    at_nine = datetime(2026, 9, 2, 21, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    before_nine = datetime(2026, 9, 2, 20, 59, tzinfo=ZoneInfo("Europe/Madrid"))
    assert not bot.promo_is_due(conn, before_nine)
    assert bot.promo_is_due(conn, at_nine)
    assert bot.promo_is_due(conn, datetime(2026, 9, 2, 22, 0, tzinfo=ZoneInfo("Europe/Madrid")))
    bot.mark_promo_as_sent(conn, at_nine)
    assert not bot.promo_is_due(conn, at_nine)
    assert bot.promo_is_due(conn, datetime(2026, 9, 3, 21, 0, tzinfo=ZoneInfo("Europe/Madrid")))


def test_old_articles_are_filtered_but_unknown_dates_are_kept(monkeypatch):
    monkeypatch.setattr(bot, "MAX_ARTICLE_AGE_HOURS", 48)
    recent = story("Noticia reciente de Switch 2")
    recent.published_timestamp = 900_000
    old = story("Noticia antigua de Switch 2")
    old.published_timestamp = 700_000
    unknown = story("Noticia sin fecha de Switch 2")
    assert bot.filter_fresh_stories([recent, old, unknown], now_timestamp=1_000_000) == [recent, unknown]


def test_similar_coverage_is_merged_and_sources_are_preserved():
    first = story("Nintendo anuncia la nueva actualización de Switch 2")
    first.source = "Medio A"
    first.relevance_score = 8
    second = story("Nueva actualización de Nintendo Switch 2 anunciada")
    second.source = "Medio B"
    second.relevance_score = 7
    merged = bot.smart_deduplicate_stories([first, second])
    assert len(merged) == 1
    assert merged[0].source == "Medio A"
    assert merged[0].other_sources == "Medio B"


def test_telegram_story_includes_read_and_share_buttons(monkeypatch):
    calls = []
    monkeypatch.setattr(bot, "TELEGRAM_CHANNEL_URL", "https://t.me/switch2noticias")
    monkeypatch.setattr(bot, "telegram_request", lambda token, method, payload: calls.append(payload) or True)
    item = story("Nueva actualización de Switch 2")
    assert bot.send_telegram_story("token", "chat", item)
    rows = json.loads(calls[0]["reply_markup"])["inline_keyboard"]
    assert len(rows) == 1
    keyboard = rows[0]
    assert keyboard[0] == {"text": "📰 Leer noticia", "url": item.link}
    assert keyboard[1]["text"] == "🔗 Compartir"
    assert keyboard[1]["url"].startswith("https://t.me/share/url?")
    assert "url=https%3A%2F%2Ft.me%2Fswitch2noticias" in keyboard[1]["url"]
    assert quote(item.link, safe="") not in keyboard[1]["url"]


def test_concise_summary_uses_at_most_two_sentences():
    result = bot.concise_summary("Primera frase. Segunda frase importante. Tercera frase que sobra.")
    assert result == "Primera frase. Segunda frase importante."


def test_summary_includes_later_switch_2_context():
    result = bot.concise_summary(
        "Capcom presentará sus novedades. El evento será en Tokio. Uno de los juegos llegará a Nintendo Switch 2."
    )
    assert result == "Capcom presentará sus novedades. Uno de los juegos llegará a Nintendo Switch 2."


def test_reliable_source_gets_higher_relevance():
    regular = story("Nintendo Switch 2 recibe una actualización")
    trusted = story("Nintendo Switch 2 recibe una actualización")
    trusted.reliability = 3
    aggregator = story("Nintendo Switch 2 recibe una actualización")
    aggregator.reliability = 1
    assert bot.relevance_score(trusted) > bot.relevance_score(regular) > bot.relevance_score(aggregator)


def test_low_reliability_source_cannot_mark_story_as_confirmed():
    item = story("Oficial: Nintendo confirma Switch 2")
    item.reliability = 1
    assert bot.classify_story(item) == "noticia"


def test_direct_digest_groups_links():
    stories = [story(f"Nintendo Direct: anuncio {index}") for index in range(3)]
    for index, item in enumerate(stories):
        item.link = f"https://example.com/{index}"
    digest = bot.build_direct_digest(stories)
    assert "3 anuncios destacados" in digest
    assert all(item.link in digest for item in stories)


def test_promotional_messages_rotate(monkeypatch):
    monkeypatch.setattr(bot, "CUSTOM_PROMO_TEXT", "")
    first = bot.daily_promo_text(datetime(2026, 9, 1, tzinfo=ZoneInfo("Europe/Madrid")))
    second = bot.daily_promo_text(datetime(2026, 9, 2, tzinfo=ZoneInfo("Europe/Madrid")))
    assert first != second
    assert bot.channel_share_text(datetime(2026, 9, 1, tzinfo=ZoneInfo("Europe/Madrid"))) != bot.channel_share_text(
        datetime(2026, 9, 2, tzinfo=ZoneInfo("Europe/Madrid"))
    )


def test_daily_promo_includes_channel_share_button(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "promo.db"))
    calls = []
    now = datetime(2026, 9, 2, 21, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    monkeypatch.setattr(bot, "TELEGRAM_CHANNEL_URL", "https://t.me/switch_news_2")
    monkeypatch.setattr(
        bot,
        "telegram_call",
        lambda token, method, payload: {"result": {"photo": {"big_file_id": "channel-logo"}}},
    )
    monkeypatch.setattr(
        bot,
        "telegram_request",
        lambda token, method, payload: calls.append((method, payload)) or True,
    )

    bot.send_daily_promo(conn)

    method, payload = calls[0]
    keyboard = json.loads(payload["reply_markup"])["inline_keyboard"]
    assert method == "sendPhoto"
    assert payload["photo"] == "channel-logo"
    assert payload["caption"] == bot.daily_promo_text(now)
    assert keyboard[0][0]["text"] == "📣 Compartir canal"
    assert keyboard[0][0]["url"].startswith(
        "https://t.me/share/url?url=https%3A%2F%2Ft.me%2Fswitch_news_2&text="
    )
    assert quote(bot.channel_share_text(now), safe="") in keyboard[0][0]["url"]


def test_daily_promo_falls_back_to_text_without_channel_photo(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "promo.db"))
    calls = []
    now = datetime(2026, 9, 2, 21, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    monkeypatch.setattr(bot, "TELEGRAM_CHANNEL_URL", "https://t.me/switch_news_2")
    monkeypatch.setattr(bot, "telegram_call", lambda token, method, payload: {"result": {}})
    monkeypatch.setattr(
        bot,
        "telegram_request",
        lambda token, method, payload: calls.append((method, payload)) or True,
    )

    bot.send_daily_promo(conn)

    assert calls[0][0] == "sendMessage"
    assert calls[0][1]["text"] == bot.daily_promo_text(now)


def test_app_promo_is_only_due_once_on_wednesday_after_2030(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "app-promo.db"))
    monkeypatch.setattr(bot, "APP_PROMO_WEEKDAY", 2)
    before = datetime(2026, 9, 2, 20, 29, tzinfo=ZoneInfo("Europe/Madrid"))
    scheduled = datetime(2026, 9, 2, 20, 30, tzinfo=ZoneInfo("Europe/Madrid"))

    assert not bot.app_promo_is_due(conn, before)
    assert bot.app_promo_is_due(conn, scheduled)
    bot.set_state(conn, "last_app_promo_week", "2026-W36")
    assert not bot.app_promo_is_due(conn, scheduled)
    assert not bot.app_promo_is_due(
        conn, datetime(2026, 9, 3, 20, 30, tzinfo=ZoneInfo("Europe/Madrid"))
    )
    assert bot.app_promo_is_due(
        conn, datetime(2026, 9, 9, 20, 30, tzinfo=ZoneInfo("Europe/Madrid"))
    )


def test_weekly_app_promo_has_store_buttons(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "app-promo.db"))
    calls = []
    now = datetime(2026, 9, 2, 20, 30, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    monkeypatch.setattr(bot, "telegram_request", lambda token, method, payload: calls.append(payload) or True)

    bot.send_weekly_app_promo(conn)

    assert "Switch y Switch 2" in calls[0]["text"]
    assert json.loads(calls[0]["reply_markup"])["inline_keyboard"] == [
        [{"text": "🍎 Descargar en App Store (iOS)", "url": bot.APP_STORE_URL}],
        [{"text": "▶️ Descargar en Google Play (Android)", "url": bot.GOOGLE_PLAY_URL}],
    ]
    assert bot.get_state(conn, "last_app_promo_week") == "2026-W36"


def test_channel_share_url_is_resolved_from_telegram_username(monkeypatch):
    monkeypatch.setattr(bot, "TELEGRAM_CHANNEL_URL", "")
    monkeypatch.setattr(bot, "TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setattr(
        bot,
        "telegram_call",
        lambda token, method, payload: {"ok": True, "result": {"username": "switch_news_2"}},
    )
    assert bot.get_channel_share_url() == "https://t.me/switch_news_2"


def test_weekly_digest_only_runs_once_on_sunday(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "WEEKLY_DIGEST_HOUR", 20)
    conn = bot.create_database(str(tmp_path / "weekly.db"))
    sunday = datetime(2026, 9, 6, 20, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert bot.weekly_digest_is_due(conn, sunday)
    iso = sunday.isocalendar()
    bot.set_state(conn, "last_weekly_digest", f"{iso.year}-W{iso.week:02d}")
    assert not bot.weekly_digest_is_due(conn, sunday)


def test_weekly_digest_prioritizes_impact_and_avoids_repeated_topics(tmp_path):
    conn = bot.create_database(str(tmp_path / "weekly-ranking.db"))
    now = datetime(2026, 9, 6, 20, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    stories = [
        ("review", "Reseña: Harold Halibut para Nintendo Switch 2", 10, "noticia", 3),
        ("zelda-a", "Nintendo anuncia un nuevo juego de Zelda para Switch 2", 9, "confirmado", 3),
        ("zelda-b", "Nuevo juego de Zelda anunciado para Nintendo Switch 2", 10, "confirmado", 3),
        ("metroid", "Metroid Prime 4 confirma su fecha de lanzamiento", 8, "confirmado", 3),
    ]
    for offset, (story_id, title, relevance, status, reliability) in enumerate(stories):
        conn.execute(
            "INSERT INTO sent_articles "
            "(id, title, link, source, created_at, relevance_score, status, reliability, feedback_key) "
            "VALUES (?, ?, ?, 'Fuente', ?, ?, ?, ?, ?)",
            (story_id, title, f"https://example.com/{story_id}", int(now.timestamp()) - offset,
             relevance, status, reliability, story_id),
        )
    conn.commit()

    selected = bot.select_weekly_digest_rows(conn, now)

    assert "Zelda" in selected[0][0]
    assert sum("Zelda" in row[0] for row in selected) == 1
    assert selected[1][0] == "Metroid Prime 4 confirma su fecha de lanzamiento"
    assert selected[-1][0] == "Reseña: Harold Halibut para Nintendo Switch 2"


def test_weekly_digest_format_is_attractive_and_escapes_html():
    rows = [("Zelda & <Hyrule>", "https://example.com/?a=1&b=2", "Fuente & Co", 9,
             "confirmado", 3, "", 0, 0, 0)]

    now = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    message = bot.build_weekly_digest(rows, now=now)

    assert "🏆 <b>LA SEMANA EN SWITCH 2</b>" in message
    assert "<i>23–29 de noviembre de 2026</i>" in message
    assert "La noticia que definió la semana 👇" in message
    assert "🥇 <b><a " in message
    assert "Zelda &amp; &lt;Hyrule&gt;" in message
    assert 'href="https://example.com/?a=1&amp;b=2"' in message
    assert "<i>Fuente &amp; Co · Confirmado</i>" in message


def test_weekly_digest_highlights_first_story_and_compacts_long_titles():
    long_title = "Nintendo anuncia " + "una noticia muy importante para todos los jugadores " * 4
    rows = [
        (long_title, "https://example.com/1", "Nintendo", 10, "confirmado", 3, "", 0, 0, 0),
        ("Metroid Prime 4 confirma su fecha de lanzamiento", "https://example.com/2", "Fuente", 9,
         "confirmado", 3, "", 0, 0, 0),
    ]

    message = bot.build_weekly_digest(
        rows, now=datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    )

    assert "Las 2 noticias que definieron la semana 👇" in message
    assert message.count("━━━━━━━━━━━━") == 1
    assert "…</a></b>" in message
    assert "2️⃣ <b><a " in message
    assert "Fuente · Lanzamiento" in message
    assert len(message) < 4096


def test_public_news_feed_contains_three_recent_distinct_stories(tmp_path):
    conn = bot.create_database(str(tmp_path / "feed.db"))
    now = datetime(2026, 11, 16, 9, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    stories = [
        ("zelda-1", "Nintendo anuncia un nuevo Zelda para Switch 2", "confirmado"),
        ("zelda-2", "Nuevo Zelda anunciado oficialmente para Nintendo Switch 2", "confirmado"),
        ("metroid", "Metroid Prime 4 confirma su fecha de lanzamiento", "confirmado"),
        ("mario", "Mario Kart recibe nuevos circuitos en Switch 2", "noticia"),
    ]
    for offset, (story_id, title, status) in enumerate(stories):
        conn.execute(
            "INSERT INTO sent_articles (id, title, link, source, created_at, relevance_score, status) "
            "VALUES (?, ?, ?, 'Fuente', ?, 9, ?)",
            (story_id, title, f"https://example.com/{story_id}", int(now.timestamp()) - offset, status),
        )
    conn.commit()
    output = tmp_path / "site" / "latest-news.json"

    payload = bot.export_latest_news_feed(conn, str(output), now=now)
    stored = json.loads(output.read_text(encoding="utf-8"))

    assert stored == payload
    assert stored["channelUrl"] == "https://t.me/switch2noticias"
    assert len(stored["news"]) == 3
    assert sum("Zelda" in item["title"] for item in stored["news"]) == 1
    assert stored["news"][0]["publishedAt"].endswith("Z")


def test_reader_feedback_adjusts_source_score(tmp_path):
    conn = bot.create_database(str(tmp_path / "feedback.db"))
    published = story("Nintendo Switch 2 recibe novedades")
    published.source = "Fuente favorita"
    bot.mark_as_sent(conn, published)
    key = bot.feedback_key(published)
    for user_id in ("1", "2", "3"):
        conn.execute(
            "INSERT INTO article_feedback (article_key, user_id, rating, created_at) VALUES (?, ?, 'hot', ?)",
            (key, user_id, int(bot.time.time())),
        )
    conn.commit()
    candidate = story("Nintendo Switch 2 estrena un juego")
    candidate.source = "Fuente favorita"
    candidate.relevance_score = 7
    assert bot.apply_feedback_adjustments(conn, [candidate])[0].relevance_score == 8


def test_english_notice_is_shown_even_when_translation_succeeds():
    item = story("Título traducido", "Resumen traducido", "en")
    item.translation_status = "complete"
    message = bot.build_message(item)
    assert "Titular y resumen traducidos automáticamente" in message
    assert "La noticia original está en inglés" in message
    assert "Leer noticia completa" not in message
    assert item.link not in message


def test_failed_translation_is_clearly_identified():
    item = story("English headline", "English description", "en")
    item.translation_status = "failed"
    assert "traducción no está disponible temporalmente" in bot.build_message(item)


def test_title_translation_survives_summary_failure(monkeypatch):
    item = story("English headline", "English description", "en")

    def fake_translate(text, source_language):
        if text == item.title:
            return "Titular en español"
        raise RuntimeError("servicio no disponible")

    monkeypatch.setattr(bot, "translate_text", fake_translate)
    translated = bot.translate_story(item)
    assert translated.title == "Titular en español"
    assert translated.summary == "English description"
    assert translated.translation_status == "partial"


def test_translation_protects_switch_2_brand(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return [[['El nuevo ZXQTERM0QXZ ya está aquí', None, None, None]]]

    monkeypatch.setattr(bot.requests, "get", lambda *args, **kwargs: Response())
    assert bot.translate_text("The new Nintendo Switch 2 is here", "en") == "El nuevo Nintendo Switch 2 ya está aquí"


def test_morning_digest_uses_previous_day_and_only_runs_once(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "MORNING_DIGEST_HOUR", 8)
    conn = bot.create_database(str(tmp_path / "morning.db"))
    now = datetime(2026, 9, 3, 8, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert bot.morning_digest_is_due(conn, now)
    start, end = bot.previous_day_bounds(now)
    assert end - start == 86400
    rows = [("Noticia A", "https://example.com/a", "Fuente", 10)]
    message = bot.build_morning_digest(rows)
    assert "La noticia más importante de ayer" in message
    assert "A ver qué nos trae hoy Nintendo Switch 2" in message
    bot.set_state(conn, "last_morning_digest", now.date().isoformat())
    assert not bot.morning_digest_is_due(conn, now)


def test_morning_digest_selects_three_different_topics():
    rows = [
        ("Mario Kart 8 Deluxe se ve precioso en Nintendo Switch 2", "https://example.com/1", "Fuente A", 10),
        ("Mario Kart 8 Deluxe recibe una actualización sorpresa para Switch 2", "https://example.com/2", "Fuente B", 9),
        ("Nintendo anuncia un nuevo juego de Zelda para Switch 2", "https://example.com/3", "Fuente C", 8),
        ("Metroid Prime 4 confirma su fecha de lanzamiento", "https://example.com/4", "Fuente D", 7),
    ]

    selected = bot.select_diverse_digest_rows(rows)

    assert [row[1] for row in selected] == [
        "https://example.com/1",
        "https://example.com/3",
        "https://example.com/4",
    ]


def test_morning_digest_groups_numbered_games_from_real_headlines():
    titles = [
        "Diablo 4 llegará a Nintendo Switch 2 la semana que viene",
        "Colección Diablo® IV: La era del odio para Nintendo Switch 2 - Nintendo",
        "Diablo IV estará disponible en Nintendo Switch 2 el 15 de septiembre",
        "Nintendo anuncia un nuevo juego de Zelda para Switch 2",
        "Metroid Prime 4 confirma su fecha de lanzamiento",
    ]
    rows = [(title, f"https://example.com/{i}", "Fuente", 10 - i)
            for i, title in enumerate(titles)]
    assert bot.select_diverse_digest_rows(rows) == [rows[0], rows[3], rows[4]]
    assert bot.select_diverse_digest_rows(rows[:3]) == [rows[0]]


def test_digest_numbered_topics_do_not_merge_platforms_dates_or_sequels():
    for first, second in [
        ("Diablo IV llega pronto", "Diablo III recibe contenido"),
        ("Zelda llegará a Switch 2", "Metroid se estrena en Nintendo Switch 2"),
        ("Zelda llega el 15 de septiembre", "Metroid se estrena el 15 de octubre"),
        ("Actualización 4 de Zelda", "Actualización 4 de Metroid"),
    ]:
        assert not (bot.digest_numbered_topics(first) & bot.digest_numbered_topics(second))


def test_morning_digest_heading_matches_two_topics():
    rows = [("Zelda", "https://example.com/a", "Fuente", 10),
            ("Metroid", "https://example.com/b", "Fuente", 9)]
    assert "Las 2 noticias más importantes de ayer" in bot.build_morning_digest(rows)


def test_run_before_eight_does_not_fetch_or_publish_news(tmp_path, monkeypatch):
    now = datetime(2026, 9, 3, 7, 59, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "DATABASE_PATH", str(tmp_path / "before-eight.db"))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    monkeypatch.setattr(bot, "fetch_feed", lambda config: (_ for _ in ()).throw(AssertionError("feed leído")))

    assert bot.run(dry_run=True) == 0


def test_first_run_from_eight_only_sends_morning_digest(tmp_path, monkeypatch):
    now = datetime(2026, 9, 3, 8, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    database_path = tmp_path / "at-eight.db"
    conn = bot.create_database(str(database_path))
    yesterday = datetime(2026, 9, 2, 12, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    item = story("La noticia más importante de ayer")
    item.relevance_score = 10
    conn.execute(
        "INSERT INTO sent_articles (id, title, link, published, source, created_at, relevance_score) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item.id, item.title, item.link, item.published, item.source, int(yesterday.timestamp()), item.relevance_score),
    )
    conn.commit()
    conn.close()
    calls = []
    monkeypatch.setattr(bot, "DATABASE_PATH", str(database_path))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    monkeypatch.setattr(bot, "TELEGRAM_BOT_TOKEN", "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHI")
    monkeypatch.setattr(bot, "TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setattr(bot, "validate_telegram_config", lambda token, chat_id: True)
    monkeypatch.setattr(bot, "process_pending_feedback", lambda conn: None)
    monkeypatch.setattr(bot, "telegram_request", lambda token, method, payload: calls.append(payload) or True)
    monkeypatch.setattr(bot, "fetch_feed", lambda config: (_ for _ in ()).throw(AssertionError("feed leído")))

    assert bot.run() == 0
    assert len(calls) == 1
    assert "☕ <b>La noticia más importante de ayer</b>" in calls[0]["text"]


def test_confirmed_release_date_is_extracted_but_rumor_is_rejected():
    item = story("Metroid Prime 4 launches on 18 September 2026 for Nintendo Switch 2", "", "en")
    item.reliability = 3
    extracted = bot.extract_release(item, today=datetime(2026, 9, 2).date())
    assert extracted[1] == "Metroid Prime 4"
    assert extracted[2] == "2026-09-18"
    item.status = "rumor"
    assert bot.extract_release(item, today=datetime(2026, 9, 2).date()) is None


def test_release_requires_date_platform_and_launch_context_in_same_sentence():
    item = story(
        "Guía: lista de todas las canciones del Stage Tour",
        "La guía llega el 10 de diciembre de 2026. También publicamos noticias de Nintendo Switch 2.",
    )
    item.reliability = 3

    assert bot.extract_release(item, today=datetime(2026, 9, 2).date()) is None


def test_unconfirmed_switch_2_game_is_rejected_even_with_noisy_feed_text():
    item = story("GTA 6", "GTA 6 llega el 19 de noviembre de 2026 para Nintendo Switch 2.")
    item.reliability = 3

    assert bot.extract_release(item, today=datetime(2026, 9, 2).date()) is None


def test_release_name_is_cleaned_from_review_roundup():
    title = "Round Up: The Reviews For Orbitals On Switch 2 Are In"
    assert bot.release_name_from_title(title) == "Orbitals"


def test_release_names_are_reduced_to_the_game_in_news_headlines():
    assert bot.release_name_from_title(
        "Fatal Fury: City of the Wolves confirma a Reina de Tekken como DLC"
    ) == "Fatal Fury: City of the Wolves"
    assert bot.release_name_from_title(
        "El director de Stellar Blade habla sobre el desarrollo"
    ) == "Stellar Blade"
    assert bot.release_name_from_title(
        "Metaphor: ReFantazio lanza demo en Nintendo Switch 2"
    ) == "Metaphor: ReFantazio"
    assert bot.release_name_from_title(
        "Resumen: las reseñas de Call Of Duty: la campaña de Modern Warfare 4 ya están disponibles"
    ) == "Call Of Duty: Modern Warfare 4"


def test_release_names_are_cleaned_from_calendar_headlines():
    cases = {
        "Anunciado Yooka-Laylee and the Impossible Lair: Definitive Edition":
            "Yooka-Laylee and the Impossible Lair: Definitive Edition",
        "Fate/EXTRA Record ya tiene fecha y llegará a Nintendo Switch 2":
            "Fate/EXTRA Record",
        "El prometedor CRPG Warhammer 40,000: Dark Heresy llega a Switch 2":
            "Warhammer 40,000: Dark Heresy",
        "Tras diez años de espera, Witchbrook por fin tiene fecha de lanzamiento":
            "Witchbrook",
    }
    for headline, expected in cases.items():
        assert bot.release_name_from_title(headline) == expected

    assert not bot.valid_switch_2_release_name(
        "RESUMEN: Todos los anuncios del Indie World, con 23 juegos para Nintendo Switch y Switch 2"
    )
    assert not bot.valid_switch_2_release_name("Lucky Luke: The Lonesome Cowboy Collection se")


def test_calendar_deduplicates_old_headlines_and_only_shows_date_and_game(tmp_path):
    conn = bot.create_database(str(tmp_path / "clean-calendar.db"))
    rows = [
        ("one", "Stellar Blade estrena tráiler", "2026-11-05", "Fuente A", "https://example.com/1", 1),
        ("two", "El director de Stellar Blade habla sobre el desarrollo", "2026-11-05", "Fuente B", "https://example.com/2", 1),
    ]
    conn.executemany(
        "INSERT INTO releases (release_key, name, release_date, source, link, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()

    calendar_rows = bot.calendar_rows(conn, today=datetime(2026, 10, 19).date())
    assert len(calendar_rows) == 1
    assert calendar_rows[0][:2] == ("Stellar Blade", "2026-11-05")
    message = bot.build_release_calendar(
        calendar_rows, datetime(2026, 10, 19, 12, 1, tzinfo=ZoneInfo("Europe/Madrid"))
    )
    assert "• 5 de noviembre — Stellar Blade" in message
    assert "Fuente A" not in message
    assert "Solo fechas confirmadas" not in message
    assert "Actualizado:" not in message


def test_calendar_removes_legacy_guides_and_unconfirmed_games(tmp_path):
    conn = bot.create_database(str(tmp_path / "filtered-calendar.db"))
    conn.executemany(
        "INSERT INTO releases (release_key, name, release_date, source, link, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("guide", "Guía: Lista de todas las canciones del Stage Tour", "2026-12-10", "Fuente", "", 1),
            ("gta", "GTA 6", "2026-11-19", "Fuente", "", 1),
            ("valid", "Rayman Legends Retold", "2026-12-03", "Fuente", "", 1),
        ],
    )
    conn.commit()

    assert bot.update_releases(conn, [], today=datetime(2026, 11, 26).date())
    rows = bot.calendar_rows(conn, today=datetime(2026, 11, 26).date())

    assert [row[0] for row in rows] == ["Rayman Legends Retold"]
    assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 1


def test_available_releases_link_to_amazon_with_affiliate_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "CALENDAR_AVAILABLE_DAYS", 30)
    conn = bot.create_database(str(tmp_path / "available-calendar.db"))
    conn.executemany(
        "INSERT INTO releases (release_key, name, release_date, source, link, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("available", "Mario Kart World", "2026-10-10", "Fuente", "https://example.com/1", 1),
            ("upcoming", "Metroid Prime 4", "2026-11-10", "Fuente", "https://example.com/2", 1),
            ("too-old", "Donkey Kong Bananza", "2026-09-01", "Fuente", "https://example.com/3", 1),
        ],
    )
    conn.commit()

    rows = bot.calendar_rows(conn, today=datetime(2026, 10, 19).date())
    message = bot.build_release_calendar(
        rows, datetime(2026, 10, 19, 12, 1, tzinfo=ZoneInfo("Europe/Madrid"))
    )

    assert "<b>Ya disponibles</b>" in message
    assert (
        '<a href="https://www.amazon.es/s?k=Mario%20Kart%20World&amp;tag=desarrolloapl-21">'
        "Mario Kart World</a>"
    ) in message
    assert "Donkey Kong Bananza" not in message
    assert ">Metroid Prime 4</a>" not in message


def test_release_calendar_never_cuts_a_release_line_at_telegram_limit():
    rows = [
        (f"Juego número {index} con un nombre suficientemente largo", "2027-01-28", "Fuente", "")
        for index in range(100)
    ]
    message = bot.build_release_calendar(
        rows, datetime(2026, 11, 30, 12, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    )

    assert len(message) <= 4096
    expected_lines = {f"• 28 de enero — {name}" for name, *_ in rows}
    assert message.splitlines()[-1] in expected_lines


def test_release_calendar_is_created_pinned_and_not_reedited_without_changes(tmp_path, monkeypatch):
    conn = bot.create_database(str(tmp_path / "calendar.db"))
    item = story("Metroid Prime 4 se lanza el 18 de septiembre de 2026 para Nintendo Switch 2")
    item.reliability = 3
    assert bot.update_releases(conn, [item], today=datetime(2026, 9, 2).date())
    now = datetime(2026, 9, 2, 12, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "local_now", lambda: now)
    calls = []

    def fake_call(token, method, payload):
        calls.append((method, payload))
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 123}}
        return {"ok": True, "result": True}

    monkeypatch.setattr(bot, "telegram_call", fake_call)
    bot.sync_release_calendar(conn)
    assert [call[0] for call in calls] == ["sendMessage", "pinChatMessage"]
    assert bot.get_state(conn, "calendar_message_id") == "123"
    assert "Metroid Prime 4" in calls[0][1]["text"]
    assert "reply_markup" not in calls[0][1]
    calls.clear()
    bot.sync_release_calendar(conn)
    assert calls == []


def test_calendar_reminder_is_monday_only(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "CALENDAR_REMINDER_HOUR", 10)
    conn = bot.create_database(str(tmp_path / "reminder.db"))
    bot.set_state(conn, "calendar_message_id", "123")
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    tuesday = datetime(2026, 9, 8, 10, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert bot.calendar_reminder_is_due(conn, monday)
    assert not bot.calendar_reminder_is_due(conn, tuesday)


def test_admin_weekly_stats_include_key_channel_metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "ADMIN_CHAT_ID", "999")
    monkeypatch.setattr(bot, "ADMIN_STATS_HOUR", 22)
    conn = bot.create_database(str(tmp_path / "stats.db"))
    item = story("Nintendo confirma una actualización de Switch 2")
    item.status = "confirmado"
    item.relevance_score = 9
    bot.mark_as_sent(conn, item)
    conn.execute(
        "INSERT INTO article_feedback (article_key, user_id, rating, created_at) VALUES (?, 'user', 'hot', ?)",
        (bot.feedback_key(item), int(bot.time.time())),
    )
    conn.commit()
    sunday = datetime(2026, 9, 6, 22, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    assert bot.admin_stats_is_due(conn, sunday)
    message = bot.build_admin_weekly_stats(conn, sunday, member_count=250)
    assert "Suscriptores: <b>250</b>" in message
    assert "Noticias publicadas: <b>1</b>" in message
    assert "Confirmadas: 1" in message
    assert "Valoraciones" not in message
    assert "Fuente &amp; Co" in message
    iso = sunday.isocalendar()
    bot.set_state(conn, "last_admin_stats", f"{iso.year}-W{iso.week:02d}")
    assert not bot.admin_stats_is_due(conn, sunday)


def test_admin_stats_are_sent_privately_and_store_subscriber_count(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "ADMIN_CHAT_ID", "admin-chat")
    conn = bot.create_database(str(tmp_path / "send-stats.db"))
    sunday = datetime(2026, 9, 6, 22, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    monkeypatch.setattr(bot, "local_now", lambda: sunday)
    monkeypatch.setattr(bot, "get_channel_member_count", lambda: 321)
    calls = []
    monkeypatch.setattr(bot, "telegram_request", lambda token, method, payload: calls.append(payload) or True)
    bot.send_admin_weekly_stats(conn)
    assert calls[0]["chat_id"] == "admin-chat"
    assert bot.get_state(conn, "last_subscriber_count") == "321"
