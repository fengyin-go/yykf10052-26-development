"""在线验证领域服务：证书链材料暂无时的待补单与补核恢复。

关键规则：
- 登记只能识别末端证书：材料暂无时首次响应即给出缺根原因并转入「待补链」，
  不发布任何有效结论。
- 补核只能从已批准的完整证书链里选依据；无完整已批准链时不能发布有效验证结论。
- 未指定链时优先选用已经取证（有效结论已回到系统）的链；指定链若仍待取证，
  只登记替代去向并继续等待，不产生有效结论。
- 补核回包中断可在原轮重试，轮次保持不变；同一末端证书同一轮只允许一份有效结论，
  重复补核按冲突拒绝。
- 迟到的旧轮验证只能回到实际发起的旧轮，可查但不生效为新轮结论。
- 待补链复核回执确认末端实际采用的完整依据，并把补齐状态同步回验证待办。

跨模块写链回执在本模块事务提交后再执行，避免两个写事务争抢同一把库锁。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 单据状态：待补链 → 核验中 → 待确认 → 已确认；旧轮无效单独留痕。
STATUS_PENDING_CHAIN = "待补链"
STATUS_VERIFYING = "核验中"
STATUS_WAIT_RECEIPT = "待确认"
STATUS_CONFIRMED = "已确认"
STATUS_OLD_ROUND_INVALID = "旧轮无效"


class OcspService(BaseModuleService):
    MODULE = "ocsp"
    ENTITY = "在线验证"
    OPERATION_TERM = "验证确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "验证编号", "证书编号", "验证时间", "验证结果", "轮次", "缺根原因",
        "指定链", "实际领用链", "取证状态", "回执状态", "待补链状态",
        "补链依据", "关联回包", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["验证编号", "证书编号", "验证时间"]
    STATUS_ORDER = [
        STATUS_PENDING_CHAIN, STATUS_VERIFYING, STATUS_WAIT_RECEIPT,
        STATUS_CONFIRMED, STATUS_OLD_ROUND_INVALID, "草稿", "已撤回",
    ]
    ACTION_RULES = {
        "提交补核": STATUS_VERIFYING,
        "中断补核重试": STATUS_WAIT_RECEIPT,
        "回执确认": STATUS_CONFIRMED,
        "登记旧轮回包": STATUS_OLD_ROUND_INVALID,
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录", "登记旧轮回包"]

    # ---- 登记：只识别末端证书，首次响应缺根原因 --------------------------------
    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        leaf = str(values["证书编号"]).strip()
        entry: dict[str, Any] = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry.update({
            "status": STATUS_PENDING_CHAIN,
            "pending": True,
            "abnormal": True,
            "验证结果": "",
            "轮次": 0,
            "缺根原因": f"证书链材料暂无：末端证书 {leaf} 缺根，无有效证书链，已转入待补链",
            "指定链": "",
            "实际领用链": "",
            "取证状态": "",
            "回执状态": "未送达",
            "待补链状态": "等待补链",
            "补链依据": "",
            "关联回包": [],
        })
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    # ---- 动作分派 -------------------------------------------------------------
    # 补核专用动作需要独立事务并跨模块回写链回执，不能在通用动作接口的外层
    # 写事务里重入（会与同一库的写锁冲突），统一引导到 /api/ocsp 专用接口。
    DEDICATED_ACTIONS = ("提交补核", "中断补核重试", "回执确认", "登记旧轮回包")

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in self.DEDICATED_ACTIONS:
            return None, f"动作「{action}」请通过在线验证补核专用接口办理（recheck/retry/receipt/late-packet）"
        if action in self.ACTION_RULES:
            return super()._run_action(entry_id, action)
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    @staticmethod
    def _chain_service():
        from app.services import SERVICES
        return SERVICES["chain"]

    # ---- 提交补核：恢复一次有效核验 -------------------------------------------
    def submit_recheck(
        self,
        entry_id: int,
        specified_chain: str = "",
        simulate_interrupt: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        selected: dict[str, Any] | None = None
        receipt = ""
        receipt_chain = ""
        waiting_message = ""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            leaf = str(entry.get("证书编号") or "").strip()
            # 同轮冲突：该单或同末端其他单已经生成有效结论时，只允许保留一份。
            if entry.get("status") in (STATUS_WAIT_RECEIPT, STATUS_CONFIRMED):
                return None, "该待补单已形成唯一有效核验结论，同轮补核冲突，不能重复生成"
            if any(
                row.get("证书编号") == leaf
                and row.get("status") in (STATUS_WAIT_RECEIPT, STATUS_CONFIRMED)
                and row.get("id") != entry_id
                for row in store.rows(self.MODULE)
            ):
                return None, f"末端证书 {leaf} 已存在有效核验结论，同轮补核冲突，只能保留一份"
            if entry.get("status") == STATUS_VERIFYING:
                return None, "上一轮补核回包中断，请使用「中断补核重试」在原轮恢复，轮次保持不变"
            if entry.get("status") != STATUS_PENDING_CHAIN:
                return None, f"当前状态「{entry.get('status')}」不允许提交补核"

            chain_svc = self._chain_service()
            usable = chain_svc.usable_chains(leaf)
            if not usable:
                entry["待补链状态"] = "无完整已批准链，继续等待"
                return None, "无完整的已批准证书链，不能发布有效验证结论，补核保持等待"

            explicit = bool(str(specified_chain or "").strip())
            if explicit:
                code = str(specified_chain).strip()
                selected = next((row for row in usable if row.get("链编号") == code), None)
                if selected is None:
                    return None, f"链 {code} 不是 {leaf} 当前已批准的完整依据，不能用于补核"
            else:
                selected = next((row for row in usable if row.get("取证状态") == "已取证"), None)
                if selected is None:
                    entry["待补链状态"] = "已批准完整链均待取证，继续等待"
                    return None, "已批准的完整链仍在等待取证，无可用有效结论，补核继续等待"

            entry["指定链"] = selected["链编号"] if explicit else ""
            entry["实际领用链"] = selected["链编号"]
            entry["补链依据"] = (
                f"{selected['链编号']}（{selected.get('批准机构', '')} 批准，"
                f"{selected.get('完整状态', '')}）"
            )
            entry["关联回包"] = list(entry.get("关联回包") or [])

            # 指定链仍待取证：只登记明确去向，不发起有效核验轮次、不发布有效结论。
            if selected.get("取证状态") != "已取证":
                entry["取证状态"] = "待取证"
                entry["回执状态"] = "依据待取证"
                entry["待补链状态"] = f"已按指定链 {selected['链编号']} 获准替代，仍待取证"
                receipt_chain = selected["链编号"]
                receipt = (
                    f"{entry['验证编号']} 指定 {selected['链编号']} 作为替代依据，待取证后办理"
                )
                waiting_message = (
                    f"已按指定链 {selected['链编号']} 登记替代去向：该链已获批准但仍待取证，"
                    "本轮不发布有效结论，取证后可继续办理"
                )
            else:
                round_no = int(entry.get("轮次") or 0) + 1
                entry["轮次"] = round_no
                entry["status"] = STATUS_VERIFYING
                entry["pending"] = True
                entry["abnormal"] = False
                entry["取证状态"] = "已取证"
                entry["回执状态"] = "未送达"
                entry["待补链状态"] = "补核进行中"

                if simulate_interrupt:
                    entry["关联回包"].append({
                        "轮次": round_no, "是否有效": False,
                        "说明": f"第 {round_no} 轮领用 {selected['链编号']}，补核回包中断，未形成结论，等待原轮重试",
                    })
                    entry["待补链状态"] = "回包中断待重试"
                    return entry, (
                        f"补核回包中断：第 {round_no} 轮已领用完整链 {selected['链编号']}，"
                        "请在原轮重试，轮次保持不变"
                    )

                entry["验证结果"] = "有效"
                entry["status"] = STATUS_WAIT_RECEIPT
                entry["回执状态"] = "系统已收到有效结论，回执未送达值班员"
                entry["待补链状态"] = "结论已确认，等待回执送达"
                entry["关联回包"].append({
                    "轮次": round_no, "是否有效": True,
                    "说明": f"领用完整链 {selected['链编号']} 的有效核验结论，系统已收到",
                })
                receipt_chain = selected["链编号"]
                receipt = (
                    f"{entry['验证编号']} 第 {round_no} 轮补核领用 {selected['链编号']}，"
                    "有效结论已回到系统，回执待送达值班员"
                )
        # 跨模块回写待补链复核回执（独立事务，待本模块事务提交后执行）。
        self._write_receipt(receipt_chain, receipt)
        if waiting_message:
            return entry, waiting_message
        return entry, (
            f"补核完成：实际使用完整链 {selected['链编号']}，"
            f"第 {entry['轮次']} 轮有效结论已回到系统，等待回执确认"
        )

    # ---- 中断后原轮重试 -------------------------------------------------------
    def retry_recheck(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        selected: dict[str, Any] | None = None
        receipt = ""
        receipt_chain = ""
        waiting_message = ""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") != STATUS_VERIFYING or entry.get("待补链状态") != "回包中断待重试":
                return None, "只有回包中断的补核才能重试，请先提交补核并确认中断状态"
            chain_svc = self._chain_service()
            selected = chain_svc.find_chain(str(entry.get("实际领用链") or ""))
            if selected is None or selected.get("status") != "已确认" or selected.get("完整状态") != "完整":
                return None, "原领用链已失效，无法在原轮重试"
            round_no = int(entry.get("轮次") or 0)
            entry["关联回包"] = list(entry.get("关联回包") or [])
            if selected.get("取证状态") != "已取证":
                entry["关联回包"].append({
                    "轮次": round_no, "是否有效": False,
                    "说明": f"原轮重试时 {selected['链编号']} 仍待取证，未取得有效结论",
                })
                entry["status"] = STATUS_PENDING_CHAIN
                entry["待补链状态"] = f"原轮重试时 {selected['链编号']} 仍待取证，继续等待"
                entry["回执状态"] = "依据待取证"
                receipt_chain = selected["链编号"]
                receipt = f"{entry['验证编号']} 第 {round_no} 轮重试，依据 {selected['链编号']} 待取证"
                waiting_message = f"原轮重试未取得有效结论：{selected['链编号']} 仍待取证"
            else:
                entry["关联回包"].append({
                    "轮次": round_no, "是否有效": True,
                    "说明": f"原轮重试成功，仍领用 {selected['链编号']}，轮次保持第 {round_no} 轮",
                })
                entry["验证结果"] = "有效"
                entry["取证状态"] = "已取证"
                entry["status"] = STATUS_WAIT_RECEIPT
                entry["pending"] = True
                entry["abnormal"] = False
                entry["回执状态"] = "系统已收到有效结论，回执未送达值班员"
                entry["待补链状态"] = "重试后结论已确认，等待回执送达"
                receipt_chain = selected["链编号"]
                receipt = (
                    f"{entry['验证编号']} 第 {round_no} 轮原轮重试成功，仍领用 {selected['链编号']}，"
                    "有效结论已回到系统"
                )
        self._write_receipt(receipt_chain, receipt)
        if waiting_message:
            return entry, waiting_message
        return entry, (
            f"原轮重试成功：轮次仍为第 {entry['轮次']} 轮，实际领用链 {selected['链编号']} 不变，"
            "唯一有效结论已恢复，等待回执确认"
        )

    # ---- 待补链复核回执确认 ---------------------------------------------------
    def confirm_receipt(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        chain_code = ""
        receipt = ""
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == STATUS_CONFIRMED:
                return entry, "待补链复核回执已确认，补齐状态已同步"
            if entry.get("status") != STATUS_WAIT_RECEIPT:
                return None, "暂无已确认的有效结论，不能送达补核回执"
            chain_code = str(entry.get("实际领用链") or "")
            entry["status"] = STATUS_CONFIRMED
            entry["pending"] = False
            entry["abnormal"] = False
            entry["回执状态"] = "回执已送达值班员"
            entry["待补链状态"] = "补齐完成"
            receipt = (
                f"{entry['验证编号']} 待补链复核回执确认：末端 {entry.get('证书编号')} 采用 "
                f"{chain_code} 作为已批准完整依据，本轮唯一有效核验结论已发布"
            )
        self._write_receipt(chain_code, receipt)
        return entry, "待补链复核回执已确认 L 采用的完整依据，补齐状态已同步到验证待办"

    # ---- 迟到的旧轮验证回包 ---------------------------------------------------
    def register_late_packet(
        self,
        entry_id: int,
        round_no: int,
        is_valid: bool,
        note: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            try:
                round_no = int(round_no)
            except (TypeError, ValueError):
                return None, "轮次必须为正整数"
            if round_no < 1:
                return None, "轮次必须为正整数"
            current_round = int(entry.get("轮次") or 0)
            if not (round_no < current_round or entry.get("status") == STATUS_OLD_ROUND_INVALID):
                return None, (
                    f"第 {round_no} 轮不是已结束的旧轮（当前第 {current_round} 轮），"
                    "迟到回包不能写入当前轮次"
                )
            entry["关联回包"] = list(entry.get("关联回包") or [])
            entry["关联回包"].append({
                "轮次": round_no,
                "是否有效": bool(is_valid),
                "说明": note or (
                    "迟到的旧轮验证回包，仅回到实际发起的旧轮，可查但不生效为新轮结论"
                ),
            })
            # 旧轮回包绝不覆盖当前轮状态与结论。
            return entry, (
                f"迟到回包已归入实际发起的第 {round_no} 轮（旧轮），"
                f"可查但不生效；当前第 {current_round} 轮结论不受影响"
            )

    # ---- 证书链确认详情：逐项对照 ---------------------------------------------
    def review_detail(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        chain_svc = self._chain_service()
        leaf = str(entry.get("证书编号") or "")
        actual_code = str(entry.get("实际领用链") or "")
        actual = chain_svc.find_chain(actual_code) if actual_code else None
        candidates = [
            {
                "链编号": row.get("链编号"),
                "完整状态": row.get("完整状态"),
                "取证状态": row.get("取证状态"),
                "批准机构": row.get("批准机构"),
                "待补链复核回执": row.get("待补链复核回执"),
            }
            for row in chain_svc.usable_chains(leaf)
        ]
        detail = {
            "验证编号": entry.get("验证编号"),
            "末端证书": leaf,
            "单据状态": entry.get("status"),
            "缺根原因": entry.get("缺根原因"),
            "当前轮次": entry.get("轮次"),
            "值班员指定链": entry.get("指定链"),
            "实际领用链": actual_code,
            "领用链详情": {
                "链编号": actual.get("链编号"),
                "根证书号": actual.get("根证书号"),
                "中间证书": actual.get("中间证书"),
                "批准机构": actual.get("批准机构"),
                "完整状态": actual.get("完整状态"),
                "取证状态": actual.get("取证状态"),
                "待补链复核回执": actual.get("待补链复核回执"),
            } if actual else None,
            "已批准完整候选链": candidates,
            "回执状态": entry.get("回执状态"),
            "待补链状态": entry.get("待补链状态"),
            "关联回包": entry.get("关联回包") or [],
            "本轮唯一有效结论": entry.get("验证结果") if entry.get("status") == STATUS_CONFIRMED else None,
        }
        return detail, "证书链确认详情已生成，可逐项对照旧轮、领用链与本轮唯一结论"

    def _write_receipt(self, chain_code: str, receipt: str) -> None:
        """跨模块回写链复核回执；无链编号时跳过（例如纯等待场景）。"""
        if chain_code:
            self._chain_service().attach_receipt(chain_code, receipt)
