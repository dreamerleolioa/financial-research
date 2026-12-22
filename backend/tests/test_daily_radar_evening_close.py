import os
from pathlib import Path
import runpy
import sys

import pytest
import yaml


DAY = "2026-12-11"


def _assert_no_discord(job):
    for value in ("DISCORD_WEBHOOK_URL", "DISCORD_SENTINEL_WEBHOOK_URL", "notify-discord", "notify-early-discord"):
        assert value not in str(job)


def test_evening_chain_publishes_without_discord():
    workflow = Path(__file__).parents[2] / ".github/workflows/daily-radar.yml"
    jobs = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)["jobs"]
    evening = jobs["evening-close-and-publish"]
    assert evening["needs"] == ["resolve-run-context", "refresh-full-margin"]
    assert evening["if"] == "github.event.schedule == '30 13 * * 1-5'"
    _assert_no_discord(evening)
    stages = [s for s in evening["steps"] if "daily_radar_close.py" in s.get("run", "")]
    assert [s["run"].split()[-1] for s in stages] == [
        "refresh-ohlcv", "refresh-managed-raw-data", "refresh-market-context", "run-scoring",
    ]
    assert [s.get("continue-on-error", "false") for s in stages] == ["false", "true", "false", "false"]
    after_scoring = evening["steps"][evening["steps"].index(stages[-1]) + 1:]
    assert any("--scope publication" in s.get("run", "") and s["if"] == "always()" for s in after_scoring)


@pytest.mark.parametrize("name", ["run-scoring", "repair-avwap-and-rescore", "durable-radar"])
def test_publication_notifications_only_on_final_repair_or_manual_dispatch(name):
    workflow = Path(__file__).parents[2] / ".github/workflows/daily-radar.yml"
    job = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)["jobs"][name]
    steps = job["steps"]
    notification, = [s for s in steps if "DISCORD_WEBHOOK_URL" in s.get("env", {})]
    assert [s for s in steps if "notify-discord" in s.get("run", "")] == [notification]
    assert notification["continue-on-error"] == "true"
    assert notification["run"].endswith("daily_radar_close.py notify-discord")
    for key in ("DISCORD_WEBHOOK_URL", "DISCORD_SENTINEL_WEBHOOK_URL"):
        assert f"secrets.{key}" in notification["env"][key]
    assert "needs.resolve-run-context.outputs.run_date" in notification["env"]["RADAR_CLOSE_DATE"]
    before = steps[:steps.index(notification)]
    condition = notification["if"]
    if name == "durable-radar":
        runner, = [s["run"] for s in before if "run_daily_radar_jobs.py" in s.get("run", "")]
        assert "--require-lanes publication" in runner
        for schedule in ("30 13 * * 1-5", "30 16 * * 1-5", "0 23 * * 1-5"):
            assert schedule in runner
        assert "30 13 * * 1-5" not in condition
        assert "30 16 * * 1-5" not in condition
        assert condition == (
            "success() && (github.event.schedule == '0 23 * * 1-5' || "
            "inputs.step == 'run-scoring' || inputs.step == 'repair-avwap-and-rescore')"
        )
    else:
        assert any("--scope publication" in s.get("run", "") for s in before)
        assert f"github.event_name == 'workflow_dispatch' && inputs.step == '{name}'" in job["if"]
        if name == "run-scoring":
            assert "github.event.schedule == '30 16 * * 1-5'" in job["if"]
            assert condition == "success() && github.event_name == 'workflow_dispatch' && inputs.step == 'run-scoring'"
        else:
            assert "github.event.schedule == '0 23 * * 1-5'" in job["if"]
            assert condition == "always() && steps.repair.outputs.scoring_repair_notifiable == 'true'"


@pytest.mark.parametrize("reason", ["no_published_run", "delivery_in_progress", "webhook_not_configured"])
def test_notification_skips_are_not_publication_failures(monkeypatch, reason):
    import daily_radar_close as close

    monkeypatch.setattr(close, "post", lambda *_: {"status": "skipped", "reason": reason})
    assert close.run("https://example.test", "key", DAY, "notify-discord") == 0


@pytest.mark.parametrize("stage", ["refresh-ohlcv", "refresh-managed-raw-data", "refresh-market-context", "run-scoring"])
def test_close_steps_verify_date_and_completeness_without_logging_symbols(monkeypatch, capsys, stage):
    import daily_radar_close as close

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "must-not-leak")
    result = {"market": "TW", "step": stage, "status": "completed", "run_date": DAY,
              "missing_symbols": [], "errors": [], "missing_record_count": 0, "error_codes": [], "run_id": 7}

    def post(endpoint, token, payload, timeout):
        assert endpoint == "https://example.test/internal/daily-radar/" + stage
        assert token == "key" and payload == {"market": "TW", "run_date": DAY}
        return result

    monkeypatch.setattr(close, "post", post)
    assert close.run("https://example.test/", "key", DAY, stage) == 0
    result["run_date"] = "2026-12-12"
    assert close.run("https://example.test/", "key", DAY, stage) == 1
    result.update(run_date=DAY, missing_symbols=["PRIVATE.TW"], missing_record_count=1, run_id=None,
                  errors=[{"symbol": "PRIVATE.TW"}], error_codes=["PRIVATE.TW"])
    assert close.run("https://example.test/", "key", DAY, stage) == 1
    assert "PRIVATE.TW" not in capsys.readouterr().out


def test_actions_only_forwards_secret_to_notify_and_sanitizes_failures(monkeypatch, capsys):
    import daily_radar_close as close

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "private-token")
    def post(endpoint, token, payload, timeout):
        assert endpoint.endswith("/internal/daily-radar/notify-discord")
        assert payload == {"market": "TW", "run_date": DAY, "webhook_url": os.environ["DISCORD_WEBHOOK_URL"]}
        raise TimeoutError("private-token")

    monkeypatch.setattr(close, "post", post)
    assert close.run("https://example.test", "key", DAY, "notify-discord") == 1
    assert "private-token" not in capsys.readouterr().out


def test_evening_workflow_cli_preserves_date_after_optional_managed_failure(monkeypatch, capsys):
    import daily_radar_http

    root = Path(__file__).parents[2]
    workflow = yaml.load((root / ".github/workflows/daily-radar.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["evening-close-and-publish"]["steps"]
    calls = []

    def post(endpoint, token, payload, timeout):
        stage = endpoint.rsplit("/", 1)[-1]
        calls.append(stage)
        assert payload == {"market": "TW", "run_date": DAY}
        if stage == "refresh-managed-raw-data":
            raise TimeoutError("PRIVATE.TW")
        return payload | {"step": stage, "status": "completed", "run_id": 123, "errors": [], "missing_symbols": []}

    monkeypatch.setattr(daily_radar_http, "post", post)
    monkeypatch.setenv("ZEABUR_BACKEND_URL", "https://example.test")
    monkeypatch.setenv("DAILY_RADAR_INTERNAL_TOKEN", "test")
    monkeypatch.setenv("RADAR_CLOSE_DATE", DAY)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    for step in steps:
        if "daily_radar_close.py" not in step.get("run", ""):
            continue
        argv = step["run"].split()[1:]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(str(root / argv[0]), run_name="__main__")
        if exit_info.value.code:
            assert step["continue-on-error"] == "true" and calls[-1] == "refresh-managed-raw-data"
    assert calls == ["refresh-ohlcv", "refresh-managed-raw-data", "refresh-market-context", "run-scoring"]
    assert "PRIVATE.TW" not in capsys.readouterr().out


def test_early_flash_waits_for_archive_jobs_and_refreshes_announcements_once():
    path = Path(__file__).parents[2] / ".github/workflows/daily-radar.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    options = workflow["on"]["workflow_dispatch"]["inputs"]["step"]["options"]
    for step in ("refresh-market-events", "run-early-flash"):
        assert step in options
        assert f"inputs.step != '{step}'" in jobs["durable-radar"]["if"]
    assert "github.event.schedule != '45 8 * * 1-5'" in jobs["durable-radar"]["if"]
    early = jobs["early-radar-flash"]
    assert early["needs"] == ["resolve-run-context", "refresh-market-bars", "durable-radar"]
    assert "always()" in early["if"]
    assert "needs.resolve-run-context.result == 'success'" in early["if"]
    assert "needs.resolve-run-context.outputs.market_open != 'false'" in early["if"]
    assert "DAILY_RADAR_RELIABILITY_ENABLED" not in early["if"]
    for trigger in ("45 8 * * 1-5", "45 9 * * 1-5", "run-early-flash"):
        assert trigger in early["if"]
    steps = [s for s in early["steps"] if "daily_radar_close.py" in s.get("run", "")]
    assert [s["run"].split("daily_radar_close.py ")[1].split()[0] for s in steps] == [
        "refresh-market-events", "refresh-institutional-flows", "refresh-market-bars",
        "run-early-flash",
    ]
    for step in steps[:3]:
        assert "45 8 * * 1-5" in step["if"] and "run-early-flash" in step["if"]
        assert step["continue-on-error"] == "true"
    assert "github.event.schedule == '45 9 * * 1-5' && '--wait-for-archives'" in steps[-1]["run"]
    _assert_no_discord(early)
    events = jobs["refresh-market-events"]
    assert "45 8 * * 1-5" not in events["if"]
    for trigger in ("30 13 * * 1-5", "refresh-market-events"):
        assert trigger in events["if"]
    assert "github.event_name == 'schedule'" in events["steps"][-1]["continue-on-error"]
    for job in ("refresh-full-margin", "durable-radar"):
        assert "refresh-market-events" in jobs[job]["needs"]


@pytest.mark.parametrize("status", ["waiting_official_archive", "market_closed", "completed"])
def test_flash_only_signals_completed_for_notify_after_date_check(monkeypatch, tmp_path, capsys, status):
    import daily_radar_close as close

    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    result = {"status": status, "market": "TW", "run_date": DAY, "candidate_count": 0,
              "missing_archives": ["private-token"] if status == "waiting_official_archive" else []}
    monkeypatch.setattr(close, "post", lambda *_: result)
    assert close.run("https://example.test", "key", DAY, "run-early-flash") == 0
    assert output.read_text().strip() == f"status={status}"
    result.update(run_date="2026-12-12")
    assert close.run("https://example.test", "key", DAY, "run-early-flash") == 1
    assert output.read_text().strip() == f"status={status}"
    assert "private-token" not in capsys.readouterr().out


def test_delayed_archive_retry_and_early_notification_are_sanitized(monkeypatch, tmp_path, capsys):
    import daily_radar_close as close

    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "early-private")
    monkeypatch.setenv("DISCORD_SENTINEL_WEBHOOK_URL", "other-private")
    slept = []
    monkeypatch.setattr(close.time, "sleep", slept.append)
    requests = []
    response = {"status": "partial", "run_date": DAY, "errors": ["private-error"]}

    def post(endpoint, token, payload, timeout):
        step = endpoint.rsplit("/", 1)[-1]
        requests.append(step)
        assert token == "private-key"
        expected = {"run_date": DAY, "market": "TW"}
        if step == "notify-early-discord":
            expected["webhook_url"] = "early-private"
        assert payload == expected
        if step == "refresh-institutional-flows":
            raise TimeoutError("private-error")
        if step == "run-early-flash":
            return expected | {"status": "completed" if slept else "waiting_official_archive",
                               "candidate_count": 3 if slept else 0, "missing_archives": [] if slept else ["TW"]}
        return response

    monkeypatch.setattr(close, "post", post)
    args = ("https://example.test", "private-key", DAY)
    assert close.run(*args, "refresh-market-events") == 1
    response.update(status="completed", errors=[])
    assert close.run(*args, "refresh-market-events") == 0
    assert close.run(*args, "refresh-institutional-flows") == 1
    response.update(start_date=DAY, end_date=DAY, market="TW")
    assert close.run(*args, "refresh-market-bars") == 0
    assert close.run(*args, "run-early-flash", wait_for_archives=True) == 0
    assert len(slept) == 1 and requests.count("run-early-flash") == 2
    for reason in ("formal_run_already_published", "no_early_flash"):
        response.update(status="skipped", reason=reason)
        assert close.run(*args, "notify-early-discord") == 0
    assert "private" not in capsys.readouterr().out
