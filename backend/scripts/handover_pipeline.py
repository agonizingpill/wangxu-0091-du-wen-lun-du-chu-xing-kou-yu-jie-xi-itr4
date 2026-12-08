"""交班报告流水线：提交 / 补码头 / 回读三入口的可重跑驱动与报告产出。

用法（在 backend/ 目录，环境变量可由仓库根 .env 提供）：

    python -m scripts.handover_pipeline ingest --wave first   # 300 原问句 + 首批补码头
    python -m scripts.handover_pipeline report --label shift-01
    python -m scripts.handover_pipeline ingest --wave late      # 晚到的 20 条补码头
    python -m scripts.handover_pipeline report --label final
    python -m scripts.handover_pipeline run                   # 以上全套（幂等）
    python -m scripts.handover_pipeline verify                # 验收口径自检

产物默认写入 /workspace/artifacts/handover/：
- handover-report.json / .csv / .md   最新现行交班报告（回读口径）
- snapshots/<report_id>.json|.md       内容寻址的历史快照，只写不改
- snapshots/<label>.json               命名班次快照，已存在则保留不改写
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_DIR))

try:  # 本地开发时从仓库根 .env 加载数据库等配置；容器内由 Compose 注入环境
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
except ImportError:  # pragma: no cover
    pass

from core.bootstrap import migrate  # noqa: E402
from core.db import transaction  # noqa: E402
from domain.handover import build_handover_report  # noqa: E402
from domain.handover_batch import (  # noqa: E402
    build_specs,
    expected_supplement_count,
    ingest_wave,
    registry_counts,
)

QUERY_LIMIT_MS = 2000


def default_out_dir() -> Path:
    """产物目录：HANDOVER_OUT_DIR 优先；否则在仓库根或 backend 下选可写目录。

    本地布局为 /workspace/artifacts/handover；容器内代码在 /app 时回退到
    /app/artifacts/handover 或当前工作目录，避免向根目录写文件失败。
    """
    env_dir = os.environ.get("HANDOVER_OUT_DIR")
    candidates = [Path(env_dir)] if env_dir else [
        REPO_ROOT / "artifacts" / "handover",
        BACKEND_DIR / "artifacts" / "handover",
        Path.cwd() / "artifacts" / "handover",
    ]
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return candidate
        except OSError:
            continue
    return candidates[-1]


DEFAULT_OUT_DIR = default_out_dir()


# --------------------------------------------------------------------------- #
# 报告渲染
# --------------------------------------------------------------------------- #

def _minute_label(value) -> str:
    if value is None:
        return ""
    return f"{int(value) // 60:02d}:{int(value) % 60:02d}"


def _dock_text(dock) -> str:
    if not dock:
        return "—"
    return f"{dock['label']}({dock['code']})"


def flatten_item(item: dict) -> dict:
    docks = item["current_docks"]
    window = item.get("travel_window") or {}
    history = " | ".join(
        f"R{h['round']}[{h['wave'] or 'manual'}] {h['note']}" for h in item["history"]
    )
    return {
        "sample_key": item["sample_key"] or "",
        "passenger_ref": item["passenger_ref"] or "",
        "root_inquiry_id": item["root_inquiry_id"],
        "utterance": item["utterance"],
        "service_day": item["service_day"],
        "submitted_at": item["submitted_at"],
        "current_inquiry_id": item["current_inquiry_id"],
        "status": item["status"],
        "status_label": item["status_label"],
        "pending_clarification": item["pending_clarification"],
        "departure_code": (docks["departure"] or {}).get("code", ""),
        "departure_label": (docks["departure"] or {}).get("label", ""),
        "arrival_code": (docks["arrival"] or {}).get("code", ""),
        "arrival_label": (docks["arrival"] or {}).get("label", ""),
        "window_day": window.get("day") or "",
        "window_start": _minute_label(window.get("start_minute")),
        "window_end": _minute_label(window.get("end_minute")),
        "vehicle": window.get("vehicle") or "",
        "match_count": item["match_count"],
        "sailing_codes": " ".join(s["code"] for s in item["sailings"]),
        "supplement_rounds": item["supplement_rounds"],
        "history": history,
    }


CSV_FIELDS = [
    "sample_key", "passenger_ref", "root_inquiry_id", "utterance", "service_day",
    "submitted_at", "current_inquiry_id", "status", "status_label",
    "pending_clarification", "departure_code", "departure_label",
    "arrival_code", "arrival_label", "window_day", "window_start", "window_end",
    "vehicle", "match_count", "sailing_codes", "supplement_rounds", "history",
]


def render_markdown(report: dict) -> str:
    s = report["summary"]
    lines: list[str] = []
    lines.append("# 渡问轮渡 · 300 条原问句交班报告")
    lines.append("")
    lines.append("| 项目 | 内容 |")
    lines.append("| --- | --- |")
    lines.append(f"| 报告编号 | `{report['report_id']}` |")
    lines.append(f"| 生成时间 | {report['generated_at']} |")
    lines.append(f"| 回读构建耗时 | {report['query_elapsed_ms']} ms（上限 {report['performance_limit_ms']} ms） |")
    lines.append("| 数据入口 | 提交 `POST /inquiries` → 补码头 `POST /inquiries/{id}/resolve` → 回读 `GET /handover/inquiries` |")
    lines.append(f"| 原问句（链根） | {s['root_count']} 条 |")
    lines.append(f"| 补码头记录 | {s['supplement_record_count']} 条（其中多轮链 {s['multi_round_chains']} 条） |")
    lines.append(f"| 旅客标识 | {s['distinct_passenger_refs']} 个 |")
    lines.append("")
    lines.append("## 队列口径修复")
    lines.append("")
    lines.append(
        "旧口径 `GET /inquiries?state=clarify` 把补完码头的原问句仍计在待澄清队列，"
        "出现“四十条处理二十条还显示四十条”。现口径：clarify 节点只要已存在补问子节点"
        "（链已继续）即离开待澄清队列；队列只返回仍是链尾、等待补问的节点，"
        "计数见 `GET /inquiries/queue-summary`。原问句的澄清快照与全部补问经过保持只追加、可回读。"
    )
    lines.append("")
    lines.append("## 现行状态汇总（一条原问句一条现行结果）")
    lines.append("")
    lines.append("| 现行状态 | 条数 | 含义 |")
    lines.append("| --- | ---: | --- |")
    status_meaning = {
        "ready": "已解析且有满足条件的可载班次",
        "no_sailing": "已解析但无满足条件班次",
        "clarify": "链尾仍待旅客确认码头",
        "queued": "解释任务尚未处理",
    }
    for status, count in sorted(s["current_status_counts"].items()):
        lines.append(f"| {status} | {count} | {status_meaning.get(status, '')} |")
    lines.append("")
    lines.append(
        f"- 有可载班次的原问句：{s['roots_with_sailings']} 条；"
        f"仍待澄清：{s['pending_clarify_roots']} 条；"
        f"有补问经过：{s['roots_with_supplement_history']} 条。"
    )
    lines.append(
        f"- 同话术不同旅客不合并：存在 {s['duplicate_utterance_groups']} 组重复话术、"
        f"共 {s['duplicate_utterance_rows']} 条独立原问句（按样本编号/问句 id 区分）。"
    )
    if s["duplicate_utterance_examples"]:
        lines.append("")
        lines.append("重复话术示例：")
        for ex in s["duplicate_utterance_examples"][:5]:
            ids = ", ".join(str(i) for i in ex["root_inquiry_ids"][:8])
            lines.append(f"  - 「{ex['utterance']}」→ 原问句 id {ids}")
    lines.append("")
    lines.append("## 逐条交班结果")
    lines.append("")
    lines.append(
        "| 样本 | 旅客 | 原问句 | 服务日 | 现行节点 | 现行码头（出发 → 到达） | 状态 | 命中班次 | 补问经过 |"
    )
    lines.append("| --- | --- | --- | --- | ---: | --- | --- | --- | --- |")
    for item in report["items"]:
        docks = item["current_docks"]
        route = f"{_dock_text(docks['departure'])} → {_dock_text(docks['arrival'])}"
        codes = "、".join(s["code"] for s in item["sailings"][:6]) or "—"
        if item["history"]:
            trail = "<br>".join(
                f"R{h['round']}：{_dock_text(h['departure']) or '—'}→"
                f"{_dock_text(h['arrival']) or '—'}／{h['state']}"
                + (f"／{', '.join(h['match_codes'][:4])}" if h["match_codes"] else "")
                for h in item["history"]
            )
        else:
            trail = "—"
        utterance = item["utterance"].replace("|", "\\|")
        if len(utterance) > 42:
            utterance = utterance[:42] + "…"
        lines.append(
            f"| {item['sample_key'] or '—'} | {item['passenger_ref'] or '—'} | {utterance} | "
            f"{item['service_day']} | {item['current_inquiry_id']} | {route} | "
            f"{item['status_label']} | {codes} | {trail} |"
        )
    lines.append("")
    lines.append("## 快照与重跑口径")
    lines.append("")
    lines.append(
        "本报告 JSON 同时归档为 `snapshots/<report_id>.json`（内容寻址，只写不改）；"
        "晚到的补码头记录只会生成新的报告编号与新快照，不回写既有历史快照。"
        "流水线按 `HQ-xxxx` / `HQ-xxxx-Rn` 稳定编号幂等摄入，重跑或续跑不新增样本。"
    )
    lines.append("")
    return "\n".join(lines)


def write_report_files(report: dict, out_dir: Path, label: str | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshots = out_dir / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / "handover-report.json"
    csv_path = out_dir / "handover-report.csv"
    md_path = out_dir / "handover-report.md"
    json_text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    md_text = render_markdown(report)
    json_path.write_text(json_text, encoding="utf-8")
    md_path.write_text(md_text, encoding="utf-8")

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for item in report["items"]:
            writer.writerow(flatten_item(item))

    archive_json = snapshots / f"{report['report_id']}.json"
    archive_md = snapshots / f"{report['report_id']}.md"
    archived = False
    if not archive_json.exists():
        archive_json.write_text(json_text, encoding="utf-8")
        archived = True
    if not archive_md.exists():
        archive_md.write_text(md_text, encoding="utf-8")

    labeled_path = None
    label_preserved = False
    if label:
        labeled_path = snapshots / f"{label}.json"
        if not labeled_path.exists():
            labeled_path.write_text(json_text, encoding="utf-8")
        else:
            label_preserved = True  # 同名班次快照已存在：保留历史，不被晚到记录改写

    return {
        "json": str(json_path), "csv": str(csv_path), "markdown": str(md_path),
        "archive_json": str(archive_json), "archive_new": archived,
        "labeled": str(labeled_path) if labeled_path else None,
        "label_preserved": label_preserved,
    }


def load_registry_keys(conn) -> list[str]:
    return [
        row["sample_key"]
        for row in conn.execute(
            "SELECT sample_key FROM handover_sample_registry ORDER BY sample_key"
        ).fetchall()
    ]


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #

def cmd_ingest(args) -> int:
    migrate()
    specs = build_specs(args.samples)
    result = ingest_wave(args.wave, specs)
    with transaction() as conn:
        counts = registry_counts(conn)
    print(json.dumps({"ingest": result, "counts": counts}, ensure_ascii=False, indent=2))
    return 0


def cmd_report(args) -> int:
    migrate()
    with transaction() as conn:
        keys = load_registry_keys(conn) if args.cohort == "registry" else None
        report = build_handover_report(conn, sample_keys=keys)
        # 外部计时：模拟回读入口的一次完整查询
        started = time.perf_counter()
        with transaction() as conn2:
            build_handover_report(conn2, sample_keys=keys)
        external_ms = round((time.perf_counter() - started) * 1000, 2)
    paths = write_report_files(report, Path(args.out_dir), label=args.label)
    print(json.dumps({
        "report_id": report["report_id"],
        "items": len(report["items"]),
        "query_elapsed_ms": report["query_elapsed_ms"],
        "external_reread_ms": external_ms,
        "limit_ms": QUERY_LIMIT_MS,
        "within_limit": external_ms < QUERY_LIMIT_MS,
        "summary": report["summary"],
        "paths": paths,
    }, ensure_ascii=False, indent=2, default=str))
    return 0 if external_ms < QUERY_LIMIT_MS else 2


def cmd_run(args) -> int:
    migrate()
    specs = build_specs(args.samples)
    print("== 第一波：提交 300 条原问句 + 首批补码头（含 HQ-0001..0020） ==")
    first = ingest_wave("first", specs)
    print(json.dumps(first, ensure_ascii=False))
    with transaction() as conn:
        keys = load_registry_keys(conn)
        report_v1 = build_handover_report(conn, sample_keys=keys)
    paths_v1 = write_report_files(report_v1, Path(args.out_dir), label="shift-01")
    print(f"shift-01 快照：{paths_v1['labeled']}（待澄清 {report_v1['summary']['pending_clarify_roots']} 条）")

    print("== 晚到波：HQ-0021..HQ-0040 的 20 条补码头到达 ==")
    late = ingest_wave("late", specs)
    print(json.dumps(late, ensure_ascii=False))
    with transaction() as conn:
        keys = load_registry_keys(conn)
        report_final = build_handover_report(conn, sample_keys=keys)
    paths_final = write_report_files(report_final, Path(args.out_dir), label="final")
    print(f"final 报告：{paths_final['markdown']}")
    print(json.dumps({
        "v1_report_id": report_v1["report_id"],
        "final_report_id": report_final["report_id"],
        "final_items": len(report_final["items"]),
        "final_elapsed_ms": report_final["query_elapsed_ms"],
        "final_summary": report_final["summary"],
        "paths": paths_final,
        "v1_snapshot_preserved": Path(paths_v1["archive_json"]).exists(),
    }, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_verify(args) -> int:
    migrate()
    specs = build_specs(args.samples)
    expected_supplements = expected_supplement_count(specs)

    ingest_wave("all", specs)
    with transaction() as conn:
        counts_a = registry_counts(conn)
    ingest_wave("all", specs)  # 重跑
    with transaction() as conn:
        counts_b = registry_counts(conn)
        keys = load_registry_keys(conn)
        started = time.perf_counter()
        report = build_handover_report(conn, sample_keys=keys)
        external_ms = round((time.perf_counter() - started) * 1000, 2)

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    check("300 条原问句样本在册", counts_b["samples"] == args.samples,
          f"samples={counts_b['samples']}")
    check("补码头记录数符合场景计划", counts_b["supplements"] == expected_supplements,
          f"supplements={counts_b['supplements']} expected={expected_supplements} "
          f"by_wave={counts_b['supplements_by_wave']}")
    check("重跑不新增样本/节点", counts_a == counts_b,
          f"before={counts_a} after={counts_b}")
    check("回读逐条返回 300 条", len(report["items"]) == args.samples,
          f"items={len(report['items'])}")
    check("一条原问句只保留一条现行结果",
          all(item["current_inquiry_id"] == item["chain_inquiry_ids"][-1]
              and len(item["chain_inquiry_ids"]) >= 1 for item in report["items"]),
          "current_inquiry_id 均为链尾")
    check("补问经过全部可查",
          report["summary"]["supplement_record_count"] == expected_supplements,
          f"history_records={report['summary']['supplement_record_count']}")
    check("同话术不同旅客仍算两条",
          report["summary"]["duplicate_utterance_groups"] >= 1
          and report["summary"]["duplicate_utterance_rows"] >= args.samples // 4,
          f"groups={report['summary']['duplicate_utterance_groups']} "
          f"rows={report['summary']['duplicate_utterance_rows']}")
    check("300 条交班回读 ≤ 2 秒", external_ms < QUERY_LIMIT_MS,
          f"external_reread={external_ms} ms (build={report['query_elapsed_ms']} ms)")

    # 快照不可变：内容寻址归档文件存在且与报告编号一致
    out = Path(args.out_dir) if args.out_dir else default_out_dir()
    snapshot = out / "snapshots" / f"{report['report_id']}.json"
    check("历史快照按内容寻址落盘", snapshot.exists(), str(snapshot))

    print("\n=== 交班验收自检 ===")
    width = max(len(name) for name, _, _ in checks)
    for name, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name.ljust(width)}  {detail}")
    passed = sum(1 for _, ok, _ in checks if ok)
    result = {
        "passed": passed, "total": len(checks),
        "all_passed": passed == len(checks),
        "external_reread_ms": external_ms,
        "build_elapsed_ms": report["query_elapsed_ms"],
        "counts": counts_b,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "verification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{passed}/{len(checks)} 项通过；明细写入 {out / 'verification.json'}")
    return 0 if result["all_passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="渡问交班报告流水线")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", help="幂等摄入样本与补码头记录")
    p_ingest.add_argument("--wave", choices=["first", "late", "all"], default="all")
    p_ingest.add_argument("--samples", type=int, default=300)
    p_ingest.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    p_ingest.set_defaults(func=cmd_ingest)

    p_report = sub.add_parser("report", help="回读并写出交班报告")
    p_report.add_argument("--cohort", choices=["registry", "all"], default="registry")
    p_report.add_argument("--label", default=None, help="命名班次快照标签（已存在则保留）")
    p_report.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    p_report.add_argument("--samples", type=int, default=300)
    p_report.set_defaults(func=cmd_report)

    p_run = sub.add_parser("run", help="第一波+晚到波全流程并产出两版快照")
    p_run.add_argument("--samples", type=int, default=300)
    p_run.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    p_run.set_defaults(func=cmd_run)

    p_verify = sub.add_parser("verify", help="验收口径与性能/幂等自检")
    p_verify.add_argument("--samples", type=int, default=300)
    p_verify.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    p_verify.set_defaults(func=cmd_verify)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(args, "out_dir") and args.command != "ingest":
        args.out_dir = Path(args.out_dir)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
