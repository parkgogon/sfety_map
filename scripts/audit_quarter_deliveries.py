"""Read three months of staff delivery history and publish only non-identifying counts."""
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
EARLIEST = date(2026, 9, 1)
RECENT_FROM = date(2026, 9, 7)
REPORT_TO = date(2026, 11, 30)
LATEST = date(2026, 12, 7)
SOURCES = ("automatic", "manual", "disaster")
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


def windows(first, last):
    day = first
    while day <= last:
        end = min(day + timedelta(days=29), last)
        yield {"from": day.isoformat(), "to": end.isoformat()}
        day = end + timedelta(days=1)


def audit_window(session, period):
    def read(params):
        response = session.get(
            BASE + PREFIX + "/history", params=params, timeout=(5, 40), allow_redirects=False,
        )
        response.raise_for_status()
        return response

    history = read(period).json()
    if {key: history[key] for key in period} != period:
        raise ValueError("unexpected_period")
    entries = history["events"]
    if any(row["source"] not in SOURCES for row in entries):
        raise ValueError("unexpected_source")
    sent = Counter(row["source"] for row in entries if not row["drill"] and row["status"] == "SENT")
    if any(sent[source] != history["sent"].get(source, 0) for source in SOURCES):
        raise ValueError("inconsistent_success_count")

    downloaded = read({**period, "format": "csv"})
    csv_rows = list(csv.DictReader(StringIO(downloaded.content.decode("utf-8-sig"))))
    csv_keys = {(row["출처"], row["전파 ID"], row["상태"], row["Telegram 메시지 수"]) for row in csv_rows}
    history_keys = {(row["source"], row["id"], row["status"], "" if row["message_count"] is None
                     else str(row["message_count"])) for row in entries}
    if csv_keys != history_keys or len(csv_rows) != len(entries) or len(history_keys) != len(entries):
        raise ValueError("inconsistent_history_and_csv")

    for row in entries:
        day = datetime.fromisoformat(row["processed_at"]).astimezone(KST).date().isoformat()
        if not period["from"] <= day <= period["to"]:
            raise ValueError("timestamp_outside_period")
        row["kst_date"] = day
    return entries, len(csv_rows)


def summarize_period(entries, first, last):
    start, end = first.isoformat(), last.isoformat()
    rows = [row for row in entries if not row["drill"] and start <= row["kst_date"] <= end]
    months = sorted({row["kst_date"][:7] for row in rows} | {"2026-09", "2026-10", "2026-11"})
    if last == LATEST:
        months = sorted(set(months) | {"2026-12"})
    return {
        "from": start,
        "to": end,
        "totals": summary(rows),
        "by_source": {source: summary([row for row in rows if row["source"] == source]) for source in SOURCES},
        "by_month": {
            month: {source: summary([row for row in rows if row["kst_date"].startswith(month) and row["source"] == source])
                    for source in SOURCES}
            for month in months
        },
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

            phase = "history_and_csv"
            entries = []
            checked_windows = []
            for period in windows(EARLIEST, LATEST):
                rows, csv_count = audit_window(session, period)
                checked_windows.append({**period, "history_rows": len(rows), "csv_rows": csv_count})
                entries.extend(rows)
            if len({(row["source"], row["id"]) for row in entries}) != len(entries):
                raise ValueError("duplicate_across_windows")
            return {
                "status": "passed",
                "checked_at_kst": datetime.now(KST).isoformat(),
                "checked_windows": checked_windows,
                "recent_three_months": summarize_period(entries, RECENT_FROM, LATEST),
                "november_reporting_cutoff": summarize_period(entries, EARLIEST, REPORT_TO),
                "control_requests": 0,
                "test_messages_sent": 0,
            }
    except Exception as exc:
        result = {"status": "blocked", "phase": phase, "error_type": type(exc).__name__}
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            result["http_status"] = exc.response.status_code
        elif type(exc) is ValueError and str(exc) in {
            "admin_login_failed", "unexpected_period", "unexpected_source", "inconsistent_success_count",
            "inconsistent_history_and_csv", "timestamp_outside_period", "duplicate_across_windows",
        }:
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
