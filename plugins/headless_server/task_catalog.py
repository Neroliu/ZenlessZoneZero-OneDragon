"""Structured Chinese task catalog & OneDragon YAML config bridge for ZenlessZoneZero-OneDragon.

Directly modeled after March7thAssistant's ``task_catalog.py`` so CloudGameManager,
CloudGameUID, and the built-in Chinese Web Console all share the exact same schema.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml

# Default OneDragon group execution order (matching upstream PRIORITY values)
ONE_DRAGON_SUBAPPS: tuple[tuple[str, str, bool, str], ...] = (
    ("redemption_code", "兑换码", False, "自动兑换配置的绝区零兑换码"),
    ("email", "邮件领取", True, "自动打开邮箱一键领取所有邮件奖励"),
    ("daily_signin", "每日签到", True, "自动前往吼吼饼铺 / 刮刮卡 / 卦象集录完成每日签到"),
    ("random_play", "录像店营业", True, "自动前往录像店开启每日营业并指派宣传员"),
    ("coffee", "咖啡店", True, "自动前往咖啡店喝咖啡恢复电量"),
    ("charge_plan", "体力刷本", True, "按体力刷本计划自动消耗电量挑战实战模拟室/区域巡防/专业挑战室"),
    ("engagement_reward", "活跃度奖励", True, "自动领取每日活跃度 100/200/300/400 奖励"),
    ("city_fund", "丽都城募", True, "自动领取大月卡（丽都城募）等级与任务奖励"),
    ("ridu_weekly", "丽都周纪领奖", True, "自动领取每周丽都周纪积分奖励"),
    ("notorious_hunt", "恶名狩猎", True, "自动完成每周免费 3 次恶名狩猎周本"),
    ("lost_void", "迷失之地", False, "自动运行零号空洞·迷失之地获取每周悬赏积分/业绩点"),
    ("withered_domain", "枯萎之都", False, "自动运行零号空洞·枯萎之都"),
    ("hollow_eval_speed", "零号业绩速刷", False, "快速刷取零号空洞每周业绩点"),
    ("shiyu_defense", "式舆防卫战", False, "自动挑战式舆防卫战剧变节点"),
    ("intel_board", "情报板", False, "自动完成情报板委托任务"),
    ("suibian_temple", "随便观", True, "自动经营随便观（饮茶仙、游历派遣、制造、百宝通等）"),
    ("world_patrol", "锄大地", False, "按大世界路线自动巡逻战斗"),
    ("drive_disc_dismantle", "驱动盘拆解", False, "自动拆解指定等级以下的驱动盘"),
)

# Cloud-compatible tasks exposed in Web Console, CloudGameManager, and CloudGameUID
CLOUD_TASK_ORDER: tuple[str, ...] = (
    "one_dragon",
    "daily_signin",
    "random_play",
    "coffee",
    "charge_plan",
    "engagement_reward",
    "city_fund",
    "ridu_weekly",
    "notorious_hunt",
    "lost_void",
    "suibian_temple",
    "shiyu_defense",
    "intel_board",
    "drive_disc_dismantle",
    "email",
    "redemption_code",
    "game",
)

TASK_META: dict[str, dict[str, Any]] = {
    "one_dragon": {
        "name": "一条龙",
        "group": "日常总览",
        "description": "按一条龙顺序自动执行所有已开启的日常与周常模块（推荐日常默认运行）",
        "page": "one_dragon",
    },
    "daily_signin": {
        "name": "每日签到",
        "group": "日常任务",
        "description": "完成每日签到（支持吼吼饼铺 / 刮刮卡 / 卦象集录）",
        "page": "daily_signin",
    },
    "random_play": {
        "name": "录像店营业",
        "group": "日常任务",
        "description": "自动开门营业并选择宣传员",
        "page": "random_play",
    },
    "coffee": {
        "name": "咖啡店",
        "group": "日常任务",
        "description": "前往咖啡店喝咖啡恢复电量，可选喝完后自动刷体力",
        "page": "coffee",
    },
    "charge_plan": {
        "name": "体力刷本",
        "group": "日常任务",
        "description": "按体力刷本计划自动刷材料/驱动盘/突破素材",
        "page": "charge_plan",
    },
    "engagement_reward": {
        "name": "活跃度奖励",
        "group": "日常任务",
        "description": "领取当日活跃度奖励",
        "page": "engagement_reward",
    },
    "city_fund": {
        "name": "丽都城募",
        "group": "日常任务",
        "description": "一键领取丽都城募任务与等级奖励",
        "page": "city_fund",
    },
    "ridu_weekly": {
        "name": "丽都周纪",
        "group": "周常 / 专项",
        "description": "领取每周丽都周纪积分奖励",
        "page": "ridu_weekly",
    },
    "notorious_hunt": {
        "name": "恶名狩猎",
        "group": "周常 / 专项",
        "description": "挑战每周免费 3 次恶名狩猎周本",
        "page": "notorious_hunt",
    },
    "lost_void": {
        "name": "迷失之地",
        "group": "周常 / 专项",
        "description": "运行零号空洞·迷失之地获取悬赏委托积分 / 业绩点",
        "page": "lost_void",
    },
    "suibian_temple": {
        "name": "随便观",
        "group": "日常任务",
        "description": "随便观日常经营（饮茶仙、游历派遣、制造、百宝通等）",
        "page": "suibian_temple",
    },
    "shiyu_defense": {
        "name": "式舆防卫战",
        "group": "周常 / 专项",
        "description": "挑战式舆防卫战剧变节点",
        "page": "shiyu_defense",
    },
    "intel_board": {
        "name": "情报板",
        "group": "日常任务",
        "description": "自动接取并完成情报板任务",
        "page": "intel_board",
    },
    "drive_disc_dismantle": {
        "name": "驱动盘拆解",
        "group": "工具任务",
        "description": "批量拆解低品质或已弃置驱动盘",
        "page": "drive_disc_dismantle",
    },
    "email": {
        "name": "邮件领取",
        "group": "日常任务",
        "description": "一键领取邮箱中的全部奖励",
        "page": "email",
    },
    "redemption_code": {
        "name": "兑换码",
        "group": "工具任务",
        "description": "批量兑换绝区零礼包码",
        "page": "redemption_code",
    },
    "game": {
        "name": "仅启动云游戏",
        "group": "云游戏",
        "description": "仅启动并进入云·绝区零画面，便于手动预览或调试",
        "page": "game",
    },
}

# Field definitions per task (all Chinese labels, descriptions, types & options)
def _build_one_dragon_fields() -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for app_id, label, default_enabled, desc in ONE_DRAGON_SUBAPPS:
        fields.append(
            {
                "key": f"enable_{app_id}",
                "label": f"启用 · {label}",
                "description": desc,
                "section": "一条龙执行开关",
                "kind": "boolean",
                "type": "boolean",
                "default": default_enabled,
                "_storage": ("group", app_id),
            }
        )
    return fields


TASK_FIELD_DEFS: dict[str, list[dict[str, Any]]] = {
    "one_dragon": _build_one_dragon_fields(),
    "daily_signin": [
        {
            "key": "selected_sign",
            "label": "每日签到方式",
            "description": "选择每日签到执行的玩法（默认吼吼饼铺）",
            "section": "每日签到",
            "kind": "select",
            "type": "string",
            "default": "hou_hou_bakery",
            "options": ["hou_hou_bakery", "scratch_card", "trigrams_collection"],
            "option_labels": {
                "hou_hou_bakery": "吼吼饼铺",
                "scratch_card": "六分街刮刮卡",
                "trigrams_collection": "卦象集录",
            },
            "_storage": ("app", "daily_signin", "selected_sign"),
        },
    ],
    "random_play": [
        {
            "key": "transport_point",
            "label": "录像店传送点",
            "description": "前往录像店营业的快捷传送点",
            "section": "录像店营业",
            "kind": "select",
            "type": "string",
            "default": "录像店 - 柜台",
            "options": ["录像店 - 柜台", "澄辉坪 - 录像店营业点", "布亚斯特城区 - 录像店营业点"],
            "option_labels": {
                "录像店 - 柜台": "录像店 · 柜台（六分街）",
                "澄辉坪 - 录像店营业点": "澄辉坪 · 录像店营业点",
                "布亚斯特城区 - 录像店营业点": "布亚斯特城区 · 录像店营业点",
            },
            "_storage": ("app", "random_play", "transport_point"),
        },
        {
            "key": "agent_name_1",
            "label": "营业宣传员 1",
            "description": "填写代理人中文名，填「随机」则自动随机选择",
            "section": "录像店营业",
            "kind": "text",
            "type": "string",
            "default": "随机",
            "_storage": ("app", "random_play", "agent_name_1"),
        },
        {
            "key": "agent_name_2",
            "label": "营业宣传员 2",
            "description": "填写代理人中文名，填「随机」则自动随机选择",
            "section": "录像店营业",
            "kind": "text",
            "type": "string",
            "default": "随机",
            "_storage": ("app", "random_play", "agent_name_2"),
        },
    ],
    "coffee": [
        {
            "key": "transport_point",
            "label": "咖啡店传送点",
            "description": "选择前往喝咖啡的地图传送点",
            "section": "咖啡店",
            "kind": "select",
            "type": "string",
            "default": "六分街 - 咖啡店",
            "options": ["六分街 - 咖啡店", "澄辉坪 - 汀曼咖啡", "布亚斯特城区 - 片刻闲"],
            "option_labels": {
                "六分街 - 咖啡店": "六分街 · 咖啡店",
                "澄辉坪 - 汀曼咖啡": "澄辉坪 · 汀曼咖啡",
                "布亚斯特城区 - 片刻闲": "布亚斯特城区 · 片刻闲",
            },
            "_storage": ("app", "coffee", "transport_point"),
        },
        {
            "key": "run_charge_plan_afterwards",
            "label": "喝完咖啡后自动运行体力刷本",
            "description": "开启后，在咖啡店补充完电量会立即衔接执行体力刷本",
            "section": "咖啡店",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "coffee", "run_charge_plan_afterwards"),
        },
    ],
    "charge_plan": [
        {
            "key": "loop",
            "label": "循环执行刷本计划",
            "description": "所有计划项完成后从头循环，直到电量不足",
            "section": "体力刷本",
            "kind": "boolean",
            "type": "boolean",
            "default": True,
            "_storage": ("app", "charge_plan", "loop"),
        },
        {
            "key": "daily_reset_plan_times",
            "label": "每日自动重置计划已完成次数",
            "description": "每天首次运行时将各计划项的已完成次数归零",
            "section": "体力刷本",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "charge_plan", "daily_reset_plan_times"),
        },
        {
            "key": "restore_charge",
            "label": "电量不足时恢复方式",
            "description": "电量不足时是否自动使用储蓄电量或以太电池补充",
            "section": "体力刷本",
            "kind": "select",
            "type": "string",
            "default": "不使用",
            "options": ["不使用", "使用储蓄电量", "使用以太电池", "同时使用储蓄电量和以太电池"],
            "option_labels": {
                "不使用": "不使用（电量不足即停止）",
                "使用储蓄电量": "使用储蓄电量",
                "使用以太电池": "使用以太电池",
                "同时使用储蓄电量和以太电池": "同时使用储蓄电量和以太电池",
            },
            "_storage": ("app", "charge_plan", "restore_charge"),
        },
        {
            "key": "double_reward",
            "label": "优先刷双倍奖励活动本",
            "description": "开启后遇到双倍掉落活动时优先消耗双倍次数",
            "section": "体力刷本",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "charge_plan", "double_reward"),
        },
        {
            "key": "skip_plan",
            "label": "跳过已配置计划（仅刷代理人方案培养）",
            "description": "启用后跳过下方自定义列表",
            "section": "体力刷本",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "charge_plan", "skip_plan"),
        },
        {
            "key": "plan_list",
            "label": "体力刷本计划列表 (JSON)",
            "description": "每项包含 category_name（实战模拟室/区域巡防/专业挑战室）、mission_type_name、mission_name、plan_times、card_num、auto_battle_config",
            "section": "体力刷本",
            "kind": "json",
            "type": "array",
            "default": [
                {
                    "tab_name": "训练",
                    "category_name": "实战模拟室",
                    "mission_type_name": "基础材料",
                    "mission_name": "调查专项",
                    "level": "默认等级",
                    "auto_battle_config": "全配队通用",
                    "run_times": 0,
                    "plan_times": 1,
                    "card_num": "默认数量",
                    "predefined_team_idx": -1,
                    "notorious_hunt_buff_num": 1,
                }
            ],
            "_storage": ("app", "charge_plan", "plan_list"),
        },
    ],
    "notorious_hunt": [
        {
            "key": "weekly_challenge_start_weekday",
            "label": "每周开始挑战星期",
            "description": "从每周星期几开始执行恶名狩猎（1=周一 … 7=周日）",
            "section": "恶名狩猎",
            "kind": "select",
            "type": "integer",
            "default": 1,
            "options": [1, 2, 3, 4, 5, 6, 7],
            "option_labels": {
                "1": "周一",
                "2": "周二",
                "3": "周三",
                "4": "周四",
                "5": "周五",
                "6": "周六",
                "7": "周日",
            },
            "_storage": ("app", "notorious_hunt", "weekly_challenge_start_weekday"),
        },
        {
            "key": "loop",
            "label": "循环挑战计划",
            "description": "按列表循环打满每周 3 次免费次数",
            "section": "恶名狩猎",
            "kind": "boolean",
            "type": "boolean",
            "default": True,
            "_storage": ("app", "notorious_hunt", "loop"),
        },
        {
            "key": "plan_list",
            "label": "恶名狩猎计划列表 (JSON)",
            "description": "配置要挑战的 Boss 名称、等级、Buff 序号与配队方案",
            "section": "恶名狩猎",
            "kind": "json",
            "type": "array",
            "default": [],
            "_storage": ("app", "notorious_hunt", "plan_list"),
        },
    ],
    "lost_void": [
        {
            "key": "extra_task",
            "label": "迷失之地目标模式",
            "description": "选择每周迷失之地自动刷取目标",
            "section": "迷失之地",
            "kind": "select",
            "type": "string",
            "default": "完成悬赏委托",
            "options": ["完成悬赏委托", "刷满业绩点", "刷满周期奖励", "完成周计划次数"],
            "option_labels": {
                "完成悬赏委托": "完成悬赏委托（每周 8000 积分）",
                "刷满业绩点": "刷满每周业绩点",
                "刷满周期奖励": "刷满每周丁尼周期奖励",
                "完成周计划次数": "完成配置的每周计划次数",
            },
            "_storage": ("app", "lost_void", "extra_task"),
        },
        {
            "key": "mission_name",
            "label": "副本名称",
            "description": "迷失之地入口副本名（默认「战线肃清」）",
            "section": "迷失之地",
            "kind": "text",
            "type": "string",
            "default": "战线肃清",
            "_storage": ("app", "lost_void", "mission_name"),
        },
        {
            "key": "challenge_config",
            "label": "挑战策略配置",
            "description": "迷失之地鸣徽/武备与战斗策略名",
            "section": "迷失之地",
            "kind": "text",
            "type": "string",
            "default": "默认-成就模式",
            "_storage": ("app", "lost_void", "challenge_config"),
        },
        {
            "key": "daily_plan_times",
            "label": "每日计划次数",
            "description": "单日最多运行迷失之地的次数",
            "section": "迷失之地",
            "kind": "integer",
            "type": "integer",
            "default": 5,
            "minimum": 0,
            "maximum": 50,
            "_storage": ("app", "lost_void", "daily_plan_times"),
        },
        {
            "key": "weekly_plan_times",
            "label": "每周计划次数",
            "description": "每周计划运行的次数",
            "section": "迷失之地",
            "kind": "integer",
            "type": "integer",
            "default": 2,
            "minimum": 0,
            "maximum": 50,
            "_storage": ("app", "lost_void", "weekly_plan_times"),
        },
    ],
    "suibian_temple": [
        {
            "key": "yum_cha_sin",
            "label": "启用饮茶仙",
            "description": "自动前往饮茶仙完成采办与交付",
            "section": "随便观",
            "kind": "boolean",
            "type": "boolean",
            "default": True,
            "_storage": ("app", "suibian_temple", "yum_cha_sin"),
        },
        {
            "key": "yum_cha_sin_period_refresh",
            "label": "饮茶仙定期采办自动刷新",
            "description": "定期采办遇到低性价比时自动刷新",
            "section": "随便观",
            "kind": "boolean",
            "type": "boolean",
            "default": True,
            "_storage": ("app", "suibian_temple", "yum_cha_sin_period_refresh"),
        },
        {
            "key": "adventure_duration",
            "label": "游历派遣时长",
            "description": "邦布游历派遣的默认时间",
            "section": "随便观",
            "kind": "select",
            "type": "string",
            "default": "HOUR_20",
            "options": ["HOUR_4", "HOUR_8", "HOUR_12", "HOUR_20"],
            "option_labels": {
                "HOUR_4": "4 小时",
                "HOUR_8": "8 小时",
                "HOUR_12": "12 小时",
                "HOUR_20": "20 小时",
            },
            "_storage": ("app", "suibian_temple", "adventure_duration"),
        },
        {
            "key": "pawnshop_omnicoin_enabled",
            "label": "启用德丰大押 · 百宝通兑换",
            "description": "自动在德丰大押兑换百宝通奖励",
            "section": "随便观",
            "kind": "boolean",
            "type": "boolean",
            "default": True,
            "_storage": ("app", "suibian_temple", "pawnshop_omnicoin_enabled"),
        },
        {
            "key": "good_goods_purchase_enabled",
            "label": "启用好物铺自动购买",
            "description": "自动在好物铺采购商品",
            "section": "随便观",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "suibian_temple", "good_goods_purchase_enabled"),
        },
        {
            "key": "boo_box_purchase_enabled",
            "label": "启用邦巢自动购买",
            "description": "自动在邦巢招募高品质邦布",
            "section": "随便观",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "suibian_temple", "boo_box_purchase_enabled"),
        },
        {
            "key": "craft_drag_times",
            "label": "制造列表最大下拉次数",
            "description": "制造界面查找可制作商品时的最大滑动次数",
            "section": "随便观",
            "kind": "integer",
            "type": "integer",
            "default": 10,
            "minimum": 1,
            "maximum": 30,
            "_storage": ("app", "suibian_temple", "craft_drag_times"),
        },
    ],
    "shiyu_defense": [
        {
            "key": "critical_max_node_idx",
            "label": "剧变节点最大挑战层数",
            "description": "式舆防卫战剧变节点最高自动打到第几层（1-7）",
            "section": "式舆防卫战",
            "kind": "integer",
            "type": "integer",
            "default": 7,
            "minimum": 1,
            "maximum": 7,
            "_storage": ("app", "shiyu_defense", "critical_max_node_idx"),
        },
    ],
    "intel_board": [
        {
            "key": "auto_battle_config",
            "label": "自动战斗配置",
            "description": "情报板战斗使用的自动战斗策略名称",
            "section": "情报板",
            "kind": "text",
            "type": "string",
            "default": "全配队通用",
            "_storage": ("app", "intel_board", "auto_battle_config"),
        },
        {
            "key": "predefined_team_idx",
            "label": "预备编队编号",
            "description": "-1 表示使用当前出战配队，0 及以上为对应预备编队下标",
            "section": "情报板",
            "kind": "integer",
            "type": "integer",
            "default": -1,
            "minimum": -1,
            "maximum": 10,
            "_storage": ("app", "intel_board", "predefined_team_idx"),
        },
        {
            "key": "exp_grind_mode",
            "label": "刷经验模式",
            "description": "开启后情报板优先刷取经验委托",
            "section": "情报板",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "intel_board", "exp_grind_mode"),
        },
    ],
    "drive_disc_dismantle": [
        {
            "key": "dismantle_level",
            "label": "拆解驱动盘品质",
            "description": "选择自动拆解的驱动盘最高品质等级",
            "section": "驱动盘拆解",
            "kind": "select",
            "type": "string",
            "default": "A及以下",
            "options": ["B", "A及以下", "S及以下"],
            "option_labels": {
                "B": "仅 B 级",
                "A及以下": "A 级及以下",
                "S及以下": "S 级及以下（谨慎）",
            },
            "_storage": ("app", "drive_disc_dismantle", "dismantle_level"),
        },
        {
            "key": "dismantle_abandon",
            "label": "同时拆解已标记弃置的驱动盘",
            "description": "开启后会将游戏中标记为「弃置」的驱动盘一并拆解",
            "section": "驱动盘拆解",
            "kind": "boolean",
            "type": "boolean",
            "default": False,
            "_storage": ("app", "drive_disc_dismantle", "dismantle_abandon"),
        },
    ],
    "redemption_code": [
        {
            "key": "codes",
            "label": "兑换码列表",
            "description": "每行或数组填写一个待兑换的绝区零礼包码",
            "section": "兑换码",
            "kind": "list",
            "type": "array",
            "default": [],
            "_storage": ("redemption_codes",),
        },
    ],
    "email": [],
    "engagement_reward": [],
    "city_fund": [],
    "ridu_weekly": [],
    "game": [],
}


class ZzzTaskCatalog:
    """Reads & writes OneDragon per-instance YAML configs using M7A's exact HTTP schema."""

    def __init__(self, repo_root: str | Path, *, instance_idx: int = 1, group_id: str = "one_dragon"):
        self.repo_root = Path(repo_root).resolve()
        self.instance_idx = int(instance_idx)
        self.group_id = group_id
        self._lock = threading.RLock()

    @property
    def group_dir(self) -> Path:
        return self.repo_root / "config" / f"{self.instance_idx:02d}" / self.group_id

    @property
    def group_yml_path(self) -> Path:
        return self.group_dir / "_group.yml"

    @property
    def redemption_yml_path(self) -> Path:
        return self.repo_root / "config" / "redemption_codes.yml"

    def _app_yml_path(self, app_id: str) -> Path:
        return self.group_dir / f"{app_id}.yml"

    def _read_yaml(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    def _write_yaml(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".zzz_cfg_", suffix=".yml.tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def _default_charge_plan_list(cls) -> list[dict[str, Any]]:
        return next(
            (copy.deepcopy(f["default"]) for f in TASK_FIELD_DEFS.get("charge_plan", []) if f["key"] == "plan_list"),
            [],
        )

    @classmethod
    def _sanitize_charge_plan_list(cls, raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        cleaned: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            entry = copy.deepcopy(item)
            try:
                pt = int(entry.get("plan_times", 1))
            except (TypeError, ValueError):
                pt = 1
            entry["plan_times"] = max(1, pt)
            cleaned.append(entry)
        return cleaned

    def ensure_default_charge_plan_exists(self) -> Path:
        """Ensure charge_plan.yml exists and has a non-empty runnable plan_list so OneDragon never sees []."""
        with self._lock:
            p = self._app_yml_path("charge_plan")
            doc = self._read_yaml(p)
            changed = False
            sanitized = self._sanitize_charge_plan_list(doc.get("plan_list"))
            if not sanitized:
                doc["plan_list"] = self._default_charge_plan_list()
                changed = True
            elif sanitized != doc.get("plan_list"):
                doc["plan_list"] = sanitized
                changed = True
            if "loop" not in doc:
                doc["loop"] = True
                changed = True
            if changed or not p.is_file():
                self._write_yaml(p, doc)
            return p

    def ensure_default_group_exists(self) -> Path:
        with self._lock:
            if not self.group_yml_path.is_file():
                default_list = [
                    {"app_id": app_id, "enabled": default_enabled}
                    for app_id, _label, default_enabled, _desc in ONE_DRAGON_SUBAPPS
                ]
                self._write_yaml(self.group_yml_path, {"app_list": default_list})
            self.ensure_default_charge_plan_exists()
            return self.group_yml_path

    def _get_group_enable_map(self) -> dict[str, bool]:
        defaults = {app_id: en for app_id, _lbl, en, _desc in ONE_DRAGON_SUBAPPS}
        doc = self._read_yaml(self.group_yml_path)
        app_list = doc.get("app_list")
        if isinstance(app_list, list):
            for item in app_list:
                if isinstance(item, dict) and item.get("app_id"):
                    defaults[str(item["app_id"])] = bool(item.get("enabled", False))
        return defaults

    def _set_group_enables(self, updates: dict[str, bool]) -> None:
        self.ensure_default_group_exists()
        doc = self._read_yaml(self.group_yml_path)
        raw_list = doc.get("app_list")
        items: list[dict[str, Any]] = [
            {"app_id": str(it["app_id"]), "enabled": bool(it.get("enabled", False))}
            for it in (raw_list if isinstance(raw_list, list) else [])
            if isinstance(it, dict) and it.get("app_id")
        ]
        by_id = {it["app_id"]: it for it in items}
        for app_id, enabled in updates.items():
            if app_id in by_id:
                by_id[app_id]["enabled"] = bool(enabled)
            else:
                entry = {"app_id": app_id, "enabled": bool(enabled)}
                items.append(entry)
                by_id[app_id] = entry
        doc["app_list"] = items
        self._write_yaml(self.group_yml_path, doc)

    def _coerce_value(self, fdef: dict[str, Any], value: Any) -> Any:
        kind = fdef.get("kind", "text")
        if kind == "boolean":
            if isinstance(value, str):
                return value.strip().lower() in ("true", "1", "yes", "on")
            return bool(value)
        if kind == "integer" or (kind == "select" and fdef.get("type") == "integer"):
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                return int(value.strip())
            try:
                return int(value)
            except (TypeError, ValueError):
                return fdef.get("default", 0)
        if kind == "json":
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    try:
                        return json.loads(stripped)
                    except ValueError:
                        return fdef.get("default")
                return copy.deepcopy(fdef.get("default"))
            return value
        if kind == "list":
            if isinstance(value, str):
                return [s.strip() for s in value.replace(",", "\n").splitlines() if s.strip()]
            if isinstance(value, list):
                return [str(s).strip() for s in value if str(s).strip()]
            return []
        if isinstance(value, str):
            return self._normalize_select_value(fdef, value)
        return str(value) if value is not None else ""

    def resolve_task_id(self, name_or_id: str) -> str:
        raw = (name_or_id or "").strip()
        if not raw:
            raise ValueError("task name is required")
        if raw in TASK_META:
            return raw
        low = raw.lower()
        if low in ("main", "daily", "routine", "一条龙", "日常"):
            return "one_dragon"
        for tid, meta in TASK_META.items():
            if tid.lower() == low or meta["name"] == raw:
                return tid
        raise ValueError(f"未知任务: {name_or_id}")

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            enables = self._get_group_enable_map()
            result: list[dict[str, Any]] = []
            for tid in CLOUD_TASK_ORDER:
                meta = TASK_META[tid]
                fdefs = TASK_FIELD_DEFS.get(tid, [])
                enabled = True if tid in ("one_dragon", "game") else bool(enables.get(tid, True))
                result.append(
                    {
                        "id": tid,
                        "name": meta["name"],
                        "group": meta["group"],
                        "description": meta["description"],
                        "pausable": False,
                        "switches": [f"enable_{tid}"] if tid not in ("one_dragon", "game") else [],
                        "enabled": enabled,
                        "config_count": len(fdefs),
                    }
                )
            return result

    _LEGACY_SELECT_ALIASES: dict[str, str] = {
        "六分街-录像店": "录像店 - 柜台",
        "澄辉坪-随便观": "澄辉坪 - 录像店营业点",
        "澄辉坪-录像店营业点": "澄辉坪 - 录像店营业点",
        "布亚斯特城区-录像店": "布亚斯特城区 - 录像店营业点",
        "布亚斯特城区-录像店营业点": "布亚斯特城区 - 录像店营业点",
        "六分街-咖啡店": "六分街 - 咖啡店",
        "澄辉坪-汀曼咖啡": "澄辉坪 - 汀曼咖啡",
        "布亚斯特城区-片刻闲": "布亚斯特城区 - 片刻闲",
    }

    @classmethod
    def _normalize_select_value(cls, fdef: dict[str, Any], value: Any) -> Any:
        if fdef.get("kind") != "select" or not isinstance(value, str):
            return value
        opts = fdef.get("options") or []
        if value in opts:
            return value
        stripped = value.strip()
        mapped = cls._LEGACY_SELECT_ALIASES.get(stripped)
        if mapped and mapped in opts:
            return mapped
        # Fallback: ignore spaces around '-' when matching enum option labels
        compact = stripped.replace(" ", "")
        for opt in opts:
            if isinstance(opt, str) and opt.replace(" ", "") == compact:
                return opt
        return value

    def migrate_legacy_configs(self) -> int:
        """Rewrite any legacy select option strings on disk so OneDragon reads valid enum values."""
        migrated = 0
        with self._lock:
            for fdefs in TASK_FIELD_DEFS.values():
                for fdef in fdefs:
                    storage = fdef.get("_storage")
                    if not storage or storage[0] != "app" or fdef.get("kind") != "select":
                        continue
                    app_id, key = storage[1], storage[2]
                    path = self._app_yml_path(app_id)
                    if not path.is_file():
                        continue
                    doc = self._read_yaml(path)
                    if key not in doc:
                        continue
                    old_val = doc[key]
                    new_val = self._normalize_select_value(fdef, old_val)
                    if new_val != old_val:
                        doc[key] = new_val
                        self._write_yaml(path, doc)
                        migrated += 1
            self.ensure_default_charge_plan_exists()
        return migrated

    def _read_field_value(self, fdef: dict[str, Any], enables: dict[str, bool]) -> Any:
        storage = fdef["_storage"]
        kind = storage[0]
        if kind == "group":
            return bool(enables.get(storage[1], fdef["default"]))
        if kind == "app":
            app_id, key = storage[1], storage[2]
            doc = self._read_yaml(self._app_yml_path(app_id))
            if key in doc:
                return self._normalize_select_value(fdef, copy.deepcopy(doc[key]))
            return copy.deepcopy(fdef["default"])
        if kind == "redemption_codes":
            doc = self._read_yaml(self.redemption_yml_path)
            codes = doc.get("codes")
            if isinstance(codes, dict):
                return list(codes.keys())
            if isinstance(codes, list):
                return list(codes)
            return []
        return copy.deepcopy(fdef["default"])

    def get_task_config(self, task_id_or_name: str) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        meta = TASK_META[tid]
        fdefs = TASK_FIELD_DEFS.get(tid, [])
        with self._lock:
            enables = self._get_group_enable_map()
            fields: list[dict[str, Any]] = []
            values: dict[str, Any] = {}
            for fdef in fdefs:
                val = self._read_field_value(fdef, enables)
                key = fdef["key"]
                values[key] = copy.deepcopy(val)
                item: dict[str, Any] = {
                    "key": key,
                    "label": fdef["label"],
                    "title": fdef["label"],
                    "description": fdef.get("description", ""),
                    "section": fdef.get("section", meta["name"]),
                    "kind": fdef["kind"],
                    "type": fdef["type"],
                    "value": val,
                    "default": copy.deepcopy(fdef["default"]),
                    "secret": False,
                }
                if "options" in fdef:
                    item["options"] = copy.deepcopy(fdef["options"])
                    item["option_labels"] = copy.deepcopy(fdef.get("option_labels") or {})
                if "minimum" in fdef:
                    item["minimum"] = fdef["minimum"]
                if "maximum" in fdef:
                    item["maximum"] = fdef["maximum"]
                fields.append(item)

        return {
            "id": tid,
            "name": meta["name"],
            "page": meta["page"],
            "fields": fields,
            "values": values,
        }

    def update_task_config(self, task_id_or_name: str, updates: dict[str, Any]) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        if not isinstance(updates, dict):
            raise ValueError("task config payload must be a JSON object")
        raw_values = (
            updates["values"]
            if isinstance(updates.get("values"), dict) and len(updates) == 1
            else updates
        )
        fdefs = TASK_FIELD_DEFS.get(tid, [])
        by_key = {f["key"]: f for f in fdefs}
        by_label = {f["label"]: f for f in fdefs}

        with self._lock:
            group_updates: dict[str, bool] = {}
            app_updates: dict[str, dict[str, Any]] = {}
            codes_update: list[str] | None = None

            for raw_k, raw_v in raw_values.items():
                fdef = by_key.get(str(raw_k)) or by_label.get(str(raw_k))
                if fdef is None:
                    continue
                val = self._coerce_value(fdef, raw_v)
                storage = fdef["_storage"]
                if storage[0] == "group":
                    group_updates[storage[1]] = bool(val)
                elif storage[0] == "app":
                    app_updates.setdefault(storage[1], {})[storage[2]] = val
                elif storage[0] == "redemption_codes":
                    codes_update = list(val) if isinstance(val, list) else []

            if group_updates:
                self._set_group_enables(group_updates)

            for app_id, patch in app_updates.items():
                p = self._app_yml_path(app_id)
                doc = self._read_yaml(p)
                if app_id == "charge_plan":
                    existing_valid = self._sanitize_charge_plan_list(doc.get("plan_list"))
                    if "plan_list" in patch:
                        incoming_valid = self._sanitize_charge_plan_list(patch["plan_list"])
                        patch["plan_list"] = (
                            incoming_valid
                            if incoming_valid
                            else (existing_valid or self._default_charge_plan_list())
                        )
                    elif not existing_valid:
                        doc["plan_list"] = self._default_charge_plan_list()
                    if "loop" not in doc and "loop" not in patch:
                        doc["loop"] = True
                doc.update(patch)
                self._write_yaml(p, doc)

            if codes_update is not None:
                doc = self._read_yaml(self.redemption_yml_path)
                doc["codes"] = {str(c): 20990101 for c in codes_update if str(c).strip()}
                self._write_yaml(self.redemption_yml_path, doc)

        return self.get_task_config(tid)

    def reset_task_config(self, task_id_or_name: str) -> dict[str, Any]:
        tid = self.resolve_task_id(task_id_or_name)
        fdefs = TASK_FIELD_DEFS.get(tid, [])
        patch = {f["key"]: copy.deepcopy(f["default"]) for f in fdefs}
        return self.update_task_config(tid, patch)

    def read_config(self, *, mask_secrets: bool = True) -> dict[str, Any]:
        """Aggregate flat view of all task configurations (aligned with GET /api/configs/default)."""
        out: dict[str, Any] = {}
        for tid in CLOUD_TASK_ORDER:
            cfg = self.get_task_config(tid)
            if tid == "one_dragon":
                out.update(cfg["values"])
            elif cfg["values"]:
                out[tid] = cfg["values"]
        return out

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("config updates must be an object")
        one_dragon_patch: dict[str, Any] = {}
        for k, v in updates.items():
            if k.startswith("enable_"):
                one_dragon_patch[k] = v
            elif k in TASK_META and isinstance(v, dict):
                self.update_task_config(k, v)
        if one_dragon_patch:
            self.update_task_config("one_dragon", one_dragon_patch)
        return self.read_config()

    def list_workflows(self) -> list[str]:
        return []
