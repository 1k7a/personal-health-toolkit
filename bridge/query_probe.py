#!/usr/bin/env python3
"""Check the Huawei token-info endpoint without printing secrets."""
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request


ROOT = pathlib.Path(__file__).resolve().parents[1]
SESSION = ROOT / ".secrets" / "huawei-health" / "session.json"
URL = "https://healthsession.things.dbankcloud.cn/commonAbility/userAccessToken/query"


def post(name, headers):
    session = json.loads(SESSION.read_text(encoding="utf-8"))
    body = {"accessToken": session["accessToken"], "appId": "10414141"}
    request = urllib.request.Request(
        URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        content_type = error.headers.get("Content-Type", "") if error.headers else ""
        status = error.code
    except Exception as error:  # noqa: BLE001 - diagnostic only
        print(json.dumps({
            "variant": name,
            "error": type(error).__name__,
            "reason": str(getattr(error, "reason", "")),
        }))
        return
    try:
        decoded = json.loads(raw.decode("utf-8"))
        result = {
            "resultCode": decoded.get("resultCode"),
            "hasUid": bool(decoded.get("uid")),
            "siteId": decoded.get("siteId"),
            "nationalCode": decoded.get("nationalCode"),
        }
    except Exception:  # noqa: BLE001 - diagnostic only
        result = {"json": False, "prefix": raw[:120].decode("utf-8", "replace")}
    print(json.dumps({
        "variant": name,
        "status": status,
        "contentType": content_type,
        "bytes": len(raw),
        **result,
    }, ensure_ascii=False))


def main():
    session = json.loads(SESSION.read_text(encoding="utf-8"))
    now = str(int(time.time() * 1000))
    base = {"x-ts": now, "x-version": "and_health_17.0.10.300"}
    variants = {
        "health.py": {**base, "x-huid": str(session["uid"])},
        "no-huid": base,
        "app-token": {
            **base,
            "x-huid": str(session["uid"]),
            "Authorization": f"Bearer {session['accessToken']}",
            "x-token": session["accessToken"],
            "x-token-type": "2",
            "User-Agent": "Mozilla/5.0 (Linux; Android 12) huawei-health-bridge/1.0",
        },
    }
    for name, headers in variants.items():
        post(name, headers)


if __name__ == "__main__":
    sys.exit(main())
