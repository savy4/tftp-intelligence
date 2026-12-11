from tests.helpers import NOW, settings_with
from tests.test_alerts import LIVE, FakeSender, make_event
from tftp import alerts, feedback, outbox

CHANNEL = LIVE["telegram_test_channel_id"]
GROUP = "-100999"


class FakeTelegram:
    def __init__(self, updates=None, ok=True, members=()):
        self.updates = updates or []
        self.ok = ok
        self.members = {str(m) for m in members}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, settings, method, body):
        self.calls.append((method, body))
        if method == "getUpdates":
            return (self.ok, {"items": self.updates}) if self.ok else (False, {})
        if method == "getChatMember":
            status = "member" if str(body["user_id"]) in self.members else "left"
            return True, {"status": status}
        return True, {}

    def methods(self, name):
        return [b for m, b in self.calls if m == name]


def _settings(monkeypatch, **extra):
    return settings_with(
        monkeypatch,
        telegram_feedback_enabled="true",
        telegram_discussion_group_id=GROUP,
        **LIVE,
        **extra,
    )


def _sent_alert(conn, s):
    make_event(conn)
    alerts.queue_alerts(conn, s, NOW)
    sender = FakeSender()
    outbox.deliver(conn, s, NOW, sender)
    a = conn.execute("SELECT * FROM alerts").fetchone()
    return a, sender


def _tap(update_id, alert, user_id, verdict, chat=CHANNEL):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cq{update_id}",
            "from": {"id": user_id, "username": f"u{user_id}"},
            "message": {"message_id": int(alert["telegram_message_id"]), "chat": {"id": int(chat)}},
            "data": f"fb:{alert['id']}:{verdict}",
        },
    }


def test_alerts_are_sent_with_buttons(conn, monkeypatch):
    s = _settings(monkeypatch, telegram_bot_username="tftp_bot")
    a, sender = _sent_alert(conn, s)
    votes, (suggest,) = sender.markups[0]["inline_keyboard"]
    assert [b["callback_data"] for b in votes] == [
        f"fb:{a['id']}:good",
        f"fb:{a['id']}:not_useful",
    ]
    assert suggest == {"text": "✏️ Suggest a fix", "url": f"https://t.me/tftp_bot?start=fb{a['id']}"}
    assert a["feedback_markup_at"] is not None


def test_no_suggest_button_without_bot_username(conn, monkeypatch):
    _, sender = _sent_alert(conn, _settings(monkeypatch))
    assert len(sender.markups[0]["inline_keyboard"]) == 1


def test_legacy_old_news_taps_still_count(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    assert feedback.collect(conn, s, FakeTelegram([_tap(1, a, 7, "already_knew")])).votes == 1


def test_latest_vote_wins_and_counts_shown(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    tg = FakeTelegram(
        [
            _tap(1, a, 7, "good"),
            _tap(2, a, 7, "good"),  # repeat tap does not cancel
            _tap(3, a, 8, "not_useful"),
            _tap(4, a, 8, "good"),  # changed mind: latest wins
        ]
    )
    summary = feedback.collect(conn, s, tg)
    assert summary.votes == 4
    votes = conn.execute(
        "SELECT telegram_user_id, verdict FROM alert_feedback ORDER BY 1"
    ).fetchall()
    assert [(v["telegram_user_id"], v["verdict"]) for v in votes] == [("7", "good"), ("8", "good")]
    edit = tg.methods("editMessageReplyMarkup")[-1]
    assert edit["reply_markup"]["inline_keyboard"][0][0]["text"] == "👍 Good lead · 2"
    offset = conn.execute("SELECT value FROM app_settings WHERE key = %s", (feedback.OFFSET_KEY,))
    assert offset.fetchone()["value"] == 5


def test_ignores_other_chats_and_bad_data(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    bad = _tap(1, a, 7, "good", chat="-100123")
    forged = _tap(2, a, 7, "good")
    forged["callback_query"]["data"] = f"fb:{a['id']}:delete_everything"
    feedback.collect(conn, s, FakeTelegram([bad, forged]))
    assert conn.execute("SELECT count(*) AS n FROM alert_feedback").fetchone()["n"] == 0


def test_comments_from_discussion_thread(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    msg_id = int(a["telegram_message_id"])
    auto_fwd = {
        "update_id": 10,
        "message": {
            "message_id": 500,
            "chat": {"id": int(GROUP)},
            "is_automatic_forward": True,
            "forward_origin": {
                "type": "channel",
                "chat": {"id": int(CHANNEL)},
                "message_id": msg_id,
            },
        },
    }
    comment = {
        "update_id": 11,
        "message": {
            "message_id": 501,
            "chat": {"id": int(GROUP)},
            "from": {"id": 9, "first_name": "Ann"},
            "message_thread_id": 500,
            "text": "Old news, ran this in May",
        },
    }
    elsewhere = {
        "update_id": 12,
        "message": {"message_id": 7, "chat": {"id": -100555}, "text": "spam", "from": {"id": 1}},
    }
    summary = feedback.collect(conn, s, FakeTelegram([auto_fwd, comment, elsewhere]))
    assert summary.comments == 1
    row = conn.execute("SELECT * FROM alert_feedback").fetchone()
    assert (row["kind"], row["comment"], row["telegram_user_name"]) == (
        "comment",
        "Old news, ran this in May",
        "Ann",
    )
    assert row["alert_id"] == a["id"]


def test_get_updates_failure_does_not_raise(conn, monkeypatch):
    s = _settings(monkeypatch)
    summary = feedback.collect(conn, s, FakeTelegram(ok=False))
    assert summary.errors == ["getUpdates failed"]


def test_backfills_buttons_on_alerts_sent_earlier(conn, monkeypatch):
    plain = settings_with(monkeypatch, **LIVE)
    a, sender = _sent_alert(conn, plain)
    assert sender.markups == [None] and a["feedback_markup_at"] is None
    s = _settings(monkeypatch)
    tg = FakeTelegram()
    summary = feedback.collect(conn, s, tg)
    assert summary.buttons_added == 1
    assert tg.methods("editMessageReplyMarkup")[0]["message_id"] == int(a["telegram_message_id"])
    assert feedback.collect(conn, s, FakeTelegram()).buttons_added == 0


def test_disabled_does_nothing(conn, settings):
    tg = FakeTelegram()
    feedback.collect(conn, settings, tg)
    assert tg.calls == []


def test_backfill_retries_after_network_error(conn, monkeypatch):
    plain = settings_with(monkeypatch, **LIVE)
    _sent_alert(conn, plain)
    s = _settings(monkeypatch)

    class Flaky(FakeTelegram):
        def __call__(self, settings, method, body):
            if method == "editMessageReplyMarkup":
                self.calls.append((method, body))
                return False, {"network_error": True}
            return super().__call__(settings, method, body)

    assert feedback.collect(conn, s, Flaky()).buttons_added == 0
    assert (
        conn.execute("SELECT feedback_markup_at FROM alerts").fetchone()["feedback_markup_at"]
        is None
    )
    assert feedback.collect(conn, s, FakeTelegram()).buttons_added == 1


def test_comment_matched_through_reply_when_forward_was_missed(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    origin = {
        "type": "channel",
        "chat": {"id": int(CHANNEL)},
        "message_id": int(a["telegram_message_id"]),
    }
    first = {
        "update_id": 20,
        "message": {
            "message_id": 601,
            "chat": {"id": int(GROUP)},
            "from": {"id": 9, "first_name": "Ann"},
            "message_thread_id": 600,
            "reply_to_message": {"message_id": 600, "forward_origin": origin},
            "text": "Useful, chasing this",
        },
    }
    later = {
        "update_id": 21,
        "message": {
            "message_id": 602,
            "chat": {"id": int(GROUP)},
            "from": {"id": 10, "first_name": "Bo"},
            "message_thread_id": 600,
            "reply_to_message": {"message_id": 601},
            "text": "Same",
        },
    }
    assert feedback.collect(conn, s, FakeTelegram([first, later])).comments == 2
    rows = conn.execute("SELECT alert_id FROM alert_feedback ORDER BY id").fetchall()
    assert [r["alert_id"] for r in rows] == [a["id"], a["id"]]


def _dm(update_id, user_id, text):
    return {
        "update_id": update_id,
        "message": {
            "message_id": 900 + update_id,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "first_name": "Ann"},
            "text": text,
        },
    }


def test_suggestion_via_private_chat(conn, monkeypatch):
    s = _settings(monkeypatch, telegram_bot_username="tftp_bot")
    a, _ = _sent_alert(conn, s)
    tg = FakeTelegram(
        [_dm(1, 9, f"/start fb{a['id']}"), _dm(2, 9, "Should name the vendor in the headline")],
        members={9},
    )
    summary = feedback.collect(conn, s, tg)
    assert summary.comments == 1
    row = conn.execute("SELECT * FROM alert_feedback").fetchone()
    assert (row["kind"], row["alert_id"], row["comment"]) == (
        "suggestion",
        a["id"],
        "Should name the vendor in the headline",
    )
    replies = [b["text"] for b in tg.methods("sendMessage")]
    assert replies[0].startswith("How could alert") and replies[1].startswith("Thanks, saved")


def test_suggestions_only_from_channel_members(conn, monkeypatch):
    s = _settings(monkeypatch, telegram_bot_username="tftp_bot")
    a, _ = _sent_alert(conn, s)
    tg = FakeTelegram([_dm(1, 66, f"/start fb{a['id']}"), _dm(2, 66, "spam")])
    assert feedback.collect(conn, s, tg).comments == 0
    assert tg.methods("sendMessage") == []
    assert conn.execute("SELECT count(*) AS n FROM alert_feedback").fetchone()["n"] == 0


def test_text_without_start_gets_a_hint(conn, monkeypatch):
    s = _settings(monkeypatch, telegram_bot_username="tftp_bot")
    _sent_alert(conn, s)
    tg = FakeTelegram([_dm(1, 9, "hello")], members={9})
    assert feedback.collect(conn, s, tg).comments == 0
    assert "Suggest a fix" in tg.methods("sendMessage")[0]["text"]


def test_reply_posted_in_channel_is_saved(conn, monkeypatch):
    s = _settings(monkeypatch)
    a, _ = _sent_alert(conn, s)
    reply = {
        "update_id": 30,
        "channel_post": {
            "message_id": 77,
            "chat": {"id": int(CHANNEL), "type": "channel"},
            "author_signature": "Matt",
            "reply_to_message": {"message_id": int(a["telegram_message_id"])},
            "text": "Good one, assign it",
        },
    }
    unrelated = {
        "update_id": 31,
        "channel_post": {"message_id": 78, "chat": {"id": int(CHANNEL)}, "text": "hello all"},
    }
    assert feedback.collect(conn, s, FakeTelegram([reply, unrelated])).comments == 1
    row = conn.execute("SELECT * FROM alert_feedback").fetchone()
    assert (row["alert_id"], row["comment"], row["telegram_user_name"]) == (
        a["id"],
        "Good one, assign it",
        "Matt",
    )
