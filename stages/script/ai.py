"""script 段的 AI 版：請 AIR 平台改寫字卡標題、說明和台詞語氣，只准用代號放重點。

AI 只決定「怎麼說」，不決定「說什麼」：放哪幾項重點由程式先選好（core.pick），
AI 回來的句子由程式檢查，不合格就退回固定句型版。
"""
import json
import os
import re
import urllib.error
import urllib.request

from . import core

BASE_URL = "https://air.cgu.edu.tw/mercuryapi/v1"
DEFAULT_MODEL = "gpt-6.2-sol"
FALLBACK_MODELS = ["gpt-6-sol", "gpt-6.1-sol"]
TIMEOUT = 90
LEAD_MAX = 12  # 代號以外的字數上限：台詞只講重點

# 不准出現在 AI 寫的字裡（代號以外）：數字、日期、金額、百分比等，避免 AI 自己加原文沒有的事實
FORBIDDEN = re.compile(r"[0-9０-９]|[一二三四五六七八九十兩]+\s*[年月日號週天點]|星期|禮拜|明天|後天|下週|下周|今天|月底|月初|元|塊錢|%|％|百分之")

STYLE_HINT = {
    "formal": "正經版：語氣清楚、客氣，像學校正式說明。",
    "meme": "迷因版：語氣輕鬆、像同學提醒，可以俏皮，但不能失禮，也不能用表情符號。",
}


class AIError(Exception):
    pass


def call(messages, model, tries=3):
    """AIR 偶爾回空白內容（實測過），空白或連線失敗就再試，最多 tries 次。"""
    err = None
    for _ in range(tries):
        try:
            return _call_once(messages, model)
        except AIError as e:
            err = e
    raise err


def _call_once(messages, model):
    key = os.environ.get("MERCURY_API_KEY")
    if not key:
        raise AIError("沒有設定環境變數 MERCURY_API_KEY")
    body = json.dumps({"model": model, "messages": messages,
                       "response_format": {"type": "json_object"}}).encode("utf-8")
    req = urllib.request.Request(BASE_URL + "/chat/completions", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise AIError(f"AIR 回應 HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:200]}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise AIError(f"連不上 AIR：{e}")
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    if not content.strip():
        raise AIError("AIR 回了空白內容")
    content = content.strip().removeprefix("```json").removesuffix("```").strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        raise AIError(f"AIR 回的不是 JSON：{content[:120]!r}")


def prompt(style, title, chosen, required):
    facts_desc = []
    for role, f in (("截止日", chosen["deadline"]), ("資格", chosen["eligibility"]), ("其他", chosen["extra"])):
        if f:
            facts_desc.append(f"- {{{f['id']}}}（{role}，{f['type']}）：{f['text']}")
    lines_rule = "\n".join(f"- {cid}：{', '.join('{%s}' % c for c in codes) if codes else '不放任何代號'}"
                           for cid, codes in required.items())
    return f"""你要幫校園公告寫直式短影音的字卡文字和台詞。{STYLE_HINT[style]}
公告標題：{short_title_safe(title)}

可以用的重點（只能用代號引用，不能把內容寫出來，程式會把代號換回原文）：
{chr(10).join(facts_desc) or '（沒有）'}

規則：
1. 四張字卡依序是 opening（開場）、deadline（截止日）、eligibility（資格）、closing（結尾提醒）。
2. 每張字卡寫 heading（{core.LIMITS['heading']} 字以內）、caption（{core.LIMITS['caption']} 字以內）和 lines（台詞陣列）。
3. 每張字卡的 lines 句數和必須用的代號如下，每個代號只能用一次，不能用其他代號：
{lines_rule}
4. heading、caption、台詞裡（代號以外）不可以出現任何數字、日期、星期、金額、百分比，也不可以加原文沒有的事實（例如資格、金額、要交的文件）。
5. 代號要當成一整段原文放進句子裡，例如「別忘了，{{F1}}」；不要拆開，也不要在代號前後重複它的內容。
6. 只講重點：每句台詞在代號以外最多 {LEAD_MAX} 個字（例如「別錯過：{{F1}}」）；沒有代號的開場和結尾句也最多 {LEAD_MAX} 個字。heading、caption 也要短。

只輸出 JSON，格式：
{{"opening": {{"heading": "", "caption": "", "lines": [""]}}, "deadline": {{...}}, "eligibility": {{...}}, "closing": {{...}}}}"""


def short_title_safe(title):
    return core.short_title(title)


def validate(out, required, counts, facts_by_id):
    problems = []
    if not isinstance(out, dict):
        return ["不是 JSON 物件"]
    for cid in core.CARD_IDS:
        card = out.get(cid)
        if not isinstance(card, dict):
            problems.append(f"缺少 {cid}")
            continue
        for key in ("heading", "caption"):
            v = card.get(key)
            if not isinstance(v, str) or not v.strip():
                problems.append(f"{cid}.{key} 是空的")
            elif FORBIDDEN.search(v) or core.CODE.search(v):
                problems.append(f"{cid}.{key} 出現數字、日期、金額或代號：{v}")
            elif len(v) > core.LIMITS[key]:
                problems.append(f"{cid}.{key} 超過 {core.LIMITS[key]} 字")
        lines = card.get("lines")
        if not isinstance(lines, list) or len(lines) != counts[cid] or not all(isinstance(x, str) and x.strip() for x in lines):
            problems.append(f"{cid}.lines 要剛好 {counts[cid]} 句")
            continue
        used = [c for x in lines for c in core.CODE.findall(x)]
        if sorted(used) != sorted(required[cid]):
            problems.append(f"{cid} 的代號要剛好是 {required[cid]}，實際是 {used}")
        for x in lines:
            bare = core.CODE.sub("", x)
            if FORBIDDEN.search(bare):
                problems.append(f"{cid} 台詞在代號以外出現數字、日期或金額：{x}")
            elif len(re.sub(r"[，。、：；！？,.:;!? ]", "", bare)) > LEAD_MAX:
                problems.append(f"{cid} 台詞在代號以外超過 {LEAD_MAX} 字，只講重點：{x}")
            elif len(core.CODE.sub(lambda m: facts_by_id.get(m.group(1), {}).get("text", ""), x)) > core.LIMITS["line"]:
                problems.append(f"{cid} 台詞換回原文後超過 {core.LIMITS['line']} 字：{x}")
    return problems


def build_ai(style, title, facts_doc, log):
    model = os.environ.get("SCRIPT_MODEL", DEFAULT_MODEL)
    chosen = core.pick(facts_doc)
    planned = core.plan_lines(style, chosen)  # same facts and line counts as the template version
    required = {cid: [c for t in tpls for c in core.CODE.findall(t)] for cid, tpls in planned.items()}
    counts = {cid: len(tpls) for cid, tpls in planned.items()}
    facts_by_id = {f["id"]: f for f in (chosen["deadline"], chosen["eligibility"], chosen["extra"]) if f}
    messages = [{"role": "user", "content": prompt(style, title, chosen, required)}]
    last = []
    for attempt in (1, 2):
        out = None
        for candidate in [model] + [m for m in FALLBACK_MODELS if m != model]:
            try:
                out = call(messages, candidate)
                model = candidate
                break
            except AIError as e:  # AIR 偶爾一直回空白：換下一個模型
                log(f"{candidate} 沒有回應：{e}")
        if out is None:
            raise AIError("所有模型都沒有回應")
        last = validate(out, required, counts, facts_by_id)
        if not last:
            log(f"AI 版通過檢查（模型 {model}，第 {attempt} 次）")
            texts = {cid: {"heading": out[cid]["heading"].strip(), "caption": out[cid]["caption"].strip()} for cid in core.CARD_IDS}
            lines = {cid: [x.strip() for x in out[cid]["lines"]] for cid in core.CARD_IDS}
            warnings = []
            if chosen["skipped_unverified"]:
                warnings.append("未驗證、沒有放進字卡的重點：" + "、".join(chosen["skipped_unverified"]))
            return core.assemble(style, title, chosen, lines, texts, "ai", warnings, core.category(title, facts_doc))
        log(f"AI 版第 {attempt} 次沒通過：" + "；".join(last))
        messages += [{"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
                     {"role": "user", "content": "有這些問題，請修正後重新輸出完整 JSON：\n" + "\n".join(last)}]
    raise AIError("AI 版兩次都沒通過檢查：" + "；".join(last))
