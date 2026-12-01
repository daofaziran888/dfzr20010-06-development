"""运动员登记领域服务：登记时校验代表队名册已审核，登记后提供关联接力检录。"""
from __future__ import annotations

from typing import Any

from app import relay_policy
from app.services.base import BaseModuleService
from app.store import store


class AthleteService(BaseModuleService):
    MODULE = "athlete"
    ENTITY = "运动员"
    OPERATION_TERM = "登记运动员"
    ACTION_HOLD = None
    LIST_FIELDS = ["姓名", "所属队伍", "参赛号码", "报名项目", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["姓名", "所属队伍", "参赛号码"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记运动员": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            self._attach_relay_sessions(entry)
        return entry, missing

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is not None and action == "登记运动员":
            self._attach_relay_sessions(entry)
        return entry, message

    def _attach_relay_sessions(self, entry: dict[str, Any]) -> None:
        """登记之后提供关联的本场接力检录（按报名项目中的接力赛项建立/查找）。"""
        from app import relay_feature

        team = (entry.get("所属队伍") or "").strip()
        if not team:
            return
        sessions = []
        for event in relay_policy.split_names(entry.get("报名项目")):
            if not relay_policy.is_relay_event(event):
                continue
            try:
                sessions.append(relay_feature.ensure_session(event, team))
            except Exception:
                continue
        if sessions:
            entry["关联接力检录"] = sessions

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        team_name = (values.get("所属队伍") or "").strip()
        if team_name:
            ok, msg = store.check_team_roster_reviewed(team_name)
            if not ok:
                return f"代表队校验失败：{msg}"

        # 校验显示项目是否在赛项列表中
        event_name = (values.get("报名项目") or "").strip()
        if event_name:
            events = store.cross_read("sport_event")
            event = next((e for e in events if e.get("项目名称") == event_name), None)
            if event is None:
                return f"报名项目「{event_name}」不在比赛项目列表中"

            # 验证赛项已确认
            if event.get("status") != "已确认":
                return f"赛项「{event_name}」尚未确认，无法报名"

        # 校验参赛号码唯一性
        bib_number = (values.get("参赛号码") or "").strip()
        if bib_number:
            athletes = store.cross_read("athlete")
            duplicates = [a for a in athletes if (a.get("参赛号码") or "").strip() == bib_number]
            if duplicates:
                return f"参赛号码「{bib_number}」已被运动员「{duplicates[0].get('姓名')}」使用"

        return None

    def _cross_action_validate(self, entry_id: int, action: str, entry: dict[str, Any]) -> str | None:
        if action == "登记运动员":
            team_name = (entry.get("所属队伍") or "").strip()
            if team_name:
                ok, msg = store.check_team_roster_reviewed(team_name)
                if not ok:
                    return f"代表队校验失败：{msg}"

            # 再次校验参赛号码唯一性
            bib_number = (entry.get("参赛号码") or "").strip()
            if bib_number:
                athletes = store.cross_read("athlete")
                duplicates = [
                    a for a in athletes
                    if (a.get("参赛号码") or "").strip() == bib_number
                    and a.get("id") != entry.get("id")
                ]
                if duplicates:
                    return f"参赛号码「{bib_number}」已被其他运动员使用"
        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """运动员登记后更新代表队人数。"""
        if action == "登记运动员":
            team_name = (entry.get("所属队伍") or "").strip()
            if team_name:
                rosters = store.rows("team_roster")
                for roster in rosters:
                    if (roster.get("代表队名称") or "").strip() == team_name:
                        team_id = int(roster.get("id", 0))
                        actual_count = store.count_athletes_by_team(team_id)
                        roster["队员人数"] = str(actual_count)
                        roster["pending"] = True