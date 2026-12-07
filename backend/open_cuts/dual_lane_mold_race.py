"""开切空桩：同模具双路抢占用（resincast-07，已落地）。

正确性口径（甲写法，唯一实现，禁止与乙写法混用）：
- 占模挂牌与模具正式占用在同一数据库事务（BEGIN IMMEDIATE）内提交；
- mold_claims 上建部分唯一索引 idx_claims_one_active
  (mold_id) WHERE active = 1，提交点原子裁决双路抢占；
- 模具已有活动占用（含影子占模条）则整笔驳回，正式占用行零改；
- 影子占模（confirmed=0）仅经 place_shadow_claim/confirm_shadow_claim
  走独立流程，升正前 molds.status 保持“空闲”，工单页显示“影子占模”。
"""
from __future__ import annotations

from backend.open_cuts import register


@register("dual_lane_mold_race")
def enforce_stub(ctx: dict) -> None:
    """门禁已内置于 actions_svc.claim_mold / place_shadow_claim，
    由数据库唯一索引与写口事务共同保证，此处保留注册锚点。"""
    return None


def describe() -> str:
    return "同模具双路抢占用"
