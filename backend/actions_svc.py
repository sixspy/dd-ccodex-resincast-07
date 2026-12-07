"""动作向 API：开浇注、占模具、状态推进。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.casting import jobs as job_svc
from backend.config import (
    JOB_STATUS_CURING,
    JOB_STATUS_DEMOLD,
    JOB_STATUS_DRAFT,
    JOB_STATUS_POURING,
    JOB_STATUS_SCRAP,
    JOB_STATUS_SHADOW,
)
from backend.cure import bays as bay_svc
from backend.db import utc_now
from backend.inventory import pails as pail_svc
from backend.rules import RuleError, require_non_empty, require_positive
from backend import validators as vld

# 甲写法口径：占模挂牌与模具正式占用在同一数据库事务内提交，
# 并发双路由 mold_claims 的部分唯一索引在提交点原子裁决。
CLAIM_RACE_MESSAGE = "同模具双路抢占用：已有活动占用"


def _active_claim_row(conn: sqlite3.Connection, mold_id: int, job_id: int | None = None):
    sql = "SELECT * FROM mold_claims WHERE mold_id = ? AND active = 1"
    params: tuple = (mold_id,)
    if job_id is not None:
        sql += " AND job_id <> ?"
        params = (mold_id, job_id)
    return conn.execute(sql, params).fetchone()


def claim_mold(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    lane: str,
    operator: str,
) -> dict[str, Any]:
    lane_val = vld.lint_lane(require_non_empty(lane, "车道不能为空"))
    try:
        # BEGIN IMMEDIATE：进场即取写锁，把“查占用—插牌—改模具态”
        # 收成一个串行化事务，杜绝两路同时读空后双双插入。
        conn.execute("BEGIN IMMEDIATE")
        mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
        if not mold:
            raise RuleError("模具不存在")
        job = job_svc.get_job(conn, job_id)
        if int(job["mold_id"]) != int(mold_id):
            raise RuleError("工单与模具不匹配")
        if _active_claim_row(conn, mold_id, job_id):
            raise RuleError(CLAIM_RACE_MESSAGE)
        own = conn.execute(
            """
            SELECT * FROM mold_claims
            WHERE mold_id = ? AND job_id = ? AND active = 1
            """,
            (mold_id, job_id),
        ).fetchone()
        if own:
            conn.rollback()  # 幂等重入：无写入，结束事务释放写锁
            return {"ok": True, "claim_id": own["id"], "message": "已占用"}
        now = utc_now()
        try:
            cur = conn.execute(
                """
                INSERT INTO mold_claims
                    (mold_id, job_id, lane, claimed_by, claimed_at, active, confirmed)
                VALUES (?,?,?,?,?,1,1)
                """,
                (mold_id, job_id, lane_val, operator, now),
            )
        except sqlite3.IntegrityError as exc:
            # 唯一索引在提交点兜底：后到一路整笔驳回，正式占用行零改。
            raise RuleError(CLAIM_RACE_MESSAGE) from exc
        conn.execute(
            "UPDATE molds SET status = '占用', last_job_id = ? WHERE id = ?",
            (job_id, mold_id),
        )
        job_svc.append_timeline(conn, job_id, "占模", f"模具 {mold['mold_code']} 车道 {lane_val}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"ok": True, "claim_id": cur.lastrowid}


def place_shadow_claim(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    lane: str,
    operator: str,
) -> dict[str, Any]:
    """乙写法：尚未确认的占模只留影子条，正式占用栏保持空闲。"""
    lane_val = vld.lint_lane(require_non_empty(lane, "车道不能为空"))
    try:
        conn.execute("BEGIN IMMEDIATE")
        mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
        if not mold:
            raise RuleError("模具不存在")
        job = job_svc.get_job(conn, job_id)
        if int(job["mold_id"]) != int(mold_id):
            raise RuleError("工单与模具不匹配")
        if _active_claim_row(conn, mold_id):
            raise RuleError(CLAIM_RACE_MESSAGE)
        now = utc_now()
        try:
            cur = conn.execute(
                """
                INSERT INTO mold_claims
                    (mold_id, job_id, lane, claimed_by, claimed_at, active, confirmed)
                VALUES (?,?,?,?,?,1,0)
                """,
                (mold_id, job_id, lane_val, operator, now),
            )
        except sqlite3.IntegrityError as exc:
            raise RuleError(CLAIM_RACE_MESSAGE) from exc
        # 升正前正式占用栏仍空：molds.status 不动。
        job_svc.append_timeline(
            conn, job_id, "影子占模", f"模具 {mold['mold_code']} 车道 {lane_val} 待确认"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"ok": True, "claim_id": cur.lastrowid, "confirmed": 0}


def confirm_shadow_claim(
    conn: sqlite3.Connection, *, job_id: int, operator: str
) -> dict[str, Any]:
    """影子条确认归属本工单后原子升正：同一事务内翻 confirmed 并占正式栏。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        claim = conn.execute(
            "SELECT * FROM mold_claims WHERE job_id = ? AND active = 1",
            (job_id,),
        ).fetchone()
        if not claim:
            raise RuleError("无影子占模可确认")
        if int(claim["confirmed"]) == 1:
            conn.rollback()  # 已升正：无写入，结束事务释放写锁
            return {"ok": True, "claim_id": claim["id"], "message": "已是正式占用"}
        # 升正前再核一次：唯一索引保证同模没有第二张活动牌
        rival = _active_claim_row(conn, int(claim["mold_id"]), job_id)
        if rival:
            raise RuleError(CLAIM_RACE_MESSAGE)
        conn.execute(
            "UPDATE mold_claims SET confirmed = 1 WHERE id = ?", (claim["id"],)
        )
        conn.execute(
            "UPDATE molds SET status = '占用', last_job_id = ? WHERE id = ?",
            (job_id, claim["mold_id"]),
        )
        job_svc.append_timeline(conn, job_id, "占模确认", "影子占模已升正为正式占用")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"ok": True, "claim_id": claim["id"], "confirmed": 1}


def release_mold_claim(conn: sqlite3.Connection, job_id: int, operator: str) -> None:
    rows = conn.execute(
        "SELECT * FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchall()
    if not rows:
        return
    now = utc_now()
    for row in rows:
        conn.execute(
            """
            UPDATE mold_claims SET active = 0, released_at = ? WHERE id = ?
            """,
            (now, row["id"]),
        )
        conn.execute(
            "UPDATE molds SET status = '空闲' WHERE id = ?", (row["mold_id"],)
        )
    job_svc.append_timeline(conn, job_id, "释模", "模具占用已释放")
    conn.commit()


def start_pour(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    vacuum_kpa: float,
    clamp_ok: bool,
    operator: str,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_DRAFT, JOB_STATUS_POURING):
        raise RuleError("当前状态不允许开浇注")
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (job["mold_id"],)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    if not int(mold["vacuum_line_ok"]):
        raise RuleError("真空未达线禁开浇注")
    vac = vld.check_vacuum_reading(require_positive(vacuum_kpa, "真空度读数无效"))
    claim = conn.execute(
        "SELECT id FROM mold_claims WHERE job_id = ? AND active = 1 AND confirmed = 1",
        (job_id,),
    ).fetchone()
    if not claim:
        raise RuleError("须先占模具并确认占用后再开浇注")
    if not clamp_ok or not int(mold["clamp_sensor_ok"]):
        raise RuleError("模具未合模到位禁开浇注")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET status = ?, vacuum_kpa = ?, clamp_ok = 1, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (JOB_STATUS_POURING, vac, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "开浇注", f"真空 {vac} kPa")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def record_pour_weight(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    pour_weight_g: float,
    return_weight_g: float | None,
    operator: str,
    same_pen: bool = True,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("仅浇注中可记重量")
    if not int(job["clamp_ok"]):
        raise RuleError("模具未合模到位禁记浇注重量")
    pw = vld.check_pour_weight(require_positive(pour_weight_g, "浇注重量须为正"))
    rw = 0.0
    if return_weight_g is not None:
        rw = require_positive(return_weight_g, "回称重量须为正")
        if not same_pen:
            raise RuleError("浇注重量与余料回称须同笔对齐")
    if int(job["archived"]):
        raise RuleError("浇注归档后禁改配比点")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET pour_weight_g = ?, return_weight_g = ?, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (pw, rw, now, operator, job_id),
    )
    if job.get("pail_id"):
        used_kg = pw / 1000.0
        pail_svc.deduct_remain(conn, int(job["pail_id"]), used_kg, operator)
    job_svc.append_timeline(conn, job_id, "称重", f"浇注 {pw}g 回称 {rw}g")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def enter_curing(
    conn: sqlite3.Connection, job_id: int, bay_id: int, operator: str
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("须先完成浇注段")
    if float(job["pour_weight_g"]) <= 0:
        raise RuleError("缺少浇注重量")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_CURING, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "固化", "进入固化计时")
    conn.commit()
    bay_svc.assign_job_to_bay(conn, bay_id=bay_id, job_id=job_id, operator=operator)
    return job_svc.get_job(conn, job_id)


def enter_demold(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_CURING:
        raise RuleError("须固化完成后方可待脱模")
    now = utc_now()
    if job.get("bay_id"):
        bay_svc.release_bay(conn, int(job["bay_id"]), operator)
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_DEMOLD, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "待脱模", "固化结束等待脱模")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def handle_wrong_pour(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    mode: str,
    operator: str,
) -> dict[str, Any]:
    """错浇处置：整模报废或影子隔离择一。"""
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("错浇处置仅适用于浇注或固化段")
    if mode not in ("scrap", "shadow"):
        raise RuleError("须选择整模报废或影子隔离")
    now = utc_now()
    st = JOB_STATUS_SCRAP if mode == "scrap" else JOB_STATUS_SHADOW
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ?, note = ?
        WHERE id = ?
        """,
        (st, now, operator, f"错浇处置:{mode}", job_id),
    )
    release_mold_claim(conn, job_id, operator)
    job_svc.append_timeline(conn, job_id, "错浇", st)
    conn.commit()
    return job_svc.get_job(conn, job_id)


def pre_demold_gate_for_next(
    conn: sqlite3.Connection, mold_id: int, operator: str
) -> None:
    """脱模未点检禁开下一模：检查同模具上一工单。"""
    mold = conn.execute("SELECT last_job_id FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold or not mold["last_job_id"]:
        return
    prev = conn.execute(
        "SELECT demold_checked, status FROM casting_jobs WHERE id = ?",
        (mold["last_job_id"],),
    ).fetchone()
    if not prev:
        return
    if prev["status"] == JOB_STATUS_DEMOLD and not int(prev["demold_checked"]):
        raise RuleError("脱模未点检禁开下一模")