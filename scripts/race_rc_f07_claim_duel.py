"""resincast-07 并发双请求对打脚本：两路同时抢同一套三通阀体模。

用法（独立临时库，不碰正式数据）：
    .venv/bin/python -I scripts/race_rc_f07_claim_duel.py

退出码：
    0 —— 恰好一路占成，另一路被驳回（占用牌只挂一家）
    1 —— 双双占成 / 出现两张活动占用牌（缺陷复现）
"""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

# 允许从仓库根直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import actions_svc  # noqa: E402
from backend.casting import jobs as job_svc  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

MOLD_ID = 2  # MOLD-B-02 三通阀体
RECIPE_ID = 2
PAIL_ID = 2


def main() -> int:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db_path = Path(tmp.name)
    conn = bootstrap(path=db_path)

    job_a = job_svc.create_draft_job(
        conn,
        job_code="RC-F07-DUEL-A",
        mold_id=MOLD_ID,
        recipe_id=RECIPE_ID,
        pail_id=PAIL_ID,
        is_trial=False,
        operator="cast01",
    )["id"]
    job_b = job_svc.create_draft_job(
        conn,
        job_code="RC-F07-DUEL-B",
        mold_id=MOLD_ID,
        recipe_id=RECIPE_ID,
        pail_id=PAIL_ID,
        is_trial=False,
        operator="cast03",
    )["id"]

    pail_before = float(conn.execute(
        "SELECT remain_kg FROM resin_pails WHERE id = ?", (PAIL_ID,)
    ).fetchone()["remain_kg"])

    barrier = threading.Barrier(2)
    outcomes: dict[str, str] = {}

    def lane(worker: str, job_id: int, lane_name: str) -> None:
        local = bootstrap(path=db_path)
        barrier.wait()
        try:
            actions_svc.claim_mold(
                local,
                mold_id=MOLD_ID,
                job_id=job_id,
                lane=lane_name,
                operator=worker,
            )
            outcomes[worker] = "占成"
        except RuleError as exc:
            outcomes[worker] = f"驳回:{exc}"

    t1 = threading.Thread(target=lane, args=("cast01", job_a, "A"))
    t2 = threading.Thread(target=lane, args=("cast03", job_b, "B"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    claims = conn.execute(
        "SELECT id, job_id, lane, claimed_by FROM mold_claims "
        "WHERE mold_id = ? AND active = 1 ORDER BY id",
        (MOLD_ID,),
    ).fetchall()
    pail_after = float(conn.execute(
        "SELECT remain_kg FROM resin_pails WHERE id = ?", (PAIL_ID,)
    ).fetchone()["remain_kg"])

    print("== resincast-07 双路抢占对打 ==")
    for worker, outcome in sorted(outcomes.items()):
        print(f"  {worker}: {outcome}")
    print(f"活动占用牌数量: {len(claims)}")
    for row in claims:
        print(
            f"  牌 id={row['id']} 工单={row['job_id']} 车道={row['lane']} "
            f"工号={row['claimed_by']}"
        )
    print(f"料桶余量: {pail_before} -> {pail_after}")

    ok = (
        len(outcomes) == 2
        and sum(1 for v in outcomes.values() if v == "占成") == 1
        and len(claims) == 1
        and pail_after == pail_before
    )
    if ok:
        print("结果: 占用牌只挂一家，蓝牌未被红牌摘下，料桶未预扣。")
        return 0
    print("结果: 缺陷复现——双路抢占未被原子拦截（或料桶被预扣）。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
