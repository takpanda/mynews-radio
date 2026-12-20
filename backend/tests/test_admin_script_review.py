import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest


def _episode_with_script(status="awaiting_review"):
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService

    episode_id = EpisodeService().create_episode("2099-08-01", status=status)
    script = {"style": "solo", "lines": [{"section": "intro", "text": "放送を始めます", "speaker": "male"}]}
    script_path = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "script.json"
    script_path.parent.mkdir(parents=True)
    script_path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET review_mode='on_failure' WHERE id=?", (episode_id,))
    return episode_id, script


def test_script_edit_uses_revision_compare_and_swap_and_audit(client):
    from app.db.connection import get_db_connection

    episode_id, script = _episode_with_script()
    first = client.get(f"/admin/episodes/{episode_id}/script")
    assert first.status_code == 200
    assert first.json()["revision"] == 1

    changed = {**script, "title": "修正版"}
    saved = client.put(f"/admin/episodes/{episode_id}/script", json={"revision": 1, "script": changed})
    assert saved.status_code == 200
    assert saved.json()["revision"] == 2

    conflict = client.put(f"/admin/episodes/{episode_id}/script", json={"revision": 1, "script": script})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["latest_revision"] == 2

    with get_db_connection() as conn:
        revisions = conn.execute("SELECT revision, source FROM script_revisions WHERE episode_id=? ORDER BY revision", (episode_id,)).fetchall()
        audits = conn.execute("SELECT operation FROM audit_logs WHERE episode_id=?", (episode_id,)).fetchall()
    assert [(row["revision"], row["source"]) for row in revisions] == [(1, "generated"), (2, "human")]
    assert any(row["operation"] == "script_update" for row in audits)


def test_get_script_returns_snapshot_cast_in_order_and_keeps_snapshot_names(client):
    from app.db.connection import get_db_connection

    episode_id, script = _episode_with_script()
    snapshot_cast = [
        {"key": "host_a", "name": "保存時の名前 A", "role": "進行", "mc_id": "mc-a"},
        {"key": "host_b", "name": "保存時の名前 B", "role": "解説", "mc_id": "mc-b"},
    ]
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO mc_profiles(id, name, role) VALUES ('mc-a', '現在の名前 A', '現在の役割 A'), ('mc-b', '現在の名前 B', '現在の役割 B')"
        )
        conn.execute(
            "UPDATE episodes SET program_snapshot=? WHERE id=?",
            (json.dumps({"name": "番組名", "cast": snapshot_cast}, ensure_ascii=False), episode_id),
        )

    response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert {key: response.json()[key] for key in ("episode_id", "revision", "script", "cast")} == {
        "episode_id": episode_id,
        "revision": 1,
        "script": script,
        "cast": [
            {"key": "host_a", "name": "保存時の名前 A", "role": "進行"},
            {"key": "host_b", "name": "保存時の名前 B", "role": "解説"},
        ],
    }
    assert response.json()["validation"]["source"] == "current"
    assert response.json()["validation"]["revision"] == 1


def test_get_script_returns_null_cast_for_episode_without_snapshot(client):
    episode_id, script = _episode_with_script()

    response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert {key: response.json()[key] for key in ("episode_id", "revision", "script", "cast")} == {
        "episode_id": episode_id,
        "revision": 1,
        "script": script,
        "cast": None,
    }
    assert response.json()["validation"]["source"] == "current"
    assert response.json()["validation"]["revision"] == 1


def test_get_script_uses_generated_final_validation_for_revision_one(client):
    episode_id, script = _episode_with_script()
    report = {
        "critical_issues": [{"code": "BLOCKED", "message": "要確認", "line_indices": [0]}],
        "warnings": [{"code": "CAUTION", "message": "注意", "line_indices": []}],
    }
    report_path = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "final_validation.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

    with patch("app.api.admin_script_review._validate_episode_script") as validate:
        response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert response.json()["script"] == script
    assert response.json()["validation"] == {
        "can_approve": False,
        "results": [
            {"code": "BLOCKED", "message": "要確認", "line_indices": [0], "severity": "error"},
            {"code": "CAUTION", "message": "注意", "line_indices": [], "severity": "warning"},
        ],
        "source": "generated",
        "revision": 1,
    }
    validate.assert_not_called()


@pytest.mark.parametrize("report_contents", [None, "{invalid json"])
def test_get_script_revalidates_when_generated_final_validation_is_missing_or_corrupt(client, report_contents):
    episode_id, script = _episode_with_script()
    report_path = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "final_validation.json"
    if report_contents is not None:
        report_path.write_text(report_contents, encoding="utf-8")
    current = {"can_approve": False, "results": [{"code": "CURRENT", "severity": "error"}]}

    with patch("app.api.admin_script_review._validate_episode_script", return_value=current) as validate:
        response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert response.json()["script"] == script
    assert response.json()["validation"] == {**current, "source": "current", "revision": 1}
    validate.assert_called_once_with(episode_id, script)


@pytest.mark.parametrize(
    "finding",
    [
        {"code": "X"},
        {"code": "X", "message": "破損", "line_indices": ["0"]},
        {"code": "X", "message": 123, "line_indices": [0]},
    ],
)
def test_get_script_revalidates_when_generated_finding_schema_is_invalid(client, finding):
    episode_id, script = _episode_with_script()
    report_path = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "final_validation.json"
    report_path.write_text(
        json.dumps({"critical_issues": [finding], "warnings": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    current = {"can_approve": True, "results": []}

    with patch("app.api.admin_script_review._validate_episode_script", return_value=current) as validate:
        response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert response.json()["validation"] == {**current, "source": "current", "revision": 1}
    validate.assert_called_once_with(episode_id, script)


def test_get_script_revalidates_human_revision_even_when_generated_report_exists(client):
    from app.db.connection import get_db_connection

    episode_id, script = _episode_with_script()
    report_path = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "final_validation.json"
    report_path.write_text(json.dumps({"critical_issues": [], "warnings": []}), encoding="utf-8")
    edited_script = {**script, "title": "手編集"}
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO script_revisions(episode_id, revision, script_json, source) VALUES (?, 2, ?, 'human')",
            (episode_id, json.dumps(edited_script, ensure_ascii=False)),
        )
    current = {"can_approve": True, "results": []}

    with patch("app.api.admin_script_review._validate_episode_script", return_value=current) as validate:
        response = client.get(f"/admin/episodes/{episode_id}/script")

    assert response.status_code == 200
    assert response.json()["script"] == edited_script
    assert response.json()["validation"] == {**current, "source": "current", "revision": 2}
    validate.assert_called_once_with(episode_id, edited_script)


def test_approve_is_idempotent_and_registers_one_audio_job(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    validation = {"can_approve": True, "results": []}
    invalid = {"can_approve": False, "results": [{"code": "BAD", "message": "NG", "line_indices": [], "severity": "error"}]}
    with patch("app.api.admin_script_review._validate_episode_script", side_effect=[validation, invalid]), \
         patch("app.api.admin_script_review.dispatch_job") as dispatch:
        first = client.post(f"/admin/episodes/{episode_id}/approve")
        second = client.post(f"/admin/episodes/{episode_id}/approve", json={"force": True})

    assert first.status_code == second.status_code == 200
    assert first.json()["job_id"] == second.json()["job_id"]
    dispatch.assert_called_once()
    with get_db_connection() as conn:
        jobs = conn.execute("SELECT operation FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchall()
        status = conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"]
        audits = conn.execute("SELECT operation FROM audit_logs WHERE episode_id=?", (episode_id,)).fetchall()
    assert [row["operation"] for row in jobs] == ["synthesize"]
    assert status == "synthesizing"
    assert [row["operation"] for row in audits].count("script_approve") == 1
    assert [row["operation"] for row in audits].count("script_force_approve") == 0


def test_approve_force_rejects_episode_outside_review(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script(status="generating")
    invalid = {"can_approve": False, "results": [{"code": "BAD", "message": "NG", "line_indices": [], "severity": "error"}]}
    with patch("app.api.admin_script_review._validate_episode_script", return_value=invalid):
        response = client.post(f"/admin/episodes/{episode_id}/approve", json={"force": True})

    assert response.status_code == 409
    assert response.json()["detail"] == "Episode is not awaiting review"
    with get_db_connection() as conn:
        jobs = conn.execute("SELECT id FROM generation_jobs WHERE episode_id=? AND operation='synthesize'", (episode_id,)).fetchall()
        status = conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"]
    assert jobs == []
    assert status == "generating"


@pytest.mark.parametrize("body", [None, {"force": False}])
def test_approve_rejects_remaining_validation_errors(client, body):
    episode_id, _ = _episode_with_script()
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": False, "results": [{"code": "BAD", "message": "NG", "line_indices": [], "severity": "error"}]}):
        response = client.post(f"/admin/episodes/{episode_id}/approve", json=body) if body is not None else client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 409
    assert response.json()["detail"]["results"][0]["code"] == "BAD"


def test_approve_force_bypasses_validation_and_is_audited(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    invalid = {"can_approve": False, "results": [{"code": "BAD", "message": "NG", "line_indices": [], "severity": "error"}]}
    with patch("app.api.admin_script_review._validate_episode_script", return_value=invalid), \
         patch("app.api.admin_script_review.dispatch_job") as dispatch, \
         patch("app.api.admin_script_review._audit", wraps=__import__("app.api.admin_script_review", fromlist=["_audit"])._audit) as audit:
        response = client.post(f"/admin/episodes/{episode_id}/approve", json={"force": True})

    assert response.status_code == 200
    assert response.json()["status"] == "synthesizing"
    dispatch.assert_called_once_with(response.json()["job_id"])
    audit.assert_called_once()
    assert audit.call_args.args[1] == "script_force_approve"
    assert audit.call_args.args[4] == {"revision": 1, "force": True}
    with get_db_connection() as conn:
        jobs = conn.execute("SELECT operation FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchall()
        status = conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"]
        audits = conn.execute("SELECT operation FROM audit_logs WHERE episode_id=?", (episode_id,)).fetchall()
    assert [row["operation"] for row in jobs] == ["synthesize"]
    assert status == "synthesizing"
    assert [row["operation"] for row in audits].count("script_force_approve") == 1


def test_reject_discard_transitions_only_awaiting_review_episode(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    response = client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "discard"})
    assert response.status_code == 200
    with get_db_connection() as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"] == "discarded"
    assert client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "discard"}).status_code == 409


def test_reject_regenerate_keeps_episode_and_registers_generation_job(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET program_id='radio_news_neighbor' WHERE id=?", (episode_id,))
        owner_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (?, 'daily', ?, 'source-hash', 'source-ip', ?, ?, 'completed')",
            (owner_id, f"source-{episode_id}", episode_id, json.dumps({"news_source": "yahoo_news", "program_id": None})),
        )
    with patch("app.api.admin_script_review.dispatch_job") as dispatch:
        response = client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"})

    assert response.status_code == 200
    assert response.json()["episode_id"] == episode_id
    assert response.json()["status"] == "generating"
    dispatch.assert_called_once_with(response.json()["job_id"])
    with get_db_connection() as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"] == "generating"
        job = conn.execute("SELECT operation, episode_id, payload FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    assert (job["operation"], job["episode_id"]) == ("daily", episode_id)
    payload = json.loads(job["payload"])
    assert payload["program_id"] == "radio_news_neighbor"
    assert payload["news_source"] == "yahoo_news"
    assert payload["preserve_news_source"] is True


def test_reject_regenerate_uses_snapshot_source_for_non_daily_generation(client):
    from dataclasses import replace

    from app.db.connection import get_db_connection
    from app.programs.profiles import get_default_profile
    from app.programs.serialization import program_profile_to_definition

    episode_id, _ = _episode_with_script()
    profile = replace(
        get_default_profile(kind="radio"),
        news_source="yahoo_news",
        priority_themes=("business",),
        excluded_themes=("sports",),
        max_articles=9,
        min_importance_score=4,
        duration_preset="short",
    )
    snapshot = json.dumps(program_profile_to_definition(profile), ensure_ascii=False)
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE episodes SET program_id=?, program_snapshot=? WHERE id=?",
            (profile.id, snapshot, episode_id),
        )
        owner_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, "
            "client_ip_hash, episode_id, payload, status) "
            "VALUES (?, 'generate', ?, 'source-hash', 'source-ip', ?, ?, 'completed')",
            (owner_id, f"api-source-{episode_id}", episode_id,
             json.dumps({"news_source": "hatena_bookmark"})),
        )

    with patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(
            f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"}
        )
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute(
            "SELECT id, episode_id, payload FROM generation_jobs WHERE id=?",
            (response.json()["job_id"],),
        ).fetchone()
        payload = json.loads(job["payload"])
    assert payload["news_source"] == "yahoo_news"

    from app.batch import run_daily

    with (
        patch("app.batch.run_daily.cleanup_episodes", return_value={}),
        patch("app.batch.run_daily.run_radio_pipeline", return_value=None) as run_pipeline,
        patch("app.batch.run_daily._write_manifest"),
    ):
        run_daily.run_daily_job(dict(job))
    assert run_pipeline.call_args.kwargs["news_source"] == "yahoo_news"
    applied = run_pipeline.call_args.kwargs["program_settings"]
    assert applied.priority_themes == ("business",)
    assert applied.excluded_themes == ("sports",)
    assert applied.generation_params()["max_articles"] == 9
    assert applied.generation_params()["min_importance_score"] == 4
    assert applied.duration_preset == "short"


def test_reject_regenerate_uses_original_source_for_legacy_snapshot(client):
    from dataclasses import replace

    from app.db.connection import get_db_connection
    from app.programs.profiles import get_default_profile
    from app.programs.serialization import program_profile_to_definition

    episode_id, _ = _episode_with_script()
    profile = replace(get_default_profile(kind="radio"), news_source="yahoo_news")
    snapshot_definition = program_profile_to_definition(profile)
    snapshot_definition.pop("news_source")
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE episodes SET program_id=?, program_snapshot=? WHERE id=?",
            (profile.id, json.dumps(snapshot_definition, ensure_ascii=False), episode_id),
        )
        owner_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, "
            "client_ip_hash, episode_id, payload, status) "
            "VALUES (?, 'generate', ?, 'legacy-source-hash', 'legacy-source-ip', ?, ?, 'completed')",
            (owner_id, f"api-legacy-source-{episode_id}", episode_id,
             json.dumps({"news_source": "yahoo_news"})),
        )

    with patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(
            f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"}
        )

    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute(
            "SELECT payload FROM generation_jobs WHERE id=?",
            (response.json()["job_id"],),
        ).fetchone()
    assert json.loads(job["payload"])["news_source"] == "yahoo_news"


def test_reject_regenerate_falls_back_to_program_source_without_original_job(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET program_id='radio_tech_news' WHERE id=?", (episode_id,))
    with patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"})
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT payload FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    payload = json.loads(job["payload"])
    assert payload["program_id"] == "radio_tech_news"
    assert payload["news_source"] == "hatena_bookmark"


def test_reject_regenerate_falls_back_for_invalid_original_payload(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET program_id='radio_news_neighbor' WHERE id=?", (episode_id,))
        owner_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (?, 'daily', ?, 'source-hash', 'source-ip', ?, '{invalid', 'completed')",
            (owner_id, f"invalid-source-{episode_id}", episode_id),
        )
    with patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"})
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT payload FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    assert json.loads(job["payload"])["news_source"] == "hatena_hotentry_all"


def test_reject_regenerate_falls_back_for_unexpected_original_news_source(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET program_id='radio_news_neighbor' WHERE id=?", (episode_id,))
        owner_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (?, 'daily', ?, 'source-hash', 'source-ip', ?, ?, 'completed')",
            (owner_id, f"unexpected-source-{episode_id}", episode_id, json.dumps({"news_source": "unexpected"})),
        )
    with patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "regenerate"})
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT payload FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    payload = json.loads(job["payload"])
    assert payload["program_id"] == "radio_news_neighbor"
    assert payload["news_source"] == "hatena_hotentry_all"


def test_regeneration_runner_uses_preserved_source_with_program_snapshot(client):
    from dataclasses import replace

    from app.batch import run_daily
    from app.programs.profiles import get_default_profile

    episode_id, _ = _episode_with_script()
    job = {
        "episode_id": episode_id,
        "payload": json.dumps({
            "date": "2099-08-01", "program_id": "radio_news_neighbor",
            "news_source": "yahoo_news", "preserve_news_source": True,
        }),
    }
    profile = replace(
        get_default_profile(kind="radio"),
        news_source="yahoo_news",
        priority_themes=("business",),
        excluded_themes=("sports",),
        max_articles=9,
        min_importance_score=4,
        duration_preset="short",
    )
    with (
        patch("app.api.generate._episode_program_profile", return_value=profile),
        patch("app.batch.run_daily.cleanup_episodes", return_value={}),
        patch("app.batch.run_daily.run_radio_pipeline", return_value=None) as run_pipeline,
        patch("app.batch.run_daily._write_manifest"),
    ):
        run_daily.run_daily_job(job)
    assert run_pipeline.call_args.kwargs["news_source"] == "yahoo_news"
    assert run_pipeline.call_args.kwargs["program_profile"] is profile
    settings = run_pipeline.call_args.kwargs["program_settings"]
    assert settings.priority_themes == ("business",)
    assert settings.excluded_themes == ("sports",)
    assert settings.generation_params()["max_articles"] == 9
    assert settings.generation_params()["min_importance_score"] == 4
    assert settings.duration_preset == "short"


def test_preview_audio_enforces_episode_daily_quota(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        admin_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?",
            (next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session"),),
        ).fetchone()["admin_user_id"]
        conn.executemany(
            "INSERT INTO script_preview_rate_limits(admin_user_id, episode_id, created_at) "
            "VALUES (?, ?, datetime('now', '-2 hours'))",
            [(admin_id, episode_id)] * 30,
        )

    with patch("app.services.voicevox_client.VoicevoxClient.synthesize_line") as synthesize:
        response = client.post(f"/admin/episodes/{episode_id}/lines/0/preview-audio")

    assert response.status_code == 429
    synthesize.assert_not_called()


def test_review_notifications_are_unique_per_transition(client):
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService
    from app.services.script_review_service import move_episode_to_awaiting_review

    episode_id = EpisodeService().create_episode("2099-08-02", status="generating")
    with get_db_connection() as conn:
        admin_id = next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session")
        admin_id = conn.execute("SELECT admin_user_id FROM sessions WHERE token=?", (admin_id,)).fetchone()["admin_user_id"]
        conn.execute(
            "INSERT INTO push_subscriptions(subscription_id_hash, endpoint_hash, endpoint, p256dh, auth, admin_user_id) "
            "VALUES ('review-cycle-id', 'review-cycle-endpoint', 'https://push.example.test/review-cycle', 'key', 'auth', ?)",
            (admin_id,),
        )
    assert move_episode_to_awaiting_review(episode_id, "first review") is True
    assert move_episode_to_awaiting_review(episode_id, "recheck") is False
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET status='generating' WHERE id=?", (episode_id,))
    assert move_episode_to_awaiting_review(episode_id, "second review") is True
    with get_db_connection() as conn:
        events = conn.execute(
            "SELECT event_type FROM notification_outbox WHERE episode_id=? ORDER BY id", (episode_id,)
        ).fetchall()
        deliveries = conn.execute(
            "SELECT COUNT(*) FROM notification_deliveries d JOIN notification_outbox o ON o.id=d.outbox_id WHERE o.episode_id=?",
            (episode_id,),
        ).fetchone()[0]
        cycle = conn.execute("SELECT review_cycle FROM episodes WHERE id=?", (episode_id,)).fetchone()["review_cycle"]
    assert [row["event_type"] for row in events] == ["script_awaiting_review:1", "script_awaiting_review:2"]
    assert cycle == 2
    assert deliveries == 2


def test_legacy_push_subscription_can_be_associated_with_admin_session(client):
    import base64
    from app.db.connection import get_db_connection
    from app.api.push import _hash

    admin_session = next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session")
    client.cookies.delete("admin_session")
    keys = {
        "p256dh": base64.urlsafe_b64encode(bytes([4]) + bytes(range(1, 65))).decode().rstrip("="),
        "auth": base64.urlsafe_b64encode(bytes(range(16))).decode().rstrip("="),
    }
    registration = client.post("/push/subscriptions", json={"endpoint": "https://legacy.example.test/push", "keys": keys})
    assert registration.status_code == 200
    subscription_id = registration.json()["subscription_id"]
    with get_db_connection() as conn:
        assert conn.execute("SELECT admin_user_id FROM push_subscriptions WHERE subscription_id_hash=?", (_hash(subscription_id),)).fetchone()["admin_user_id"] is None

    # Restore the authenticated fixture cookie and bind the old opaque ID.
    client.cookies.set("admin_session", admin_session)
    associated = client.post("/push/subscriptions/associate", json={"subscription_id": subscription_id})
    assert associated.status_code == 204
    with get_db_connection() as conn:
        assert conn.execute("SELECT admin_user_id FROM push_subscriptions WHERE subscription_id_hash=?", (_hash(subscription_id),)).fetchone()["admin_user_id"] is not None


def test_preview_audio_enforces_admin_per_minute_quota(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    other_episode_id, _ = _episode_with_script()

    with get_db_connection() as conn:
        session_token = next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session")
        admin_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?", (session_token,),
        ).fetchone()["admin_user_id"]
        other_admin_id = conn.execute(
            "INSERT INTO admin_users (username, password_hash) VALUES (?, ?)",
            ("other-preview-admin", "test-hash"),
        ).lastrowid
        # 4件を別エピソードに置き、管理者上限がエピソードをまたいで数えられることを確認する。
        conn.executemany(
            "INSERT INTO script_preview_rate_limits(admin_user_id, episode_id, created_at) "
            "VALUES (?, ?, datetime('now', '-5 seconds'))",
            [(admin_id, other_episode_id)] * 4,
        )
        # 別管理者の記録は、この管理者の1分上限に含まれないことを確認する。
        conn.executemany(
            "INSERT INTO script_preview_rate_limits(admin_user_id, episode_id, created_at) "
            "VALUES (?, ?, datetime('now', '-5 seconds'))",
            [(other_admin_id, episode_id)] * 24,
        )

    def write_fake_audio(self, text, speaker, output_path, **kwargs):
        Path(output_path).write_bytes(b"RIFF-preview")
        return True

    with (
        patch("app.services.voicevox_client.VoicevoxClient.synthesize_line", autospec=True) as voicevox_synthesize,
        patch("app.services.fishs2pro_client.FishS2ProClient.synthesize_line", autospec=True) as fish_synthesize,
        patch("app.services.drama3_client.Drama3Client.synthesize_line", autospec=True) as drama3_synthesize,
    ):
        voicevox_synthesize.side_effect = write_fake_audio
        fish_synthesize.side_effect = write_fake_audio
        drama3_synthesize.side_effect = write_fake_audio
        allowed = client.post(f"/admin/episodes/{episode_id}/lines/0/preview-audio")
        limited = client.post(f"/admin/episodes/{episode_id}/lines/0/preview-audio")

    assert allowed.status_code == 200
    assert limited.status_code == 429
    assert voicevox_synthesize.call_count + fish_synthesize.call_count + drama3_synthesize.call_count == 1


def test_preview_audio_ignores_admin_entries_older_than_one_minute(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        session_token = next(cookie.value for cookie in client.cookies.jar if cookie.name == "admin_session")
        admin_id = conn.execute(
            "SELECT admin_user_id FROM sessions WHERE token=?", (session_token,),
        ).fetchone()["admin_user_id"]
        conn.executemany(
            "INSERT INTO script_preview_rate_limits(admin_user_id, episode_id, created_at) "
            "VALUES (?, ?, datetime('now', '-61 seconds'))",
            [(admin_id, episode_id)] * 5,
        )

    def write_fake_audio(self, text, speaker, output_path, **kwargs):
        Path(output_path).write_bytes(b"RIFF-preview")
        return True

    with patch("app.services.drama3_client.Drama3Client.synthesize_line", write_fake_audio):
        response = client.post(f"/admin/episodes/{episode_id}/lines/0/preview-audio")

    assert response.status_code == 200


def test_script_revision_migration_keeps_existing_episode_states():
    from app.db.migration import migrate_script_revisions

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE episodes(id INTEGER PRIMARY KEY, status TEXT NOT NULL)")
    conn.executemany("INSERT INTO episodes(id, status) VALUES (?, ?)", [(1, "generating"), (2, "failed")])

    assert migrate_script_revisions(conn) is True
    rows = conn.execute("SELECT id, status, review_mode, review_cycle FROM episodes ORDER BY id").fetchall()
    assert [(row["status"], row["review_mode"], row["review_cycle"]) for row in rows] == [
        ("generating", "on_failure", 0),
        ("failed", "on_failure", 0),
    ]
    conn.close()


INVALID_VALIDATION = {"can_approve": False, "results": [{"code": "BAD", "message": "NG", "line_indices": [], "severity": "error"}]}


def test_bearer_api_key_can_validate_approve_force_approve_and_reject(client):
    from app.db.connection import get_db_connection

    client.cookies.clear()
    episode_id, _ = _episode_with_script()
    with patch("app.api.admin_script_review._validate_episode_script", return_value=INVALID_VALIDATION), \
         patch("app.api.admin_script_review.dispatch_job") as dispatch:
        validated = client.post(f"/admin/episodes/{episode_id}/validate")
        blocked = client.post(f"/admin/episodes/{episode_id}/approve")
        forced = client.post(f"/admin/episodes/{episode_id}/approve", json={"force": True})

    assert validated.status_code == 200
    assert validated.json()["can_approve"] is False
    assert blocked.status_code == 409
    assert forced.status_code == 200
    assert forced.json()["status"] == "synthesizing"
    dispatch.assert_called_once_with(forced.json()["job_id"])
    with get_db_connection() as conn:
        jobs = conn.execute("SELECT operation, owner_user_id FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchall()
        status = conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()["status"]
        audits = conn.execute("SELECT operation, actor_user_id FROM audit_logs WHERE episode_id=?", (episode_id,)).fetchall()
    assert [(row["operation"], row["owner_user_id"]) for row in jobs] == [("synthesize", -1)]
    assert status == "synthesizing"
    assert ("script_validate", -1) in [(row["operation"], row["actor_user_id"]) for row in audits]
    assert ("script_force_approve", -1) in [(row["operation"], row["actor_user_id"]) for row in audits]

    discard_episode_id, _ = _episode_with_script()
    discarded = client.post(f"/admin/episodes/{discard_episode_id}/reject", json={"action": "discard"})
    assert discarded.status_code == 200
    assert discarded.json()["status"] == "discarded"

    regenerate_episode_id, _ = _episode_with_script()
    with patch("app.api.admin_script_review.dispatch_job"):
        regenerated = client.post(f"/admin/episodes/{regenerate_episode_id}/reject", json={"action": "regenerate"})
    assert regenerated.status_code == 200
    assert regenerated.json()["status"] == "generating"
    with get_db_connection() as conn:
        actors = conn.execute(
            "SELECT operation, actor_user_id FROM audit_logs WHERE episode_id IN (?, ?) AND operation IN ('script_discard', 'script_regenerate')",
            (discard_episode_id, regenerate_episode_id),
        ).fetchall()
    assert sorted((row["operation"], row["actor_user_id"]) for row in actors) == [("script_discard", -1), ("script_regenerate", -1)]


def test_session_cookie_still_validates_approves_and_rejects_with_real_actor(client):
    from app.db.connection import get_db_connection

    client.headers.pop("Authorization", None)
    episode_id, _ = _episode_with_script()
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        validated = client.post(f"/admin/episodes/{episode_id}/validate")
        approved = client.post(f"/admin/episodes/{episode_id}/approve")
    discarded = client.post(f"/admin/episodes/{_episode_with_script()[0]}/reject", json={"action": "discard"})

    assert validated.status_code == approved.status_code == discarded.status_code == 200
    with get_db_connection() as conn:
        owner_id = conn.execute("SELECT id FROM admin_users WHERE username='fixture-owner'").fetchone()["id"]
        actors = conn.execute(
            "SELECT operation, actor_user_id FROM audit_logs WHERE operation IN ('script_validate', 'script_approve', 'script_discard')"
        ).fetchall()
    assert sorted(row["operation"] for row in actors) == ["script_approve", "script_discard", "script_validate"]
    assert {row["actor_user_id"] for row in actors} == {owner_id}


@pytest.mark.parametrize("authorization", ["Bearer wrong-key", "Bearer "])
def test_invalid_bearer_is_rejected_for_script_review_actions(client, authorization):
    client.cookies.clear()
    episode_id, _ = _episode_with_script()
    headers = {"Authorization": authorization}

    assert client.post(f"/admin/episodes/{episode_id}/validate", headers=headers).status_code == 401
    assert client.post(f"/admin/episodes/{episode_id}/approve", json={"force": True}, headers=headers).status_code == 401
    assert client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "discard"}, headers=headers).status_code == 401


def test_bearer_is_rejected_when_api_key_is_unset(client, monkeypatch):
    from app import config as cfg_mod

    monkeypatch.setenv("API_KEY", "")
    cfg_mod.get_settings.cache_clear()
    client.cookies.clear()
    episode_id, _ = _episode_with_script()

    assert client.post(f"/admin/episodes/{episode_id}/validate").status_code == 401
    assert client.post(f"/admin/episodes/{episode_id}/approve").status_code == 401
    assert client.post(f"/admin/episodes/{episode_id}/reject", json={"action": "discard"}).status_code == 401


def test_bearer_remains_rejected_for_out_of_scope_script_operations(client):
    client.cookies.clear()
    episode_id, script = _episode_with_script()

    assert client.get(f"/admin/episodes/{episode_id}/script").status_code == 401
    assert client.put(f"/admin/episodes/{episode_id}/script", json={"revision": 1, "script": script}).status_code == 401
    assert client.get(f"/admin/episodes/{episode_id}/script/revisions").status_code == 401
    assert client.post(f"/admin/episodes/{episode_id}/lines/0/preview-audio").status_code == 401


def test_bearer_approved_synthesize_job_is_processed_by_existing_worker(client, monkeypatch):
    from app.api import generate as generate_api
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 200
    job_id = response.json()["job_id"]

    synthesized = []
    finalized = []
    monkeypatch.setattr(generate_api, "_stream_synthesize", lambda ep_id, _body, **_kw: synthesized.append(ep_id) or iter(()))
    monkeypatch.setattr(generate_api, "_finalize_synthesis_job", lambda jid, ep_id, **_kwargs: finalized.append((jid, ep_id)))
    with get_db_connection() as conn:
        job = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()

    generate_api.execute_queued_job(job, dispatch=False)

    assert job["owner_user_id"] == -1
    assert synthesized == [episode_id]
    assert finalized == [(job_id, episode_id)]
    with get_db_connection() as conn:
        approved = conn.execute(
            "SELECT owner_user_id, actor_user_id, result FROM audit_logs WHERE episode_id=? AND operation='script_approve'",
            (episode_id,),
        ).fetchall()
    assert [(row["owner_user_id"], row["actor_user_id"]) for row in approved] == [(-1, -1)]


def _approve_and_run_synthesize(client, snapshot):
    """承認APIでジョブを投入し、実際の_stream_synthesizeで合成呼び出し引数を得る。"""
    from app.api import generate as generate_api
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET program_snapshot=? WHERE id=?", (snapshot, episode_id))
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()

    with patch.object(generate_api, "DEFAULT_EPISODES_DIR", str(Path(__import__("os").environ["EPISODES_DIR"]))), \
         patch.object(generate_api, "synthesize_episode", return_value=1) as synthesize, \
         patch.object(generate_api, "build_episode", return_value={"audio_path": "episode.mp3"}), \
         patch.object(generate_api, "_finalize_synthesis_job"):
        generate_api.execute_queued_job(job, dispatch=False)
    return synthesize.call_args.kwargs


def test_approved_synthesize_job_uses_program_snapshot_cast_voices(client):
    from dataclasses import replace

    from app.programs.profiles import RADIO_TWO_PERSON
    from app.programs.serialization import program_profile_to_definition

    profile = replace(RADIO_TWO_PERSON, cast=(
        replace(RADIO_TWO_PERSON.cast[0], voice_fishs2pro="cast-male"),
        replace(RADIO_TWO_PERSON.cast[1], voice_fishs2pro="akimoto_yuri"),
    ))
    kwargs = _approve_and_run_synthesize(client, json.dumps(program_profile_to_definition(profile)))

    assert kwargs["speaker_overrides"] == {"male": "cast-male", "female": "akimoto_yuri"}
    assert kwargs["speaker_female"] == "akimoto_yuri"


@pytest.mark.parametrize("snapshot", [None, "[1]", "{}", "not-json", '"text"', "null"])
def test_approved_synthesize_job_falls_back_to_global_voices_for_missing_or_invalid_snapshot(client, snapshot):
    from app.services.settings_service import resolve_tts_speakers

    kwargs = _approve_and_run_synthesize(client, snapshot)

    assert not kwargs["speaker_overrides"]
    assert (kwargs["speaker_male"], kwargs["speaker_female"]) == resolve_tts_speakers(kwargs["tts_engine"])


def _synthesize_approved(client, episode_id, categories, *, source_job=True):
    from app.api import generate as generate_api
    from app.db.connection import get_db_connection

    if source_job:  # 元の生成ジョブが残っている通常ケース（無い場合は source_job=False）
        with get_db_connection() as conn:
            if not conn.execute("SELECT 1 FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchone():
                conn.execute(
                    "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
                    "VALUES (-1, 'generate', ?, 'h', 'ip', ?, ?, 'completed')",
                    (f"k-default-{episode_id}", episode_id, json.dumps({"content_provider": "codex"})),
                )

    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    with patch.object(generate_api, "DEFAULT_EPISODES_DIR", str(Path(__import__("os").environ["EPISODES_DIR"]))), \
         patch("app.services.episode_category_service.select_episode_categories", side_effect=categories) as select, \
         patch.object(generate_api, "synthesize_episode", return_value=1), \
         patch.object(generate_api, "build_episode", return_value={"audio_path": "episode.mp3"}), \
         patch.object(generate_api, "_finalize_synthesis_job"):
        generate_api.execute_queued_job(job, dispatch=False)
    return select


def _saved_categories(episode_id):
    from app.services.episode_service import EpisodeService
    return json.loads(EpisodeService().get_episode(episode_id)["categories"])


def test_approved_synthesis_persists_categories(client):
    episode_id, _ = _episode_with_script()
    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"])
    assert _saved_categories(episode_id) == ["テック・IT"]
    assert select.call_args.kwargs["episode_id"] == episode_id


def test_approved_synthesis_continues_and_keeps_categories_when_selection_fails(client):
    from app.services.episode_service import EpisodeService

    episode_id, _ = _episode_with_script()
    EpisodeService().update_episode_categories(episode_id, ["国際"])
    _synthesize_approved(client, episode_id, RuntimeError("llm down"))
    assert _saved_categories(episode_id) == ["国際"]
    assert EpisodeService().get_episode(episode_id)["audio_path"] == "episode.mp3"

    other_id, _ = _episode_with_script()
    _synthesize_approved(client, other_id, lambda *a, **k: [])  # 空結果は保存しない
    assert _saved_categories(other_id) == []


@pytest.mark.parametrize("mode", ["always", "validation_blocked"])
def test_review_route_pipeline_then_approval_saves_categories(client, tmp_path, mode):
    """レビュー待ちで中断する2経路（review_mode=always / can_synthesize=False）から承認後に完成するとcategoriesが保存される。"""
    from app.batch import radio_pipeline
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService

    service = EpisodeService()
    episode_id, _ = service.create_radio_episode("2099-09-01")
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE episodes SET review_mode=? WHERE id=?",
            ("always" if mode == "always" else "on_failure", episode_id),
        )

    def write_script(path, **kwargs):
        p = Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "script.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"lines": [{"article_id": None, "text": "本文"}]}), encoding="utf-8")
        return 1

    blocked = {"can_synthesize": False, "warnings": [], "errors": [{"message": "x"}]}
    with patch.object(radio_pipeline, "import_articles_by_source", return_value=(1, 0)), \
         patch.object(radio_pipeline, "summarize_articles", return_value=1), \
         patch.object(radio_pipeline, "generate_script", side_effect=write_script), \
         patch.object(radio_pipeline, "review_script", return_value={"revised": False, "review_count": 0}), \
         patch.object(radio_pipeline, "should_run_final_validation", return_value=mode != "always"), \
         patch.object(radio_pipeline, "validate_final_script_file", return_value=blocked if mode != "always" else {"can_synthesize": True, "warnings": []}), \
         patch.object(radio_pipeline, "human_review_message", return_value="要確認"), \
         patch.object(radio_pipeline, "notify_review_needed"), \
         patch.object(radio_pipeline, "select_episode_categories", return_value=[]):
        result = radio_pipeline.run_radio_pipeline(
            episode_id, episode_date="2099-09-01", tts_engine="fishs2pro",
            default_episodes_dir=str(Path(__import__("os").environ["EPISODES_DIR"])),
        )
    assert result == radio_pipeline.PipelineResult.REVIEW_REQUIRED
    # レビュー待ちに入る時点で、生成時のTTSエンジンがエピソード側へ保存される。
    saved = json.loads((Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / radio_pipeline.CONTENT_LLM_SELECTION_FILE).read_text(encoding="utf-8"))
    assert saved["tts_engine"] == "fishs2pro"
    assert service.get_episode(episode_id)["status"] == "awaiting_review"
    assert _saved_categories(episode_id) == []

    _synthesize_approved(client, episode_id, lambda *a, **k: ["AI・先端技術"])
    assert _saved_categories(episode_id) == ["AI・先端技術"]


def test_manual_resynthesis_does_not_touch_categories(client):
    from app.api import generate as generate_api
    from app.services.episode_service import EpisodeService

    episode_id, _ = _episode_with_script(status="completed")
    EpisodeService().update_episode_categories(episode_id, ["社会・暮らし"])
    with patch.object(generate_api, "DEFAULT_EPISODES_DIR", str(Path(__import__("os").environ["EPISODES_DIR"]))), \
         patch("app.services.episode_category_service.select_episode_categories") as select, \
         patch.object(generate_api, "synthesize_episode", return_value=1), \
         patch.object(generate_api, "build_episode", return_value={"audio_path": "episode.mp3"}):
        list(generate_api._stream_synthesize(episode_id, generate_api.SynthesizeRequest()))
    select.assert_not_called()
    assert _saved_categories(episode_id) == ["社会・暮らし"]


def test_approval_carries_original_content_llm_to_category_selection(client):
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (-1, 'generate', 'k-orig', 'h', 'ip', ?, ?, 'completed')",
            (episode_id, json.dumps({"content_provider": "lm_studio", "content_model": "local-model"})),
        )
    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"])
    assert select.call_args.kwargs["llm_provider"] == "lm_studio"
    assert select.call_args.kwargs["llm_model"] == "local-model"


def test_approval_without_any_stored_llm_skips_category_selection_but_synthesizes(client):
    from app.services.episode_service import EpisodeService

    episode_id, _ = _episode_with_script()
    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"], source_job=False)
    select.assert_not_called()  # 既定の外部LLMへ台本を送らない
    assert _saved_categories(episode_id) == []
    assert EpisodeService().get_episode(episode_id)["audio_path"] == "episode.mp3"


def test_selection_file_write_failure_and_missing_job_skips_category_selection(client):
    """設定ファイル書込失敗と元ジョブ不在が重なっても、別プロバイダーへ台本を送らない。"""
    import os
    from types import SimpleNamespace
    from app.batch import radio_pipeline
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService

    service = EpisodeService()
    episode_id, _ = service.create_radio_episode("2099-10-02")
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET review_mode='always' WHERE id=?", (episode_id,))

    def write_script(path, **kwargs):
        p = Path(os.environ["EPISODES_DIR"]) / str(episode_id) / "script.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"lines": [{"article_id": None, "text": "本文"}]}), encoding="utf-8")
        return 1

    real_open = open

    def failing_open(file, *a, **k):
        if str(file).endswith(radio_pipeline.CONTENT_LLM_SELECTION_FILE):
            raise OSError("disk full")
        return real_open(file, *a, **k)

    with patch.object(radio_pipeline, "import_articles_by_source", return_value=(1, 0)), \
         patch.object(radio_pipeline, "summarize_articles", return_value=1), \
         patch.object(radio_pipeline, "generate_script", side_effect=write_script), \
         patch.object(radio_pipeline, "review_script", return_value={"revised": False, "review_count": 0}), \
         patch.object(radio_pipeline, "notify_review_needed"), \
         patch("builtins.open", side_effect=failing_open), \
         patch("app.services.llm_provider.validate_provider_model",
               side_effect=lambda provider, model: SimpleNamespace(name=provider or "codex", model=model or "m")):
        result = radio_pipeline.run_radio_pipeline(
            episode_id, episode_date="2099-10-02",
            default_episodes_dir=os.environ["EPISODES_DIR"],
            content_provider="lm_studio", content_model="local-model",
        )
    assert result == radio_pipeline.PipelineResult.REVIEW_REQUIRED
    assert not (Path(os.environ["EPISODES_DIR"]) / str(episode_id) / radio_pipeline.CONTENT_LLM_SELECTION_FILE).exists()
    with get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchone()[0] == 0

    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"], source_job=False)
    select.assert_not_called()
    assert EpisodeService().get_episode(episode_id)["audio_path"] == "episode.mp3"


def test_pipeline_persists_content_llm_and_approval_uses_it_after_job_deleted(client, tmp_path):
    """レビュー待ち中に元の生成ジョブが削除されても、承認後は元の content LLM で選定する。"""
    import os
    from types import SimpleNamespace
    from app.batch import radio_pipeline
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService

    service = EpisodeService()
    episode_id, _ = service.create_radio_episode("2099-10-01")
    with get_db_connection() as conn:
        conn.execute("UPDATE episodes SET review_mode='always' WHERE id=?", (episode_id,))

    def write_script(path, **kwargs):
        p = Path(os.environ["EPISODES_DIR"]) / str(episode_id) / "script.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"lines": [{"article_id": None, "text": "本文"}]}), encoding="utf-8")
        return 1

    with patch.object(radio_pipeline, "import_articles_by_source", return_value=(1, 0)), \
         patch.object(radio_pipeline, "summarize_articles", return_value=1), \
         patch.object(radio_pipeline, "generate_script", side_effect=write_script), \
         patch.object(radio_pipeline, "review_script", return_value={"revised": False, "review_count": 0}), \
         patch.object(radio_pipeline, "notify_review_needed"), \
         patch("app.services.llm_provider.validate_provider_model",
               side_effect=lambda provider, model: SimpleNamespace(name=provider or "codex", model=model or "m")), \
         patch.object(radio_pipeline, "select_episode_categories", return_value=[]):
        result = radio_pipeline.run_radio_pipeline(
            episode_id, episode_date="2099-10-01",
            default_episodes_dir=os.environ["EPISODES_DIR"],
            content_provider="lm_studio", content_model="local-model",
        )
    assert result == radio_pipeline.PipelineResult.REVIEW_REQUIRED
    # 元の生成ジョブは存在しない（期限削除後）状態で承認する
    with get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchone()[0] == 0

    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"])
    assert select.call_args.kwargs["llm_provider"] == "lm_studio"
    assert select.call_args.kwargs["llm_model"] == "local-model"


@pytest.mark.parametrize("payload", ["{}", "[]", '"text"', "not-json", "null", '{"content_model": "m"}'])
def test_remaining_job_without_recorded_provider_skips_category_selection(client, payload):
    """元ジョブが残っていても provider が記録されていなければ、既定値で代用せず選定しない。"""
    from app.db.connection import get_db_connection
    from app.services.episode_service import EpisodeService

    episode_id, _ = _episode_with_script()
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (-1, 'generate', 'k-empty', 'h', 'ip', ?, ?, 'completed')",
            (episode_id, payload),
        )
    select = _synthesize_approved(client, episode_id, lambda *a, **k: ["テック・IT"])
    select.assert_not_called()
    assert _saved_categories(episode_id) == []
    assert EpisodeService().get_episode(episode_id)["audio_path"] == "episode.mp3"


@pytest.mark.parametrize(
    "recorded, expected",
    [
        ("fishs2pro", "fishs2pro"),
        ("drama3", "drama3"),
        (None, "drama3"),        # エンジン未記録の既存回は既定値
        ("voicevox", "drama3"),  # 無効エンジンは既定値
    ],
)
def test_approved_synthesis_keeps_original_tts_engine(client, recorded, expected):
    """承認後の合成ジョブが元の生成で選んだTTSエンジンを引き継ぐ。"""
    from app.api import generate as generate_api
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    source = {"content_provider": "codex"}
    if recorded is not None:
        source["tts_engine"] = recorded
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO generation_jobs(owner_user_id, operation, idempotency_key, input_hash, client_ip_hash, episode_id, payload, status) "
            "VALUES (-1, 'generate', ?, 'h', 'ip', ?, ?, 'completed')",
            (f"k-engine-{episode_id}", episode_id, json.dumps(source)),
        )
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()

    with patch.object(generate_api, "DEFAULT_EPISODES_DIR", str(Path(__import__("os").environ["EPISODES_DIR"]))), \
         patch("app.services.episode_category_service.select_episode_categories", return_value=[]), \
         patch.object(generate_api, "synthesize_episode", return_value=1) as synthesize, \
         patch.object(generate_api, "build_episode", return_value={"audio_path": "episode.mp3"}), \
         patch.object(generate_api, "_finalize_synthesis_job"):
        generate_api.execute_queued_job(job, dispatch=False)
    assert synthesize.call_args.kwargs["tts_engine"] == expected


@pytest.mark.parametrize("engine", ["fishs2pro", "drama3"])
def test_approved_synthesis_keeps_tts_engine_after_source_job_expired(client, engine):
    """元の生成ジョブが期限削除された後でも、エピソード側に保存した明示エンジンで合成する。"""
    from app.api import generate as generate_api
    from app.db.connection import get_db_connection

    episode_id, _ = _episode_with_script()
    (Path(__import__("os").environ["EPISODES_DIR"]) / str(episode_id) / "content_llm.json").write_text(
        json.dumps({"provider": "codex", "model": None, "tts_engine": engine}), encoding="utf-8",
    )
    with get_db_connection() as conn:  # 元の生成ジョブは存在しない（期限削除済み）
        assert conn.execute("SELECT 1 FROM generation_jobs WHERE episode_id=?", (episode_id,)).fetchone() is None
    with patch("app.api.admin_script_review._validate_episode_script", return_value={"can_approve": True, "results": []}), \
         patch("app.api.admin_script_review.dispatch_job"):
        response = client.post(f"/admin/episodes/{episode_id}/approve")
    assert response.status_code == 200
    with get_db_connection() as conn:
        job = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (response.json()["job_id"],)).fetchone()
    assert json.loads(job["payload"])["tts_engine"] == engine

    with patch.object(generate_api, "DEFAULT_EPISODES_DIR", str(Path(__import__("os").environ["EPISODES_DIR"]))), \
         patch("app.services.episode_category_service.select_episode_categories", return_value=[]), \
         patch.object(generate_api, "synthesize_episode", return_value=1) as synthesize, \
         patch.object(generate_api, "build_episode", return_value={"audio_path": "episode.mp3"}), \
         patch.object(generate_api, "_finalize_synthesis_job"):
        generate_api.execute_queued_job(job, dispatch=False)
    assert synthesize.call_args.kwargs["tts_engine"] == engine
