# 在线验证补核：待补链、补链依据、原轮重试与旧轮迟到回包的端到端领域测试
from __future__ import annotations

import os
import tempfile

import pytest

# 每个进程使用独立临时库，避免与开发库互相污染。
_TMP_DB = os.path.join(tempfile.gettempdir(), "ocsp_recheck_test.sqlite3")
if os.path.exists(_TMP_DB):
    os.remove(_TMP_DB)
os.environ["WORKBENCH_DB"] = _TMP_DB

from app import store as store_module  # noqa: E402
from app.services import SERVICES  # noqa: E402
from app.services import base as base_module  # noqa: E402
import app.services.chain as chain_module  # noqa: E402
import app.services.ocsp as ocsp_module  # noqa: E402


def _reset_store():
    if os.path.exists(_TMP_DB):
        os.remove(_TMP_DB)
    fresh = store_module.Store()
    # base / ocsp / chain 都用 `from app.store import store` 绑定了单例，
    # 必须同时替换基类引用与各模块属性，所有服务才会换到同一个新库。
    base_module.store = fresh
    store_module.store = fresh
    ocsp_module.store = fresh
    chain_module.store = fresh


_reset_store()


def _reset_store():
    if os.path.exists(_TMP_DB):
        os.remove(_TMP_DB)
    fresh = store_module.Store()
    # base / ocsp / chain 都用 `from app.store import store` 绑定了单例，
    # 必须同时替换基类引用与 app.store 模块属性，所有服务才会换到同一个新库。
    base_module.store = fresh
    store_module.store = fresh
    ocsp_module.store = fresh
    chain_module.store = fresh


@pytest.fixture(autouse=True)
def reset_store():
    _reset_store()
    yield


@pytest.fixture()
def ocsp():
    _reset_store()
    return SERVICES["ocsp"]


@pytest.fixture()
def chain():
    _reset_store()
    return SERVICES["chain"]


def _find(service, entry_id):
    return service.get_entry(entry_id)


class TestSeedScenario:
    def test_seed_has_leaf_L_and_two_approved_chains(self, chain, ocsp):
        rows = {row["链编号"]: row for row in chain.list_entries(size=50)[0]}
        k1, k2, k3 = rows["K1"], rows["K2"], rows["K3"]
        assert k1["status"] == "已确认" and k1["完整状态"] == "完整" and k1["取证状态"] == "已取证"
        assert k2["status"] == "已确认" and k2["完整状态"] == "完整" and k2["取证状态"] == "待取证"
        assert k3["完整状态"] == "不完整" and k3["status"] != "已确认"
        r1 = _find(ocsp, 5)
        assert r1["验证编号"] == "R1" and r1["证书编号"] == "L"
        assert r1["status"] == "待补链" and "缺根" in r1["缺根原因"]
        r0 = _find(ocsp, 4)
        assert r0["status"] == "旧轮无效"

    def test_incomplete_chain_cannot_be_approved(self, chain):
        k3 = next(row for row in chain.list_entries(size=50)[0] if row["链编号"] == "K3")
        entry, message = chain.run_action(k3["id"], "链确认")
        assert entry is None and "不完整" in message


class TestPendingRegistration:
    def test_register_only_recognizes_leaf_and_answers_missing_root(self, ocsp):
        entry, missing = ocsp.create_entry({
            "验证编号": "R-NEW", "证书编号": "L", "验证时间": "2026-12-06 10:00",
            "负责人": "值班员",
        })
        assert missing == [] and entry is not None
        assert entry["status"] == "待补链"
        assert entry["验证结果"] == ""  # 未发布任何有效结论
        assert "L" in entry["缺根原因"] and "无有效证书链" in entry["缺根原因"]
        assert entry["待补链状态"] == "等待补链" and entry["轮次"] == 0

    def test_missing_required_fields_rejected(self, ocsp):
        entry, missing = ocsp.create_entry({"验证编号": "R-X"})
        assert entry is None and "证书编号" in missing and "验证时间" in missing


class TestRecheck:
    def test_unspecified_chain_uses_complete_k1_and_publishes_once(self, ocsp, chain):
        r1 = _find(ocsp, 5)
        entry, message = ocsp.submit_recheck(r1["id"])
        assert entry is not None and "K1" in message
        assert entry["实际领用链"] == "K1" and entry["指定链"] == ""
        assert entry["轮次"] == 1 and entry["验证结果"] == "有效"
        assert entry["status"] == "待确认" and "回执未送达" in entry["回执状态"]
        # 有效结论已回系统，但值班员尚未确认回执。
        k1 = next(row for row in chain.list_entries(size=50)[0] if row["链编号"] == "K1")
        assert "R1" in k1["待补链复核回执"]

        # 同轮冲突：不能为 L 再生成第二份有效结论。
        again, conflict = ocsp.submit_recheck(r1["id"])
        assert again is None
        assert "唯一有效核验结论" in conflict or "不能重复生成" in conflict

        # 回执确认后补齐状态同步到验证待办。
        confirmed, ok_msg = ocsp.confirm_receipt(r1["id"])
        assert confirmed["status"] == "已确认" and confirmed["pending"] is False
        assert confirmed["待补链状态"] == "补齐完成" and "已送达" in confirmed["回执状态"]
        assert "补齐" in ok_msg and "同步" in ok_msg
        k1 = next(row for row in chain.list_entries(size=50)[0] if row["链编号"] == "K1")
        assert "采用 K1" in k1["待补链复核回执"]

    def test_specified_k2_registers_destination_and_keeps_waiting(self, ocsp, chain):
        r1 = _find(ocsp, 5)
        entry, message = ocsp.submit_recheck(r1["id"], specified_chain="K2")
        assert entry is not None and "待取证" in message
        assert entry["实际领用链"] == "K2" and entry["指定链"] == "K2"
        assert entry["验证结果"] == "" and entry["轮次"] == 0  # 未发起有效轮次
        assert entry["待补链状态"].startswith("已按指定链 K2")
        assert entry["status"] == "待补链"  # 仍可继续等待，不发布有效结论
        k2 = next(row for row in chain.list_entries(size=50)[0] if row["链编号"] == "K2")
        assert "指定 K2" in k2["待补链复核回执"]

        # 另一条已取证链仍可让该单恢复有效核验，且只产生一份结论。
        entry2, _ = ocsp.submit_recheck(r1["id"])
        assert entry2 is not None and entry2["实际领用链"] == "K1"
        assert entry2["轮次"] == 1 and entry2["验证结果"] == "有效"

    def test_interrupted_recheck_retries_in_same_round(self, ocsp, chain):
        r1 = _find(ocsp, 5)
        broken, msg = ocsp.submit_recheck(r1["id"], simulate_interrupt=True)
        assert broken is not None and "中断" in msg
        assert broken["status"] == "核验中" and broken["轮次"] == 1
        assert broken["待补链状态"] == "回包中断待重试"
        # 中断期间再次提交补核会被拒绝，必须走原轮重试。
        refused, why = ocsp.submit_recheck(r1["id"])
        assert refused is None and "中断补核重试" in why

        retried, retry_msg = ocsp.retry_recheck(r1["id"])
        assert retried is not None and "轮次仍为第 1 轮" in retry_msg
        assert retried["轮次"] == 1 and retried["实际领用链"] == "K1"
        assert retried["验证结果"] == "有效" and retried["status"] == "待确认"
        # 中断包与重试包都可逐项对照。
        packets = retried["关联回包"]
        assert packets[-2]["是否有效"] is False and "中断" in packets[-2]["说明"]
        assert packets[-1]["是否有效"] is True and "原轮重试" in packets[-1]["说明"]

    def test_no_approved_complete_chain_blocks_valid_conclusion(self, ocsp):
        entry, _ = ocsp.create_entry({
            "验证编号": "R-NOCHAIN", "证书编号": "L-NOCHAIN", "验证时间": "2026-12-06 11:00",
        })
        result, message = ocsp.submit_recheck(entry["id"])
        assert result is None and "无完整的已批准证书链" in message
        again = _find(ocsp, entry["id"])
        assert again["验证结果"] == "" and again["status"] == "待补链"

    def test_late_old_round_packet_is_kept_but_never_effective(self, ocsp):
        # R0 是已失效旧轮，迟到回包只能回到旧轮，可查但不生效。
        r0 = _find(ocsp, 4)
        entry, message = ocsp.register_late_packet(r0["id"], 1, False, "迟到的旧轮无效回包")
        assert entry is not None and "旧轮" in message
        assert entry["status"] == "旧轮无效"
        assert entry["关联回包"][-1]["轮次"] == 1 and entry["关联回包"][-1]["是否有效"] is False

        # R1 走完一轮后，迟到回包只能回到实际发起的旧轮 R0，可查但不生效。
        r1 = _find(ocsp, 5)
        ocsp.submit_recheck(r1["id"])
        r0 = _find(ocsp, r0["id"])
        before = len(r0["关联回包"])
        late, late_msg = ocsp.register_late_packet(r0["id"], 1, False)
        assert late is not None and "不生效" in late_msg
        r0 = _find(ocsp, r0["id"])
        assert len(r0["关联回包"]) == before + 1
        r1 = _find(ocsp, r1["id"])
        # R1 当前轮的有效结论不受迟到旧轮回包影响。
        assert r1["验证结果"] == "有效" and r1["实际领用链"] == "K1"
        # 试图把回包写到 R1 当前轮会被拒绝。
        bad, bad_msg = ocsp.register_late_packet(r1["id"], 1, True)
        assert bad is None and "旧轮" in bad_msg

    def test_one_leaf_keeps_single_valid_conclusion_across_orders(self, ocsp):
        r1 = _find(ocsp, 5)
        ocsp.submit_recheck(r1["id"])
        ocsp.confirm_receipt(r1["id"])
        other, _ = ocsp.create_entry({
            "验证编号": "R-DUP", "证书编号": "L", "验证时间": "2026-12-06 12:00",
        })
        result, message = ocsp.submit_recheck(other["id"])
        assert result is None and "已存在有效核验结论" in message

    def test_chain_review_detail_maps_everything(self, ocsp):
        r1 = _find(ocsp, 5)
        ocsp.submit_recheck(r1["id"], simulate_interrupt=True)
        ocsp.retry_recheck(r1["id"])
        ocsp.register_late_packet(r1["id"], 1, False, "旧轮迟到包")
        detail, message = ocsp.review_detail(r1["id"])
        assert detail is not None and "逐项对照" in message
        assert detail["末端证书"] == "L"
        assert detail["当前轮次"] == 1 and detail["实际领用链"] == "K1"
        assert detail["领用链详情"]["完整状态"] == "完整"
        assert {c["链编号"] for c in detail["已批准完整候选链"]} == {"K1", "K2"}
        assert any(p["轮次"] == 1 and not p["是否有效"] for p in detail["关联回包"])
        # 回执确认后详情中才出现本轮唯一有效结论。
        assert detail["本轮唯一有效结论"] is None
        ocsp.confirm_receipt(r1["id"])
        detail2, _ = ocsp.review_detail(r1["id"])
        assert detail2["本轮唯一有效结论"] == "有效"


    def test_generic_action_endpoint_defers_to_dedicated_recheck_api(self, ocsp):
        # 通用动作接口不能重入补核事务，必须引导到补核专用接口。
        r1 = _find(ocsp, 5)
        for action in ("提交补核", "中断补核重试", "回执确认", "登记旧轮回包"):
            result, message = ocsp.run_action(r1["id"], action)
            assert result is None and "专用接口" in message
        # 通用动作（撤回）仍按基类流程可用。
        result, _ = ocsp.run_action(r1["id"], "撤回记录")
        assert result is not None and result["status"] == "已撤回"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
