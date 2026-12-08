"""交班修复与 300 条口径的验收测试（真实 PostgreSQL + 领域函数 + 同一 worker 路径）。"""

from datetime import date
from pathlib import Path
import time

import pytest

from core.db import transaction
from core.errors import DomainError
from domain.handover import build_handover_item, build_handover_report
from domain.handover_batch import (
    build_specs,
    drain_jobs,
    expected_supplement_count,
    get_actor_id,
    ingest_wave,
    registry_counts,
)
from domain.inquiries import create, list_inquiries, queue_summary, resolve
from domain.travel_contracts import InquiryState
from scripts.handover_pipeline import write_report_files


def _actor() -> int:
    with transaction() as conn:
        return get_actor_id(conn)


def _submit_many(utterance: str, day, count: int, actor: int) -> list[int]:
    ids = []
    for _ in range(count):
        with transaction() as conn:
            row = create(conn, utterance=utterance, service_day=day,
                         context_scope=None, actor=actor)
            ids.append(row["id"])
    drain_jobs()
    return ids


def test_clarify_queue_leaves_after_dock_supplement():
    """四十条处理二十条：修复后 clarify 队列只显示仍待补问的 20 条。"""
    actor = _actor()
    utterance = "【TEST-QUEUE】早上从南岸去石港"
    ids = _submit_many(utterance, date(2026, 12, 4), 40, actor)
    assert len(ids) == 40

    with transaction() as conn:
        rows, total = list_inquiries(conn, InquiryState.CLARIFY, 500, 0)
        summary = queue_summary(conn)
    assert total == 40 and len(rows) == 40
    assert summary["clarify_pending"] == 40
    # 旧口径（裸 state='clarify'）此时也确为 40： bug 复现基线
    with transaction() as conn:
        raw_clarify = conn.execute(
            "SELECT count(*) c FROM ferry_inquiries WHERE state='clarify'").fetchone()["c"]
    assert raw_clarify >= 40

    # 处理（补码头）前 20 条
    for pid in ids[:20]:
        with transaction() as conn:
            resolve(conn, pid, None, "STONE_E", actor)
    drain_jobs()

    with transaction() as conn:
        rows, total = list_inquiries(conn, InquiryState.CLARIFY, 500, 0)
        summary = queue_summary(conn)
        # 原问句快照未被改写：40 个根仍是 clarify
        roots_still_clarify = conn.execute(
            "SELECT count(*) c FROM ferry_inquiries WHERE id = ANY(%s) AND state='clarify'",
            (ids,),
        ).fetchone()["c"]
        child_states = conn.execute(
            "SELECT state, count(*) c FROM ferry_inquiries WHERE previous_id = ANY(%s) GROUP BY state",
            (ids[:20],),
        ).fetchall()

    pending_ids = {row["id"] for row in rows}
    assert total == 20
    assert pending_ids == set(ids[20:])  # 已补的 20 条离开队列，未处理的 20 条仍在
    assert summary["clarify_pending"] == 20
    assert summary["clarify_answered"] == 20
    assert roots_still_clarify == 40  # 历史快照保留
    assert {row["state"] for row in child_states} == {"ready"}


def test_same_utterance_two_passengers_count_as_two():
    """两位旅客说同样的话仍是两条独立原问句，回读给出两条现行结果。"""
    actor = _actor()
    utterance = "【TEST-DUP】明天早上从南湾渡口去石港东，带自行车"
    ids = _submit_many(utterance, date(2026, 12, 3), 2, actor)

    with transaction() as conn:
        report = build_handover_report(conn)
    matches = [item for item in report["items"] if item["utterance"] == utterance]
    assert {item["root_inquiry_id"] for item in matches} == set(ids)
    assert len(matches) == 2
    for item in matches:
        assert item["status"] == "ready"
        assert item["current_docks"]["departure"]["code"] == "SOUTH"
        assert item["current_docks"]["arrival"]["code"] == "STONE_E"
        assert [s["code"] for s in item["sailings"]] == ["SW-E-081"]


def test_two_round_supplement_chain_and_full_history():
    """南渡（未入词表）→ 石港东 → 补出发 SOUTH：两轮补问经过完整可查。"""
    actor = _actor()
    [root_id] = _submit_many("【TEST-CHAIN】从南渡去石港", date(2026, 12, 4), 1, actor)

    with transaction() as conn:
        root = conn.execute(
            "SELECT state,interpretation FROM ferry_inquiries WHERE id=%s", (root_id,)
        ).fetchone()
    assert root["state"] == "clarify"
    assert root["interpretation"]["docks"]["arrival"]["candidates"] == ["STONE_E", "STONE_I"]
    assert root["interpretation"]["docks"]["departure"]["candidates"] == []

    with transaction() as conn:
        first_child = resolve(conn, root_id, None, "STONE_E", actor)
    drain_jobs()

    with transaction() as conn:
        mid = conn.execute(
            "SELECT state FROM ferry_inquiries WHERE id=%s", (first_child["id"],)
        ).fetchone()
    assert mid["state"] == "clarify"  # 出发码头仍未补

    with transaction() as conn:
        resolve(conn, first_child["id"], "SOUTH", None, actor)
    drain_jobs()

    with transaction() as conn:
        item = build_handover_item(conn, root_id)
        # 传入链上子节点 id 也能归一回同一条原始问句
        item_by_child = build_handover_item(conn, first_child["id"])
    assert item_by_child["root_inquiry_id"] == root_id
    assert item["root_inquiry_id"] == root_id
    assert item["supplement_rounds"] == 2
    assert item["status"] == "ready"
    assert item["current_docks"]["departure"]["code"] == "SOUTH"
    assert item["current_docks"]["arrival"]["code"] == "STONE_E"
    codes = [s["code"] for s in item["sailings"]]
    assert "SW-E-081" in codes and "SW-E-132" in codes
    assert [h["round"] for h in item["history"]] == [1, 2]
    assert item["history"][0]["arrival"]["code"] == "STONE_E"
    assert item["history"][1]["departure"]["code"] == "SOUTH"
    assert "第1轮补码头" in item["history"][0]["note"]


def test_duplicate_resolve_on_same_clarify_is_rejected():
    actor = _actor()
    [root_id] = _submit_many("【TEST-DUPRES】早上从南岸去石港", date(2026, 12, 4), 1, actor)
    with transaction() as conn:
        resolve(conn, root_id, None, "STONE_E", actor)
    drain_jobs()
    with pytest.raises(DomainError) as exc:
        with transaction() as conn:
            resolve(conn, root_id, None, "STONE_I", actor)
    assert exc.value.status == 409


def test_handover_300_performance_idempotency_and_snapshots(tmp_path):
    specs = build_specs(300)
    assert len({s.key for s in specs}) == 300
    expected_supplements = expected_supplement_count(specs)
    assert expected_supplements == 170  # 40 队列块 + 78 单轮 + 52 两轮

    ingest_wave("all", specs)
    with transaction() as conn:
        counts_a = registry_counts(conn)
        keys = [r["sample_key"] for r in conn.execute(
            "SELECT sample_key FROM handover_sample_registry ORDER BY sample_key")]
    assert counts_a["samples"] == 300
    assert counts_a["supplements"] == expected_supplements
    assert counts_a["inquiry_nodes"] == 300 + expected_supplements

    # 重跑：不新增样本/节点
    ingest_wave("all", specs)
    with transaction() as conn:
        counts_b = registry_counts(conn)
        started = time.perf_counter()
        report = build_handover_report(conn, sample_keys=keys)
        external_ms = (time.perf_counter() - started) * 1000
    assert counts_b == counts_a
    assert len(report["items"]) == 300
    assert report["query_elapsed_ms"] < 2000
    assert external_ms < 2000  # 三百条交班结果 2 秒内可查
    assert report["summary"]["supplement_record_count"] == expected_supplements
    assert report["summary"]["duplicate_utterance_groups"] >= 1
    assert report["summary"]["duplicate_utterance_rows"] >= 100  # 模板重复话术均为独立两条

    # 内容寻址快照：重复写出同名标签快照不被改写
    paths = write_report_files(report, tmp_path, label="unit-shift")
    labeled = Path(paths["labeled"])
    first_bytes = labeled.read_bytes()
    paths2 = write_report_files(report, tmp_path, label="unit-shift")
    assert Path(paths2["labeled"]).read_bytes() == first_bytes
    assert paths2["label_preserved"] is True
    assert Path(paths["archive_json"]).exists()
