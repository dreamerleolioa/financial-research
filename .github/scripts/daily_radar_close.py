"""Run a dated Radar step. Never print payloads, response bodies or exception messages."""
import argparse
from datetime import date
from http.client import HTTPException
import os
import time

from daily_radar_http import post, request_deadline


STEPS = ("refresh-ohlcv", "refresh-managed-raw-data", "refresh-market-context", "run-scoring", "notify-discord",
         "refresh-market-events", "refresh-institutional-flows", "refresh-market-bars",
         "run-early-flash", "notify-early-discord")


def run(base_url, token, run_date, step, *, wait_for_archives=False):
    if step not in STEPS or date.fromisoformat(run_date).isoformat() != run_date:
        raise ValueError("invalid_evening_step")
    payload = {"market": "TW", "run_date": run_date}
    notify = step in ("notify-discord", "notify-early-discord")
    if notify and (webhook := os.getenv("DISCORD_WEBHOOK_URL", "").strip()):
        payload["webhook_url"] = webhook
    if step == "notify-discord" and (sentinel := os.getenv("DISCORD_SENTINEL_WEBHOOK_URL", "").strip()):
        payload["sentinel_webhook_url"] = sentinel
    timeout = 30 if notify else 300
    try:
        # The 17:45 archive job runs concurrently in both scheduling modes. Only
        # retry an explicit pending response, with one shared time budget.
        with request_deadline(timeout):
            attempts = 4 if wait_for_archives and step == "run-early-flash" else 1
            for attempt in range(attempts):
                result = post(f"{base_url.rstrip('/')}/internal/daily-radar/{step}", token, payload, timeout)
                if not (attempt + 1 < attempts and isinstance(result, dict)
                        and result.get("status") == "waiting_official_archive"
                        and result.get("market") == "TW" and result.get("run_date") == run_date):
                    break
                time.sleep(45)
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
        skips = ("webhook_not_configured", "delivery_in_progress")
        skips += (("formal_run_already_published", "no_early_flash") if step == "notify-early-discord"
                  else ("no_published_run",))
        if status == "skipped" and reason in skips:
            print(f"Discord {run_date} skipped ({reason})")
            return 0
        print("::warning::Discord notification was not delivered.")
        return 1

    dated = result.get("market") == "TW" and result.get("run_date") == run_date
    ok = status == "completed" and dated
    if step == "run-early-flash":
        if dated and status in ("completed", "waiting_official_archive", "market_closed"):
            print(f"{step} {run_date} {status}")
            if output := os.getenv("GITHUB_OUTPUT"):
                with open(output, "a", encoding="utf-8") as file:
                    print(f"status={status}", file=file)
            return 0
    elif step == "refresh-market-events":
        ok = status == "completed" and result.get("run_date") == run_date
    elif step == "refresh-market-bars":
        ok = (status == "completed" and result.get("market") == "TW"
              and result.get("start_date") == result.get("end_date") == run_date)
    elif step == "refresh-institutional-flows":
        ok = ok and result.get("markets_completed") in (["TW", "TWO"], ["TWO", "TW"])
    elif step == "run-scoring":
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
    parser.add_argument("--wait-for-archives", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run(os.environ["ZEABUR_BACKEND_URL"], os.environ["DAILY_RADAR_INTERNAL_TOKEN"],
                         os.environ["RADAR_CLOSE_DATE"], args.step, wait_for_archives=args.wait_for_archives))
