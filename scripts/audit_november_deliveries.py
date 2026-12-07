"""Read November's delivery history and publish only non-identifying counts."""
from collections import Counter
import csv
from datetime import date, datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
import logging
import os
import requests

BASE = "https://keco-safety-map.web.app"
PERIOD = {"from": "2026-11-01", "to": "2026-11-30"}
PREFIX = "/internal/v1/notifications"
KST = timezone(timedelta(hours=9))


def summary(rows):
    delivered = [row for row in rows if row["status"] == "SENT"]
    messages = [row["message_count"] for row in delivered if row["message_count"] is not None]
    facilities = [row["facility_count"] for row in delivered if row["facility_count"] is not None]
    return {
        "history_rows": len(rows),
        "states": dict(Counter(row["status"] for row in rows)),
        "sent_rounds": len(delivered),
        "telegram_messages_with_receipt_count": sum(messages),
        "sent_rounds_without_message_count": len(delivered) - len(messages),
        "facility_references": sum(facilities),
        "sent_rounds_without_facility_count": len(delivered) - len(facilities),
        "sms_accepted": sum(row["sms_accepted"] for row in rows),
    }


def verify():
    phase = "login"
    try:
        with requests.Session() as session:
            login = session.post(
                BASE + "/internal/v1/admin/access",
                json={"password": os.environ["ADMIN_ACCESS_PASSWORD"]},
                timeout=(5, 20), allow_redirects=False,
            )
            login.raise_for_status()
            result = login.json()
            if result.get("status") != "ok":
                raise ValueError("admin_login_failed")
            session.headers["X-Alert-Admin-Token"] = result["token"]

            def read(path, params):
                response = session.get(BASE + PREFIX + path, params=params, timeout=(5, 45), allow_redirects=False)
                response.raise_for_status()
                return response

            phase = "history"
            history = read("/history", PERIOD).json()
            if {key: history[key] for key in PERIOD} != PERIOD:
                raise ValueError("unexpected_period")
            entries = history["events"]
            by_source = {}
            for source in ("automatic", "manual", "disaster"):
                by_source[source] = summary([row for row in entries if row["source"] == source and not row["drill"]])
                if by_source[source]["sent_rounds"] != history["sent"].get(source, 0):
                    raise ValueError("inconsistent_success_count")

            phase = "csv"
            downloaded = read("/history", {**PERIOD, "format": "csv"})
            records = list(csv.DictReader(StringIO(downloaded.content.decode("utf-8-sig"))))
            csv_keys = {(row["출처"], row["전파 ID"], row["상태"], row["Telegram 메시지 수"]) for row in records}
            history_keys = {(row["source"], row["id"], row["status"], "" if row["message_count"] is None
                             else str(row["message_count"])) for row in entries}
            if csv_keys != history_keys or len(records) != len(entries) or len(history_keys) != len(entries):
                raise ValueError("inconsistent_history_and_csv")
            days = {}
            for row in entries:
                day = datetime.fromisoformat(row["processed_at"]).astimezone(KST).date().isoformat()
                if not PERIOD["from"] <= day <= PERIOD["to"]:
                    raise ValueError("timestamp_outside_period")
                if row["status"] == "SENT" and not row["drill"]:
                    days.setdefault(day, Counter())[row["source"]] += 1

            phase = "operational_metrics"
            metrics = read("/metrics", PERIOD).json()
            totals = metrics.get("totals", {})
            keys = ("telegram_admin_sent", "telegram_user_primary_sent", "telegram_user_fallback_sent",
                    "telegram_manual_sent", "telegram_test_sent", "manual_drill_sent", "sms_accepted", "sms_delivered",
                    "telegram_admin_failed", "telegram_user_primary_failed", "telegram_user_fallback_failed")
            counts = {key: totals[key] for key in keys if type(totals.get(key)) is int}

            return {
                "status": "passed",
                "period_kst": PERIOD,
                "checked_at_kst": datetime.now(KST).isoformat(),
                "history_rows": len(entries),
                "csv_rows": len(records),
                "csv_match": True,
                "operational": summary([row for row in entries if not row["drill"]]),
                "by_source": by_source,
                "training_rows": sum(bool(row["drill"]) for row in entries),
                "daily_sent_rounds": days,
                "operational_metrics": counts,
                "control_requests": 0,
                "test_messages_sent": 0,
            }
    except Exception as exc:
        result = {"status": "blocked", "phase": phase, "error_type": type(exc).__name__}
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            result["http_status"] = exc.response.status_code
        elif type(exc) is ValueError and str(exc) in {"admin_login_failed", "unexpected_period", "inconsistent_success_count",
                                                     "inconsistent_history_and_csv", "timestamp_outside_period"}:
            result["reason"] = str(exc)
        return result


class Handler(BaseHTTPRequestHandler):
    result = None

    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != "/verify" or self.headers.get("Content-Length", "0") != "0":
            self.send_error(400)
            return
        if type(self).result is None:
            type(self).result = verify()
        output = json.dumps(type(self).result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    HTTPServer(("0.0.0.0", int(os.getenv("PORT", "8080"))), Handler).serve_forever()
