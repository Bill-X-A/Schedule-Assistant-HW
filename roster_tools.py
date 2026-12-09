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

# 权重的大白话含义。模型靠它把"换班太多了"对应到 SWITCH。
WEIGHT_GUIDE = {
    "SWITCH": "连续两天上班却换了班次（早→晚直接换）。嫌班次不规律、来回换班，就调高它",
    "SWITCH_MID": "经过中班的换班（早→中、中→晚等）。同上，力度弱一些",
    "SHORTRUN": "只连上两三天的短段里班次不统一",
    "R15": "连上超过个人上限（默认 4 天）。嫌连上太久，就调高它",
    "R10": "个人早班和晚班天数差太多。嫌有人早班太多或晚班太多，就调高它",
    "SANDWICH": "休-上-休，休息被一天班割裂",
    "REQUEST": "员工需求满足了就加分。嫌需求满足得太少，就调高它",
    "MID": "每天中班超过 2 人的部分。嫌中班太多，就调高它",
    "R7": "连休前一天排早、后一天排晚",
    "R3": "销售每天早班人数多于晚班",
    "R14": "管理组周末排休（本月开关打开时才有效）",
    "R4b": "周中在岗人数超过周末最低值（基本只作观察）",
    "HABIT_REST": "个人习惯·休息方式没被照顾到",
    "HABIT_WEEKEND": "个人习惯·周末休息没被照顾到",
}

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
    """解释某条规则。说明文字直接取自引擎里检查函数的文档，保证和代码是同一份。"""
    key = rule.strip().upper()
    fname = RULE_FUNCS.get(key)
    if fname is None:
        return {"错误": f"没有规则「{rule}」", "可查的规则": sorted(RULE_FUNCS)}
    func = None
    for f in HARD_RULES + SOFT_RULES:
        if f.__name__ == fname:
            func = f
    hard = func in HARD_RULES
    out = {"规则": key, "类型": "硬约束（违反就排不出来）" if hard else "软约束（违反会罚分）",
           "说明": inspect.getdoc(func) or ""}
    if not hard:
        prm = get_params(ctx.store, ctx.mk)
        w = dict(DEFAULT_PARAMS["weights"])
        if prm:
            w.update(prm["设置"].get("权重", {}))
        if key in w:
            out["当前权重"] = w[key]
        if key in WEIGHT_GUIDE:
            out["白话"] = WEIGHT_GUIDE[key]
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
        count[v.rule] = count.get(v.rule, 0) + 1
        penalty[v.rule] = penalty.get(v.rule, 0) + v.penalty

    imbalance = []
    for n in nm:
        e = sum(1 for v in grid[n] if v == EARLY)
        l = sum(1 for v in grid[n] if v == LATE)
        imbalance.append((abs(e - l), n, e, l))
    imbalance.sort(reverse=True)

    total_req = 0
    for dd in req.values():
        total_req += len(dd)
    unmet = count.get("REQUEST", 0)

    return {
        "硬约束违规": hard,
        "连上段长度分布（天数: 段数）": dict(sorted(dist.items())),
        "超出个人连上上限的段数": over_runs,
        "其中包含全员上班日的段数（多半是结构性的，调权重作用有限）": near_all_hands,
        "超出最多的人": [f"{n} {k}段" for n, k in top],
        "换班次数": count.get("SWITCH", 0) + count.get("SWITCH_MID", 0),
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
        issues.append({"规则": v.rule, "日期": v.day, "说明": v.msg,
                       "罚分": v.penalty, "硬约束": v.level == "HARD"})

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
            errors.append(f"没有权重「{k}」，可调的有：{'、'.join(sorted(w))}")
            continue
        if not isinstance(v, int) or not 0 <= v <= 200:
            errors.append(f"{k} 的值 {v} 不合理（0~200 的整数）")
            continue
        new[k] = v
        summary.append(f"{k}：{w[k]} → {v}（{WEIGHT_GUIDE.get(k, '')}）" + (f"。理由：{why}" if why else ""))
        if w[k] and (v >= w[k] * 3 or v * 3 <= w[k]):
            warnings.append(f"{k} 变化超过 3 倍，幅度很大，建议先小步调")
    warnings.append("调完后需要在「④ 生成排班」重新生成，才能看到效果")
    return _proposal(ctx, "调整权重", summary, {"权重": new}, errors, warnings)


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
}

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_month_status",
        "description": "查看本月排班准备情况：参数是否设置、全员上班日、额度、年假、锁定数、当前权重、"
                       "谁还没交需求、个人习惯填写情况、预检结果、是否已生成排班。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "explain_rule",
        "description": "解释某条排班规则是什么意思、是硬约束还是软约束、当前权重多少。",
        "parameters": {"type": "object", "properties": {
            "rule": {"type": "string", "description": "规则编号，如 SWITCH、R15、R6B、MIDCAP"}},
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
        "description": "提议调整软约束权重（不会立即生效，需人事确认）。一次最多两个。"
                       "把人事对班表的抱怨对应到权重：" +
                       "；".join(f"{k}={v}" for k, v in WEIGHT_GUIDE.items()),
        "parameters": {"type": "object", "properties": {
            "changes": {"type": "array", "items": {"type": "object", "properties": {
                "key": {"type": "string"}, "value": {"type": "integer"},
                "reason": {"type": "string"}}, "required": ["key", "value"]}}},
            "required": ["changes"]}}},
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
