#!/usr/bin/env python3
"""Aggregate Claude Code token usage using only the Python standard library.

The period includes today and the preceding days in KST. IDs are deduplicated
across streams and attributed to the first stream seen. Usage and timestamp
come from the record with the largest output_tokens (the last record breaks ties).
Records without IDs are counted
individually. Totals and ratios use an unweighted sum of the four token fields.
Message content is never included in the returned report or diagnostics.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


KST = timezone(timedelta(hours=9))
TOKEN_FIELDS = (
    "input_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "output_tokens",
)
KINDS = ("main", "subagent")


def empty_tokens():
    return dict.fromkeys(TOKEN_FIELDS, 0)


def empty_groups():
    return {kind: empty_tokens() for kind in KINDS}


def add_tokens(target, usage):
    for field in TOKEN_FIELDS:
        target[field] += usage[field]


def parse_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp requires timezone")
    return parsed.astimezone(KST)


def iter_streams(root):
    for project in sorted(root.iterdir()):
        if not project.is_dir() or project.is_symlink():
            continue
        for main in sorted(project.glob("*.jsonl")):
            if main.is_file() and not main.is_symlink():
                yield main, "main", project.name + "/" + main.stem
        for session in sorted(project.iterdir()):
            if session.is_symlink() or not session.is_dir():
                continue
            subagents = session / "subagents"
            if subagents.is_symlink() or not subagents.is_dir():
                continue
            for worker in sorted(subagents.rglob("*.jsonl")):
                if not worker.is_symlink() and worker.is_file():
                    yield worker, "subagent", project.name + "/" + session.name


def collect_report(root, days=21, now=None):
    """Return aggregates; now may be supplied for deterministic synthetic tests."""
    if days < 1:
        raise ValueError("days must be positive")
    root = Path(root).expanduser()
    if not root.is_dir():
        raise ValueError("root must be an existing directory")
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        raise ValueError("now requires timezone")
    today = current.astimezone(KST).date()
    first_day = today - timedelta(days=days - 1)
    daily, models, sessions = {}, {}, {}
    totals = empty_groups()
    skipped = 0
    identifiers_to_group = {}
    groups = {}
    next_group = 0

    for stream_number, (path, kind, session) in enumerate(iter_streams(root)):
        with path.open("rb") as source:
            for line_number, line in enumerate(source):
                try:
                    record = json.loads(line.decode("utf-8"))
                    if not isinstance(record, dict) or record.get("type") != "assistant":
                        continue
                    message = record.get("message")
                    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                        continue
                    date = parse_timestamp(record.get("timestamp")).date()
                    usage = {field: message["usage"].get(field, 0) for field in TOKEN_FIELDS}
                    if any(type(value) is not int or value < 0 for value in usage.values()):
                        raise ValueError("invalid usage")
                    identifiers = []
                    for namespace, value in (("message", message.get("id")),
                                             ("request", record.get("requestId"))):
                        if isinstance(value, str) and value:
                            identifiers.append((namespace, value))
                    model = message.get("model")
                    if not isinstance(model, str) or not model:
                        model = "unknown"
                    candidate = (date, model, usage, (stream_number, line_number))
                    matching = {identifiers_to_group[key] for key in identifiers
                                if key in identifiers_to_group}
                    if matching:
                        group = min(matching)
                        origin = groups[group][2]
                    else:
                        group = next_group
                        next_group += 1
                        origin = (kind, session)
                    # A row can connect a message ID to a request ID previously
                    # seen separately. Merge those groups before choosing usage.
                    keys = set(identifiers)
                    for previous_group in matching:
                        previous, previous_keys, _ = groups.pop(previous_group)
                        keys.update(previous_keys)
                        if (previous[2]["output_tokens"], previous[3]) > (candidate[2]["output_tokens"], candidate[3]):
                            candidate = previous
                    groups[group] = (candidate, keys, origin)
                    for key in keys:
                        identifiers_to_group[key] = group
                except (ValueError, TypeError, OverflowError):
                    # JSON decoder exception text can contain original message text.
                    skipped += 1

    for (date, model, usage, _), _keys, (kind, session) in groups.values():
        if not first_day <= date <= today:
            continue
        day_bucket = daily.setdefault(date.isoformat(), empty_groups())
        model_bucket = models.setdefault(model, empty_groups())
        session_bucket = sessions.setdefault(session, empty_tokens())
        for bucket in (day_bucket[kind], model_bucket[kind], session_bucket, totals[kind]):
            add_tokens(bucket, usage)

    main_total = sum(totals["main"].values())
    worker_total = sum(totals["subagent"].values())
    combined = main_total + worker_total
    top = sorted(sessions.items(), key=lambda item: (-sum(item[1].values()), item[0]))[:10]
    return {
        "period": {"start": first_day.isoformat(), "end": today.isoformat(), "timezone": "KST", "days": days},
        "daily": dict(sorted(daily.items())),
        "models": dict(sorted(models.items())),
        "top_sessions": [{"session": name, **usage, "total_tokens": sum(usage.values())} for name, usage in top],
        "totals": totals,
        "ratio": {
            "main_tokens": main_total,
            "subagent_tokens": worker_total,
            "main_to_subagent": main_total / worker_total if worker_total else None,
            "main_share": main_total / combined if combined else 0,
            "subagent_share": worker_total / combined if combined else 0,
        },
        "skipped_invalid_records": skipped,
    }


def render_text(report):
    period = report["period"]
    lines = ["기간: {} ~ {} (KST)".format(period["start"], period["end"]),
             "토큰 합계와 비율은 네 필드의 단순 합이며 가중치를 적용하지 않습니다."]
    header = "구분\t" + "\t".join(TOKEN_FIELDS)
    for title, section in (("날짜별", "daily"), ("모델별", "models")):
        lines.extend([title, header])
        for label, buckets in report[section].items():
            for kind, usage in buckets.items():
                safe_label = json.dumps(label, ensure_ascii=False)
                lines.append("{} / {}\t{}".format(safe_label, kind, "\t".join(str(usage[f]) for f in TOKEN_FIELDS)))
    lines.extend(["세션 상위 10개 (메인+작업자)", header + "\ttotal_tokens"])
    for session in report["top_sessions"]:
        lines.append("{}\t{}\t{}".format(json.dumps(session["session"], ensure_ascii=False),
                     "\t".join(str(session[f]) for f in TOKEN_FIELDS), session["total_tokens"]))
    ratio = report["ratio"]
    lines.append("전체 메인:작업자 = {}:{} (토큰 단순 합)".format(ratio["main_tokens"], ratio["subagent_tokens"]))
    lines.append("메인 {:.2%}, 작업자 {:.2%}".format(ratio["main_share"], ratio["subagent_share"]))
    lines.append("잘못된 기록 제외: {}".format(report["skipped_invalid_records"]))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="~/.claude/projects")
    parser.add_argument("--days", type=int, default=21)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be positive")
    try:
        report = collect_report(args.root, args.days)
    except (OSError, ValueError, OverflowError):
        print("사용량 기록을 읽을 수 없습니다. root와 파일 형식을 확인하세요.", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.as_json else render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
