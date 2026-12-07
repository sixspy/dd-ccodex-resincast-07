"""resincast-07 争用失败测：双路无锁同时抢同一套模，禁止双双占成。

这是主链路 dual_lane_mold_race 的核心红测：两路各持独立连接，
在同一屏障后同时对同一空闲模具写正式占用。当前实现仅“先查后插”，
数据库无唯一约束，两路会双双 INSERT 成功（本测试因此见红）。
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from backend import actions_svc  # noqa: E402
from backend.casting import jobs as job_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

MOLD_ID = 3  # MOLD-C-03 种子内空闲，无任何活动占用行


@pytest.fixture()
def db_path(tmp_path) -> Path:
    return tmp_path / "rc_f07_race.db"


@pytest.fixture()
def conn(db_path: Path):
    c = bootstrap(path=db_path)
    job_svc.create_draft_job(
        c,
        job_code="RC-F07-RACE-A",
        mold_id=MOLD_ID,
        recipe_id=1,
        pail_id=1,
        is_trial=False,
        operator="cast01",
    )
    job_svc.create_draft_job(
        c,
        job_code="RC-F07-RACE-B",
        mold_id=MOLD_ID,
        recipe_id=1,
        pail_id=1,
        is_trial=False,
        operator="cast03",
    )
    yield c


def _job_id(conn, code: str) -> int:
    return int(
        conn.execute(
            "SELECT id FROM casting_jobs WHERE job_code = ?", (code,)
        ).fetchone()["id"]
    )


def test_dual_lane_simultaneous_claim_only_one_wins(conn, db_path: Path):
    job_a = _job_id(conn, "RC-F07-RACE-A")
    job_b = _job_id(conn, "RC-F07-RACE-B")
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def lane(worker: str, job_id: int) -> None:
        local = bootstrap(path=db_path)
        barrier.wait()
        try:
            actions_svc.claim_mold(
                local,
                mold_id=MOLD_ID,
                job_id=job_id,
                lane="A" if worker == "cast01" else "B",
                operator=worker,
            )
            results[worker] = "won"
        except RuleError as exc:
            results[worker] = f"rejected:{exc}"

    t1 = threading.Thread(target=lane, args=("cast01", job_a))
    t2 = threading.Thread(target=lane, args=("cast03", job_b))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert set(results) == {"cast01", "cast03"}
    winners = [w for w, outcome in results.items() if outcome == "won"]
    assert len(winners) == 1, (
        f"双路无锁同时抢占，必须恰好一路占成，实际占成 {len(winners)} 路：{results}"
    )
    loser = next(w for w in results if w not in winners)
    assert "占用" in str(results[loser])

    # 滑轨上只允许一张牌，且记的是胜利者工号
    claims = conn.execute(
        "SELECT * FROM mold_claims WHERE mold_id = ? AND active = 1", (MOLD_ID,)
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["claimed_by"] == winners[0]
    mold = conn.execute(
        "SELECT status, last_job_id FROM molds WHERE id = ?", (MOLD_ID,)
    ).fetchone()
    assert mold["status"] == "占用"

    # 争用期间不得预扣料桶
    pail = conn.execute(
        "SELECT remain_kg FROM resin_pails WHERE id = 1"
    ).fetchone()
    assert float(pail["remain_kg"]) == 132.5


def test_idempotent_reclaim_keeps_single_tag(conn, db_path: Path):
    """同一路重复提交占模：幂等返回，滑轨上仍只有原牌，事务不残留写锁。"""
    job_a = _job_id(conn, "RC-F07-RACE-A")
    first = actions_svc.claim_mold(
        conn, mold_id=MOLD_ID, job_id=job_a, lane="A", operator="cast01"
    )
    second = actions_svc.claim_mold(
        conn, mold_id=MOLD_ID, job_id=job_a, lane="A", operator="cast01"
    )
    assert second["claim_id"] == first["claim_id"]
    # 写锁已释放：另一连接仍可正常读取并被规则驳回（而非 SQLITE_BUSY）
    other = bootstrap(path=db_path)
    job_b = _job_id(conn, "RC-F07-RACE-B")
    with pytest.raises(RuleError):
        actions_svc.claim_mold(
            other, mold_id=MOLD_ID, job_id=job_b, lane="B", operator="cast03"
        )
    claims = conn.execute(
        "SELECT * FROM mold_claims WHERE mold_id = ? AND active = 1", (MOLD_ID,)
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["claimed_by"] == "cast01"
