"""接力检录业务测试：替补名单人数上限与资格、检录资格回执、棒次状态机、
第四棒冲突唯一实跑人、扣留/锁定/迟到回执、交棒核对与结果可追溯。"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException


class RelayCase(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(tmp) / "workbench.sqlite3"),
            "RELAY_DB": str(Path(tmp) / "relay.sqlite3"),
        }))
        for key in list(sys.modules):
            if key == "app" or key.startswith("app."):
                del sys.modules[key]
        import app.store as mod_store
        mod_store.store = mod_store.Store()
        self.store = mod_store.store
        from app.services.sport_event import SportEventService
        from app.services.team_roster import TeamRosterService
        from app.services.athlete import AthleteService
        from app import relay_feature
        self.relay = relay_feature
        self.event_svc = SportEventService()
        self.roster_svc = TeamRosterService()
        self.athlete_svc = AthleteService()
        self.created_entries = []
        self.action_results = []

    # ------------------------------------------------------------ 场景搭建

    def build_world(self) -> int:
        """赛项确认 → 名册审核 → 7 名运动员登记 → 核定替补名单 → 预报棒次。"""
        event, missing = self.event_svc.create_entry({
            "项目名称": "4x200米接力", "组别分类": "青年组", "场地需求": "主体育场",
        })
        self.assertIsNotNone(event, missing)
        result, msg = self.event_svc.run_action(event["id"], "登记赛项")
        self.assertIsNotNone(result, msg)

        roster, missing = self.roster_svc.create_entry({
            "代表队名称": "厦门队", "领队姓名": "林领队", "队员人数": "0",
            "参赛项目": "4x200米接力",
        })
        self.assertIsNotNone(roster, missing)
        result, msg = self.roster_svc.run_action(roster["id"], "审核名册")
        self.assertIsNotNone(result, msg)

        athletes = [
            ("甲一", "XM-01"), ("乙二", "XM-02"), ("丙三", "XM-03"), ("丁四", "XM-04"),
            ("沈替补", "XM-05"), ("何候补", "XM-06"), ("阮候补", "XM-07"),
        ]
        for name, bib in athletes:
            entry, missing = self.athlete_svc.create_entry({
                "姓名": name, "所属队伍": "厦门队", "参赛号码": bib,
                "报名项目": "4x200米接力",
            })
            self.assertIsNotNone(entry, missing)
            self.created_entries.append(entry)
            result, msg = self.athlete_svc.run_action(entry["id"], "登记运动员")
            self.assertIsNotNone(result, msg)
            self.action_results.append(result)

        updated = self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
            "常规替补": "沈替补", "候补": "何候补、阮候补", "人数上限": "2",
        }))
        self.assertEqual(updated["接力替补名单"], "沈替补")
        self.assertEqual(updated["接力候补名单"], "何候补、阮候补")
        self.assertEqual(updated["替补人数上限"], "2")

        sessions = self.relay.list_sessions(event="4x200米接力", team="厦门队")
        self.assertEqual(sessions["total"], 1)
        session_id = sessions["items"][0]["id"]
        self.relay.update_lineup(session_id, self.relay.LineupUpdate(**{
            "预报棒次": {1: "甲一", 2: "乙二", 3: "丙三", 4: "丁四"},
        }))
        return session_id

    def issue(self, session_id, leg_no, name, kind):
        return self.relay.issue_receipt(session_id, self.relay.ReceiptCreate(**{
            "棒次": leg_no, "运动员": name, "类别": kind,
        }))

    def checkin(self, session_id, leg_no, name, kind="正选"):
        receipt = self.issue(session_id, leg_no, name, kind)
        self.assertEqual(receipt["状态"], "候场条")
        result = self.relay.confirm_receipt(receipt["回执编号"])
        self.assertEqual(result["回执"]["状态"], "已确认")
        return receipt, result

    def checkin_first_three(self, session_id):
        for leg_no, name in ((1, "甲一"), (2, "乙二"), (3, "丙三")):
            self.checkin(session_id, leg_no, name)

    def sheet_version(self, session_id) -> int:
        return self.relay.starter_sheet(session_id)["棒次表版本"]

    def receipt_state(self, session_id, code):
        receipts = self.relay.list_receipts(session_id)["items"]
        return next(item for item in receipts if item["回执编号"] == code)

    # ------------------------------------------------------------ 人数上限

    def test_01_substitute_quota_and_format(self):
        self.build_world()
        # 常规替补超过核定上限 2 人
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补、何候补、阮候补",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("超过核定上限", ctx.exception.detail)
        # 申报上限超出政策范围
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补", "人数上限": "5",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("超出核定范围", ctx.exception.detail)
        # 上限格式非法
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补", "人数上限": "两名",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("不是有效数字", ctx.exception.detail)
        # 名单重复
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补、沈替补",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("重复", ctx.exception.detail)
        # 常规替补与候补重叠
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补", "候补": "沈替补",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("重叠", ctx.exception.detail)
        # 候补超过核定上限 2 人
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "候补": "何候补、阮候补、第三人",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("超过核定上限", ctx.exception.detail)
        # 登记名册时即核定人数上限
        entry, missing = self.roster_svc.create_entry({
            "代表队名称": "福州队", "领队姓名": "测试", "队员人数": "0",
            "参赛项目": "4x200米接力", "接力替补名单": "甲、乙、丙",
        })
        self.assertIsNone(entry)
        self.assertIn("超过核定上限", missing[0])
        # 审核名册时再次核定：篡改候补名单后审核被拒绝
        entry, missing = self.roster_svc.create_entry({
            "代表队名称": "漳州队", "领队姓名": "测试", "队员人数": "0",
            "参赛项目": "4x200米接力",
        })
        self.assertIsNotNone(entry, missing)
        with self.store.edit("team_roster"):
            for row in self.store.rows("team_roster"):
                if row["代表队名称"] == "漳州队":
                    row["接力候补名单"] = "甲、乙、丙"
        result, msg = self.roster_svc.run_action(entry["id"], "审核名册")
        self.assertIsNone(result)
        self.assertIn("超过核定上限", msg)

    # ------------------------------------------------------------ 资格规则

    def test_02_substitute_must_come_from_reviewed_event_roster(self):
        session_id = self.build_world()
        # 未登记的运动员不能进替补名单
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "局外人",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("本赛项名单", ctx.exception.detail)
        # 本队但未报名本赛项的运动员也不能进替补名单
        entry, missing = self.athlete_svc.create_entry({
            "姓名": "周单项", "所属队伍": "厦门队", "参赛号码": "XM-08",
            "报名项目": "男子100米",
        })
        self.assertIsNotNone(entry, missing)
        self.athlete_svc.run_action(entry["id"], "登记运动员")
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("厦门队", self.relay.SubstituteSheet(**{
                "常规替补": "周单项",
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("本赛项名单", ctx.exception.detail)
        # 名册未审核的代表队不能核定替补名单，也不能开设检录场次
        roster, missing = self.roster_svc.create_entry({
            "代表队名称": "泉州队", "领队姓名": "测试", "队员人数": "0",
            "参赛项目": "4x200米接力",
        })
        self.assertIsNotNone(roster, missing)
        with self.assertRaises(HTTPException) as ctx:
            self.relay.set_substitutes("泉州队", self.relay.SubstituteSheet(**{
                "常规替补": "沈替补",
            }))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("尚未审核", ctx.exception.detail)
        with self.assertRaises(HTTPException) as ctx:
            self.relay.create_session(self.relay.SessionCreate(**{
                "所属赛项": "4x200米接力", "代表队名称": "泉州队",
            }))
        self.assertEqual(ctx.exception.status_code, 409)
        # 类别与名单不匹配：候补不能按常规替补检录，正选不能顶替
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 4, "何候补", "常规替补")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("接力替补名单", ctx.exception.detail)
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 4, "沈替补", "候补")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("候补名单", ctx.exception.detail)
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 4, "沈替补", "正选")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("正选", ctx.exception.detail)

    # ------------------------------------------------------------ 登记联动

    def test_03_athlete_registration_returns_relay_checkin(self):
        session_id = self.build_world()
        # 登记接口在登记之后提供关联的本场接力检录
        attached = self.created_entries[0].get("关联接力检录")
        self.assertIsNotNone(attached)
        self.assertEqual(attached[0]["id"], session_id)
        self.assertEqual(attached[0]["所属赛项"], "4x200米接力")
        self.assertEqual(attached[0]["代表队名称"], "厦门队")
        self.assertEqual(len(attached[0]["棒次"]), 4)
        # 登记运动员动作的返回同样携带关联检录
        attached_action = self.action_results[0].get("关联接力检录")
        self.assertIsNotNone(attached_action)
        self.assertEqual(attached_action[0]["id"], session_id)
        # 非接力项目不携带关联检录
        entry, missing = self.athlete_svc.create_entry({
            "姓名": "吴短跑", "所属队伍": "厦门队", "参赛号码": "XM-09",
            "报名项目": "男子100米",
        })
        self.assertIsNotNone(entry, missing)
        self.assertNotIn("关联接力检录", entry)

    # ------------------------------------------------------------ 第四棒冲突

    def test_04_anchor_conflict_single_runner_and_traceable(self):
        session_id = self.build_world()
        self.checkin_first_three(session_id)
        # 最后一人未到：领队先后报来常规替补与刚完成签到的候补，正选同时赶到
        sub_receipt = self.issue(session_id, 4, "沈替补", "常规替补")
        self.relay.signin(session_id, self.relay.SigninBody(**{"运动员": "何候补"}))
        reserve_receipt = self.issue(session_id, 4, "何候补", "候补")
        starter_receipt = self.issue(session_id, 4, "丁四", "正选")
        # 依次到检录入口确认：替补候场条先生效
        first = self.relay.confirm_receipt(sub_receipt["回执编号"])
        self.assertEqual(first["棒次"]["当前确认人"], "沈替补")
        self.assertEqual(first["棒次"]["剩余改报机会"], 1)
        # 正选赶回确认：用掉交棒前唯一一次改报机会
        second = self.relay.confirm_receipt(starter_receipt["回执编号"])
        self.assertEqual(second["棒次"]["当前确认人"], "丁四")
        self.assertEqual(second["棒次"]["剩余改报机会"], 0)
        self.assertEqual(second["棒次"]["原运动员"], "沈替补")
        # 候补再确认：改报机会已用完，回执被拒绝且留痕
        with self.assertRaises(HTTPException) as ctx:
            self.relay.confirm_receipt(reserve_receipt["回执编号"])
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("改报机会已用完", str(ctx.exception.detail))
        # 最终只有一名第四棒：检录席与发令台核对一致
        runner = self.relay.unique_runner(session_id, 4)
        self.assertEqual(runner["当前确认人"], "丁四")
        sheet = self.relay.starter_sheet(session_id)
        leg4 = next(item for item in sheet["棒次"] if item["棒次"] == 4)
        self.assertEqual(leg4["参赛人"], "丁四")
        # 另一人（及被替换者）的办理结果均可追溯
        replaced = self.receipt_state(session_id, sub_receipt["回执编号"])
        self.assertEqual(replaced["状态"], "已替换")
        self.assertIn("丁四", replaced["办理结果"])
        rejected = self.receipt_state(session_id, reserve_receipt["回执编号"])
        self.assertEqual(rejected["状态"], "已拒绝")
        self.assertIn("改报机会已用完", rejected["办理结果"])
        confirmed = self.receipt_state(session_id, starter_receipt["回执编号"])
        self.assertEqual(confirmed["状态"], "已确认")
        # 已确认回执重复确认幂等
        again = self.relay.confirm_receipt(starter_receipt["回执编号"])
        self.assertEqual(again["回执"]["状态"], "已确认")

    # ------------------------------------------------------------ 扣留/锁定/迟到回执

    def test_05_hold_lock_and_late_receipt_cannot_replace_started_leg(self):
        session_id = self.build_world()
        self.checkin_first_three(session_id)
        # 第四棒替补候场条确认
        sub_receipt = self.issue(session_id, 4, "沈替补", "常规替补")
        self.relay.confirm_receipt(sub_receipt["回执编号"])
        # 正选赶回开候场条，与替补确认交错：该回执被扣留
        starter_receipt = self.issue(session_id, 4, "丁四", "正选")
        held = self.relay.hold_receipt(starter_receipt["回执编号"])
        self.assertEqual(held["状态"], "被扣留")
        with self.assertRaises(HTTPException) as ctx:
            self.relay.confirm_receipt(starter_receipt["回执编号"])
        self.assertEqual(ctx.exception.status_code, 409)
        # 发令台按当前棒次表申请锁定第四棒
        version = self.sheet_version(session_id)
        locked = self.relay.lock_leg(session_id, 4, self.relay.LockBody(**{
            "申请方": "发令台", "棒次表版本": version,
        }))
        self.assertEqual(locked["状态"], "已锁定")
        # 前三棒依次起跑、交棒，第三棒交棒带动第四棒起跑
        self.relay.start_leg(session_id, 1)
        self.relay.exchange_leg(session_id, 1, self.relay.ExchangeBody(**{"实跑人": "甲一"}))
        self.relay.exchange_leg(session_id, 2, self.relay.ExchangeBody(**{"实跑人": "乙二"}))
        third = self.relay.exchange_leg(session_id, 3, self.relay.ExchangeBody(**{"实跑人": "丙三"}))
        self.assertEqual(third["下一棒"]["状态"], "已起跑")
        self.assertEqual(third["下一棒"]["起跑名单快照"], "沈替补")
        # 交棒后重送被扣回执：迟到回执不能把已起跑的棒次换人
        with self.assertRaises(HTTPException) as ctx:
            self.relay.resend_receipt(starter_receipt["回执编号"])
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("迟到回执", str(ctx.exception.detail))
        late = self.receipt_state(session_id, starter_receipt["回执编号"])
        self.assertEqual(late["状态"], "已拒绝")
        self.assertIn("不能更换已起跑棒次", late["办理结果"])
        # 两处核对唯一实跑人：仍是替补
        runner = self.relay.unique_runner(session_id, 4)
        self.assertEqual(runner["实跑人"], "沈替补")
        sheet = self.relay.starter_sheet(session_id)
        leg4 = next(item for item in sheet["棒次"] if item["棒次"] == 4)
        self.assertEqual(leg4["参赛人"], "沈替补")
        # 第四棒交棒（冲线）核对实跑人一致，场次完结
        finish = self.relay.exchange_leg(session_id, 4, self.relay.ExchangeBody(**{
            "实跑人": "沈替补",
        }))
        self.assertEqual(finish["核对结果"], "一致")
        self.assertEqual(self.relay.get_session(session_id)["状态"], "已完结")
        # 被扣回执的最终办理结果依然可追溯，且未改变起跑名单
        late = self.receipt_state(session_id, starter_receipt["回执编号"])
        self.assertEqual(late["状态"], "已拒绝")
        runner = self.relay.unique_runner(session_id, 4)
        self.assertEqual(runner["起跑名单快照"], "沈替补")

    # ------------------------------------------------------------ 棒次表版本

    def test_06_starter_lock_requires_current_sheet_version(self):
        session_id = self.build_world()
        self.checkin_first_three(session_id)
        self.checkin(session_id, 4, "沈替补", "常规替补")
        # 发令台拿到当前棒次表后，检录回执又改报了第四棒
        stale_version = self.sheet_version(session_id)
        self.checkin(session_id, 4, "丁四", "正选")
        self.assertGreater(self.sheet_version(session_id), stale_version)
        # 持上一版棒次表申请锁定被拒绝
        with self.assertRaises(HTTPException) as ctx:
            self.relay.lock_leg(session_id, 4, self.relay.LockBody(**{
                "申请方": "发令台", "棒次表版本": stale_version,
            }))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("已过期", ctx.exception.detail)
        # 重新获取后按最新版本锁定成功
        locked = self.relay.lock_leg(session_id, 4, self.relay.LockBody(**{
            "申请方": "发令台", "棒次表版本": self.sheet_version(session_id),
        }))
        self.assertEqual(locked["状态"], "已锁定")
        # 锁定期间不能确认新回执；解除锁定恢复交棒前的改报通道
        unlocked = self.relay.unlock_leg(session_id, 4, self.relay.UnlockBody(**{
            "申请方": "发令台",
        }))
        self.assertEqual(unlocked["状态"], "已检录")

    # ------------------------------------------------------------ 交棒核对

    def test_07_exchange_verifies_actual_runner_against_start_list(self):
        session_id = self.build_world()
        self.checkin_first_three(session_id)
        self.checkin(session_id, 4, "丁四")
        self.relay.start_leg(session_id, 1)
        first = self.relay.exchange_leg(session_id, 1, self.relay.ExchangeBody(**{
            "实跑人": "甲一",
        }))
        self.assertEqual(first["核对结果"], "一致")
        # 第二棒实跑人与起跑名单不一致：核对结果留痕
        second = self.relay.exchange_leg(session_id, 2, self.relay.ExchangeBody(**{
            "实跑人": "乙九",
        }))
        self.assertEqual(second["核对结果"], "不一致")
        self.assertEqual(second["起跑名单"], "乙二")
        self.assertEqual(second["实跑人"], "乙九")
        detail = self.relay.get_session(session_id)
        leg2 = next(item for item in detail["棒次"] if item["棒次"] == 2)
        self.assertEqual(leg2["核对结果"], "不一致")
        self.assertEqual(leg2["实跑人"], "乙九")
        self.assertEqual(leg2["起跑名单快照"], "乙二")

    # ------------------------------------------------------------ 重排限制

    def test_08_only_unexchanged_slots_rearranged_and_original_recoverable(self):
        session_id = self.build_world()
        # 预报阶段同一运动员不能占两个棒次
        with self.assertRaises(HTTPException) as ctx:
            self.relay.update_lineup(session_id, self.relay.LineupUpdate(**{
                "预报棒次": {1: "甲一", 2: "甲一"},
            }))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("两个棒次", ctx.exception.detail)
        self.checkin_first_three(session_id)
        self.relay.start_leg(session_id, 1)
        self.relay.exchange_leg(session_id, 1, self.relay.ExchangeBody(**{"实跑人": "甲一"}))
        # 已交棒的席位不能重排
        with self.assertRaises(HTTPException) as ctx:
            self.relay.update_lineup(session_id, self.relay.LineupUpdate(**{
                "预报棒次": {1: "沈替补"},
            }))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("仍未交棒", ctx.exception.detail)
        # 已检录的席位须走检录回执改报
        with self.assertRaises(HTTPException) as ctx:
            self.relay.update_lineup(session_id, self.relay.LineupUpdate(**{
                "预报棒次": {3: "沈替补"},
            }))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("已检录", ctx.exception.detail)
        # 仍未交棒且未检录的第四棒可以重排
        updated = self.relay.update_lineup(session_id, self.relay.LineupUpdate(**{
            "预报棒次": {4: "沈替补"},
        }))
        leg4 = next(item for item in updated["棒次"] if item["棒次"] == 4)
        self.assertEqual(leg4["预报运动员"], "沈替补")
        # 已核验的位置能找回原运动员
        detail = self.relay.get_session(session_id)
        leg1 = next(item for item in detail["棒次"] if item["棒次"] == 1)
        self.assertEqual(leg1["原运动员"], "甲一")
        self.assertEqual(leg1["当前确认人"], "甲一")

    # ------------------------------------------------------------ 领队查询

    def test_09_leader_queries_unsigned_substitute_availability(self):
        session_id = self.build_world()
        # 阮候补始终未签到
        before = self.relay.list_substitutes(session_id)["替补"]
        self.assertEqual(len(before), 3)
        unsigned = next(item for item in before if item["姓名"] == "阮候补")
        self.assertFalse(unsigned["已签到"])
        self.assertTrue(unsigned["可补位"])
        # 何候补完成签到后状态可见
        self.relay.signin(session_id, self.relay.SigninBody(**{"运动员": "何候补"}))
        signed = next(item for item in self.relay.list_substitutes(session_id)["替补"]
                      if item["姓名"] == "何候补")
        self.assertTrue(signed["已签到"])
        # 四棒全部锁定后，未签到的替补不再可补位
        self.checkin_first_three(session_id)
        self.checkin(session_id, 4, "沈替补", "常规替补")
        for leg_no in (1, 2, 3, 4):
            self.relay.lock_leg(session_id, leg_no, self.relay.LockBody(**{
                "申请方": "发令台", "棒次表版本": self.sheet_version(session_id),
            }))
        after = self.relay.list_substitutes(session_id)["替补"]
        unsigned = next(item for item in after if item["姓名"] == "阮候补")
        self.assertFalse(unsigned["已签到"])
        self.assertFalse(unsigned["可补位"])
        self.assertIn("无法补位", unsigned["说明"])

    # ------------------------------------------------------------ 候场条作废

    def test_10_void_waiting_slip_is_traceable(self):
        session_id = self.build_world()
        receipt = self.issue(session_id, 4, "沈替补", "常规替补")
        voided = self.relay.void_receipt(receipt["回执编号"], self.relay.ReasonBody(**{
            "原因": "正选已到，候场条作废",
        }))
        self.assertEqual(voided["状态"], "已作废")
        self.assertEqual(voided["办理结果"], "正选已到，候场条作废")
        with self.assertRaises(HTTPException) as ctx:
            self.relay.confirm_receipt(receipt["回执编号"])
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx:
            self.relay.void_receipt(receipt["回执编号"], self.relay.ReasonBody(**{}))
        self.assertEqual(ctx.exception.status_code, 409)
        stored = self.receipt_state(session_id, receipt["回执编号"])
        self.assertEqual(stored["状态"], "已作废")

    # ------------------------------------------------------------ 棒次边界

    def test_11_leg_limit_and_single_athlete_single_leg(self):
        session_id = self.build_world()
        # 接力最多四个有效棒次
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 5, "沈替补", "常规替补")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("四个有效棒次", ctx.exception.detail)
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 0, "沈替补", "常规替补")
        self.assertEqual(ctx.exception.status_code, 422)
        # 同一运动员不能同时占用两个棒次
        self.checkin(session_id, 4, "沈替补", "常规替补")
        with self.assertRaises(HTTPException) as ctx:
            self.issue(session_id, 1, "沈替补", "常规替补")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("两个棒次", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
