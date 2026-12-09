"""排班助手的对话层：和大模型来回传话、执行工具、收集提议。

一轮对话的流程：
    人说一句话 -> 发给模型（带上工具清单）
      -> 模型要调工具：执行工具，把结果交回模型，再问一次
      -> 模型给出回答：结束
    最多来回 MAX_ROUNDS 次，防止模型一直调工具停不下来。

模型客户端是"注入"进来的：线上用智谱，测试时换成一个按剧本回答的假模型，
这样整条链路不连网也能测。
"""

import json

from roster_tools import TOOL_SPECS, call_tool, for_model

MAX_ROUNDS = 6           # 一轮对话里最多调几次模型
KEEP_TURNS = 10          # 历史里保留最近几轮问答

SYSTEM_PROMPT = """你是华为零售门店排班系统的人事助手，服务对象是负责排班的人事专员。当前处理的是 {month}。

你能做的事（都通过工具）：
- 查本月准备情况：get_month_status
- 解释某条规则：explain_rule
- 解释某人在本次排班里的情况、某天为什么这么排：explain_person
- 本次排班的整体体检：roster_summary
- 提议修改本月参数、人事锁定、权重：propose_params / propose_locks / propose_weights

必须遵守：
1. 事实只能来自工具的返回结果。不确定就调工具查，不要凭印象或猜测回答。
2. 解释"为什么"时，只能用 explain_person 返回的原因和触发的规则，不要自己编造原因。
   如果返回的原因是"与其他规则综合权衡后未能满足"，就照实说，不要替它补理由。
3. 要修改参数、锁定或权重，必须调用 propose_params / propose_locks / propose_weights。
   只有工具真的返回了"提议编号"，你才能说"已提议，请到下方「待确认」处核对，点确认才生效"。
   没有调用工具，就绝对不能说已经提议、也不能提"待确认"。
   提议返回了错误时，把错误告诉他，问清楚再重新提议。
4. 你不能生成排班。需要重新生成时，请他到「④ 生成排班」点生成按钮。
5. 人事抱怨班表时（连上太多、换班太乱、需求满足太少……），按这个顺序：
   a. 先调 roster_summary 看数据。还没生成排班的话，请他先去④生成。
   b. 用数据回答：问题有多严重、集中在谁身上、是不是结构性的（比如挨着全员上班日）。
   c. 如果是结构性的，直接说调权重作用有限，不要硬提议。
   d. 否则直接提议调对应的权重：抱怨的方向是明确的（太多就是要罚得更重），不要反问"增加还是减少"。
      先用 get_month_status 看当前值，小步调整（大约 1.5 倍），一次最多两个，
      并说明依据的数据和可能的代价（调高一项通常会让别的项变差）。
   e. 只有完全对应不到哪个权重时，才先问清楚。
6. 回答用中文，简短直接。不知道就说不知道。超出排班范围的问题，说明你只负责排班。"""


def make_client(api_key: str):
    """线上用的智谱客户端。"""
    from zhipuai import ZhipuAI
    return ZhipuAI(api_key=api_key)


def _calls_of(message):
    """取出模型这次要调的工具。不同版本 SDK 返回的对象略有不同，这里统一一下。"""
    calls = getattr(message, "tool_calls", None) or []
    out = []
    for c in calls:
        out.append({"id": c.id, "name": c.function.name,
                    "arguments": c.function.arguments or "{}"})
    return out


def chat_turn(client, model: str, history: list, user_text: str, ctx):
    """处理一句话。返回 (回答文字, 新的历史, 本轮产生的提议列表)。

    history 里只存人说的话和助手的最终回答；工具调用的中间过程只在本轮内使用，
    不留到下一轮——工具结果都是大段数据，留着几轮就把上下文撑爆了；
    下一轮需要事实时模型会再调一次工具，数据是实时读的，反而更新鲜。
    """
    system = SYSTEM_PROMPT.format(month=f"{ctx.year}年{ctx.month}月")
    messages = [{"role": "system", "content": system}]
    for h in history:                       # 历史里可能带着页面用的 _tools 字段，发给模型前去掉
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_text})
    proposals = []
    used = []                               # 本轮调用过的工具名，给页面显示用

    for _ in range(MAX_ROUNDS):
        resp = client.chat.completions.create(model=model, messages=messages,
                                              tools=TOOL_SPECS, tool_choice="auto")
        msg = resp.choices[0].message
        calls = _calls_of(msg)

        if not calls:                                     # 模型给出了回答，本轮结束
            reply = (msg.content or "").strip() or "（助手没有给出回答）"
            # 确定性检查：嘴上说"待确认"，实际却没产生任何提议——模型在编，戳穿它
            if "待确认" in reply and not proposals:
                reply += ("\n\n⚠️ 系统提示：助手提到了「待确认」，但这一轮它并没有调用提议工具，"
                          "所以没有生成任何提议。请换个更明确的说法再试，"
                          "比如「把换班的罚分调高一点」「孟妍 20 号不能排晚班」。")
            new_history = list(history)
            new_history.append({"role": "user", "content": user_text})
            new_history.append({"role": "assistant", "content": reply, "_tools": used})
            return reply, new_history[-2 * KEEP_TURNS:], proposals

        # 模型要调工具：先把它的调用请求记进本轮消息，再逐个执行，把结果交回去
        tool_calls = []
        for c in calls:
            tool_calls.append({"id": c["id"], "type": "function",
                               "function": {"name": c["name"], "arguments": c["arguments"]}})
        messages.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": tool_calls})
        for c in calls:
            used.append(c["name"])
            try:
                args = json.loads(c["arguments"])
            except ValueError:
                result = {"错误": "参数不是合法的 JSON，请重新调用"}
            else:
                result = call_tool(ctx, c["name"], args)
            if "提议编号" in result:
                proposals.append(result)
            messages.append({"role": "tool", "tool_call_id": c["id"],
                             "content": for_model(result)})

    reply = "这个问题我来回查了几次还是没理清，请换个更具体的说法再问一次。"
    new_history = list(history)
    new_history.append({"role": "user", "content": user_text})
    new_history.append({"role": "assistant", "content": reply, "_tools": used})
    return reply, new_history[-2 * KEEP_TURNS:], proposals
