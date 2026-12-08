"""Persist original questions, follow-up choices, and their ranked results.

链路口径：``POST /inquiries`` 提交的是原始问句（链根，``previous_id IS NULL``）；
每次补码头都在原澄清节点下追加一条子问句，原问句的槽位快照保持不变。
一条澄清节点至多有一条补问子节点（应用加锁 + 部分唯一索引双重保证），
因此一条原始出行问句始终只有一条现行结果链，而完整补问经过可逐节回读。
"""

from core.errors import DomainError
from core.jobs import enqueue
from domain.network import SAILING_DOCKS, SAILING_FIELDS
from domain.travel_contracts import InquiryState


def create(conn, *, utterance, service_day, context_scope, actor, previous=None,
           departure=None, arrival=None):
    row = conn.execute(
        """INSERT INTO ferry_inquiries(utterance,service_day,context_scope,requested_by,
                                      previous_id,explicit_departure,explicit_arrival)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id,state""",
        (utterance, service_day, context_scope, actor, previous, departure, arrival),
    ).fetchone()
    return {**row, "job": enqueue(conn, "interpret_ferry_question", {"inquiry": row["id"]})}


def resolve(conn, previous_id, departure, arrival, actor):
    """对一条待澄清节点补码头：校验候选后追加唯一子问句。

    已被补问过的节点再次提交会返回 409——这是“重跑/重复提交不新增样本”的
    数据库内保证；晚到的补码头应针对当前链尾的新澄清节点发起，而不是改写旧节点。
    """
    original = conn.execute(
        """SELECT id,utterance,service_day,context_scope,state,interpretation
           FROM ferry_inquiries WHERE id=%s FOR UPDATE""",
        (previous_id,),
    ).fetchone()
    if original is None:
        raise DomainError(404, "原查询不存在")
    if original["state"] != InquiryState.CLARIFY:
        raise DomainError(409, "只有待澄清查询接受补充码头")
    if not departure and not arrival:
        raise DomainError(422, "请至少补充一个码头")
    if original["interpretation"]["input_issues"]:
        raise DomainError(409, "先用新查询修正出行日期、钟点或车辆描述")
    existing = conn.execute(
        "SELECT id FROM ferry_inquiries WHERE previous_id=%s LIMIT 1",
        (previous_id,),
    ).fetchone()
    if existing is not None:
        raise DomainError(409, "该澄清查询已有补码头记录，现行结果唯一；请回读最新子问句后继续补充")
    for role, chosen in (("departure", departure), ("arrival", arrival)):
        if chosen is None:
            continue
        slot = original["interpretation"]["docks"][role]
        if slot["candidates"] and chosen not in slot["candidates"]:
            raise DomainError(409, "所选码头不在该查询的候选中")
        if not conn.execute("SELECT 1 FROM ferry_docks WHERE code=%s", (chosen,)).fetchone():
            raise DomainError(404, "所选码头不存在")
    return create(
        conn, utterance=original["utterance"], service_day=original["service_day"],
        context_scope=original["context_scope"], actor=actor, previous=previous_id,
        departure=departure, arrival=arrival,
    )


def inquiry_detail(conn, inquiry_id):
    inquiry = conn.execute(
        """SELECT id,previous_id,utterance,service_day,context_scope,state,interpretation,created_at
           FROM ferry_inquiries WHERE id=%s""",
        (inquiry_id,),
    ).fetchone()
    if inquiry is None:
        raise DomainError(404, "查询不存在")
    if inquiry["state"] == InquiryState.QUEUED:
        return {"inquiry": inquiry, "matches": []}
    matches = conn.execute(
        f"""SELECT m.rank,{SAILING_FIELDS} FROM ferry_inquiry_matches m
            JOIN ferry_sailings s ON s.code=m.sailing_code {SAILING_DOCKS}
            WHERE m.inquiry_id=%s ORDER BY m.rank""",
        (inquiry_id,),
    ).fetchall()
    return {"inquiry": inquiry, "matches": matches}


# 待澄清队列的链路口径：state='clarify' 且仍是链尾（没有补问子节点）。
# 原问句补完码头后，原节点保留 clarify 快照但不再进入队列，
# 因而“处理二十条、队列仍显示四十条”的计数失真被消除。
CLARIFY_PENDING_WHERE = """
    q.state = 'clarify'
    AND NOT EXISTS (
        SELECT 1 FROM ferry_inquiries c WHERE c.previous_id = q.id
    )
"""


def list_inquiries(conn, state: InquiryState | None, limit: int, offset: int):
    """分页列出问句；clarify 队列只返回当前真正等待补问的链尾节点。"""
    if state == InquiryState.CLARIFY:
        where = CLARIFY_PENDING_WHERE
        params: tuple = ()
        count_sql = f"SELECT count(*) AS c FROM ferry_inquiries q WHERE {where}"
        list_sql = f"""
            SELECT q.id,q.previous_id,q.utterance,q.state,q.service_day,q.created_at
            FROM ferry_inquiries q WHERE {where}
            ORDER BY q.id DESC LIMIT %s OFFSET %s
        """
        list_params = (limit, offset)
    else:
        where = "%s::text IS NULL OR state = %s"
        params = (state.value if state else None, state.value if state else None)
        count_sql = f"SELECT count(*) AS c FROM ferry_inquiries WHERE {where}"
        list_sql = """
            SELECT id,previous_id,utterance,state,service_day,created_at
            FROM ferry_inquiries WHERE """ + where + """
            ORDER BY id DESC LIMIT %s OFFSET %s
        """
        list_params = (*params, limit, offset)
    total = conn.execute(count_sql, params).fetchone()["c"]
    rows = conn.execute(list_sql, list_params).fetchall()
    return rows, total


def queue_summary(conn) -> dict:
    """队列计数：区分仍待补问的 clarify 链尾与已被补问回答的 clarify 原节点。"""
    row = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE state='queued') AS queued,
            count(*) FILTER (WHERE state='clarify'
                              AND NOT EXISTS (SELECT 1 FROM ferry_inquiries c
                                              WHERE c.previous_id=ferry_inquiries.id))
                AS clarify_pending,
            count(*) FILTER (WHERE state='clarify'
                              AND EXISTS (SELECT 1 FROM ferry_inquiries c
                                          WHERE c.previous_id=ferry_inquiries.id))
                AS clarify_answered,
            count(*) FILTER (WHERE state='ready') AS ready,
            count(*) FILTER (WHERE state='no_sailing') AS no_sailing,
            count(*) FILTER (WHERE previous_id IS NULL) AS root_count,
            count(*) AS node_count
        FROM ferry_inquiries
        """
    ).fetchone()
    return dict(row)
