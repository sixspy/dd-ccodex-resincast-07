"""resincast-07 乙写法守口：影子占模不得在工单页被标成正式占用。

乙写法口径：尚未确认的占模只留影子占模条（mold_claims.confirmed=0），
确认归属本工单后原子升正（confirmed=1 且 molds.status='占用'），
升正前正式占用栏（molds.status）仍为空闲。

本文件盯浇注工单服务与工单页（GET /api/jobs → jobs_desk）：
影子占模期间页面模具态不得显示“占用”；只有升正后才显示占用。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import main as main_mod  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

FREE_MOLD_ID = 3  # MOLD-C-03 上盖罩壳，种子内空闲


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "rc_f07_yi.db"
    monkeypatch.setenv("RESINCAST_DB", str(db_path))
    main_mod._conn = None
    bootstrap(path=db_path)
    with TestClient(main_mod.app) as c:
        yield c
    main_mod._conn = None


def _login(client: TestClient) -> dict:
    r = client.post(
        "/api/login", json={"username": "cast01", "password": "cast01"}
    )
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _draft(client: TestClient, headers: dict, code: str, mold_id: int) -> int:
    r = client.post(
        "/api/jobs/draft",
        headers=headers,
        json={
            "job_code": code,
            "mold_id": mold_id,
            "recipe_id": 1,
            "pail_id": 1,
            "is_trial": False,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["job"]["id"]


def _board_row(client: TestClient, headers: dict, job_id: int) -> dict:
    r = client.get("/api/jobs", headers=headers)
    assert r.status_code == 200, r.text
    rows = [j for j in r.json()["items"] if j["id"] == job_id]
    assert rows, "工单页查不到该工单"
    return rows[0]


def _mold_status(mold_id: int) -> str:
    return main_mod.conn().execute(
        "SELECT status FROM molds WHERE id = ?", (mold_id,)
    ).fetchone()["status"]


def test_shadow_claim_not_boarded_as_occupied(client):
    """影子占模期间，工单页模具态不得显示“占用”，正式占用栏仍空。"""
    from backend import actions_svc

    headers = _login(client)
    job_id = _draft(client, headers, "RC-F07-YI-SHADOW", FREE_MOLD_ID)
    conn = main_mod.conn()

    # 乙写法：先挂影子条
    actions_svc.place_shadow_claim(
        conn, mold_id=FREE_MOLD_ID, job_id=job_id, lane="A", operator="cast01"
    )

    row = _board_row(client, headers, job_id)
    assert "mold_status" in row, "工单页数据须带模具占用态字段"
    assert row["mold_status"] != "占用", (
        "影子占模尚未确认，工单页不得标成已占用成功"
    )
    assert row["mold_status"] == "影子占模"
    # 升正前正式占用栏仍空
    assert _mold_status(FREE_MOLD_ID) == "空闲"

    # 确认归属本工单后原子升正
    actions_svc.confirm_shadow_claim(conn, job_id=job_id, operator="cast01")
    row = _board_row(client, headers, job_id)
    assert row["mold_status"] == "占用"
    assert _mold_status(FREE_MOLD_ID) == "占用"
    claim = conn.execute(
        "SELECT * FROM mold_claims WHERE mold_id = ? AND job_id = ? AND active = 1",
        (FREE_MOLD_ID, job_id),
    ).fetchone()
    assert int(claim["confirmed"]) == 1
    assert claim["claimed_by"] == "cast01"


def test_second_lane_shadow_rejected_and_board_stays_free(client):
    """同模具第二路影子条也不得落：滑轨上始终只有一张牌。"""
    from backend import actions_svc

    headers = _login(client)
    job_a = _draft(client, headers, "RC-F07-YI-LANE-A", FREE_MOLD_ID)
    job_b = _draft(client, headers, "RC-F07-YI-LANE-B", FREE_MOLD_ID)
    conn = main_mod.conn()

    actions_svc.place_shadow_claim(
        conn, mold_id=FREE_MOLD_ID, job_id=job_a, lane="A", operator="cast01"
    )
    with pytest.raises(RuleError):
        actions_svc.place_shadow_claim(
            conn, mold_id=FREE_MOLD_ID, job_id=job_b, lane="B", operator="cast03"
        )

    rows = conn.execute(
        "SELECT * FROM mold_claims WHERE mold_id = ? AND active = 1",
        (FREE_MOLD_ID,),
    ).fetchall()
    assert len(rows) == 1, "滑轨上不得出现两张牌"
    assert _mold_status(FREE_MOLD_ID) == "空闲"
    row_a = _board_row(client, headers, job_a)
    row_b = _board_row(client, headers, job_b)
    assert row_a["mold_status"] == "影子占模"
    assert row_b["mold_status"] != "占用"


def test_pour_blocked_while_shadow_not_promoted(client):
    """影子占模未升正不得开浇注：正式占用未确认。"""
    from backend import actions_svc

    headers = _login(client)
    job_id = _draft(client, headers, "RC-F07-YI-NOPOUR", FREE_MOLD_ID)
    conn = main_mod.conn()
    actions_svc.place_shadow_claim(
        conn, mold_id=FREE_MOLD_ID, job_id=job_id, lane="A", operator="cast01"
    )
    with pytest.raises(RuleError):
        actions_svc.start_pour(
            conn,
            job_id=job_id,
            vacuum_kpa=92.0,
            clamp_ok=True,
            operator="cast01",
        )
