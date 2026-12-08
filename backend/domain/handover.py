"""交班回读读模型。

为每条原始出行问句（``previous_id IS NULL`` 的链根）汇总唯一一条现行结果：
沿 ``previous_id`` 线性链走到链尾，链尾的状态与码头选择即“现行码头、状态”；
链上其余节点按轮次构成“补问经过”，只追加、不改写。

所有读取都是少量集合式 SQL（码头目录、全部问句、链尾班次、台账），
300 条原问句的交班结果在本地与演示库上均为毫秒级，满足 2 秒查询上限。
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime

from core.errors import DomainError
from domain.network import SAILING_DOCKS, SAILING_FIELDS
from domain.travel_contracts import InquiryState

# 回读结果中允许出现的现行状态顺序（中文报告与汇总使用）。
STATUS_LABELS = {
    InquiryState.QUEUED.value: "排队处理中",
    InquiryState.CLARIFY.value: "待澄清",
    InquiryState.READY.value: "有可载班次",
    InquiryState.NO_SAILING.value: "无可载班次",
}


def _iso(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "isoformat"):  # date
        return value.isoformat()
    return value


def _dock_ref(code: str | None, docks: dict[str, dict]) -> dict | None:
    if not code:
        return None
    dock = docks.get(code, {})
    return {"code": code, "label": dock.get("label"), "municipality": dock.get("municipality")}


def fetch_dock_map(conn) -> dict[str, dict]:
    return {
        row["code"]: dict(row)
        for row in conn.execute("SELECT code,label,municipality FROM ferry_docks").fetchall()
    }


def fetch_inquiries(conn) -> list[dict]:
    return conn.execute(
        """SELECT id,previous_id,utterance,service_day,context_scope,state,interpretation,
                  explicit_departure,explicit_arrival,created_at
           FROM ferry_inquiries ORDER BY id"""
    ).fetchall()


def fetch_matches_by_inquiry(conn, inquiry_ids) -> dict[int, list[dict]]:
    ids = list(inquiry_ids)
    if not ids:
        return {}
    rows = conn.execute(
        f"""SELECT m.inquiry_id, m.rank,{SAILING_FIELDS}
            FROM ferry_inquiry_matches m
            JOIN ferry_sailings s ON s.code = m.sailing_code
            {SAILING_DOCKS}
            WHERE m.inquiry_id = ANY(%s) ORDER BY m.inquiry_id, m.rank""",
        (ids,),
    ).fetchall()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        item = dict(row)
        item.pop("inquiry_id", None)
        grouped.setdefault(row["inquiry_id"], []).append(item)
    return grouped


def fetch_registries(conn) -> tuple[dict[int, dict], dict[int, dict]]:
    """返回 root_inquiry_id -> 样本台账、child_inquiry_id -> 补问台账。

    台账表由 013 迁移创建；若库尚未迁移（例如仅导入了旧结构），回读仍可
    基于问句链工作，只是缺少稳定样本编号与旅客标识。
    """
    roots: dict[int, dict] = {}
    supplements: dict[int, dict] = {}
    try:
        for row in conn.execute(
            """SELECT sample_key,passenger_ref,root_inquiry_id,utterance,service_day,created_at
               FROM handover_sample_registry"""
        ).fetchall():
            roots[row["root_inquiry_id"]] = dict(row)
        for row in conn.execute(
            """SELECT supplement_key,sample_key,round_no,wave,target_inquiry_id,
                      child_inquiry_id,departure,arrival,arrived_at,ingested_at
               FROM handover_supplement_registry"""
        ).fetchall():
            supplements[row["child_inquiry_id"]] = dict(row)
    except Exception:
        # 旧库结构：台账缺失时退化为纯链回读，不影响核心回读入口。
        conn.rollback()
    return roots, supplements


def build_chain(root: dict, children: dict[int, list[dict]]) -> list[dict]:
    """从链根沿 previous_id 走唯一现行链；异常分叉时取最新子节点保证一条现行结果。"""
    chain = [root]
    seen = {root["id"]}
    current = root
    while True:
        kids = children.get(current["id"]) or []
        if not kids:
            break
        nxt = max(kids, key=lambda row: row["id"])
        if nxt["id"] in seen:  # 防御环
            break
        chain.append(nxt)
        seen.add(nxt["id"])
        current = nxt
    return chain


def _current_docks(node: dict, docks: dict[str, dict]) -> dict[str, dict | None]:
    intent = node.get("interpretation") or {}
    slots = intent.get("docks") or {}
    departure_code = (slots.get("departure") or {}).get("selected") or node.get("explicit_departure")
    arrival_code = (slots.get("arrival") or {}).get("selected") or node.get("explicit_arrival")
    return {"departure": _dock_ref(departure_code, docks), "arrival": _dock_ref(arrival_code, docks)}


def _trace_note(round_no: int, node: dict, docks: dict[str, dict], matches: list[dict]) -> str:
    parts = [f"第{round_no}轮补码头"]
    chosen = []
    dep = _dock_ref(node.get("explicit_departure"), docks)
    arr = _dock_ref(node.get("explicit_arrival"), docks)
    if dep:
        chosen.append(f"出发确认为「{dep['label']}({dep['code']})」")
    if arr:
        chosen.append(f"到达确认为「{arr['label']}({arr['code']})」")
    if chosen:
        parts.append("、".join(chosen))
    state_label = STATUS_LABELS.get(node["state"], node["state"])
    tail = f"处理后状态：{state_label}"
    if matches:
        tail += "；命中班次 " + "、".join(m["code"] for m in matches[:12])
    elif node["state"] == InquiryState.NO_SAILING.value:
        tail += "；无满足条件班次"
    elif node["state"] == InquiryState.CLARIFY.value:
        issues = ((node.get("interpretation") or {}).get("clarifications") or [])
        if issues:
            tail += "；仍需澄清：" + "；".join(issues)
    return "，".join(parts) + "，" + tail + "。"


def assemble_item(root: dict, chain: list[dict], docks: dict[str, dict],
                  matches_by_node: dict[int, list[dict]],
                  sample_reg: dict | None, supplement_by_child: dict[int, dict]) -> dict:
    tail = chain[-1]
    current_matches = matches_by_node.get(tail["id"], [])
    intent = tail.get("interpretation") or root.get("interpretation") or {}
    history = []
    for round_no, node in enumerate(chain[1:], start=1):
        node_matches = matches_by_node.get(node["id"], [])
        reg = supplement_by_child.get(node["id"])
        history.append({
            "round": round_no,
            "supplement_key": reg["supplement_key"] if reg else None,
            "wave": reg["wave"] if reg else None,
            "inquiry_id": node["id"],
            "target_inquiry_id": node["previous_id"],
            "recorded_at": _iso(reg["arrived_at"]) if reg else _iso(node["created_at"]),
            "ingested_at": _iso(reg["ingested_at"]) if reg else _iso(node["created_at"]),
            "departure": _dock_ref(node.get("explicit_departure"), docks),
            "arrival": _dock_ref(node.get("explicit_arrival"), docks),
            "state": node["state"],
            "match_codes": [m["code"] for m in node_matches],
            "note": _trace_note(round_no, node, docks, node_matches),
        })
    current_docks = _current_docks(tail, docks)
    clarifications = intent.get("clarifications") or []
    item = {
        "sample_key": sample_reg["sample_key"] if sample_reg else None,
        "passenger_ref": sample_reg["passenger_ref"] if sample_reg else None,
        "root_inquiry_id": root["id"],
        "utterance": root["utterance"],
        "service_day": _iso(root["service_day"]),
        "context_scope": root["context_scope"],
        "submitted_at": _iso(root["created_at"]),
        "chain_inquiry_ids": [node["id"] for node in chain],
        "supplement_rounds": len(history),
        "current_inquiry_id": tail["id"],
        "status": tail["state"],
        "status_label": STATUS_LABELS.get(tail["state"], tail["state"]),
        "pending_clarification": tail["state"] == InquiryState.CLARIFY.value,
        "current_docks": current_docks,
        "travel_window": {
            "day": intent.get("day"),
            "start_minute": intent.get("start_minute"),
            "end_minute": intent.get("end_minute"),
            "vehicle": intent.get("vehicle"),
        } if intent else None,
        "clarifications": clarifications,
        "match_count": len(current_matches),
        "sailings": current_matches,
        "history": history,
    }
    return item


def summarize(items: list[dict]) -> dict:
    status_counts: dict[str, int] = {}
    utterance_owners: dict[str, set[int]] = {}
    passenger_refs: set[str] = set()
    supplement_records = 0
    multi_round = 0
    hit_roots = 0
    pending = 0
    for item in items:
        status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
        utterance_owners.setdefault(item["utterance"], set()).add(item["root_inquiry_id"])
        if item["passenger_ref"]:
            passenger_refs.add(item["passenger_ref"])
        supplement_records += item["supplement_rounds"]
        if item["supplement_rounds"] >= 2:
            multi_round += 1
        if item["match_count"] > 0:
            hit_roots += 1
        if item["pending_clarification"]:
            pending += 1
    duplicate_groups = {text: sorted(ids) for text, ids in utterance_owners.items() if len(ids) > 1}
    return {
        "root_count": len(items),
        "current_status_counts": status_counts,
        "pending_clarify_roots": pending,
        "roots_with_supplement_history": sum(1 for i in items if i["supplement_rounds"] > 0),
        "multi_round_chains": multi_round,
        "supplement_record_count": supplement_records,
        "roots_with_sailings": hit_roots,
        "distinct_passenger_refs": len(passenger_refs),
        "duplicate_utterance_groups": len(duplicate_groups),
        "duplicate_utterance_rows": sum(len(ids) for ids in duplicate_groups.values()),
        "duplicate_utterance_examples": [
            {"utterance": text, "root_inquiry_ids": ids}
            for text, ids in list(duplicate_groups.items())[:10]
        ],
    }


def build_handover_report(conn, *, sample_keys=None, root_ids=None) -> dict:
    """构建交班报告负载（含逐条现行码头/状态/补问经过），并计时。"""
    started = time.perf_counter()
    inquiries = fetch_inquiries(conn)
    docks = fetch_dock_map(conn)
    sample_registry, supplement_by_child = fetch_registries(conn)

    children: dict[int, list[dict]] = {}
    roots: list[dict] = []
    for row in inquiries:
        if row["previous_id"] is None:
            roots.append(row)
        else:
            children.setdefault(row["previous_id"], []).append(row)

    wanted_keys = set(sample_keys) if sample_keys is not None else None
    wanted_roots = set(root_ids) if root_ids is not None else None

    tail_ids: set[int] = set()
    chains: list[tuple[dict, list[dict], dict | None]] = []
    for root in sorted(roots, key=lambda r: r["id"]):
        reg = sample_registry.get(root["id"])
        if wanted_keys is not None and (reg is None or reg["sample_key"] not in wanted_keys):
            continue
        if wanted_roots is not None and root["id"] not in wanted_roots:
            continue
        chain = build_chain(root, children)
        chains.append((root, chain, reg))
        tail_ids.add(chain[-1]["id"])
        for node in chain[1:]:
            tail_ids.add(node["id"])

    matches_by_node = fetch_matches_by_inquiry(conn, tail_ids)

    items = [
        assemble_item(root, chain, docks, matches_by_node, reg, supplement_by_child)
        for root, chain, reg in chains
    ]
    items.sort(key=lambda item: item["root_inquiry_id"])
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    summary = summarize(items)
    canonical = json.dumps(items, ensure_ascii=False, sort_keys=True, default=str)
    report_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {
        "report_id": report_id,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "query_elapsed_ms": elapsed_ms,
        "performance_limit_ms": 2000,
        "summary": summary,
        "items": items,
    }


def _root_of(by_id: dict[int, dict], inquiry_id: int) -> dict | None:
    current = by_id.get(inquiry_id)
    seen = set()
    while current is not None and current["previous_id"] is not None:
        if current["id"] in seen:
            return None
        seen.add(current["id"])
        current = by_id.get(current["previous_id"])
    return current


def build_handover_item(conn, root_or_node_id: int) -> dict:
    """回读单条：接受链根或链上任意节点 id，返回其所属原始问句的现行结果。"""
    inquiries = fetch_inquiries(conn)
    by_id = {row["id"]: row for row in inquiries}
    root = _root_of(by_id, root_or_node_id)
    if root is None:
        raise DomainError(404, "查询不存在")
    report = build_handover_report(conn, root_ids={root["id"]})
    if not report["items"]:
        raise DomainError(404, "交班记录不存在")
    return report["items"][0]
