"""确定性的 300 条原问句 + 补码头记录交班 workload。

驱动方式与 HTTP 三入口完全同构：

1. 提交：``domain.inquiries.create``（``POST /inquiries`` 的同一函数）入队；
2. 处理：``core.queue_worker.perform_one``（worker 同一取任务/执行路径）回写状态；
3. 回读：``domain.handover.build_handover_item`` 读取候选与现行链尾；
4. 补码头：``domain.inquiries.resolve``（``POST /inquiries/{id}/resolve`` 的同一函数）
   追加唯一子问句，再排空任务。

幂等与续跑：每条样本有稳定业务编号 ``HQ-0001``（不是话术哈希），每条补问有
``HQ-0001-R1`` 编号并写入台账；重跑/续跑按编号跳过，数据库还有“一父一子”
唯一索引兜底，绝不新增样本。两位旅客话术完全相同也拥有不同编号与 passenger_ref。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from core.db import transaction
from core.queue_worker import perform_one
from domain.handover import build_handover_item
from domain.inquiries import create, resolve

BATCH_PREFIX = "HQ"
SERVICE_DAY = date(2026, 12, 4)
ANCHOR_DAY = date(2026, 12, 3)  # 配合“明天/明早”落到 2026-12-04 演示班次日
CN_TZ = timezone(timedelta(hours=8))

# 晨班队列叙事块：HQ-0001..HQ-0040 全部是待澄清问句；
# first 波只补 HQ-0001..HQ-0020（处理二十条），HQ-0021..HQ-0040 的补码头晚到。
QUEUE_BLOCK_SIZE = 40
QUEUE_FIRST_WAVE_SIZE = 20
TOTAL_SAMPLES = 300


@dataclass(frozen=True)
class RoundChoice:
    role: str  # "departure" | "arrival"
    code: str


@dataclass(frozen=True)
class SampleSpec:
    key: str
    passenger_ref: str
    utterance: str
    service_day: date
    wave: str  # 补码头记录到达波次："first" | "late"
    choices: tuple[RoundChoice, ...]
    arrived_at: datetime


def _bike_suffix(with_bike: bool) -> str:
    return "，带自行车" if with_bike else ""


def build_specs(total: int = TOTAL_SAMPLES) -> list[SampleSpec]:
    """生成 deterministic 场景；索引即样本序号，重跑生成完全相同的计划。"""
    specs: list[SampleSpec] = []
    for i in range(total):
        key = f"{BATCH_PREFIX}-{i + 1:04d}"
        passenger_ref = f"P-{i + 1:04d}"
        arrived = datetime(2026, 12, 4, 7, 0, tzinfo=CN_TZ) + timedelta(minutes=i * 2)

        if i < QUEUE_BLOCK_SIZE:
            # 40 条晨班待澄清队列：出发码头唯一，到达“石港”有东/岛两个候选。
            with_bike = (i % 3 == 0)
            if i % 2 == 0:
                utterance = f"早上从南岸去石港{_bike_suffix(with_bike)}"
            else:
                utterance = f"早上从南湾渡口去石港{_bike_suffix(with_bike)}"
            choice_east = (i % 2 == 0)
            choice = RoundChoice("arrival", "STONE_E" if choice_east else "STONE_I")
            wave = "first" if i < QUEUE_FIRST_WAVE_SIZE else "late"
            specs.append(SampleSpec(key, passenger_ref, utterance, SERVICE_DAY, wave,
                                    (choice,), arrived))
            continue

        j = i - QUEUE_BLOCK_SIZE  # 0..259
        r = j % 10
        if r == 0:
            utterance, day, choices = "明天早上从南湾渡口去石港东，带自行车", ANCHOR_DAY, ()
        elif r == 1:
            utterance, day, choices = "早上从南湾渡口去石港东，带自行车", SERVICE_DAY, ()
        elif r == 2:
            utterance, day, choices = "明早从南湾渡口去石港东，带自行车", ANCHOR_DAY, ()
        elif r == 3:
            # 8 点前半开区间 [06:00? 实际 360..480) + 自行车：07:50 无车位、08:10 越界 -> no_sailing
            utterance, day, choices = "早上8点前从南湾渡口去石港东，带自行车", SERVICE_DAY, ()
        elif r == 4:
            # 步行早班：07:50 与 08:10 两班
            utterance, day, choices = "早上从南湾渡口去石港东", SERVICE_DAY, ()
        elif r == 5:
            utterance, day, choices = "早上从南岸去石港", SERVICE_DAY, (
                RoundChoice("arrival", "STONE_E"),)
        elif r == 6:
            utterance, day, choices = "早上从南岸去石港", SERVICE_DAY, (
                RoundChoice("arrival", "STONE_I"),)
        elif r == 7:
            utterance, day, choices = "早上从南岸去石港，带自行车", SERVICE_DAY, (
                RoundChoice("arrival", "STONE_E"),)
        elif r == 8:
            # “南渡”尚未进入发布词表：第一轮确认到达石港东，第二轮补出发南湾(SOUTH)，
            # 形成两轮补问链（对应 README 的南渡→石港东晨班场景）。
            utterance, day, choices = "从南渡去石港", SERVICE_DAY, (
                RoundChoice("arrival", "STONE_E"),
                RoundChoice("departure", "SOUTH"),
            )
        else:  # r == 9
            if j % 2 == 0:
                utterance, day, choices = "从石港东到南湾渡口", SERVICE_DAY, ()
            else:
                # 下午窗口 [12:00,18:00)，白汐→石港东仅 09:40 一班 -> no_sailing
                utterance, day, choices = "下午从白汐客运码头去石港东", SERVICE_DAY, ()
        specs.append(SampleSpec(key, passenger_ref, utterance, day, "first", choices, arrived))
    return specs


def expected_supplement_count(specs: list[SampleSpec]) -> int:
    return sum(len(spec.choices) for spec in specs)


def drain_jobs() -> int:
    """排空 PostgreSQL 任务队列（与独立 worker 的 perform_one 同一实现）。"""
    processed = 0
    while perform_one():
        processed += 1
    return processed


def get_actor_id(conn, username: str = "operator") -> int:
    row = conn.execute("SELECT id FROM users WHERE username=%s", (username,)).fetchone()
    if row is None:
        raise RuntimeError("缺少 operator 账号，请先执行 python -m scripts.seed_demo")
    return row["id"]


def ensure_root(spec: SampleSpec, actor_id: int) -> int:
    """提交原始问句并登记稳定样本编号；已登记则直接返回（续跑不新增样本）。"""
    with transaction() as conn:
        existing = conn.execute(
            "SELECT root_inquiry_id FROM handover_sample_registry WHERE sample_key=%s",
            (spec.key,),
        ).fetchone()
        if existing is not None:
            return existing["root_inquiry_id"]
        created = create(
            conn, utterance=spec.utterance, service_day=spec.service_day,
            context_scope=None, actor=actor_id,
        )
        root_id = created["id"]
        conn.execute(
            """INSERT INTO handover_sample_registry
                   (sample_key,passenger_ref,root_inquiry_id,utterance,service_day)
               VALUES (%s,%s,%s,%s,%s)""",
            (spec.key, spec.passenger_ref, root_id, spec.utterance, spec.service_day),
        )
        return root_id


def _supplement_done(conn, supplement_key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM handover_supplement_registry WHERE supplement_key=%s",
        (supplement_key,),
    ).fetchone() is not None


def apply_round(spec: SampleSpec, round_no: int, choice: RoundChoice, actor_id: int) -> bool:
    """回读当前链尾并提交一轮补码头，同时登记补问记录；幂等。"""
    supplement_key = f"{spec.key}-R{round_no}"
    with transaction() as conn:
        if _supplement_done(conn, supplement_key):
            return False
        reg = conn.execute(
            "SELECT root_inquiry_id FROM handover_sample_registry WHERE sample_key=%s",
            (spec.key,),
        ).fetchone()
        if reg is None:
            raise RuntimeError(f"样本 {spec.key} 尚未提交")
        item = build_handover_item(conn, reg["root_inquiry_id"])
        tail_id = item["current_inquiry_id"]
        if item["status"] != "clarify":
            # 链尾已终态（可能由其他轮次/晚到记录完成），不重复补问。
            return False
        departure = choice.code if choice.role == "departure" else None
        arrival = choice.code if choice.role == "arrival" else None
        child = resolve(conn, tail_id, departure, arrival, actor_id)
        child_id = child["id"]
        arrived_at = spec.arrived_at + timedelta(minutes=round_no * 7)
        conn.execute(
            """INSERT INTO handover_supplement_registry
                   (supplement_key,sample_key,round_no,wave,target_inquiry_id,
                    child_inquiry_id,departure,arrival,arrived_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (supplement_key, spec.key, round_no, spec.wave, tail_id, child_id,
             departure, arrival, arrived_at),
        )
    return True


def ingest_spec(spec: SampleSpec, actor_id: int) -> dict:
    root_id = ensure_root(spec, actor_id)
    jobs = drain_jobs()  # 处理链根的解释任务
    rounds_applied = 0
    for round_no, choice in enumerate(spec.choices, start=1):
        if apply_round(spec, round_no, choice, actor_id):
            rounds_applied += 1
            jobs += drain_jobs()  # 多轮链需等子问句解释完成，下一轮才能回读链尾
    return {"key": spec.key, "root_id": root_id, "rounds_applied": rounds_applied,
            "jobs_processed": jobs}


def ingest_wave(wave: str, specs: list[SampleSpec] | None = None) -> dict:
    """摄入一个波次。

    ``first``：提交全部 300 条原问句，并完成 first 波样本的补码头；
    ``late`` ：保证 300 条原问句在册，仅补 late 波（HQ-0021..HQ-0040）的记录；
    ``all``  ：两波全部完成（重跑/验收用，全程幂等）。
    """
    if wave not in {"first", "late", "all"}:
        raise ValueError(f"未知波次 {wave}")
    specs = specs or build_specs()
    with transaction() as conn:
        actor_id = get_actor_id(conn)

    rounds = 0
    jobs = 0
    for spec in specs:
        if wave == "all" or spec.wave == wave:
            # 该波次负责的样本：提交根（幂等）并完成其全部补问轮次。
            result = ingest_spec(spec, actor_id)
            rounds += result["rounds_applied"]
            jobs += result["jobs_processed"]
        else:
            # 其他波次的样本：仅保证 300 条原问句已提交，补码头记录等待对应波次。
            ensure_root(spec, actor_id)
    jobs += drain_jobs()  # 排空仅提交根所产生的解释任务
    return {"wave": wave, "roots_total": len(specs), "rounds_applied": rounds,
            "jobs_processed": jobs, "spec_total": len(specs)}


def registry_counts(conn) -> dict:
    samples = conn.execute("SELECT count(*) c FROM handover_sample_registry").fetchone()["c"]
    supplements = conn.execute(
        "SELECT count(*) c FROM handover_supplement_registry").fetchone()["c"]
    by_wave = {
        row["wave"]: row["c"]
        for row in conn.execute(
            "SELECT wave,count(*) c FROM handover_supplement_registry GROUP BY wave"
        ).fetchall()
    }
    inquiries = conn.execute("SELECT count(*) c FROM ferry_inquiries").fetchone()["c"]
    return {"samples": samples, "supplements": supplements, "supplements_by_wave": by_wave,
            "inquiry_nodes": inquiries}
