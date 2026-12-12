# -*- coding: utf-8 -*-
"""
آزمون یکپارچهٔ واقعی (HTTP + WebSocket) روی سرور محلی:

    سفارش مشتری → مأموریت → فرمان به ربات شبیه‌ساز → ack → completed

پیش‌نیاز: سرور روی BASE با ROBOT_TRANSPORT_BACKEND=channels و ROBOT_API_TOKEN
و شبیه‌ساز متصل. Staff user از محیط خوانده می‌شود.

    python scripts/e2e_check.py
"""

import http.cookiejar
import json
import os
import sys
import time
import urllib.parse
import urllib.request

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8021")
USERNAME = os.environ.get("E2E_USER", "e2e_staff")
PASSWORD = os.environ.get("E2E_PASS", "e2e-pass-12345")
TABLE = os.environ.get("E2E_TABLE", "2")

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def cookie(name):
    for c in jar:
        if c.name == name:
            return c.value
    return ""


def request(path, *, data=None, headers=None, method=None):
    url = BASE + path
    body = None
    hdrs = dict(headers or {})
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def login():
    status, html = request("/admin/login/")
    if status != 200:
        raise SystemExit(f"login page failed: {status}")
    token = cookie("csrftoken")
    post = urllib.parse.urlencode({
        "username": USERNAME, "password": PASSWORD,
        "csrfmiddlewaretoken": token, "next": "/dashboard/",
    }).encode()
    req = urllib.request.Request(
        BASE + "/admin/login/", data=post,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Referer": BASE + "/admin/login/"},
    )
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main():
    status, _ = request("/")
    print("GET / ->", status)
    print("login ->", login())
    if not cookie("sessionid"):
        raise SystemExit("no sessionid: login failed")

    csrf = cookie("csrftoken")
    headers = {"X-CSRFToken": csrf, "Referer": BASE + "/dashboard/"}

    status, body = request("/api/foods/")
    foods = json.loads(body) if status == 200 else []
    if isinstance(foods, dict):
        foods = foods.get("foods") or foods.get("data") or []
    if not foods:
        raise SystemExit("no food found: seed the menu first")
    food_id = foods[0]["id"]

    key = "e2e-" + os.urandom(8).hex()
    status, body = request("/api/create_order/", headers=headers, data={
        "table": int(TABLE),
        "seats": [f"T{TABLE}-top"],
        "name": "مشتری آزمون",
        "foods": [{"id": food_id, "qty": 1}],
        "idempotency_key": key,
    })
    print("create_order ->", status, body[:160])
    if status != 200:
        raise SystemExit("order was not created")
    order_id = json.loads(body)["order_id"]

    # سفارش تازه بدون آیتم نمی‌تواند به آشپزخانه برود؛ مستقیم «آماده» اعلام می‌شود.
    status, body = request(f"/api/orders/{order_id}/ready/", headers=headers, data={})
    print("ready ->", status, body[:200])
    if status != 200:
        raise SystemExit("order not ready")

    status, body = request(f"/api/orders/{order_id}/send/", headers=headers, data={})
    print("send ->", status, body[:400])
    if status != 200:
        raise SystemExit("dispatch failed")
    sent = json.loads(body)
    print("destination_id:", sent.get("destination_id"),
          "| mission_status:", sent.get("mission_status"),
          "| robot_acknowledged:", sent.get("robot_acknowledged"))

    mission_code = sent.get("mission_code")
    for attempt in range(20):
        time.sleep(1)
        status, body = request(f"/api/missions/?q={mission_code}", headers=headers)
        if status != 200:
            continue
        missions = json.loads(body)["missions"]
        if not missions:
            continue
        mission = missions[0]
        print(f"[{attempt + 1}s] mission {mission['status']} "
              f"ack={mission.get('ack_status')} dest={mission['destination_table']}")
        if mission["status"] in ("completed", "failed", "cancelled"):
            print("final:", json.dumps(mission, ensure_ascii=False))
            return 0 if mission["status"] == "completed" else 1
    print("timeout waiting for mission completion")
    return 2


if __name__ == "__main__":
    sys.exit(main())
