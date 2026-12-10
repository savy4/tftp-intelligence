import json
import logging

from tftp.logs import REDACTED, JsonFormatter, Redactor


def _format(redactor: Redactor, msg: str, **extra) -> dict:
    record = logging.makeLogRecord({"msg": msg, "levelname": "INFO", "name": "t", **extra})
    return json.loads(JsonFormatter(redactor).format(record))


def test_known_secret_redacted_in_message_and_extra():
    out = _format(
        Redactor(["hunter2-secret"]), "token hunter2-secret used", detail="hunter2-secret"
    )
    assert "hunter2-secret" not in json.dumps(out)
    assert out["msg"] == f"token {REDACTED} used"


def test_pattern_redaction_without_known_secrets():
    r = Redactor()
    assert "abc.def-123456789" not in r("Authorization: Bearer abc.def-123456789")
    assert r("postgresql://user:pa55word@db.example.com:5432/x") == (
        f"postgresql://user:{REDACTED}@db.example.com:5432/x"
    )
    url = "https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/sendMessage"
    assert "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw" not in r(url)
    assert "sk-abcdefghijklmnopqrstuv" not in r("key=sk-abcdefghijklmnopqrstuv")
    assert "AbCdEfGhIjKlMnOpQrSt" not in r("x-api-key: sk-ant-api03-AbCdEfGhIjKlMnOpQrSt")


def test_structured_fields_included():
    out = _format(Redactor(), "dispatch.start", owner="host:1", leased=3)
    assert out["owner"] == "host:1"
    assert out["leased"] == 3
    assert out["level"] == "INFO"
