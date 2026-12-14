#!/usr/bin/env python3
"""Synthetic external status probe for gmrglobe.com/status/.

Uses pure Python 3 stdlib, full TLS verification, a single immediate retry on
transient network blips, and multi-probe hysteresis (2 consecutive failures =
degraded, 3+ = outage) so zero-downtime rolling deployments never show up as
false outages.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGETS = ROOT / "status" / "targets.json"
DEFAULT_OUTPUT = ROOT / "status" / "status.json"


def _ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("SSL_CERT_FILE") or None
    return ssl.create_default_context(cafile=cafile)


def probe_once(target: Dict[str, Any], timeout: float) -> Tuple[bool, int, int, str]:
    """Perform a single HTTP GET probe. Returns (ok, http_status, latency_ms, detail)."""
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
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            body = resp.read(65536).decode("utf-8", errors="replace")
            latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
    except urllib.error.HTTPError as exc:
        latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
        return False, int(exc.code), latency_ms, f"HTTP {exc.code}"
    except Exception as exc:
        latency_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
        return False, 0, latency_ms, f"{type(exc).__name__}: {str(exc)[:140]}"

    if status_code not in expect_status:
        return False, status_code, latency_ms, f"Unexpected HTTP {status_code}"

    if expect_json:
        try:
            payload = json.loads(body)
        except Exception:
            return False, status_code, latency_ms, "Invalid JSON payload"
        for k, expected in expect_json.items():
            if payload.get(k) != expected:
                return False, status_code, latency_ms, f"JSON mismatch for '{k}'"

    return True, status_code, latency_ms, "ok"


def probe_with_retry(target: Dict[str, Any], timeout: float, retry_delay: float) -> Tuple[bool, int, int, str]:
    ok, code, latency_ms, detail = probe_once(target, timeout)
    if ok:
        return ok, code, latency_ms, detail
    if retry_delay > 0:
        time.sleep(retry_delay)
    return probe_once(target, timeout)


def evaluate_status(consecutive_failures: int, degraded_after: int = 2, outage_after: int = 3) -> str:
    """Apply deployment-safe hysteresis so a single blip stays operational."""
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
    if status == "operational":
        bucket["ok"] = int(bucket.get("ok", 0)) + 1
    elif status == "degraded":
        bucket["degraded"] = int(bucket.get("degraded", 0)) + 1
    else:
        bucket["outage"] = int(bucket.get("outage", 0)) + 1
    new_total = prev_total + 1
    bucket["total"] = new_total
    if latency_ms > 0:
        bucket["avg_latency_ms"] = int(round(((prev_avg * prev_total) + latency_ms) / new_total))
    by_day[day_iso] = bucket
    ordered = sorted(by_day.values(), key=lambda x: x["date"])
    return ordered[-max_days:]


def compute_uptime_pct(history: List[Dict[str, Any]]) -> float:
    total = sum(int(d.get("total", 0)) for d in history)
    if total <= 0:
        return 100.0
    ok = sum(int(d.get("ok", 0)) for d in history)
    # Degraded counts as 0.5 availability; outage counts as 0.
    degraded = sum(int(d.get("degraded", 0)) for d in history)
    return round(100.0 * (ok + 0.5 * degraded) / total, 2)


def update_incidents(
    incidents: List[Dict[str, Any]],
    service_id: str,
    service_name: Dict[str, str],
    prev_status: str,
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


def compute_overall(statuses: List[str]) -> str:
    if any(s == "outage" for s in statuses):
        return "outage"
    if any(s == "degraded" for s in statuses):
        return "degraded"
    return "operational"


def run(targets_path: Path = DEFAULT_TARGETS, output_path: Path = DEFAULT_OUTPUT) -> Dict[str, Any]:
    cfg = json.loads(targets_path.read_text(encoding="utf-8"))
    policy = cfg.get("policy") or {}
    timeout = float(policy.get("timeout_seconds", 12))
    retry_delay = float(policy.get("retry_delay_seconds", 3))
    degraded_after = int(policy.get("degraded_after_consecutive_failures", 2))
    outage_after = int(policy.get("outage_after_consecutive_failures", 3))
    history_days = int(policy.get("history_days", 90))
    max_incidents = int(policy.get("max_incidents", 20))

    prev_data: Dict[str, Any] = {}
    if output_path.exists():
        try:
            prev_data = json.loads(output_path.read_text(encoding="utf-8"))
        except Exception:
            prev_data = {}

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
        prev_status = str(prev.get("status") or "operational")
        prev_failures = int(prev.get("consecutive_failures") or 0)

        ok, http_code, latency_ms, detail = probe_with_retry(target, timeout, retry_delay)
        consecutive_failures = 0 if ok else (prev_failures + 1)
        status = evaluate_status(consecutive_failures, degraded_after=degraded_after, outage_after=outage_after)

        history = update_daily_history(
            list(prev.get("history") or []),
            day_iso=day_iso,
            status=status,
            latency_ms=latency_ms if ok else 0,
            max_days=history_days,
        )
        uptime_90d = compute_uptime_pct(history)
        incidents = update_incidents(
            incidents,
            service_id=sid,
            service_name=target.get("name") or {"es": sid, "en": sid},
            prev_status=prev_status,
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
                "http_status": http_code,
                "latency_ms": latency_ms,
                "consecutive_failures": consecutive_failures,
                "soft_warning": (not ok and status == "operational"),
                "last_checked": now_iso,
                "uptime_90d_pct": uptime_90d,
                "history": history,
            }
        )

    result = {
        "schema_version": 1,
        "generated_at": now_iso,
        "overall": compute_overall([s["status"] for s in services_out]),
        "policy": {
            "interval_minutes": int(policy.get("interval_minutes", 5)),
            "degraded_after_consecutive_failures": degraded_after,
            "outage_after_consecutive_failures": outage_after,
            "history_days": history_days,
        },
        "services": services_out,
        "incidents": incidents,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    data = run()
    summary = ", ".join(f"{s['id']}={s['status']}({s['latency_ms']}ms)" for s in data["services"])
    print(f"STATUS_CHECK_OK overall={data['overall']} | {summary}")
    sys.exit(0)
