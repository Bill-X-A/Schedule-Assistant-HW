"""人事排班助手的工具层 —— 大模型能调用的全部能力都在这里。

设计原则：
  1. 大模型只能调这里列出的函数，不能自己发明能力
  2. 提议类工具只校验、不写入。返回一个"提议"，真正写入靠人在页面上点确认，
     页面再调 apply_proposal()。模型理解错了，错的东西会摆在人眼前，而不是悄悄写进飞书
  3. 校验复用现有函数（parse_leave、lock_precheck、feasibility_precheck），模型绕不过去
  4. 解释类工具只读本次生成的结果，原因由确定性代码给出，模型只负责把话说顺

这一层不依赖 Streamlit，也不依赖大模型，可以单独测试。
"""

import inspect
import json
from typing import Dict, List, Optional

from roster_io import DEFAULT_PARAMS, SHIFT_ALIAS, RosterDataError, parse_leave
from roster_rules import (CN, EARLY, GROUP_MGMT, HARD_RULES, LATE, MID, OFF, SOFT_RULES,
                          Roster, _work_runs, check_all, feasibility_precheck,
                          lock_precheck)
from roster_store import (FINAL, DRAFT, get_habits, get_params, get_requests, get_result,
                          list_people, load_month, month_key)

SHIFT_CN = {"早": EARLY, "中": MID, "晚": LATE, "休": OFF}
MAX_WEIGHT_CHANGES = 2          # 一轮最多改两个权重——上次和人事一起调权重时定下的规矩

# ---------------------------------------------------------------- 给人事看的规则说明表
# 模型解释规则、提议调权重、体检报告，全部用这里的话，不让模型自己组织解释——
# 它会把方向说反、把意思说错。这里写错了，改这一处就全改了。
# 键是规则编号（和检查函数报的违规编号一致）。新增规则漏写这里，模块加载时直接报错。
RULE_GLOSSARY = {
    # ---- 硬约束：违反了就排不出来 ----
    "QUOTA": {"名称": "休息天数", "类型": "硬",
              "意思": "每人本月的休息天数必须正好等于额度（一般额度、个别调整、年假加起来）。",
              "例子": "本月一般休 9 天，赵爽有 3 天年假，他就必须休 12 天。"},
    "R11": {"名称": "全员上班日", "类型": "硬",
            "意思": "三薪、首销、月末小周六这些指定的日子，所有人都要上班，不能排休。",
            "例子": "10 月 1~3 日是三薪，这三天谁都不能休。"},
    "R5": {"名称": "销售每日人手", "类型": "硬",
           "意思": "个人消费和智慧办公加起来，每天早班至少 4 人、晚班至少 4 人（不算管理组）。",
           "例子": "某天销售早班只排了 3 个人，就排不出来。"},
    "R3b": {"名称": "晚班不能比早班多太多", "类型": "硬",
            "意思": "销售每天的晚班人数，最多只能比早班多 2 人。",
            "例子": "某天早班 4 人、晚班 7 人，多了 3 人，不允许。"},
    "R6": {"名称": "小组每日覆盖", "类型": "硬",
           "意思": "管理组、智慧办公每天各至少要有 1 个早班和 1 个晚班。",
           "例子": "管理组 3 人某天全排了早班，没人上晚班，不允许。"},
    "R6b": {"名称": "智慧办公不扎堆", "类型": "硬",
            "意思": "智慧办公同一天同一个班次最多 2 人，避免出现早早早晚、早晚晚晚。",
            "例子": "智慧办公 4 人都上班时，只能是两早两晚这类组合。"},
    "R4": {"名称": "周末人手", "类型": "硬",
           "意思": "周六周日全店在岗至少 12 人（含管理组）。",
           "例子": "某个周六只有 11 人上班，不允许。"},
    "R1": {"名称": "连上不超过 7 天", "类型": "硬",
           "意思": "任何人连续上班不能超过 7 天，跨月也连着算。",
           "例子": "上月最后 4 天在上班，本月 1~4 号又上班，就是连上 8 天，不允许。"},
    "R2": {"名称": "晚班不接早班", "类型": "硬",
           "意思": "前一天上晚班，第二天不能排早班，休息时间太短。早班接晚班是可以的。",
           "例子": "15 号晚班、16 号早班，不允许；中间要隔一个中班或休息。"},
    "R9b": {"名称": "连休长度", "类型": "硬",
            "意思": "系统安排的连休最多 2 天；员工自己申请的连休最多 3 天；4 天任何情况都不行。",
            "例子": "员工申请 15~17 号休可以；系统不会再在 14 号给他多加一天。"},
    "R9": {"名称": "连休次数", "类型": "硬",
           "意思": "每人每月连休（连着休 2 天及以上）最多 2 次。年假算一次连休。",
           "例子": "一个月里已经连休了两次，剩下的休息只能是单天。"},
    "MIDCAP": {"名称": "中班个数", "类型": "硬",
               "意思": "每人每月中班最多 4 个。",
               "例子": "某人已经排了 4 个中班，就不会再给他排第 5 个。"},
    "LEAVE": {"名称": "年假", "类型": "硬",
              "意思": "年假那几天必须是休息。",
              "例子": "赵爽 10~12 号年假，这三天一定是休。"},
    "LOCK": {"名称": "人事安排", "类型": "硬",
             "意思": "人事在「③ 人事安排」里锁定的必须排、不能排，必须照办。",
             "例子": "锁了孟妍 20 号不能排晚班，那天她就一定不是晚班。"},
    # ---- 软约束：尽量做到，做不到扣分，权重越高越优先照顾 ----
    "R3": {"名称": "销售早班不多于晚班", "类型": "软",
           "意思": "每天销售的早班人数尽量不超过晚班。",
           "例子": "某天早班 6 人、晚班 5 人，会扣分。",
           "调高会怎样": "早晚人数比例更符合要求；代价是其他方面更难兼顾。"},
    "R4b": {"名称": "周中不比周末人多", "类型": "软",
            "意思": "周中在岗人数尽量不超过周末最少的那天。这条基本只作观察，权重很低。",
            "例子": "周二上班 15 人、周六只有 13 人，会扣一点分。",
            "调高会怎样": "不建议调高：会逼着周末几乎没人能休。"},
    "R7": {"名称": "连休前后的班次", "类型": "软",
           "意思": "连休前一天尽量排早班（早下班）、后一天尽量排晚班（晚上班），让休息更完整。",
           "例子": "14 号晚班、15~16 号连休，14 号这个晚班会扣分。",
           "调高会怎样": "连休前后的班次更合理；代价是换班可能变多。"},
    "R14": {"名称": "管理组周末不休", "类型": "软",
            "意思": "管理组尽量周六周日不休。只有本月打开这个开关时才有效。",
            "例子": "开关打开时，管理组排在周六休会扣分。",
            "调高会怎样": "管理组周末更少休；管理组人少，调太高容易排不开。"},
    "R15": {"名称": "连上太久", "类型": "软",
            "意思": "连续上班超过个人上限（没填习惯的人是 4 天），每多一天扣一次分。",
            "例子": "上限 4 天的人连上了 6 天，扣两次。",
            "调高会怎样": "连上的段会变短；代价是休息更零散、连休可能变少、换班可能变多。"},
    "R16": {"名称": "全员日前集中放休", "类型": "软",
            "意思": "全员上班日的前一天，适合多安排一些人休息。只提示，不扣分。",
            "例子": "25 号是三薪，24 号多放几个人休。",
            "调高会怎样": "这条不扣分，调权重没有作用。"},
    "MID": {"名称": "中班太多", "类型": "软",
            "意思": "每天上中班的人超过 2 个时，多出来的部分扣分。",
            "例子": "某天 4 个人上中班，多出 2 个，扣两次。",
            "调高会怎样": "中班更少；代价是早晚之间少了过渡，可能更难排出规律的班。"},
    "SANDWICH": {"名称": "休息被打断", "类型": "软",
                 "意思": "出现\"休-上-休\"——休一天、上一天、又休一天，员工实际没歇到，扣分。",
                 "例子": "1 号休、2 号上班、3 号休，扣分。",
                 "调高会怎样": "休息更集中；代价是连上可能变长。"},
    "SHORTRUN": {"名称": "短段班次乱", "类型": "软",
                 "意思": "只连上 2~3 天的那一段里，班次不一致就扣分（应该全早或全晚）。",
                 "例子": "休、早、晚、休——这两天的班不一样，扣分。",
                 "调高会怎样": "短段的班更规整；代价是别的安排更难兼顾。"},
    "SWITCH": {"名称": "早晚直接换班", "类型": "软",
               "意思": "连续两天都上班，前一天早班、后一天晚班，扣分。让班次成块，不要来回换。",
               "例子": "早早晚晚 中间换了一次，扣分；早早早早 不扣。",
               "调高会怎样": "班次更成块、更规律；代价是个人早晚可能更不平均、连上可能变长。"},
    "SWITCH_MID": {"名称": "经中班换班", "类型": "软",
                   "意思": "早→中、中→晚、晚→中、中→早这类换班，扣分，力度比早晚直接换小。",
                   "例子": "早、中、晚 这样一路换过去，扣两次。",
                   "调高会怎样": "中班前后的换班更少；代价同上。"},
    "R10": {"名称": "早晚班不均衡", "类型": "软",
            "意思": "一个人一个月的早班天数和晚班天数相差超过 2 天，多出来的部分扣分。",
            "例子": "小王早班 14 天、晚班 8 天，差 6 天，超出 4 天，扣四次。",
            "调高会怎样": "每个人的早晚更平均；代价是班次可能更常切换。"
                          "注意：这是全店的规则，调它会改动所有人的班表。"},
    "REQUEST": {"名称": "员工需求", "类型": "软",
                "意思": "员工提的需求（某天想休、想上某个班）每满足一条就加分。",
                "例子": "孟妍想 20 号休，排成休就加分，排成晚班就失去这份分。",
                "调高会怎样": "需求满足得更多；代价是其他规则更容易被牺牲。"},
    "HABIT_REST": {"名称": "休息方式习惯", "类型": "软",
                   "意思": "员工选了\"喜欢连休\"或\"喜欢分散\"，没照顾到时扣分。",
                   "例子": "选了喜欢分散的人被排了两天连休，扣分。",
                   "调高会怎样": "更照顾大家的休息习惯；代价是其他安排更难兼顾。"},
    "HABIT_WEEKEND": {"名称": "周末休息习惯", "类型": "软",
                      "意思": "选了\"每周至少休一个周末日\"的人，哪一周没休到周末，扣分。",
                      "例子": "某人这周六周日都在上班，扣分。",
                      "调高会怎样": "更多人能休到周末；但周末人手有下限，选的人多时不可能人人满足。"},
}

# 人事的抱怨 -> 该调高的权重。方向永远是"调高"：所有抱怨的本质都是"这件事罚得不够重"。
# 方向和幅度由代码定，模型只负责把人事的话归到下面某一类。
COMPLAINTS = {
    "换班太乱": ["SWITCH", "SWITCH_MID"],
    "连上太久": ["R15"],
    "早晚班不均衡": ["R10"],
    "需求满足太少": ["REQUEST"],
    "中班太多": ["MID"],
    "休息太碎": ["SANDWICH"],
    "习惯没照顾到": ["HABIT_REST", "HABIT_WEEKEND"],
    "销售早班比晚班多": ["R3"],
    "连休前后班次不好": ["R7"],
}


def find_rule(text: str) -> Optional[str]:
    """按编号或中文名称找规则编号。找不到返回 None。"""
    t = (text or "").strip()
    for code in RULE_GLOSSARY:
        if code.upper() == t.upper():
            return code
    for code, g in RULE_GLOSSARY.items():
        if t and (t in g["名称"] or g["名称"] in t):
            return code
    return None


def rule_label(code: str) -> str:
    """"R10" -> "早晚班不均衡（R10）"。"""
    g = RULE_GLOSSARY.get(code)
    return f"{g['名称']}（{code}）" if g else code


def _weight_lines(code, before, after):
    g = RULE_GLOSSARY[code]
    return [f"{rule_label(code)}：{before} → {after}",
            f"    意思：{g['意思']}",
            f"    调高后：{g.get('调高会怎样', '')}"]


# 规则编号 -> 检查函数。解释规则时读函数的说明文字，保证解释和代码是同一份。
RULE_FUNCS = {
    "QUOTA": "c_quota", "R11": "c_r11_all_hands", "R5": "c_r5_daily_min",
    "R3B": "c_r3b_late_early_gap", "R6": "c_r6_group_coverage", "R6B": "c_r6b_smart_shift_cap",
    "R4": "c_r4_weekend_min", "R1": "c_r1_max_consecutive", "R2": "c_r2_shift_adjacency",
    "R9B": "c_r9b_off_run_length", "R9": "c_r9_off_run_count", "MIDCAP": "c_mid_cap",
    "LEAVE": "c_annual_leave", "LOCK": "c_lock", "R3": "c_r3_early_le_late",
    "R4B": "c_r4b_weekday_le_weekend", "R7": "c_r7_off_flanking", "R14": "c_r14_mgmt_weekend",
    "R15": "c_r15_soft_consecutive", "R16": "c_r16_pre_all_hands", "MID": "c_mid_usage",
    "SANDWICH": "c_sandwich", "SHORTRUN": "c_shortrun", "SWITCH": "c_switch",
    "R10": "c_r10_balance", "HABIT_REST": "c_habit_rest", "HABIT_WEEKEND": "c_habit_weekend",
}


class ToolContext:
    """工具运行时需要的东西：数据层、哪个月、本次生成的结果。由页面创建并传进来。"""

    def __init__(self, store, year: int, month: int, result: Optional[dict] = None):
        self.store = store
        self.year = year
        self.month = month
        self.mk = month_key(year, month)
        self.result = result            # 人事端 ④ 生成后存在 session_state 里的那份
        self._seq = 0

    def next_id(self) -> str:
        self._seq += 1
        return f"提议{self._seq}"


# ================================================================ 内部小工具

def _no_params_msg(ctx):
    return (f"{ctx.year}年{ctx.month}月的参数还没设置。请先到「① 本月设置」保存全员上班日和休息额度"
            f"（或者直接告诉我这个月哪几天全员上班、一般休几天）。"
            f"如果你要调的是别的月份，先在左侧栏切换月份。")


def _int(v):
    """大模型经常把数字写成文字（"30" 而不是 30），或写成 30.0。能看懂的都转成整数；
    看不懂的原样返回，交给后面的校验报错。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str):
        t = v.strip().replace("号", "").replace("日", "").replace("天", "")
        if t.lstrip("-").isdigit():
            return int(t)
    return v


def _active(ctx):
    names, gof = [], {}
    for p in list_people(ctx.store):
        if p["状态"] == "在编":
            names.append(p["姓名"])
            gof[p["姓名"]] = p["组别"]
    return names, gof


def _days_in_month(ctx):
    import calendar
    return calendar.monthrange(ctx.year, ctx.month)[1]


def _snapshot(ctx) -> str:
    """本月参数的快照。提议时记一份，确认时再比一次。"""
    return json.dumps(get_params(ctx.store, ctx.mk), ensure_ascii=False, sort_keys=True)


def _proposal(ctx, kind, summary, payload, errors, warnings):
    return {"提议编号": ctx.next_id(), "类型": kind, "内容": summary,
            "错误": errors, "警告": warnings, "可以确认": len(errors) == 0,
            "_payload": payload, "_base": _snapshot(ctx),
            "提示": ("请人事专员在页面上核对后点【确认】才会生效。" if not errors
                     else "有错误，不能确认。请改正后重新描述。")}


# ================================================================ 只读工具

def get_month_status(ctx) -> dict:
    """本月准备情况：参数、需求提交、习惯、定稿、预检。"""
    names, gof = _active(ctx)
    prm = get_params(ctx.store, ctx.mk)
    out = {"月份": f"{ctx.year}年{ctx.month}月", "在编人数": len(names)}
    if prm is None:
        out["本月参数"] = "未设置"
    else:
        st = prm["设置"]
        locks = 0
        for dd in st.get("锁定", {}).values():
            locks += len(dd)
        forbids = 0
        for dd in st.get("禁止", {}).values():
            forbids += len(dd)
        out["本月参数"] = {"全员上班日": prm["全员上班日"], "一般休息额度": prm["休息额度"],
                       "额度调整": st.get("额度调整", {}), "年假": st.get("年假", {}),
                       "锁定格数": locks, "禁止格数": forbids}
        w = dict(DEFAULT_PARAMS["weights"])
        w.update(st.get("权重", {}))
        out["当前权重"] = w

    submitted = set()
    for r in get_requests(ctx.store, ctx.mk):
        submitted.add(r["姓名"])
    missing = []
    for n in names:
        if n not in submitted:
            missing.append(n)
    out["需求"] = {"已提交人数": len(submitted & set(names)), "未提交": missing}

    habits = get_habits(ctx.store)
    filled = []
    wk = 0
    for n in names:
        if n in habits:
            filled.append(n)
            if habits[n]["周末休息"] != "无所谓":
                wk += 1
    out["个人习惯"] = {"填过的人数": len(filled), "要求每周休一个周末日的人数": wk}
    out["定稿"] = "已上传" if get_result(ctx.store, ctx.mk, FINAL) else "未上传"
    out["本次是否已生成排班"] = ctx.result is not None

    if prm is not None:
        try:
            cfg, nm, g2, _, _, warns = load_month(ctx.store, ctx.year, ctx.month, verbose=False)
            out["预检"] = feasibility_precheck(nm, g2, cfg) or ["全部通过"]
            out["数据提示"] = warns
        except RosterDataError as e:
            out["预检"] = [f"数据错误：{e}"]
    return out


def explain_rule(ctx, rule: str) -> dict:
    """解释某条规则，内容全部来自 RULE_GLOSSARY。可以用编号（R10）或中文名（早晚班不均衡）查。"""
    code = find_rule(rule)
    if code is None:
        names = []
        for c, g in RULE_GLOSSARY.items():
            names.append(rule_label(c))
        return {"错误": f"没有规则「{rule}」", "所有规则": names}
    g = RULE_GLOSSARY[code]
    out = {"规则": rule_label(code),
           "类型": "硬性规则（必须做到，做不到就排不出来）" if g["类型"] == "硬"
                   else "尽量做到的规则（做不到会扣分，权重越高越优先照顾）",
           "意思": g["意思"], "例子": g["例子"]}
    if g["类型"] == "软":
        prm = get_params(ctx.store, ctx.mk)
        w = dict(DEFAULT_PARAMS["weights"])
        if prm:
            w.update(prm["设置"].get("权重", {}))
        if code in w:
            out["当前权重"] = w[code]
        out["调高会怎样"] = g.get("调高会怎样", "")
    return out


def roster_summary(ctx) -> dict:
    """排班体检：本次生成结果的整体指标。调权重之前必须先看它——
    要先分清问题是"权衡出来的"（调权重有用）还是"结构性的"（调权重没用）。
    所有数字都由检查函数算出，模型只负责解读。"""
    if ctx.result is None:
        return {"错误": "本次还没有生成排班。请先在「④ 生成排班」点生成，再来体检。"}
    cfg, nm, g2, req, _, _ = load_month(ctx.store, ctx.year, ctx.month, verbose=False)
    grid = ctx.result["grid"]
    r = Roster(nm, g2, cfg, grid)
    vs = check_all(r, requests=req)

    # 连上段长度分布、超出个人上限的段
    dist = {}
    over_by_person = {}
    over_runs = 0
    near_all_hands = 0
    for n in nm:
        limit = cfg.consec_limit(n)
        for st, ln in _work_runs(grid[n]):
            dist[ln] = dist.get(ln, 0) + 1
            if ln > limit:
                over_runs += 1
                over_by_person[n] = over_by_person.get(n, 0) + 1
                # 这段里有全员上班日 -> 多半是结构性的：那几天谁都不能休
                for d in range(st, st + ln):
                    if (d + 1) in cfg.all_hands_days:
                        near_all_hands += 1
                        break
    top = sorted(over_by_person.items(), key=lambda kv: -kv[1])[:5]

    count, penalty = {}, {}
    hard = 0
    for v in vs:
        if v.level == "HARD":
            hard += 1
            continue
        lab = rule_label(v.rule)
        count[lab] = count.get(lab, 0) + 1
        penalty[lab] = penalty.get(lab, 0) + v.penalty

    imbalance = []
    for n in nm:
        e = sum(1 for v in grid[n] if v == EARLY)
        l = sum(1 for v in grid[n] if v == LATE)
        imbalance.append((abs(e - l), n, e, l))
    imbalance.sort(reverse=True)

    total_req = 0
    for dd in req.values():
        total_req += len(dd)
    unmet = count.get(rule_label("REQUEST"), 0)

    return {
        "硬约束违规": hard,
        "连上段长度分布（天数: 段数）": dict(sorted(dist.items())),
        "超出个人连上上限的段数": over_runs,
        "其中包含全员上班日的段数（多半是结构性的，调权重作用有限）": near_all_hands,
        "超出最多的人": [f"{n} {k}段" for n, k in top],
        "换班次数": count.get(rule_label("SWITCH"), 0),
        "员工需求": f"共 {total_req} 条，未满足 {unmet} 条",
        "早晚偏差最大的人": [f"{n} 早{e}晚{l}" for _, n, e, l in imbalance[:3]],
        "各软约束违规次数": count,
        "各软约束罚分": penalty,
        "说明": "某项罚分很高、且不是结构性原因，调高对应权重才有用；"
                "调高一项通常会让其他项变差，提议时要说明可能的代价。",
    }


def explain_person(ctx, name: str, day: Optional[int] = None) -> dict:
    """解释某人在本次生成结果里的情况。所有原因都来自检查函数和归因代码，不是模型编的。"""
    if ctx.result is None:
        return {"错误": "本次还没有生成排班。请先在「④ 生成排班」点生成，再来问。"}
    if day is not None:
        day = _int(day)
    from solve_roster import report_unmet
    names, gof = _active(ctx)
    if name not in names:
        return {"错误": f"在编人员里没有「{name}」", "在编人员": names}
    cfg, nm, g2, req, _, _ = load_month(ctx.store, ctx.year, ctx.month, verbose=False)
    grid = ctx.result["grid"]
    r = Roster(nm, g2, cfg, grid)
    row = grid[name]

    counts = {}
    for code in (EARLY, MID, LATE, OFF):
        counts[CN[code]] = sum(1 for v in row if v == code)
    longest = 0
    for st, ln in _work_runs(row):
        longest = max(longest, ln)

    issues = []
    for v in check_all(r, requests=req):
        if v.person != name:
            continue
        if day is not None and v.day not in (None, day):
            continue
        issues.append({"规则": rule_label(v.rule), "日期": v.day, "说明": v.msg,
                       "罚分": v.penalty, "硬性规则": v.level == "HARD"})

    unmet = []
    for n, d1, want, got, why in report_unmet(r, {name: req.get(name, {})}):
        if day is not None and d1 != day:
            continue
        unmet.append({"日期": d1, "想要": CN[want], "实排": CN[got], "原因": why})

    out = {"姓名": name, "组别": g2[name],
           "本月班表": "".join(CN[v] for v in row),
           "统计": counts, "最长连上": longest,
           "个人上限": cfg.consec_limit(name),
           "未满足的需求": unmet, "触发的规则": issues}
    if day is not None:
        out["当天"] = f"{day}日排的是{CN[row[day - 1]]}"
    return out


# ================================================================ 提议类工具（只校验，不写入）

def propose_params(ctx, all_hands_days: Optional[List[int]] = None, quota: Optional[int] = None,
                   quota_adjust: Optional[List[dict]] = None,
                   annual_leave: Optional[List[dict]] = None) -> dict:
    """提议本月参数。没给的项保持原样；额度调整和年假按人合并（日期写空表示取消此人年假）。"""
    days = _days_in_month(ctx)
    names, gof = _active(ctx)
    cur = get_params(ctx.store, ctx.mk)
    cur_ah = cur["全员上班日"] if cur else []
    cur_q = cur["休息额度"] if cur else None
    cur_st = dict(cur["设置"]) if cur else {}

    errors, warnings, summary = [], [], []
    new_ah = cur_ah
    if all_hands_days is not None:
        new_ah = []
        for d in all_hands_days:
            d = _int(d)
            if not isinstance(d, int) or not 1 <= d <= days:
                errors.append(f"全员上班日 {d} 不在 1~{days} 之间")
            else:
                new_ah.append(d)
        new_ah = sorted(set(new_ah))
        summary.append(f"全员上班日：{cur_ah or '无'} → {new_ah or '无'}")

    new_q = cur_q
    if quota is not None:
        quota = _int(quota)
        if not isinstance(quota, int) or not 0 <= quota <= days:
            errors.append(f"休息额度 {quota} 不合理")
        else:
            new_q = quota
            summary.append(f"一般休息额度：{cur_q} → {quota} 天")
    if new_q is None:
        errors.append("本月还没有休息额度，必须给一个")

    adjust = dict(cur_st.get("额度调整", {}))
    for item in quota_adjust or []:
        n, v = item.get("name"), item.get("days")
        v = _int(v) if v is not None else None
        if n not in names:
            errors.append(f"额度调整：在编人员里没有「{n}」")
            continue
        if v is None:
            adjust.pop(n, None)
            summary.append(f"额度调整：取消 {n} 的单独额度")
        elif not isinstance(v, int) or not 0 <= v <= days:
            errors.append(f"额度调整：{n} 的 {v} 天不合理")
        else:
            adjust[n] = v
            summary.append(f"额度调整：{n} 本月休 {v} 天")

    leave = dict(cur_st.get("年假", {}))
    for item in annual_leave or []:
        n, text = item.get("name"), (item.get("dates") or "").strip()
        if n not in names:
            errors.append(f"年假：在编人员里没有「{n}」")
            continue
        if gof[n] == GROUP_MGMT:
            errors.append(f"年假：{n} 是管理组，管理组年假请手工安排")
            continue
        if not text:
            leave.pop(n, None)
            summary.append(f"年假：取消 {n} 的年假")
            continue
        try:
            ds = parse_leave(text, days)
        except ValueError as e:
            errors.append(f"年假：{n} 的日期「{text}」有误：{e}")
            continue
        leave[n] = text
        summary.append(f"年假：{n} {ds[0]}~{ds[-1]} 日共 {len(ds)} 天（额外的，不占一般额度）")
        for d in ds:
            if d in new_ah:
                warnings.append(f"{n} 的年假 {d} 日是全员上班日")

    if not summary and not errors:
        errors.append("没有任何要改的内容")
    new_st = dict(cur_st)
    new_st["额度调整"] = adjust
    new_st["年假"] = leave
    payload = {"all_hands": new_ah, "quota": new_q, "settings": new_st}
    return _proposal(ctx, "本月参数", summary, payload, errors, warnings)


def propose_locks(ctx, items: List[dict]) -> dict:
    """提议锁定。每项 {name, day, kind: 必须/不能/清除, shift: 早/中/晚/休}。
    在现有锁定基础上合并，然后跑锁定预检。冲突作为警告列出，仍可确认（和 ③ 页一致）。"""
    days = _days_in_month(ctx)
    names, gof = _active(ctx)
    cur = get_params(ctx.store, ctx.mk)
    if cur is None:
        return _proposal(ctx, "人事锁定", [], {}, [_no_params_msg(ctx)], [])
    st = cur["设置"]
    locked, forbidden = {}, {}
    for n, dd in st.get("锁定", {}).items():
        locked[n] = dict(dd)
    for n, dd in st.get("禁止", {}).items():
        forbidden[n] = dict(dd)

    errors, summary = [], []
    for it in items:
        n, d, kind, sh = it.get("name"), _int(it.get("day")), it.get("kind"), it.get("shift")
        if n not in names:
            errors.append(f"在编人员里没有「{n}」")
            continue
        if not isinstance(d, int) or not 1 <= d <= days:
            errors.append(f"{n} 的日期 {d} 不在 1~{days} 之间")
            continue
        key = str(d)
        if kind == "清除":
            locked.get(n, {}).pop(key, None)
            forbidden.get(n, {}).pop(key, None)
            summary.append(f"{n} {d}日：清除锁定")
            continue
        if sh not in SHIFT_CN:
            errors.append(f"{n} {d}日的班次「{sh}」只能是 早/中/晚/休")
            continue
        code = SHIFT_CN[sh]
        locked.get(n, {}).pop(key, None)            # 同一格只保留一种状态
        forbidden.get(n, {}).pop(key, None)
        if kind == "必须":
            locked.setdefault(n, {})[key] = code
            summary.append(f"{n} {d}日：必须排{sh}")
        elif kind == "不能":
            forbidden.setdefault(n, {})[key] = code
            summary.append(f"{n} {d}日：不能排{sh}")
        else:
            errors.append(f"{n} {d}日：kind 只能是 必须/不能/清除")

    warnings = []
    if not errors:
        try:
            cfg, nm, g2, _, _, _ = load_month(ctx.store, ctx.year, ctx.month, verbose=False)
            cfg.locked = {}
            for n, dd in locked.items():
                cfg.locked[n] = {int(k): v for k, v in dd.items()}
            cfg.forbidden = {}
            for n, dd in forbidden.items():
                cfg.forbidden[n] = {int(k): v for k, v in dd.items()}
            warnings = lock_precheck(nm, g2, cfg)
        except RosterDataError as e:
            errors.append(str(e))
    payload = {"锁定": locked, "禁止": forbidden}
    return _proposal(ctx, "人事锁定", summary, payload, errors, warnings)


def propose_weights(ctx, changes: List[dict]) -> dict:
    """提议调权重。每项 {key, value, reason}。一轮最多改两个。"""
    cur = get_params(ctx.store, ctx.mk)
    if cur is None:
        return _proposal(ctx, "调整权重", [], {}, [_no_params_msg(ctx)], [])
    w = dict(DEFAULT_PARAMS["weights"])
    w.update(cur["设置"].get("权重", {}))
    errors, summary, warnings = [], [], []
    if len(changes) > MAX_WEIGHT_CHANGES:
        errors.append(f"一次最多调 {MAX_WEIGHT_CHANGES} 个权重——同时改太多，"
                      f"效果变了也分不清是哪个起的作用")
    new = dict(w)
    for c in changes[:MAX_WEIGHT_CHANGES]:
        k, v, why = c.get("key"), _int(c.get("value")), c.get("reason", "")
        if k not in w:
            k2 = find_rule(k)                     # 模型可能写了中文名
            if k2 in w:
                k = k2
            else:
                errors.append(f"没有权重「{k}」，可调的有："
                              f"{'、'.join(rule_label(x) for x in sorted(w))}")
                continue
        if not isinstance(v, int) or not 0 <= v <= 200:
            errors.append(f"{k} 的值 {v} 不合理（0~200 的整数）")
            continue
        new[k] = v
        summary.extend(_weight_lines(k, w[k], v))
        if why:
            summary.append(f"    理由：{why}")
        if w[k] and (v >= w[k] * 3 or v * 3 <= w[k]):
            warnings.append(f"{k} 变化超过 3 倍，幅度很大，建议先小步调")
    warnings.append("调完后需要在「④ 生成排班」重新生成，才能看到效果")
    return _proposal(ctx, "调整权重", summary, {"权重": new}, errors, warnings)


def propose_fix(ctx, complaint: str, affected: str) -> dict:
    """人事抱怨班表 -> 提议调高对应权重。调哪个、往哪调、调多少全部由代码决定：
    模型只负责把人事的话归到 COMPLAINTS 的某一类，并判断是很多人还是个别人。"""
    if complaint not in COMPLAINTS:
        return {"错误": f"抱怨类别只能是：{'、'.join(COMPLAINTS)}"}
    if affected == "个别人":
        return {"不适用": "这是个别人的问题。调权重会改动全店所有人的班表，代价太大。"
                          "请先用 explain_person 查这个人的情况和原因，"
                          "再用 propose_locks 针对他本人调整（比如某几天不能排早班）。"}
    if affected != "很多人":
        return {"错误": "affected 只能是「很多人」或「个别人」"}
    cur = get_params(ctx.store, ctx.mk)
    if cur is None:
        return _proposal(ctx, "调整权重", [], {}, [_no_params_msg(ctx)], [])
    w = dict(DEFAULT_PARAMS["weights"])
    w.update(cur["设置"].get("权重", {}))
    new = dict(w)
    summary = [f"针对：{complaint}"]
    for code in COMPLAINTS[complaint]:
        before = w[code]
        after = min(200, max(before + 2, round(before * 1.5)))      # 一律调高，约 1.5 倍
        new[code] = after
        summary.extend(_weight_lines(code, before, after))
    warnings = ["调完后需要在「④ 生成排班」重新生成，才能看到效果",
                "调高一项通常会让别的方面变差，生成后请对比一下"]
    return _proposal(ctx, "调整权重", summary, {"权重": new}, [], warnings)


# ================================================================ 确认后写入（只由页面调用）

def apply_proposal(ctx, proposal: dict):
    """人点了确认后，页面调这个函数写入飞书。模型调不到它——它不在工具清单里。"""
    from roster_store import save_params
    if not proposal.get("可以确认"):
        raise RosterDataError("这个提议有错误，不能确认")
    # 提议里存的是"当时的全部锁定/参数 + 这次的改动"。如果提议之后有人在页面上改过，
    # 直接写入会把那些改动悄悄冲掉。所以比对快照，变了就拒绝。
    if _snapshot(ctx) != proposal.get("_base"):
        raise RosterDataError(f"{proposal['提议编号']} 提出之后，本月参数被改过，这个提议已过期。"
                              f"请让助手重新提议。")
    kind, p = proposal["类型"], proposal["_payload"]
    cur = get_params(ctx.store, ctx.mk)
    if kind == "本月参数":
        save_params(ctx.store, ctx.mk, p["all_hands"], p["quota"], p["settings"])
        return
    if cur is None:
        raise RosterDataError("本月参数不存在")
    st = dict(cur["设置"])
    st.update(p)                                     # 锁定/禁止 或 权重，其余原样保留
    save_params(ctx.store, ctx.mk, cur["全员上班日"], cur["休息额度"], st)


# ================================================================ 给大模型的工具清单

TOOLS = {
    "get_month_status": get_month_status,
    "explain_rule": explain_rule,
    "explain_person": explain_person,
    "roster_summary": roster_summary,
    "propose_params": propose_params,
    "propose_locks": propose_locks,
    "propose_weights": propose_weights,
    "propose_fix": propose_fix,
}

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_month_status",
        "description": "查看本月排班准备情况：参数是否设置、全员上班日、额度、年假、锁定数、当前权重、"
                       "谁还没交需求、个人习惯填写情况、预检结果、是否已生成排班。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "explain_rule",
        "description": "解释某条排班规则：中文名称、意思、例子、是不是硬性规则、当前权重、调高会怎样。"
                       "向人事解释任何规则时都必须先调用它，用它返回的话来讲。",
        "parameters": {"type": "object", "properties": {
            "rule": {"type": "string", "description": "规则编号（如 SWITCH、R10）或中文名称（如 早晚班不均衡）"}},
            "required": ["rule"]}}},
    {"type": "function", "function": {
        "name": "explain_person",
        "description": "解释某人在本次生成的排班里的情况：整月班表、早中晚休统计、最长连上、"
                       "触发了哪些规则、哪些需求没满足及原因。必须先生成过排班。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "员工姓名"},
            "day": {"type": "integer", "description": "可选，只看某一天"}},
            "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "roster_summary",
        "description": "排班体检：本次生成结果的整体指标——连上段长度分布、超出个人上限的段数和集中在谁、"
                       "其中多少是全员上班日造成的结构性问题、换班次数、需求满足情况、早晚偏差最大的人、"
                       "各软约束的违规次数和罚分。调权重之前必须先调用它。必须先生成过排班。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "propose_params",
        "description": "提议修改本月参数（不会立即生效，需人事确认）。没提到的项保持原样。",
        "parameters": {"type": "object", "properties": {
            "all_hands_days": {"type": "array", "items": {"type": "integer"},
                               "description": "全员上班日的完整列表（三薪、首销、月末小周六）"},
            "quota": {"type": "integer", "description": "一般员工本月休息天数"},
            "quota_adjust": {"type": "array", "description": "个别人的休息天数；days 为 null 表示取消",
                             "items": {"type": "object", "properties": {
                                 "name": {"type": "string"}, "days": {"type": "integer"}}}},
            "annual_leave": {"type": "array", "description": "年假；dates 如 10-14 或 3,10-14，空字符串表示取消",
                             "items": {"type": "object", "properties": {
                                 "name": {"type": "string"}, "dates": {"type": "string"}}}}}}}},
    {"type": "function", "function": {
        "name": "propose_locks",
        "description": "提议人事锁定（不会立即生效，需人事确认）。会自动检查冲突。",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"},
                "day": {"type": "integer"},
                "kind": {"type": "string", "enum": ["必须", "不能", "清除"]},
                "shift": {"type": "string", "enum": ["早", "中", "晚", "休"]}},
                "required": ["name", "day", "kind"]}}},
            "required": ["items"]}}},
    {"type": "function", "function": {
        "name": "propose_weights",
        "description": "只在人事明确说出具体数值时使用，比如「把换班的权重调到 25」。"
                       "人事只是抱怨班表、没给数字时，不要用这个，用 propose_fix。"
                       "提议不会立即生效，需人事确认。一次最多两个。",
        "parameters": {"type": "object", "properties": {
            "changes": {"type": "array", "items": {"type": "object", "properties": {
                "key": {"type": "string"}, "value": {"type": "integer"},
                "reason": {"type": "string"}}, "required": ["key", "value"]}}},
            "required": ["changes"]}}},
    {"type": "function", "function": {
        "name": "propose_fix",
        "description": "人事抱怨班表时使用（连上太久、换班太乱、早晚不均衡……）。"
                       "你只需要把抱怨归到一个类别、并判断是很多人还是个别人；调哪个权重、调高多少由系统决定。"
                       "个别人的问题系统会拒绝，改用 explain_person 和 propose_locks。提议需人事确认。",
        "parameters": {"type": "object", "properties": {
            "complaint": {"type": "string", "enum": list(COMPLAINTS)},
            "affected": {"type": "string", "enum": ["很多人", "个别人"],
                         "description": "抱怨针对很多人还是个别人。不确定就先调 roster_summary 看数据"}},
            "required": ["complaint", "affected"]}}},
]


def call_tool(ctx, name: str, arguments: dict) -> dict:
    """按名字调工具。模型传来的名字不在清单里、参数不对，都返回错误而不是抛异常，
    让模型能看到错误并自己修正。"""
    func = TOOLS.get(name)
    if func is None:
        return {"错误": f"没有工具「{name}」"}
    try:
        return func(ctx, **(arguments or {}))
    except TypeError as e:
        return {"错误": f"参数不对：{e}"}
    except RosterDataError as e:
        return {"错误": str(e)}


def for_model(result: dict) -> str:
    """交给模型看的版本：去掉内部用的 _payload，转成 JSON 文本。"""
    clean = {}
    for k, v in result.items():
        if not k.startswith("_"):
            clean[k] = v
    return json.dumps(clean, ensure_ascii=False)



def _glossary_self_check():
    """新增规则或权重时漏写了说明表，模块一加载就报错——
    否则助手解释那条规则时只能自己编，或者给人事看一串编号。"""
    missing = []
    for k in DEFAULT_PARAMS["weights"]:
        if k not in RULE_GLOSSARY:
            missing.append(k)
    covered = set()
    for code in RULE_FUNCS:
        if find_rule(code) is None:
            missing.append(code)
        covered.add(RULE_FUNCS[code])
    for f in HARD_RULES + SOFT_RULES:
        if f.__name__ not in covered:
            missing.append(f.__name__)
    for codes in COMPLAINTS.values():
        for c in codes:
            if c not in DEFAULT_PARAMS["weights"]:
                missing.append(f"抱怨类别里的 {c} 不是可调的权重")
    if missing:
        raise RuntimeError(f"规则说明表 RULE_GLOSSARY 缺少：{missing}")


_glossary_self_check()
