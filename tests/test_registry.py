from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from tftp import registry
from tftp.registry import Registry, load_registry, sync_registry

LIVE_TESTED = {
    "flock_newsroom",
    "palantir_ir_news",
    "palantir_edgar",
    "federal_register",
    "usaspending",
    "sam_gov",
    "media_404",
    "eff_updates",
    "legistar_councils",  # live-tested on 21 clients, approved 11 Dec 2026
    "muckrock_records",  # live-tested 11 Dec 2026, approved the same day
}


# Approved by Matt on 10 Dec 2026 after the ID lookup. Protected accounts (evan_greer,
# NateWessler) stay off; axon_enterprise waits for its ID lookup.
X_DISABLED = {"evan_greer", "NateWessler"}


def test_shipped_registry_only_tested_sources_enabled():
    reg = load_registry()
    assert len(reg.x_accounts) == 54
    assert {a.handle for a in reg.x_accounts if not a.enabled} == X_DISABLED
    assert all(a.user_id for a in reg.x_accounts if a.enabled)  # resolved IDs only
    assert not any(q.enabled for q in reg.x_searches)
    assert {d.id for d in reg.direct_sources if d.enabled} == LIVE_TESTED


def _reg(**overrides) -> Registry:
    data = {"version": 1, "x_accounts": [], "x_searches": [], "direct_sources": []}
    data.update(overrides)
    return Registry.model_validate(data)


def test_rejects_invalid_handle():
    with pytest.raises(ValidationError, match="invalid X handle"):
        _reg(x_accounts=[{"handle": "WayTooLongHandle1", "group": "t"}])


def test_rejects_numeric_user_id():
    with pytest.raises(ValidationError, match="quoted as a string"):
        _reg(x_accounts=[{"handle": "EFF", "group": "t", "user_id": 1234567890123456789}])


def test_rejects_duplicates_case_insensitive():
    with pytest.raises(ValidationError, match="duplicate"):
        _reg(x_accounts=[{"handle": "EFF", "group": "a"}, {"handle": "eff", "group": "b"}])


def test_rejects_unknown_fields_on_accounts():
    with pytest.raises(ValidationError):
        _reg(x_accounts=[{"handle": "EFF", "group": "a", "enabeld": True}])


def test_rejects_non_http_url():
    with pytest.raises(ValidationError, match="http"):
        _reg(direct_sources=[{"id": "x", "type": "rss", "url": "file:///etc/passwd"}])


def test_priority_from_note():
    reg = _reg(
        x_accounts=[
            {"handle": "a", "group": "g", "note": "High"},
            {"handle": "b", "group": "g", "note": "Review / low"},
            {"handle": "c", "group": "g", "note": "something else"},
            {"handle": "d", "group": "g", "note": "High", "priority": 10},
        ]
    )
    assert [a.resolved_priority() for a in reg.x_accounts] == [80, 30, 50, 10]


@pytest.mark.db
def test_sync_is_idempotent(conn):
    reg = load_registry()
    first = sync_registry(conn, reg)
    assert first.inserted == len(reg.all_sources())
    count = conn.execute("SELECT count(*) AS n FROM sources").fetchone()["n"]
    second = sync_registry(conn, reg)
    assert second.inserted == 0
    assert second.updated == len(reg.all_sources())
    assert conn.execute("SELECT count(*) AS n FROM sources").fetchone()["n"] == count
    enabled = conn.execute("SELECT count(*) AS n FROM sources WHERE enabled").fetchone()["n"]
    assert enabled == len(LIVE_TESTED) + len(reg.x_accounts) - len(X_DISABLED)


@pytest.mark.db
def test_sync_preserves_runtime_state_and_retires_removed(conn):
    reg = _reg(x_accounts=[{"handle": "EFF", "group": "g"}, {"handle": "ACLU", "group": "g"}])
    sync_registry(conn, reg)
    conn.execute(
        "UPDATE sources SET external_id = '4816', cursor = '{\"since_id\": \"99\"}', "
        "failure_count = 2 WHERE key = 'x:eff'"
    )
    conn.commit()

    reg2 = _reg(x_accounts=[{"handle": "EFF", "group": "g", "enabled": True}])
    result = sync_registry(conn, reg2)
    assert result.retired == 1

    eff = conn.execute("SELECT * FROM sources WHERE key = 'x:eff'").fetchone()
    assert eff["external_id"] == "4816"  # not clobbered by YAML null
    assert eff["cursor"] == {"since_id": "99"}
    assert eff["failure_count"] == 2
    assert eff["enabled"] is True

    aclu = conn.execute("SELECT * FROM sources WHERE key = 'x:aclu'").fetchone()
    assert aclu["in_registry"] is False
    assert aclu["enabled"] is False


@pytest.mark.db
def test_direct_source_extra_fields_go_to_config(conn, tmp_path: Path):
    path = tmp_path / "s.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "direct_sources": [
                    {"id": "fr", "type": "federal_register_api", "terms": ["Palantir"]}
                ],
            }
        )
    )
    sync_registry(conn, registry.load_registry(path))
    row = conn.execute("SELECT * FROM sources WHERE key = 'federal_register_api:fr'").fetchone()
    assert row["config"] == {"terms": ["Palantir"]}
