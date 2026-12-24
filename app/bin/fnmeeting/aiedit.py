"""纪要 AI 编辑：指令校验、去寒暄、输出校验与提示词。"""

from __future__ import annotations

import re

AI_EDIT_PROMPT = (
    "你是会议纪要的文字编辑助手。你唯一能做的事，是按照用户给出的修改指令，"
    "修改 <纪要原文> 中的文字。必须严格遵守：\n"
    "1. 只输出修改后的完整纪要正文（Markdown），不要输出任何解释、说明、开场白、"
    "代码块围栏或对话内容；\n"
    "2. 不得回答问题、不得聊天、不得扩写或创作与指令无关的内容；如果指令不是在要求修改纪要文字，"
    "或无法在不改变事实的前提下完成，就原样输出 <纪要原文> 的内容，不要添加任何说明；\n"
    "3. 保持原有标题层级、列表、表格结构（表格的行数、列数、对齐行不变）、数字、金额、日期和事实不变，"
    "除非指令明确要求修改；\n"
    "4. 不要编造原文没有的信息；只改指令涉及的部分，其余文字逐字保持不变。"
)
_AI_EDIT_RE = re.compile(
    r"(替换|改为|改成|换成|精简|缩写|压缩|润色|改写|正式|书面|口语|删除|删掉|去掉|补全|统一|"
    r"修正|纠错|错别字|调整|整理|改名)")
_AI_CHAT_RE = re.compile(
    r"([?？]|吗$|^你好|^hi\b|^hello|你是谁|什么|怎么|为什么|谁是|几点|哪里|多少|介绍一下|"
    r"讲讲|写一|写个|翻译|笑话|故事)", re.I)

def guard_ai_edit_instruction(ins: str) -> dict:
    """第一道防线：判断是不是「修改纪要文字」的指令；聊天/提问/创作类直接拦截。"""
    t = str(ins or "").strip()
    if not t:
        return {"ok": False, "kind": "empty",
                "msg": "请先输入修改指令，例如：把“小明”改成“晓明”。"}
    is_edit = bool(_AI_EDIT_RE.search(t))
    is_chat = bool(_AI_CHAT_RE.search(t))
    if is_chat and not is_edit:
        return {
            "ok": False, "kind": "chat",
            "msg": "越权指令已拦截：AI 只修改这份会议纪要的文字，不聊天、不回答问题。"
                   "请换成修改指令，例如：把“小明”改成“晓明”。",
        }
    if not is_edit:
        return {
            "ok": False, "kind": "unknown",
            "msg": "看不出要改哪里。支持的说法：把 A 替换为 B / 精简 / 改为正式语气 / 删掉某句。",
        }
    return {"ok": True, "kind": ""}

def strip_ai_chatter(raw: str) -> dict:
    """剥掉模型爱加的开场白（「好的，以下是修改后的纪要：」）或 ``` 代码块包裹。"""
    out = str(raw or "").strip()
    cleaned = False
    # 先去掉开场白：模型常写成「好的，以下是修改后的纪要：」再跟代码块包裹
    for _ in range(2):
        before = out
        out = re.sub(r"^(好的|当然|没问题|收到)[，,。!！\s]*", "", out)
        out = re.sub(r"^以下是(修改|改写|调整|校对)(后|过)?的[^：:\n]*[：:]\s*", "", out)
        out = out.strip()
        if out == before:
            break
        cleaned = True
    # ``` 包裹（通常在开场白之后；取完整包裹的内容）
    if out.startswith("```"):
        m = re.match(r"^```[a-zA-Z]*\n([\s\S]*?)\n```\s*$", out) \
            or re.match(r"^```[a-zA-Z]*\n([\s\S]*?)\n```", out)
        if m:
            out = m.group(1).strip()
            cleaned = True
    return {"text": out, "cleaned": cleaned}

def _text_bigrams(s: str) -> tuple[dict, int]:
    t = re.sub(r"\s+", "", str(s or ""))
    m: dict[str, int] = {}
    for i in range(len(t) - 1):
        g = t[i:i + 2]
        m[g] = m.get(g, 0) + 1
    return m, max(0, len(t) - 1)

def _text_similarity(a: str, b: str) -> float:
    A, an = _text_bigrams(a)
    B, bn = _text_bigrams(b)
    if not an and not bn:
        return 1.0
    if not an or not bn:
        return 0.0
    hit = 0
    for g, c in A.items():
        hit += min(c, B.get(g, 0))
    return (2.0 * hit) / (an + bn)

def validate_ai_edit_output(orig: str, next_text: str) -> dict:
    """第四道防线：输出跑偏（回答提问/扩写/写文案/破坏表格）一律拦截，不返回给前端。"""
    out = str(next_text or "")
    if not out.strip():
        return {"ok": False, "msg": "AI 返回了空内容，已丢弃，没有写入。"}
    o = str(orig or "")
    if len(o.strip()) < 30:
        if len(out) > len(o) * 4 + 30:
            return {"ok": False,
                    "msg": "返回内容明显变长（疑似扩写或夹带解释），已拦截，没有写入。"}
        return {"ok": True, "sim": 1.0}
    sim = _text_similarity(o, out)
    if sim < 0.55:
        return {
            "ok": False,
            "msg": f"改动幅度过大（与原内容相似度仅 {round(sim * 100)}%），"
                   "超出「只修改纪要文字」的范围，已拦截，没有写入。",
        }
    if len(out) > len(o) * 1.8 + 120:
        return {"ok": False,
                "msg": "返回内容明显变长（疑似扩写或夹带解释），已拦截，没有写入。"}
    ol = len(re.findall(r"^\s*\|.*\|\s*$", o, flags=re.M))
    nl = len(re.findall(r"^\s*\|.*\|\s*$", out, flags=re.M))
    if ol and ol != nl:
        return {"ok": False, "msg": "表格结构被破坏（表格行数不一致），已拦截，没有写入。"}
    return {"ok": True, "sim": sim}
