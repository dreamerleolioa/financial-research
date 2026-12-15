"""Run one evening step. Never print request payloads, response bodies or exception messages."""
import argparse
from datetime import date
from http.client import HTTPException
import os

from daily_radar_http import post, request_deadline


STEPS = ("refresh-ohlcv", "refresh-managed-raw-data", "refresh-market-context", "run-scoring", "notify-discord")


def run(base_url, token, run_date, step):
    if step not in STEPS or date.fromisoformat(run_date).isoformat() != run_date:
        raise ValueError("invalid_evening_step")
    payload = {"market": "TW", "run_date": run_date}
    notify = step == "notify-discord"
    if notify and (webhook := os.getenv("DISCORD_WEBHOOK_URL", "").strip()):
        payload["webhook_url"] = webhook
    if notify and (sentinel := os.getenv("DISCORD_SENTINEL_WEBHOOK_URL", "").strip()):
        payload["sentinel_webhook_url"] = sentinel
    timeout = 30 if notify else 300
    try:
        with request_deadline(timeout):
            result = post(f"{base_url.rstrip('/')}/internal/daily-radar/{step}", token, payload, timeout)
    except (OSError, HTTPException, ValueError) as error:
        print(f"{step} {run_date} failed ({type(error).__name__})")
        return 1

    result = result if isinstance(result, dict) else {}
    status = result.get("status")
    if notify:
        if status in ("sent", "already_sent"):
            print(f"Discord {run_date} {status}")
            sentinel = result.get("sentinel")
            if isinstance(sentinel, dict) and sentinel.get("status") == "failed":
                print("::warning::Discord sentinel notification was not delivered.")
            return 0
        reason = result.get("reason")
        if status == "skipped" and reason in ("webhook_not_configured", "no_published_run", "delivery_in_progress"):
            print(f"Discord {run_date} skipped ({reason})")
            return 0
        print("::warning::Discord notification was not delivered.")
        return 1

    ok = status == "completed" and result.get("market") == "TW" and result.get("run_date") == run_date
    if step == "run-scoring":
        ok = ok and type(result.get("run_id")) is int and result["run_id"] > 0
    else:
        ok = ok and result.get("step") == step
        if step == "refresh-managed-raw-data":
            ok = (ok and type(result.get("missing_record_count")) is int
                  and result["missing_record_count"] == 0 and result.get("error_codes") == [])
        else:
            ok = ok and result.get("errors") == [] and result.get("missing_symbols") == []
    print(f"{step} {run_date} {'completed' if ok else 'incomplete'}")
    return int(not ok)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=STEPS)
    args = parser.parse_args()
    raise SystemExit(run(os.environ["ZEABUR_BACKEND_URL"], os.environ["DAILY_RADAR_INTERNAL_TOKEN"],
                         os.environ["RADAR_CLOSE_DATE"], args.step))
