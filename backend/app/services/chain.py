"""证书链领域服务：补链材料的批准、取证与待补链复核回执。

业务规则：
- 链只有在「完整」且经两家机构批准（链确认）后，才能作为在线验证的补链依据；
  材料暂无、不完整的链不允许确认，更不能据此发布有效验证结论。
- 「取证登记」表示该链的有效验证结论已经回到系统，与是否已把回执送给值班员无关。
- 「待补链复核回执」由在线验证补核回写，说明末端证书实际采用了哪份已批准依据。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ChainService(BaseModuleService):
    MODULE = "chain"
    ENTITY = "证书链"
    OPERATION_TERM = "链确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "链编号", "根证书号", "中间证书", "末端证书", "链类型", "批准机构",
        "完整状态", "取证状态", "待补链复核回执", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["链编号", "根证书号", "中间证书", "末端证书"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "链确认": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "取证登记": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry: dict[str, Any]) -> None:
        # 新登记的链默认材料不完整、尚未取证，避免在材料暂无时被误当成有效依据。
        entry.setdefault("链类型", "替代链")
        entry.setdefault("批准机构", "")
        entry.setdefault("完整状态", "不完整")
        entry.setdefault("取证状态", "待取证")
        entry.setdefault("待补链复核回执", "")
        root = str(entry.get("根证书号") or "").strip()
        middle = str(entry.get("中间证书") or "").strip()
        leaf = str(entry.get("末端证书") or "").strip()
        if root and middle and leaf:
            entry["完整状态"] = "完整"

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "链确认":
            if entry.get("完整状态") != "完整":
                return None, "证书链材料不完整，未获两家机构批准前不能作为补链依据"
            if not str(entry.get("批准机构") or "").strip():
                return None, "缺少两家机构的批准记录，不能确认证书链"
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            self.after_action(entry, action)
            return entry, "证书链已由两家机构批准，可作为完整补链依据"
        if action == "取证登记":
            if entry.get("status") != "已确认" or entry.get("完整状态") != "完整":
                return None, "只有已批准的完整证书链才能登记有效取证结论"
            entry["取证状态"] = "已取证"
            self.after_action(entry, action)
            return entry, f"证书链 {entry.get('链编号')} 的有效验证结论已回到系统"
        return super()._run_action(entry_id, action)

    def usable_chains(self, leaf_cert: str) -> list[dict[str, Any]]:
        """返回某末端证书当前可作为补链依据的完整、已批准链。"""
        return [
            row for row in store.rows(self.MODULE)
            if row.get("末端证书") == leaf_cert
            and row.get("status") == "已确认"
            and row.get("完整状态") == "完整"
        ]

    def find_chain(self, chain_code: str) -> dict[str, Any] | None:
        return next(
            (row for row in store.rows(self.MODULE) if row.get("链编号") == chain_code),
            None,
        )

    def attach_receipt(self, chain_code: str, receipt: str) -> None:
        """把待补链复核回执写到实际领用的链上（独立事务，跨模块持久化）。"""
        with store.edit(self.MODULE):
            chain = self.find_chain(chain_code)
            if chain is not None:
                chain["待补链复核回执"] = receipt
