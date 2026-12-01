#!/usr/bin/env python3
"""Read-only quantitative business metrics calculator for Answer Autopilot.

Implements the four core business KPIs specified in docs/METRICS_SPEC.md:
  1. True QA accuracy (strictly from independent reviews, never model self-check)
  2. Autonomous completion rate within SLA (with 7-way outcome classification)
  3. Average direct cost per completed ticket (separating cloud vs local inference)
  4. Continuous fault-free effective duty runtime (with MTTR, SLA, and P50/P95)

Zero third-party dependencies. Strictly read-only on SQLite databases.
Never emits student PII (names, message quotes, or phone numbers).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULTS_PATH = REPO_ROOT / "rust" / "src" / "settings_defaults.json"

OPEN_STATUSES = {
    "COLLECTING",
    "READY",
    "CLASSIFYING",
    "NEEDS_CONTEXT",
    "CLASSIFIED",
    "ANSWERING",
    "ANSWERED",
    "SENDING",
}
GUIDANCE_KINDS = {"请先批改", "确认批改"}
DEFAULT_TEST_GROUPS = {"测试", "测试1群", "测试2群"}

DEGRADED_EVENT_PATTERNS = (
    "搜题结果不可信",
    "搜题服务不可用",
    "看图判对错",
    "原图清点",
    "作文模型未能读取",
    "本地意图判断不可用",
    "本地解析学生原话不可用",
    "写重发话术失败",
    "改用备用办法",
    "改用文字识别",
)
RETRY_EVENT_PATTERNS = (
    "秒后重试",
    "发送出错",
    "回“收到”失败",
    "重试",
)
HUMAN_INTERVENTION_PATTERNS = (
    "老师已人工",
    "标为人工已答",
    "请在工作台",
    "人工修改",
    "已保存修改",
)
MISSED_EVENT_PATTERNS = ("请留意是否漏收",)
SYSTEM_OUTAGE_PATTERNS = (
    "DEEPSEEK_API_KEY_MISSING",
    "HTTP_401",
    "HTTP_402",
    "窗口任务出错",
    "工作进程意外退出",
    "没有心跳",
    "工作进程启动失败",
    "仍起不来",
    "搜题服务不可用",
)
BUSINESS_FAULT_PATTERNS = (
    "已标记失败",
    "还没答完（时限",
    "请在工作台",
    "作文单元",
    *SYSTEM_OUTAGE_PATTERNS,
)
AUTO_RECOVERY_PATTERNS = (
    "已自动重启",
    "已强制重启",
    "恢复正常",
    "服务已恢复",
)


def parse_iso(value: Any, default_tz: timezone | ZoneInfo) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=default_tz)
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text.replace(" ", "T"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=default_tz)
    except ValueError:
        return None


def parse_hm(text: str) -> dt_time | None:
    parts = text.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
        return dt_time(hour=h, minute=m)
    except ValueError:
        return None


def load_config(data_dir: Path, explicit: Path | None) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if DEFAULTS_PATH.is_file():
        cfg.update(json.loads(DEFAULTS_PATH.read_text(encoding="utf-8")))
    candidates = [explicit] if explicit else [data_dir / "config.json"]
    for p in candidates:
        if p and p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
    return cfg


def open_readonly_db(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri()
    for query in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            conn = sqlite3.connect(uri + query, uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError:
            continue
    raise RuntimeError(f"无法以只读模式打开数据库: {db_path}")


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (p / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def classify_duty_schedule(cfg: dict[str, Any]) -> tuple[str, str | None]:
    if cfg.get("test_mode") is True:
        return "test_mode_24x7", "test_mode=true，按 24×7 计算值守时长"
    spec = str(cfg.get("duty_hours") or "").strip()
    if spec and "-" in spec:
        left, right = spec.split("-", 1)
        if parse_hm(left) is not None and parse_hm(right) is not None:
            return "configured_shift", None
    return (
        "unconfigured_24x7_fallback",
        "config.json 未配置有效 duty_hours，当前按 24×7 自然跨度折算；如需按真实班次核算请传入 --duty-hours",
    )


def duty_intervals(start: datetime, end: datetime, cfg: dict[str, Any]) -> list[tuple[datetime, datetime]]:
    """Build effective duty intervals within [start, end] matching rust/src/duty.rs."""
    if end <= start:
        return []
    tz_name = str(cfg.get("duty_timezone") or "Asia/Tokyo")
    try:
        tz: timezone | ZoneInfo = ZoneInfo(tz_name)
    except Exception:
        tz = timezone(timedelta(hours=9))
    s_loc = start.astimezone(tz)
    e_loc = end.astimezone(tz)
    spec = str(cfg.get("duty_hours") or "").strip()
    if cfg.get("test_mode") is True or not spec or "-" not in spec:
        return [(s_loc, e_loc)]
    left, right = spec.split("-", 1)
    start_hm, end_hm = parse_hm(left), parse_hm(right)
    if start_hm is None or end_hm is None:
        return [(s_loc, e_loc)]
    weekend_hm = parse_hm(str(cfg.get("weekend_duty_start") or "")) or start_hm

    intervals: list[tuple[datetime, datetime]] = []
    cur_date = s_loc.date() - timedelta(days=1)
    last_date = e_loc.date() + timedelta(days=1)
    while cur_date <= last_date:
        opens_hm = weekend_hm if cur_date.isoweekday() >= 6 else start_hm
        opens = datetime.combine(cur_date, opens_hm, tzinfo=tz)
        close_date = cur_date + timedelta(days=1) if opens_hm >= end_hm else cur_date
        closes = datetime.combine(close_date, end_hm, tzinfo=tz)
        clipped_start = max(opens, s_loc)
        clipped_end = min(closes, e_loc)
        if clipped_end > clipped_start:
            intervals.append((clipped_start, clipped_end))
        cur_date += timedelta(days=1)
    return intervals


def duty_seconds_between(a: datetime, b: datetime, intervals: list[tuple[datetime, datetime]]) -> float:
    if b <= a:
        return 0.0
    total = 0.0
    for iv_start, iv_end in intervals:
        lo = max(a, iv_start)
        hi = min(b, iv_end)
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


def load_reviews(path: Path | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    if not path.is_file():
        raise FileNotFoundError(f"独立验收样本文件不存在: {path}")
    records: list[dict[str, Any]] = []
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                norm: dict[str, Any] = dict(row)
                for key in ("original_match_ok", "ocr_ok", "final_answer_ok", "explanation_ok"):
                    if key in norm and str(norm[key]).strip() != "":
                        norm[key] = str(norm[key]).strip().lower() in ("1", "true", "yes", "ok", "是")
                    else:
                        norm[key] = None
                records.append(norm)
    else:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                records.append(obj)
    return records


def load_usage_rows(data_dir: Path, since: datetime | None, until: datetime | None) -> tuple[list[dict[str, Any]], list[str]]:
    files = sorted(data_dir.glob("usage-*.jsonl"))
    rows: list[dict[str, Any]] = []
    for path in files:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            at = row.get("at")
            if isinstance(at, (int, float)):
                dt = datetime.fromtimestamp(float(at), tz=timezone.utc)
                if since and dt < since.astimezone(timezone.utc):
                    continue
                if until and dt > until.astimezone(timezone.utc):
                    continue
            rows.append(row)
    return rows, [f.name for f in files]


def compute_true_accuracy(
    reviews: list[dict[str, Any]],
    completed_valid_ids: set[int],
    questions_by_id: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    # Separate auxiliary signal from SQLite check_note (never used as true accuracy).
    self_checked = 0
    self_check_clean = 0
    for qid in completed_valid_ids:
        note = str(questions_by_id[qid].get("check_note") or "").strip()
        if note:
            self_checked += 1
            if "相符" in note and "需核对" not in note:
                self_check_clean += 1

    auxiliary = {
        "warning": "模型自检/核对信号仅作工程参考，严禁视作真实答疑正确率",
        "tickets_with_check_note": self_checked,
        "tickets_with_clean_check_note": self_check_clean,
    }

    if not reviews:
        return {
            "status": "unknown",
            "reason": "缺少独立标答或人工抽检记录；禁止将模型自检通过率充当真实答疑正确率",
            "rate": None,
            "reviewed_tickets": 0,
            "confirmed_correct": 0,
            "sampling_coverage": 0.0 if completed_valid_ids else None,
            "by_question_type": {},
            "sub_metrics": {
                "original_match_accuracy": None,
                "recognition_accuracy": None,
                "final_answer_accuracy": None,
                "explanation_accuracy": None,
            },
            "error_cause_distribution": {},
            "auxiliary_model_self_check": auxiliary,
        }

    reviewed = 0
    correct = 0
    by_type: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    sub_counts: dict[str, list[int]] = {
        "original_match_ok": [0, 0],
        "ocr_ok": [0, 0],
        "final_answer_ok": [0, 0],
        "explanation_ok": [0, 0],
    }
    errors: Counter[str] = Counter()

    for item in reviews:
        verdict_val = str(item.get("verdict") or "").strip().lower()
        if verdict_val not in ("correct", "incorrect", "pass", "fail", "true", "false"):
            continue
        is_ok = verdict_val in ("correct", "pass", "true")
        reviewed += 1
        if is_ok:
            correct += 1
        else:
            cause = str(item.get("error_category") or "unspecified").strip() or "unspecified"
            errors[cause] += 1

        qid = item.get("question_id")
        qtype = str(item.get("question_type") or "").strip()
        if not qtype and qid is not None:
            try:
                qtype = str(questions_by_id.get(int(qid), {}).get("kind") or "未知题型")
            except (TypeError, ValueError):
                qtype = "未知题型"
        qtype = qtype or "未知题型"
        by_type[qtype][1] += 1
        if is_ok:
            by_type[qtype][0] += 1

        for field in sub_counts:
            val = item.get(field)
            if isinstance(val, bool):
                sub_counts[field][1] += 1
                if val:
                    sub_counts[field][0] += 1

    def ratio(num: int, den: int) -> float | None:
        return round(num / den, 4) if den > 0 else None

    return {
        "status": "measured" if reviewed > 0 else "unknown",
        "rate": ratio(correct, reviewed),
        "reviewed_tickets": reviewed,
        "confirmed_correct": correct,
        "sampling_coverage": ratio(reviewed, len(completed_valid_ids)),
        "by_question_type": {
            k: {"correct": v[0], "reviewed": v[1], "rate": ratio(v[0], v[1])}
            for k, v in sorted(by_type.items())
        },
        "sub_metrics": {
            "original_match_accuracy": ratio(*sub_counts["original_match_ok"]),
            "recognition_accuracy": ratio(*sub_counts["ocr_ok"]),
            "final_answer_accuracy": ratio(*sub_counts["final_answer_ok"]),
            "explanation_accuracy": ratio(*sub_counts["explanation_ok"]),
        },
        "error_cause_distribution": dict(errors.most_common()),
        "auxiliary_model_self_check": auxiliary,
    }


def compute_cost_metrics(
    usage_rows: list[dict[str, Any]],
    usage_files: list[str],
    completed_count: int,
    failed_ids: set[int],
    pricing_path: Path | None,
) -> dict[str, Any]:
    pricing: dict[str, Any] = {}
    billing_basis = "unknown_price"
    currency = None
    if pricing_path and pricing_path.is_file():
        pricing = json.loads(pricing_path.read_text(encoding="utf-8-sig"))
        billing_basis = str(pricing.get("billing_basis") or "estimated")
        currency = pricing.get("currency")

    if not usage_rows:
        return {
            "status": "unknown",
            "reason": "数据目录中未找到统计周期内的 usage-*.jsonl 用量记录" if not usage_files else "统计周期内无用量记录",
            "usage_files_found": usage_files,
            "billing_basis": "unknown_price",
            "currency": currency,
            "completed_tickets": completed_count,
            "avg_direct_cost_per_completed_ticket": None,
            "total_direct_cost": None,
            "cloud_calls": 0,
            "tokens": {"prompt": 0, "hit": 0, "miss": 0, "output": 0, "reasoning": 0},
            "prompt_cache_hit_rate": None,
            "by_provider_model": {},
            "third_party_services": {},
            "retry_consumption": {"calls": 0, "direct_cost": None},
            "failed_ticket_consumption": {"calls": 0, "direct_cost": None},
            "local_inference": {
                "note": "本地推理不计入云端直接账单",
                "calls": 0,
                "models": {},
            },
        }

    tokens = Counter()
    by_pm: dict[str, dict[str, Any]] = {}
    third_party: dict[str, dict[str, Any]] = {}
    local_calls = 0
    local_models: Counter[str] = Counter()
    cloud_calls = 0

    total_cost = 0.0
    priced_calls = 0
    unpriced_cloud_calls = 0
    failed_calls = 0
    failed_cost = 0.0
    retry_calls = 0
    retry_cost = 0.0
    seen_ticket_purpose: set[tuple[Any, str, str]] = set()

    providers_cfg = pricing.get("providers", {}) if isinstance(pricing, dict) else {}

    for row in usage_rows:
        provider = str(row.get("provider") or "unknown").lower()
        model = str(row.get("model") or "default")
        purpose = str(row.get("purpose") or "other")
        qid = row.get("question_id")

        if provider in ("ollama", "local", "rapidocr"):
            local_calls += 1
            local_models[model] += 1
            continue

        cloud_calls += 1
        p_tok = int(row.get("prompt") or 0)
        h_tok = int(row.get("hit") or 0)
        m_tok = int(row.get("miss") or max(0, p_tok - h_tok))
        o_tok = int(row.get("output") or 0)
        r_tok = int(row.get("reasoning") or 0)
        tokens["prompt"] += p_tok
        tokens["hit"] += h_tok
        tokens["miss"] += m_tok
        tokens["output"] += o_tok
        tokens["reasoning"] += r_tok

        key = f"{provider}/{model}"
        slot = by_pm.setdefault(
            key,
            {"calls": 0, "prompt": 0, "hit": 0, "miss": 0, "output": 0, "reasoning": 0, "cost": 0.0},
        )
        slot["calls"] += 1
        slot["prompt"] += p_tok
        slot["hit"] += h_tok
        slot["miss"] += m_tok
        slot["output"] += o_tok
        slot["reasoning"] += r_tok

        if provider in ("u2", "youdao", "zyb"):
            tp = third_party.setdefault(provider, {"calls": 0, "cost": 0.0, "priced": True})
            tp["calls"] += 1

        row_cost: float | None = None
        pcfg = providers_cfg.get(provider)
        if isinstance(pcfg, dict):
            if provider == "deepseek":
                mcfg = pcfg.get(model) or pcfg.get("default")
                if isinstance(mcfg, dict):
                    row_cost = (
                        (h_tok / 1_000_000.0) * float(mcfg.get("input_cache_hit_per_1m", 0.0))
                        + (m_tok / 1_000_000.0) * float(mcfg.get("input_cache_miss_per_1m", 0.0))
                        + (o_tok / 1_000_000.0) * float(mcfg.get("output_per_1m", 0.0))
                    )
            elif pcfg.get("per_call") is not None:
                row_cost = float(pcfg["per_call"])

        is_retry = False
        if qid is not None:
            sig = (qid, provider, purpose)
            if sig in seen_ticket_purpose:
                is_retry = True
            seen_ticket_purpose.add(sig)

        if row_cost is not None:
            priced_calls += 1
            total_cost += row_cost
            slot["cost"] = round(slot["cost"] + row_cost, 6)
            if provider in third_party:
                third_party[provider]["cost"] = round(third_party[provider]["cost"] + row_cost, 6)
            if qid in failed_ids:
                failed_cost += row_cost
            if is_retry:
                retry_cost += row_cost
        else:
            unpriced_cloud_calls += 1
            if provider in third_party:
                third_party[provider]["priced"] = False

        if qid in failed_ids:
            failed_calls += 1
        if is_retry:
            retry_calls += 1

    effective_basis = billing_basis
    if priced_calls == 0:
        effective_basis = "unknown_price"
    elif unpriced_cloud_calls > 0 and effective_basis == "actual_billed":
        effective_basis = "partial_actual_with_unknown_price"

    avg_cost = (
        round(total_cost / completed_count, 6)
        if priced_calls > 0 and completed_count > 0
        else None
    )
    cache_rate = round(tokens["hit"] / tokens["prompt"], 4) if tokens["prompt"] > 0 else None

    return {
        "status": "measured" if priced_calls > 0 else "usage_only_no_price",
        "usage_files_found": usage_files,
        "billing_basis": effective_basis,
        "currency": currency,
        "completed_tickets": completed_count,
        "avg_direct_cost_per_completed_ticket": avg_cost,
        "total_direct_cost": round(total_cost, 6) if priced_calls > 0 else None,
        "unpriced_cloud_calls": unpriced_cloud_calls,
        "cloud_calls": cloud_calls,
        "tokens": {k: int(tokens[k]) for k in ("prompt", "hit", "miss", "output", "reasoning")},
        "prompt_cache_hit_rate": cache_rate,
        "by_provider_model": by_pm,
        "third_party_services": third_party,
        "retry_consumption": {
            "calls": retry_calls,
            "direct_cost": round(retry_cost, 6) if priced_calls > 0 else None,
        },
        "failed_ticket_consumption": {
            "calls": failed_calls,
            "direct_cost": round(failed_cost, 6) if priced_calls > 0 else None,
        },
        "local_inference": {
            "note": "本地推理资源与云端账单严格分离",
            "calls": local_calls,
            "models": dict(local_models),
        },
    }


def collect_metrics(
    db_path: Path,
    data_dir: Path,
    config_path: Path | None = None,
    reviews_path: Path | None = None,
    pricing_path: Path | None = None,
    since_str: str | None = None,
    until_str: str | None = None,
    exclude_test_groups: bool = False,
    duty_hours_override: str | None = None,
    audited_missed: int | None = None,
    source_kind: str = "unspecified",
    source_label: str | None = None,
) -> dict[str, Any]:
    cfg = load_config(data_dir, config_path)
    if duty_hours_override is not None:
        cfg["duty_hours"] = duty_hours_override
    duty_basis, duty_warning = classify_duty_schedule(cfg)
    tz_name = str(cfg.get("duty_timezone") or "Asia/Tokyo")
    try:
        tz: timezone | ZoneInfo = ZoneInfo(tz_name)
    except Exception:
        tz = timezone(timedelta(hours=9))

    since_dt = parse_iso(since_str, tz) if since_str else None
    until_dt = parse_iso(until_str, tz) if until_str else None
    test_group_names = set(DEFAULT_TEST_GROUPS)
    if cfg.get("test_group"):
        test_group_names.add(str(cfg["test_group"]))

    ack_deadline_sec = float(cfg.get("ack_deadline_minutes") or 15.0) * 60.0
    answer_deadline_sec = float(cfg.get("answer_deadline_minutes") or 60.0) * 60.0

    conn = open_readonly_db(db_path)
    try:
        q_rows = [dict(r) for r in conn.execute("SELECT * FROM questions ORDER BY id").fetchall()]
        e_rows = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id").fetchall()]
        kv_map: dict[str, Any] = {}
        for k, v in conn.execute("SELECT key, value FROM kv").fetchall():
            try:
                kv_map[k] = json.loads(v)
            except (TypeError, json.JSONDecodeError):
                kv_map[k] = v
    finally:
        conn.close()

    # Filter questions & events by time window and optional group scope.
    questions: list[dict[str, Any]] = []
    for q in q_rows:
        if exclude_test_groups and str(q.get("group_name") or "") in test_group_names:
            continue
        created = parse_iso(q.get("created_at"), tz)
        if since_dt and (created is None or created < since_dt):
            continue
        if until_dt and (created is None or created > until_dt):
            continue
        questions.append(q)

    events: list[dict[str, Any]] = []
    events_by_q: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for ev in e_rows:
        if exclude_test_groups and str(ev.get("group_name") or "") in test_group_names:
            continue
        at = parse_iso(ev.get("at"), tz)
        if since_dt and (at is None or at < since_dt):
            continue
        if until_dt and (at is None or at > until_dt):
            continue
        events.append(ev)
        qid = ev.get("question_id")
        if qid is not None:
            events_by_q[int(qid)].append(ev)

    questions_by_id = {int(q["id"]): q for q in questions}

    # --- KPI 2: Autonomous completion & SLA ---
    breakdown: dict[str, Any] = {
        "normal_autonomous": 0,
        "retried_autonomous": 0,
        "degraded_autonomous": 0,
        "human_takeover": 0,
        "completed_late": 0,
        "abandoned_or_rejected": 0,
        "missed_events": 0,
        "missed_audited": audited_missed if (audited_missed is not None and audited_missed >= 0) else None,
    }
    abandoned_detail = {"failed": 0, "skipped": 0}
    guidance_completed = 0
    ignored_count = 0
    open_backlog = 0
    failed_ids: set[int] = set()
    completed_valid_ids: set[int] = set()
    ack_sla_eligible = 0
    ack_sla_met = 0
    ack_skipped_before_ack = 0
    answer_sla_eligible = 0
    answer_sla_met = 0
    sent_within_sla = 0
    sent_with_latency = 0
    e2e_latencies: list[float] = []

    for q in questions:
        qid = int(q["id"])
        status = str(q.get("status") or "")
        kind = str(q.get("kind") or "")
        if status == "IGNORED":
            ignored_count += 1
            continue
        if status in OPEN_STATUSES:
            open_backlog += 1
            continue

        q_events = events_by_q.get(qid, [])
        ev_texts = [str(e.get("text") or "") for e in q_events]
        created_dt = parse_iso(q.get("created_at"), tz)
        restarted_epoch = kv_map.get(f"deadline_from:{qid}")
        base_dt = created_dt
        if isinstance(restarted_epoch, (int, float)) and restarted_epoch > 0:
            restarted_dt = datetime.fromtimestamp(float(restarted_epoch), tz=tz)
            if base_dt is None or restarted_dt > base_dt:
                base_dt = restarted_dt

        # Ack SLA check: include FAILED/SKIPPED tickets that closed while ack_state stayed PENDING/DUE as ack misses.
        ack_state = str(q.get("ack_state") or "")
        ack_at = q.get("ack_at")
        if base_dt is not None:
            if ack_state == "SENT":
                ack_sla_eligible += 1
                if isinstance(ack_at, (int, float)) and ack_at > 0:
                    ack_dt = datetime.fromtimestamp(float(ack_at), tz=tz)
                    if (ack_dt - base_dt).total_seconds() <= ack_deadline_sec:
                        ack_sla_met += 1
            elif ack_state == "FAILED":
                ack_sla_eligible += 1
            elif ack_state in ("PENDING", "DUE") and status in ("FAILED", "SKIPPED"):
                ack_sla_eligible += 1
            elif ack_state == "SKIPPED":
                ack_skipped_before_ack += 1

        if status == "HUMAN":
            breakdown["human_takeover"] += 1
            continue
        if status == "FAILED":
            breakdown["abandoned_or_rejected"] += 1
            abandoned_detail["failed"] += 1
            failed_ids.add(qid)
            answer_sla_eligible += 1
            continue
        if status == "SKIPPED":
            breakdown["abandoned_or_rejected"] += 1
            abandoned_detail["skipped"] += 1
            continue
        if status != "SENT":
            breakdown["abandoned_or_rejected"] += 1
            continue

        completed_valid_ids.add(qid)
        if kind in GUIDANCE_KINDS:
            guidance_completed += 1

        sent_dt = parse_iso(q.get("sent_at"), tz)
        elapsed_sec: float | None = None
        if base_dt is not None and sent_dt is not None:
            elapsed_sec = max(0.0, (sent_dt - base_dt).total_seconds())
            e2e_latencies.append(elapsed_sec)
            answer_sla_eligible += 1
            sent_with_latency += 1

        is_late = (
            f"late:{qid}" in kv_map
            or any("还没答完（时限" in t for t in ev_texts)
            or (elapsed_sec is not None and elapsed_sec > answer_deadline_sec)
        )
        if not is_late and elapsed_sec is not None:
            answer_sla_met += 1
            sent_within_sla += 1

        has_human = any(any(p in t for p in HUMAN_INTERVENTION_PATTERNS) for t in ev_texts)
        has_degraded = any(any(p in t for p in DEGRADED_EVENT_PATTERNS) for t in ev_texts)
        has_retry = (int(q.get("attempts") or 0) > 0) or any(
            any(p in t for p in RETRY_EVENT_PATTERNS) for t in ev_texts
        )

        if has_human:
            breakdown["human_takeover"] += 1
        elif is_late:
            breakdown["completed_late"] += 1
        elif has_degraded:
            breakdown["degraded_autonomous"] += 1
        elif has_retry:
            breakdown["retried_autonomous"] += 1
        else:
            breakdown["normal_autonomous"] += 1

    missed_events = sum(
        1 for ev in events if any(p in str(ev.get("text") or "") for p in MISSED_EVENT_PATTERNS)
    )
    breakdown["missed_events"] = missed_events
    audited_missed_add = int(breakdown["missed_audited"]) if isinstance(breakdown["missed_audited"], int) else 0

    autonomous_within_sla = (
        breakdown["normal_autonomous"]
        + breakdown["retried_autonomous"]
        + breakdown["degraded_autonomous"]
    )
    valid_due_total = (
        autonomous_within_sla
        + breakdown["human_takeover"]
        + breakdown["completed_late"]
        + breakdown["abandoned_or_rejected"]
        + audited_missed_add
    )

    autonomous_completion = {
        "rate": round(autonomous_within_sla / valid_due_total, 4) if valid_due_total > 0 else None,
        "autonomous_within_sla": autonomous_within_sla,
        "valid_tickets_due": valid_due_total,
        "open_in_flight_excluded_from_closed_denominator": open_backlog,
        "ignored_non_questions": ignored_count,
        "guidance_only_completed": guidance_completed,
        "breakdown": breakdown,
        "abandoned_detail": abandoned_detail,
        "missed_audit_status": (
            "audited_external_count_included"
            if breakdown["missed_audited"] is not None
            else "events_only_unobserved_external_gap"
        ),
        "sla_config": {
            "ack_deadline_minutes": ack_deadline_sec / 60.0,
            "answer_deadline_minutes": answer_deadline_sec / 60.0,
            "duty_hours": cfg.get("duty_hours") or "",
            "weekend_duty_start": cfg.get("weekend_duty_start") or "",
            "duty_timezone": tz_name,
            "duty_schedule_basis": duty_basis,
        },
    }

    # --- KPI 1: True QA accuracy ---
    reviews = load_reviews(reviews_path)
    true_accuracy = compute_true_accuracy(reviews, completed_valid_ids, questions_by_id)

    # --- KPI 3: Cost per completed ticket ---
    usage_rows, usage_files = load_usage_rows(data_dir, since_dt, until_dt)
    cost_metrics = compute_cost_metrics(
        usage_rows,
        usage_files,
        len(completed_valid_ids),
        failed_ids,
        pricing_path,
    )

    # --- KPI 4: Continuous fault-free effective duty runtime ---
    event_times = [
        (parse_iso(ev.get("at"), tz), ev)
        for ev in events
    ]
    event_times = [(t, ev) for t, ev in event_times if t is not None]
    q_times = [parse_iso(q.get("created_at"), tz) for q in questions]
    q_times = [t for t in q_times if t is not None]
    all_times = [t for t, _ in event_times] + q_times

    window_start = since_dt or (min(all_times) if all_times else None)
    window_end = until_dt or (max(all_times) if all_times else None)

    fault_events: list[tuple[datetime, dict[str, Any]]] = []
    fault_breakdown = {
        "system_outage_faults": 0,
        "ticket_terminal_failures": 0,
        "sla_breach_errors": 0,
        "other_errors": 0,
    }
    recovery_times: list[float] = []
    auto_recovered = 0
    human_interventions = breakdown["human_takeover"]

    for idx, (ts, ev) in enumerate(event_times):
        lvl = str(ev.get("level") or "").upper()
        txt = str(ev.get("text") or "")
        is_fault = lvl == "ERROR" or any(p in txt for p in BUSINESS_FAULT_PATTERNS)
        if not is_fault:
            continue
        fault_events.append((ts, ev))
        fault_qid = ev.get("question_id")
        if "已标记失败" in txt:
            fault_kind = "ticket_terminal_failures"
        elif "还没答完（时限" in txt:
            fault_kind = "sla_breach_errors"
        elif any(p in txt for p in SYSTEM_OUTAGE_PATTERNS):
            fault_kind = "system_outage_faults"
        else:
            fault_kind = "other_errors"
        fault_breakdown[fault_kind] += 1

        # Strictly verify genuine recovery; never treat an unrelated later delivery as recovery of a FAILED ticket.
        if fault_kind == "sla_breach_errors":
            continue
        for next_ts, next_ev in event_times[idx + 1 :]:
            next_txt = str(next_ev.get("text") or "")
            next_lvl = str(next_ev.get("level") or "").upper()
            next_qid = next_ev.get("question_id")
            if fault_kind == "system_outage_faults":
                if any(p in next_txt for p in AUTO_RECOVERY_PATTERNS) or (
                    next_lvl == "INFO" and ("已把回答发给" in next_txt or "恢复" in next_txt)
                ):
                    recovery_times.append(max(0.0, (next_ts - ts).total_seconds()))
                    auto_recovered += 1
                    break
            elif fault_qid is not None:
                # Ticket-scoped error/failure is auto-recovered only if THAT SAME ticket later delivers autonomously.
                if (
                    next_qid == fault_qid
                    and next_lvl == "INFO"
                    and "已把回答发给" in next_txt
                    and int(fault_qid) in completed_valid_ids
                ):
                    recovery_times.append(max(0.0, (next_ts - ts).total_seconds()))
                    auto_recovered += 1
                    break
            else:
                if any(p in next_txt for p in AUTO_RECOVERY_PATTERNS):
                    recovery_times.append(max(0.0, (next_ts - ts).total_seconds()))
                    auto_recovered += 1
                    break

    if window_start and window_end and window_end > window_start:
        intervals = duty_intervals(window_start, window_end, cfg)
        total_duty_sec = sum((b - a).total_seconds() for a, b in intervals)
        boundaries = [window_start] + [ts for ts, _ in fault_events] + [window_end]
        streaks = [
            duty_seconds_between(boundaries[i], boundaries[i + 1], intervals)
            for i in range(len(boundaries) - 1)
        ]
        longest_streak_hr = round(max(streaks) / 3600.0, 2) if streaks else 0.0
        current_streak_hr = round(streaks[-1] / 3600.0, 2) if streaks else 0.0
        total_duty_hr = round(total_duty_sec / 3600.0, 2)
    else:
        longest_streak_hr = None
        current_streak_hr = None
        total_duty_hr = None

    reliability = {
        "note": "按有效值守时段统计业务无故障时长，区分进程存活与业务正常",
        "duty_schedule_basis": duty_basis,
        "duty_schedule_warning": duty_warning,
        "window_start": window_start.isoformat() if window_start else None,
        "window_end": window_end.isoformat() if window_end else None,
        "total_effective_duty_hours": total_duty_hr,
        "current_fault_free_duty_hours": current_streak_hr,
        "longest_fault_free_duty_hours": longest_streak_hr,
        "business_fault_count": len(fault_events),
        "fault_breakdown": fault_breakdown,
        "auto_recovered_faults": auto_recovered,
        "auto_recovery_success_rate": (
            round(auto_recovered / len(fault_events), 4) if fault_events else None
        ),
        "mttr_seconds": round(sum(recovery_times) / len(recovery_times), 2) if recovery_times else None,
        "human_interventions": human_interventions,
        "current_backlog": open_backlog,
        "ack_sla_rate": round(ack_sla_met / ack_sla_eligible, 4) if ack_sla_eligible > 0 else None,
        "ack_sla_counts": {
            "met": ack_sla_met,
            "eligible": ack_sla_eligible,
            "skipped_before_ack": ack_skipped_before_ack,
        },
        "answer_sla_rate": (
            round(answer_sla_met / answer_sla_eligible, 4) if answer_sla_eligible > 0 else None
        ),
        "answer_sla_counts": {
            "met": answer_sla_met,
            "eligible_including_failed": answer_sla_eligible,
            "sent_within_sla": sent_within_sla,
            "sent_with_latency": sent_with_latency,
        },
        "e2e_latency_seconds": {
            "count": len(e2e_latencies),
            "p50": percentile(e2e_latencies, 50),
            "p95": percentile(e2e_latencies, 95),
        },
    }

    provenance_warning = (
        None
        if source_kind == "live_production"
        else "本报告非当前 Rust 正式版在线生产实例实测数据（source_kind != live_production），仅作历史基线或离线参考，严禁视作当前 Rust 生产版本实测结果。"
    )

    return {
        "schema_version": 1,
        "generated_at": datetime.now(tz).isoformat(timespec="seconds"),
        "methodology_note": "工程运行与业务结果评估指标；与现有月度绩效统计保持独立。",
        "scope": {
            "db_source": db_path.name,
            "source_kind": source_kind,
            "source_label": source_label,
            "provenance_warning": provenance_warning,
            "exclude_test_groups": exclude_test_groups,
            "since": since_str,
            "until": until_str,
            "total_questions_in_scope": len(questions),
            "total_events_in_scope": len(events),
        },
        "kpis": {
            "true_accuracy": true_accuracy,
            "autonomous_completion": autonomous_completion,
            "cost_per_ticket": cost_metrics,
            "continuous_fault_free_runtime": reliability,
        },
    }


def compare_baseline(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    def delta(cur: Any, base: Any) -> float | None:
        if isinstance(cur, (int, float)) and isinstance(base, (int, float)):
            return round(cur - base, 4)
        return None

    c_kpi = current["kpis"]
    b_kpi = baseline["kpis"]
    same_scope = (
        current["scope"].get("exclude_test_groups") == baseline["scope"].get("exclude_test_groups")
        and c_kpi["autonomous_completion"]["sla_config"] == b_kpi["autonomous_completion"]["sla_config"]
    )
    return {
        "methodology_aligned": same_scope,
        "baseline_generated_at": baseline.get("generated_at"),
        "deltas": {
            "true_accuracy_rate": delta(
                c_kpi["true_accuracy"]["rate"], b_kpi["true_accuracy"]["rate"]
            ),
            "autonomous_completion_rate": delta(
                c_kpi["autonomous_completion"]["rate"], b_kpi["autonomous_completion"]["rate"]
            ),
            "avg_direct_cost_per_completed_ticket": delta(
                c_kpi["cost_per_ticket"]["avg_direct_cost_per_completed_ticket"],
                b_kpi["cost_per_ticket"]["avg_direct_cost_per_completed_ticket"],
            ),
            "current_fault_free_duty_hours": delta(
                c_kpi["continuous_fault_free_runtime"]["current_fault_free_duty_hours"],
                b_kpi["continuous_fault_free_runtime"]["current_fault_free_duty_hours"],
            ),
            "e2e_p95_seconds": delta(
                c_kpi["continuous_fault_free_runtime"]["e2e_latency_seconds"]["p95"],
                b_kpi["continuous_fault_free_runtime"]["e2e_latency_seconds"]["p95"],
            ),
        },
    }


def fmt_pct(val: float | None) -> str:
    return "未知" if val is None else f"{val * 100:.2f}%"


def fmt_num(val: Any, suffix: str = "") -> str:
    return "未知" if val is None else f"{val}{suffix}"


def render_markdown(report: dict[str, Any]) -> str:
    k = report["kpis"]
    acc = k["true_accuracy"]
    aut = k["autonomous_completion"]
    cost = k["cost_per_ticket"]
    rel = k["continuous_fault_free_runtime"]
    lines = [
        "# Answer Autopilot 量化业务评估报告",
        "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- 数据来源：`{report['scope']['db_source']}`（来源类型：`{report['scope']['source_kind']}`，工单 {report['scope']['total_questions_in_scope']} 条，事件 {report['scope']['total_events_in_scope']} 条，排除测试群：`{report['scope']['exclude_test_groups']}`）",
        f"- 统计声明：{report['methodology_note']}",
    ]
    if report["scope"].get("provenance_warning"):
        lines.append(f"- **来源警告**：{report['scope']['provenance_warning']}")
    if rel.get("duty_schedule_warning"):
        lines.append(f"- **值守口径提示**：`{rel['duty_schedule_basis']}` — {rel['duty_schedule_warning']}")
    lines.extend(
        [
            "",
            "## 四项核心业务指标总览",
            "",
            "| 核心指标 | 当前值 | 状态 / 备注 |",
            "| --- | --- | --- |",
            f"| 1. 真实答疑正确率 | **{fmt_pct(acc['rate'])}** | `{acc['status']}`（独立抽检 {acc['reviewed_tickets']} 单，覆盖率 {fmt_pct(acc['sampling_coverage'])}） |",
            f"| 2. 无人干预完成率（时限内） | **{fmt_pct(aut['rate'])}** | {aut['autonomous_within_sla']} / {aut['valid_tickets_due']} 有效结案工单（忽略非问题 {aut['ignored_non_questions']}，在途 {aut['open_in_flight_excluded_from_closed_denominator']}） |",
            f"| 3. 单工单平均直接成本 | **{fmt_num(cost['avg_direct_cost_per_completed_ticket'])}** | `{cost['billing_basis']}`（云端调用 {cost['cloud_calls']} 次，缓存命中 {fmt_pct(cost['prompt_cache_hit_rate'])}，本地推理 {cost['local_inference']['calls']} 次单列） |",
            f"| 4. 有效值守连续无故障时长 | **{fmt_num(rel['current_fault_free_duty_hours'], ' h')}** | 窗口内最长 {fmt_num(rel['longest_fault_free_duty_hours'], ' h')} / 总值守 {fmt_num(rel['total_effective_duty_hours'], ' h')}（口径：`{rel['duty_schedule_basis']}`），业务故障 {rel['business_fault_count']} 次 |",
            "",
            "## 无人干预完成率明细",
            "",
            "| 分类 | 数量 |",
            "| --- | --- |",
            f"| 正常自主完成（时限内） | {aut['breakdown']['normal_autonomous']} |",
            f"| 自动重试后完成（时限内） | {aut['breakdown']['retried_autonomous']} |",
            f"| 自动降级后完成（时限内） | {aut['breakdown']['degraded_autonomous']} |",
            f"| 人工接管完成 | {aut['breakdown']['human_takeover']} |",
            f"| 超时完成 | {aut['breakdown']['completed_late']} |",
            f"| 失败 / 放弃 / 跳过 | {aut['breakdown']['abandoned_or_rejected']}（失败 {aut['abandoned_detail']['failed']}，跳过 {aut['abandoned_detail']['skipped']}） |",
            f"| 外部抽核漏单 | {aut['breakdown']['missed_audited'] if aut['breakdown']['missed_audited'] is not None else '未抽核'}（日志告警事件 {aut['breakdown']['missed_events']}；状态：`{aut['missed_audit_status']}`） |",
            "",
            "## 时效与可靠性明细",
            "",
            f"- 接收（回“收到”）SLA 达成率：{fmt_pct(rel['ack_sla_rate'])}（{rel['ack_sla_counts']['met']}/{rel['ack_sla_counts']['eligible']}，免发收到 {rel['ack_sla_counts']['skipped_before_ack']}，时限 {aut['sla_config']['ack_deadline_minutes']} min）",
            f"- 解答 SLA 达成率（含失败单）：{fmt_pct(rel['answer_sla_rate'])}（{rel['answer_sla_counts']['met']}/{rel['answer_sla_counts']['eligible_including_failed']}，时限 {aut['sla_config']['answer_deadline_minutes']} min）",
            f"- 端到端处理耗时（n={rel['e2e_latency_seconds']['count']}）：P50 = {fmt_num(rel['e2e_latency_seconds']['p50'], ' s')}，P95 = {fmt_num(rel['e2e_latency_seconds']['p95'], ' s')}",
            f"- 故障分类：`{json.dumps(rel['fault_breakdown'], ensure_ascii=False)}`",
            f"- 自动恢复成功率：{fmt_pct(rel['auto_recovery_success_rate'])}（{rel['auto_recovered_faults']}/{rel['business_fault_count']}），平均恢复时间 MTTR = {fmt_num(rel['mttr_seconds'], ' s')}，当前积压 = {rel['current_backlog']}",
            "",
        ]
    )
    if "comparison" in report:
        cmp_d = report["comparison"]
        lines.extend(
            [
                "## 基线前后对照",
                "",
                f"- 口径一致：`{cmp_d['methodology_aligned']}`（对比基线时间：`{cmp_d['baseline_generated_at']}`）",
                f"- 指标变化：`{json.dumps(cmp_d['deltas'], ensure_ascii=False)}`",
                "",
            ]
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Answer Autopilot quantitative business metrics (read-only)")
    parser.add_argument("--db", required=True, type=Path, help="Path to SQLite autopilot.db (opened read-only)")
    parser.add_argument("--data-dir", type=Path, help="Data directory holding config.json and usage-*.jsonl")
    parser.add_argument("--config", type=Path, help="Optional explicit config.json path")
    parser.add_argument("--reviews", type=Path, help="Optional independent human/gold review file (.jsonl or .csv)")
    parser.add_argument("--pricing", type=Path, help="Optional pricing config JSON")
    parser.add_argument("--since", help="Optional window start ISO timestamp")
    parser.add_argument("--until", help="Optional window end ISO timestamp")
    parser.add_argument("--duty-hours", help="Optional duty hours override (e.g. 19:00-08:00)")
    parser.add_argument("--audited-missed", type=int, help="Optional externally audited missed ticket count")
    parser.add_argument(
        "--source-kind",
        choices=["live_production", "historical_snapshot", "synthetic_test", "unspecified"],
        default="unspecified",
        help="Explicitly declare DB provenance so historical snapshots are never presented as live production",
    )
    parser.add_argument("--source-label", help="Optional human-readable provenance label")
    parser.add_argument("--exclude-test-groups", action="store_true", help="Exclude test groups (测试/测试1群/测试2群)")
    parser.add_argument("--baseline", type=Path, help="Optional baseline metrics JSON for before/after comparison")
    parser.add_argument("--out-json", type=Path, help="Write machine-readable JSON output")
    parser.add_argument("--out-md", type=Path, help="Write human-readable Markdown summary")
    args = parser.parse_args()

    data_dir = args.data_dir or args.db.parent
    report = collect_metrics(
        db_path=args.db,
        data_dir=data_dir,
        config_path=args.config,
        reviews_path=args.reviews,
        pricing_path=args.pricing,
        since_str=args.since,
        until_str=args.until,
        exclude_test_groups=args.exclude_test_groups,
        duty_hours_override=args.duty_hours,
        audited_missed=args.audited_missed,
        source_kind=args.source_kind,
        source_label=args.source_label,
    )
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        report["comparison"] = compare_baseline(report, baseline)

    md = render_markdown(report)
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if args.out_md:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md, encoding="utf-8", newline="\n")
    if not args.out_json and not args.out_md:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
