"""resincast-07 甲写法守口：动作写口服务的正式占用原子性。

主链路：同模具双路抢占用（dual_lane_mold_race）。
场景：三通阀体模 MOLD-B-02（mold_id=2）已挂占用牌（蓝牌=工单 2），
第二条浇注线又来登记同一套模。

甲写法口径：占模挂牌与模具正式占用在同一数据库事务落库，
模具已有占用则整笔驳回，正式占用行零改（行数零增、原牌零摘）。
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from backend import actions_svc  # noqa: E402
from backend.casting import jobs as job_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

MOLD_ID = 2  # MOLD-B-02 三通阀体，种子内 molds.status=占用、last_job_id=2
BLUE_JOB = 2


@pytest.fixture()
def db_path(tmp_path) -> Path:
    return tmp_path / "rc_f07_jia.db"


@pytest.fixture()
def conn(db_path: Path):
    c = bootstrap(path=db_path)
    # 现场复现：MOLD-B-02 滑轨上已挂蓝牌（工单 2 正在浇注）
    c.execute(
        """
        INSERT INTO mold_claims (mold_id, job_id, lane, claimed_by, claimed_at, active, confirmed)
        VALUES (?, ?, 'A', 'cast01', '2025-12-01T06:05:00+00:00', 1, 1)
        """,
        (MOLD_ID, BLUE_JOB),
    )
    c.commit()
    job_svc.create_draft_job(
        c,
        job_code="RC-F07-JIA-A",
        mold_id=MOLD_ID,
        recipe_id=2,
        pail_id=2,
        is_trial=False,
        operator="cast01",
    )
    job_svc.create_draft_job(
        c,
        job_code="RC-F07-JIA-B",
        mold_id=MOLD_ID,
        recipe_id=2,
        pail_id=2,
        is_trial=False,
        operator="cast03",
    )
    yield c


def _active_claims(conn, mold_id: int) -> list:
    return conn.execute(
        "SELECT * FROM mold_claims WHERE mold_id = ? AND active = 1 ORDER BY id",
        (mold_id,),
    ).fetchall()


def _job_id(conn, code: str) -> int:
    return int(
        conn.execute(
            "SELECT id FROM casting_jobs WHERE job_code = ?", (code,)
        ).fetchone()["id"]
    )


def test_second_lane_claim_rejected_and_blue_tag_kept(conn):
    """顺序抢口：模具已有蓝牌，第二路整笔驳回，正式占用行零改。"""
    job_b = _job_id(conn, "RC-F07-JIA-B")
    before = _active_claims(conn, MOLD_ID)
    assert len(before) == 1 and int(before[0]["job_id"]) == BLUE_JOB

    with pytest.raises(RuleError) as ei:
        actions_svc.claim_mold(
            conn, mold_id=MOLD_ID, job_id=job_b, lane="B", operator="cast03"
        )
    assert "占用" in str(ei.value)

    # 正式占用行零改：还是那一张蓝牌
    after = _active_claims(conn, MOLD_ID)
    assert len(after) == 1
    assert after[0]["id"] == before[0]["id"]
    assert int(after[0]["job_id"]) == BLUE_JOB
    mold = conn.execute(
        "SELECT status, last_job_id FROM molds WHERE id = ?", (MOLD_ID,)
    ).fetchone()
    assert mold["status"] == "占用"
    assert int(mold["last_job_id"]) == BLUE_JOB
    # 败者工号不得留下任何活动占用
    assert not conn.execute(
        "SELECT 1 FROM mold_claims WHERE mold_id = ? AND claimed_by = 'cast03' AND active = 1",
        (MOLD_ID,),
    ).fetchall()


def test_concurrent_second_lane_cannot_write_second_formal_claim(conn, db_path: Path):
    """并发抢口：蓝牌已挂，两路屏障后同时抢，双双驳回，正式占用行零改。"""
    job_a = _job_id(conn, "RC-F07-JIA-A")
    job_b = _job_id(conn, "RC-F07-JIA-B")
    before = _active_claims(conn, MOLD_ID)
    assert len(before) == 1
    blue_claim_id = before[0]["id"]

    barrier = threading.Barrier(2)
    outcomes: list[dict] = []

    def lane(job_id: int, lane_name: str, operator: str) -> None:
        # 每个线程独立连接，模拟两路写口服务实例
        local = bootstrap(path=db_path)
        barrier.wait()
        try:
            actions_svc.claim_mold(
                local,
                mold_id=MOLD_ID,
                job_id=job_id,
                lane=lane_name,
                operator=operator,
            )
            outcomes.append({"ok": True, "operator": operator})
        except RuleError as exc:
            outcomes.append({"ok": False, "operator": operator, "error": str(exc)})

    t1 = threading.Thread(target=lane, args=(job_a, "A", "cast01"))
    t2 = threading.Thread(target=lane, args=(job_b, "B", "cast03"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # 蓝牌在挂：两路新占必须双双整笔驳回，无一路写下正式占用
    assert len(outcomes) == 2
    assert all(not o["ok"] for o in outcomes), f"蓝牌在挂时不得有新占成：{outcomes}"
    assert all("占用" in o["error"] for o in outcomes)

    # 滑轨上仍是一张牌：蓝牌不得被后到的红牌摘下
    after = _active_claims(conn, MOLD_ID)
    assert len(after) == 1, f"正式占用行被多写：实际 {len(after)} 行"
    assert after[0]["id"] == blue_claim_id
    assert int(after[0]["job_id"]) == BLUE_JOB
    mold = conn.execute(
        "SELECT status, last_job_id FROM molds WHERE id = ?", (MOLD_ID,)
    ).fetchone()
    assert mold["status"] == "占用"
    assert int(mold["last_job_id"]) == BLUE_JOB

    # 两名操作者各留各的工号：牌上只有蓝牌工号，败者不顶替
    assert after[0]["claimed_by"] == "cast01"
    assert not conn.execute(
        "SELECT 1 FROM mold_claims WHERE mold_id = ? AND claimed_by = 'cast03' AND active = 1",
        (MOLD_ID,),
    ).fetchall()

    # 料桶不预扣、固化房位不连带
    pail = conn.execute(
        "SELECT remain_kg FROM resin_pails WHERE id = 2"
    ).fetchone()
    assert float(pail["remain_kg"]) == 48.2
    bays = conn.execute(
        "SELECT COUNT(*) FROM cure_bays WHERE current_job_id IN (?, ?)",
        (job_a, job_b),
    ).fetchone()[0]
    assert int(bays) == 0
