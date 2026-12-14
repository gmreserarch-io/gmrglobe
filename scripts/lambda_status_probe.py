#!/usr/bin/env python3
"""AWS Lambda synthetic status probe for https://gmrglobe.com/status/.

Runs every 5 minutes via EventBridge in us-east-2 (AWS Lambda permanent Free Tier).
Reads status/targets.json and status/status.json from gmreserarch-io/gmrglobe,
executes TLS-verified probes with deployment-safe hysteresis (2 consecutive failures
= degraded, 3+ = outage), and updates status/status.json via GitHub Contents API.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import boto3


REPO = os.environ.get("GITHUB_REPO", "gmreserarch-io/gmrglobe")
BRANCH = os.environ.get("GITHUB_BRANCH", "main")
SSM_TOKEN_PARAM = os.environ.get("SSM_TOKEN_PARAM", "/gmr-status/github-token")
STEADY_COMMIT_MINUTES = int(os.environ.get("STEADY_COMMIT_MINUTES", "15"))

_cached_token: Optional[str] = None


def _get_github_token() -> str:
    global _cached_token
    if _cached_token:
        return _cached_token
    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "us-east-2"))
    resp = ssm.get_parameter(Name=SSM_TOKEN_PARAM, WithDecryption=True)
    _cached_token = str(resp["Parameter"]["Value"]).strip()
    return _cached_token


def _gh_request(path: str, method: str = "GET", payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    token = _get_github_token()
    url = f"https://api.github.com/repos/{REPO}/{path.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "gmr-status-probe-lambda/1.0",
        },
        method=method,
    )
    with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _gh_read_json(file_path: str) -> Tuple[Dict[str, Any], Optional[str]]:
    try:
        res = _gh_request(f"contents/{file_path}?ref={BRANCH}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}, None
        raise
    raw = base64.b64decode(res["content"]).decode("utf-8")
    return json.loads(raw), str(res["sha"])


def _gh_write_json(file_path: str, data: Dict[str, Any], sha: Optional[str], message: str) -> None:
    encoded = base64.b64encode((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")).decode("ascii")
    payload: Dict[str, Any] = {
        "message": message,
        "content": encoded,
        "branch": BRANCH,
        "committer": {"name": "gmr-status-bot", "email": "support@gmrglobe.com"},
    }
    if sha:
        payload["sha"] = sha
    _gh_request(f"contents/{file_path}", method="PUT", payload=payload)


def probe_once(target: Dict[str, Any], timeout: float) -> Tuple[bool, int, int, str]:
    url = str(target.get("url") or "").strip()
    expect_status = set(target.get("expect_status") or [200])
    expect_json = target.get("expect_json") or {}
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "GMR-Status-Probe/1.0 (+https://gmrglobe.com/status/)"},
        method="GET",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=timeout) as resp:
            code = int(getattr(resp, "status", 200))
            body = resp.read(65536).decode("utf-8", errors="replace")
            latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), max(1, int(round((time.monotonic() - t0) * 1000))), f"HTTP {exc.code}"
    except Exception as exc:
        return False, 0, max(1, int(round((time.monotonic() - t0) * 1000))), f"{type(exc).__name__}: {str(exc)[:140]}"

    if code not in expect_status:
        return False, code, latency_ms, f"Unexpected HTTP {code}"
    if expect_json:
        try:
            parsed = json.loads(body)
        except Exception:
            return False, code, latency_ms, "Invalid JSON payload"
        for k, expected in expect_json.items():
            if parsed.get(k) != expected:
                return False, code, latency_ms, f"JSON mismatch for '{k}'"
    return True, code, latency_ms, "ok"


def probe_with_retry(target: Dict[str, Any], timeout: float, retry_delay: float) -> Tuple[bool, int, int, str]:
    ok, code, ms, detail = probe_once(target, timeout)
    if ok:
        return ok, code, ms, detail
    if retry_delay > 0:
        time.sleep(retry_delay)
    return probe_once(target, timeout)


def evaluate_status(consecutive_failures: int, degraded_after: int = 2, outage_after: int = 3) -> str:
    if consecutive_failures >= outage_after:
        return "outage"
    if consecutive_failures >= degraded_after:
        return "degraded"
    return "operational"


def update_daily_history(
    history: List[Dict[str, Any]],
    day_iso: str,
    status: str,
    latency_ms: int,
    max_days: int = 90,
) -> List[Dict[str, Any]]:
    by_day = {str(item["date"]): dict(item) for item in history if isinstance(item, dict) and item.get("date")}
    bucket = by_day.get(
        day_iso,
        {"date": day_iso, "ok": 0, "degraded": 0, "outage": 0, "total": 0, "avg_latency_ms": 0},
    )
    prev_total = int(bucket.get("total", 0))
    prev_avg = float(bucket.get("avg_latency_ms", 0))
    key = "ok" if status == "operational" else ("degraded" if status == "degraded" else "outage")
    bucket[key] = int(bucket.get(key, 0)) + 1
    new_total = prev_total + 1
    bucket["total"] = new_total
    if latency_ms > 0:
        bucket["avg_latency_ms"] = int(round(((prev_avg * prev_total) + latency_ms) / new_total))
    by_day[day_iso] = bucket
    return sorted(by_day.values(), key=lambda x: x["date"])[-max_days:]


def compute_uptime_pct(history: List[Dict[str, Any]]) -> float:
    total = sum(int(d.get("total", 0)) for d in history)
    if total <= 0:
        return 100.0
    ok = sum(int(d.get("ok", 0)) for d in history)
    degraded = sum(int(d.get("degraded", 0)) for d in history)
    return round(100.0 * (ok + 0.5 * degraded) / total, 2)


def update_incidents(
    incidents: List[Dict[str, Any]],
    service_id: str,
    service_name: Dict[str, str],
    new_status: str,
    now_iso: str,
    detail: str,
    max_incidents: int = 20,
) -> List[Dict[str, Any]]:
    out = [dict(i) for i in incidents if isinstance(i, dict)]
    open_idx = next(
        (idx for idx, inc in enumerate(out) if inc.get("service_id") == service_id and not inc.get("resolved_at")),
        None,
    )
    if new_status in ("degraded", "outage"):
        if open_idx is None:
            out.insert(
                0,
                {
                    "id": f"{service_id}-{now_iso}",
                    "service_id": service_id,
                    "service_name": service_name,
                    "severity": new_status,
                    "started_at": now_iso,
                    "resolved_at": None,
                    "detail": detail,
                },
            )
        else:
            out[open_idx]["severity"] = "outage" if new_status == "outage" else out[open_idx].get("severity", new_status)
            out[open_idx]["detail"] = detail
    elif new_status == "operational" and open_idx is not None:
        out[open_idx]["resolved_at"] = now_iso
    return out[:max_incidents]


def _should_commit(prev_data: Dict[str, Any], new_data: Dict[str, Any], now: dt.datetime, force: bool) -> bool:
    if force or not prev_data:
        return True
    if prev_data.get("overall") != new_data.get("overall"):
        return True
    prev_map = {s["id"]: s for s in (prev_data.get("services") or []) if isinstance(s, dict) and s.get("id")}
    for s in new_data.get("services") or []:
        p = prev_map.get(s["id"]) or {}
        if p.get("status") != s.get("status") or p.get("consecutive_failures") != s.get("consecutive_failures"):
            return True
    prev_ts = str(prev_data.get("generated_at") or "")
    if prev_ts[:10] != str(new_data.get("generated_at") or "")[:10]:
        return True
    try:
        prev_dt = dt.datetime.fromisoformat(prev_ts.replace("Z", "+00:00"))
        if (now - prev_dt).total_seconds() >= STEADY_COMMIT_MINUTES * 60:
            return True
    except Exception:
        return True
    return False


def lambda_handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    force = bool((event or {}).get("force_commit", False))
    cfg, _ = _gh_read_json("status/targets.json")
    prev_data, prev_sha = _gh_read_json("status/status.json")

    policy = cfg.get("policy") or {}
    timeout = float(policy.get("timeout_seconds", 12))
    retry_delay = float(policy.get("retry_delay_seconds", 3))
    degraded_after = int(policy.get("degraded_after_consecutive_failures", 2))
    outage_after = int(policy.get("outage_after_consecutive_failures", 3))
    history_days = int(policy.get("history_days", 90))
    max_incidents = int(policy.get("max_incidents", 20))

    prev_services = {s["id"]: s for s in (prev_data.get("services") or []) if isinstance(s, dict) and s.get("id")}
    incidents: List[Dict[str, Any]] = list(prev_data.get("incidents") or [])

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat().replace("+00:00", "Z")
    day_iso = now.date().isoformat()

    services_out: List[Dict[str, Any]] = []
    for target in cfg.get("targets") or []:
        if not target.get("enabled", True) or not str(target.get("url") or "").strip():
            continue
        sid = str(target["id"])
        prev = prev_services.get(sid) or {}
        prev_failures = int(prev.get("consecutive_failures") or 0)

        ok, code, ms, detail = probe_with_retry(target, timeout, retry_delay)
        consecutive_failures = 0 if ok else (prev_failures + 1)
        status = evaluate_status(consecutive_failures, degraded_after=degraded_after, outage_after=outage_after)

        history = update_daily_history(
            list(prev.get("history") or []),
            day_iso=day_iso,
            status=status,
            latency_ms=ms if ok else 0,
            max_days=history_days,
        )
        incidents = update_incidents(
            incidents,
            service_id=sid,
            service_name=target.get("name") or {"es": sid, "en": sid},
            new_status=status,
            now_iso=now_iso,
            detail=detail,
            max_incidents=max_incidents,
        )
        services_out.append(
            {
                "id": sid,
                "group": target.get("group", "Platform"),
                "name": target.get("name") or {"es": sid, "en": sid},
                "description": target.get("description") or {"es": "", "en": ""},
                "status": status,
                "http_status": code,
                "latency_ms": ms,
                "consecutive_failures": consecutive_failures,
                "soft_warning": (not ok and status == "operational"),
                "last_checked": now_iso,
                "uptime_90d_pct": compute_uptime_pct(history),
                "history": history,
            }
        )

    statuses = [s["status"] for s in services_out]
    overall = "outage" if "outage" in statuses else ("degraded" if "degraded" in statuses else "operational")

    new_data = {
        "schema_version": 1,
        "generated_at": now_iso,
        "overall": overall,
        "policy": {
            "interval_minutes": int(policy.get("interval_minutes", 5)),
            "degraded_after_consecutive_failures": degraded_after,
            "outage_after_consecutive_failures": outage_after,
            "history_days": history_days,
        },
        "services": services_out,
        "incidents": incidents,
    }

    committed = False
    if _should_commit(prev_data, new_data, now, force=force):
        _gh_write_json(
            "status/status.json",
            new_data,
            prev_sha,
            f"chore(status): update snapshot ({overall})",
        )
        committed = True

    return {
        "overall": overall,
        "committed": committed,
        "generated_at": now_iso,
        "services": {s["id"]: {"status": s["status"], "ms": s["latency_ms"]} for s in services_out},
    }
