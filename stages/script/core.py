"""script 段：把 facts.json 變成 <風格>/script.json（AGENTS.md 第 6、9、10 節）。

台詞只放代號（例如「請注意期限：{F1}」），由程式把代號換回原文（text），再轉成念法（spoken）。
截止日與資格只來自 verified=true 的重點，原文一字不改；開場與結尾不放任何重點。
"""
import re

from .spoken import to_spoken

STYLES = ("formal", "meme")
CARD_IDS = ("opening", "deadline", "eligibility", "closing")
MAX_LINES = 5  # 開場、截止日、資格、結尾各一句；有金額時資格卡多一句
# 字數上限（暫定，第一支影片出來後再調；以 text 的字數算，代號換回原文後）
LIMITS = {"heading": 10, "caption": 24, "quote": 80, "line": 70}
CODE = re.compile(r"\{(F\d+)\}")

TEMPLATES = {
    "formal": {
        "opening": {"heading": "公告重點", "line": "這則公告的重點，一次看完。"},
        "deadline": {"heading": "截止日", "caption": "請留意期限", "line": "請注意期限：{F}",
                     "none_caption": "原文沒有寫截止日", "none_line": "這則公告沒有寫截止日，請看原文確認。"},
        "eligibility": {"heading": "資格條件", "caption": "請確認你符合條件", "line": "資格條件：{F}",
                        "too_long": "資格條件比較長，請看畫面上的原文。",
                        "none_caption": "原文沒有寫資格", "none_line": "這則公告沒有寫資格限制，請看原文確認。"},
        "amount": "金額：{F}",
        "documents": "需要準備：{F}",
        "closing": {"heading": "回到原文", "caption": "詳細規定以原文為準", "line": "詳細內容請點回原文確認。"},
    },
    "meme": {
        "opening": {"heading": "先別滑走", "line": "欸，這則公告有重點，快速帶你看完。"},
        "deadline": {"heading": "死線警報", "caption": "錯過就沒了", "line": "死線在這：{F}",
                     "none_caption": "原文沒寫死線", "none_line": "這則公告沒寫死線，記得自己點原文確認。"},
        "eligibility": {"heading": "你符合嗎", "caption": "先對一下條件", "line": "先看你符不符合：{F}",
                        "too_long": "條件有點長，直接看畫面上的原文。",
                        "none_caption": "原文沒寫條件", "none_line": "這則公告沒寫資格限制，點原文再確認一次。"},
        "amount": "錢的部分：{F}",
        "documents": "要交的東西：{F}",
        "closing": {"heading": "別拖", "caption": "細節以原文為準", "line": "不要拖到最後，細節點回原文看。"},
    },
}

# 公告類型 → 背景圖。cards 段先用字卡的 image 找 theme.json 的 images，找不到再用字卡 id
CATEGORIES = (
    ("scholarship", re.compile(r"獎學金|助學金|獎助|補助|工讀")),
    ("graduation", re.compile(r"畢業|離校|學位證書")),
    ("course", re.compile(r"停修|選課|加退選|課程|修課|學分|轉系|輔系|雙主修")),
)


def category(title, facts_doc):
    text = (title or "") + "".join(f.get("text", "") for f in facts_doc.get("facts", [])[:3])
    for name, pattern in CATEGORIES:
        if pattern.search(text):
            return name
    return "general"  # 不屬於上面三類（例如活動公告、Outlook 信件）就用一般公告的背景


ELIG_WORDS = re.compile(r"資格|須|需|應|限|符合|具|年級|學生|成績|以上|以內|不得")
CONTACT_LINE = re.compile(r"承辦|聯絡|分機|洽詢|如有疑問|經辦|(?:信箱|[Ee]-?mail|電話)\s*[:：]|[\w.+-]+@[\w-]+\.[\w.]+")


def find_contact(document):
    """從原文找聯絡窗口（承辦人、分機、信箱…），照原文回傳（文字, 出處）；找不到回 None。"""
    for page in document.get("pages", []):
        lines = [l.strip() for l in (page.get("text") or "").splitlines()]
        for i, line in enumerate(lines):
            if line and CONTACT_LINE.search(line):
                picked = [l for l in lines[i:i + 3] if l and (CONTACT_LINE.search(l) or len(l) <= 20)]
                text = "　".join(picked)[:120]
                label = "內文" if page.get("page", 0) == 0 else f"附件第 {page['page']} 頁"
                return text, label
    return None


DATE_IN_TITLE = re.compile(r"\d{2,3}年\d{1,2}月\d{1,2}日|\d{1,4}/\d{1,2}(?:/\d{1,2})?|\d{1,2}月\d{1,2}日")


class ScriptError(Exception):
    """Input problem; message says which file and field."""


def page_label(fact):
    return "內文" if fact.get("page", 0) == 0 else f"附件第 {fact['page']} 頁"


def short_title(title):
    """Title without the date part, so headings never carry a deadline (第 10 節)."""
    title = title or ""
    # 英文為主的標題（例如「115-1 Applying for Course Withdrawal (申請課程停修)」）改用括號裡的中文
    cjk = re.search(r"[（(]([^()（）]*[一-鿿][^()（）]*)[)）]", title)
    if cjk and sum(c.isascii() for c in title) > len(title) / 2:
        title = cjk.group(1)
    m = DATE_IN_TITLE.search(title)
    t = title[: m.start()] if m else title
    t = t.rstrip("，,、 (（[【-—:：")
    return t or "公告重點"


def clip(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def check_facts(facts_doc):
    if not isinstance(facts_doc, dict):
        raise ScriptError("facts.json 必須是一個物件")
    if "facts" not in facts_doc or not isinstance(facts_doc["facts"], list):
        raise ScriptError("facts.json 缺少 facts 欄（要是陣列）")
    for i, f in enumerate(facts_doc["facts"]):
        for key in ("id", "type", "text", "source", "page", "verified"):
            if key not in f:
                raise ScriptError(f"facts.json 的 facts[{i}] 缺少 {key} 欄")
        if not CODE.fullmatch("{" + str(f["id"]) + "}"):
            raise ScriptError(f"facts.json 的 facts[{i}].id 要像 F1、F2：{f['id']!r}")


def pick(facts_doc):
    """Choose the facts each card uses. Only verified facts may go into cards and lines."""
    usable = [f for f in facts_doc["facts"] if f.get("verified") is True]
    by_type = {}
    for f in usable:
        by_type.setdefault(f["type"], []).append(f)
    deadline = (by_type.get("deadline") or [None])[0]
    elig_all = by_type.get("eligibility") or []
    # 台詞只講重點：資格選最短的那一條；原文寫了金額才多念一句金額（應備文件不念，原文仍在面板與核對報告裡）
    # 優先選像資格條件的句子（有「資格、須、限、符合…」），同分再選短的
    eligibility = min(elig_all, key=lambda f: (-len(ELIG_WORDS.findall(f["text"])), len(f["text"]))) if elig_all else None
    extra = (by_type.get("amount") or [None])[0]
    skipped = [f["id"] for f in facts_doc["facts"] if f.get("verified") is not True]
    return {"deadline": deadline, "eligibility": eligibility, "extra": extra, "skipped_unverified": skipped}


def fill(template, facts_by_id):
    """{F1} -> 原文。Add 。 only when the sentence does not already end with punctuation."""
    def sub(m):
        if m.group(1) not in facts_by_id:
            raise ScriptError(f"台詞用了不存在或未驗證的代號 {{{m.group(1)}}}")
        return facts_by_id[m.group(1)]["text"]
    text = CODE.sub(sub, template)
    # 原文以句號結尾、句型又在代號後加句號時，只留一個（原文那個保留，原句仍一字不改）
    text = re.sub(r"([。！？!?])[。！？!?]+", r"\1", text)
    if text and text[-1] not in "。！？!?…":
        text += "。"
    return text


def make_line(card_id, n, template, facts_by_id):
    text = fill(template, facts_by_id)
    spoken = to_spoken(text)
    if not re.search(r"[一-鿿]", spoken):
        raise ScriptError(f"{card_id}-{n} 念法裡沒有中文字，語音模型會當成英文念")
    return {"id": f"{card_id}-{n}", "template": template, "text": text, "spoken": spoken}


def plan_lines(style, chosen):
    """Line templates per card (only codes, no facts written out)."""
    t = TEMPLATES[style]
    d, e, x = chosen["deadline"], chosen["eligibility"], chosen["extra"]
    lines = {
        "opening": [t["opening"]["line"]],
        "deadline": [t["deadline"]["line"].replace("{F}", "{%s}" % d["id"]) if d else t["deadline"]["none_line"]],
        "eligibility": [],
        "closing": [t["closing"]["line"]],
    }
    if e is None:
        lines["eligibility"].append(t["eligibility"]["none_line"])
    elif len(e["text"]) <= LIMITS["line"]:
        lines["eligibility"].append(t["eligibility"]["line"].replace("{F}", "{%s}" % e["id"]))
    else:
        lines["eligibility"].append(t["eligibility"]["too_long"])
    if x is not None:
        target = "eligibility" if x["type"] == "amount" else "deadline"
        lines[target].append(t[x["type"]].replace("{F}", "{%s}" % x["id"]))
    return lines


def assemble(style, title, chosen, lines, texts, origin, warnings, kind=""):
    """texts: per card {heading, caption}. lines: per card list of templates. kind: 公告類型（背景圖用）."""
    facts_by_id = {f["id"]: f for f in (chosen["deadline"], chosen["eligibility"], chosen["extra"]) if f}
    cards = []
    total = 0
    for cid in CARD_IDS:
        fact = chosen.get(cid) if cid in ("deadline", "eligibility") else None
        built = [make_line(cid, i, tpl, facts_by_id) for i, tpl in enumerate(lines[cid], 1)]
        total += len(built)
        used = []
        for tpl in lines[cid]:
            used += [c for c in CODE.findall(tpl) if c not in used]
        if fact and fact["id"] not in used:
            used.insert(0, fact["id"])
        quote = fact["text"] if fact else ""
        if fact and cid == "eligibility" and len(quote) > LIMITS["quote"]:
            warnings.append(f"資格 {fact['id']} 有 {len(quote)} 字，超過原文框上限 {LIMITS['quote']}，原文框改成「詳見原文」")
            quote = "詳見原文" + ("內文" if fact["page"] == 0 else f"第 {fact['page']} 頁")
        if fact and cid == "deadline" and len(quote) > LIMITS["quote"]:
            warnings.append(f"截止日 {fact['id']} 有 {len(quote)} 字，超過原文框上限，但截止日不能截斷，照原文放")
        for ln in built:
            if len(ln["text"]) > LIMITS["line"]:
                warnings.append(f"{ln['id']} 有 {len(ln['text'])} 字，超過台詞上限 {LIMITS['line']}")
        heading = texts[cid]["heading"]
        caption = texts[cid]["caption"]
        if len(heading) > LIMITS["heading"]:
            warnings.append(f"{cid} 標題超過 {LIMITS['heading']} 字，已截短")
            heading = clip(heading, LIMITS["heading"])
        if len(caption) > LIMITS["caption"]:
            caption = clip(caption, LIMITS["caption"])
        cards.append({
            "id": cid,
            "heading": heading,
            "caption": caption,
            "fact_ids": used if cid in ("deadline", "eligibility") else [],
            "quote": quote,
            "page_label": page_label(fact) if fact else "",
            "image": kind,
            "lines": built,
        })
    if total > MAX_LINES:
        raise ScriptError(f"台詞有 {total} 句，超過上限 {MAX_LINES} 句")
    for cid in ("opening", "closing"):
        for ln in next(c for c in cards if c["id"] == cid)["lines"]:
            if CODE.search(ln["template"]):
                raise ScriptError(f"{ln['id']} 是開場或結尾，不能放重點代號")
    return {"style": style, "title": title, "origin": origin, "category": kind, "cards": cards, "warnings": warnings}


def template_texts(style, title, chosen):
    t = TEMPLATES[style]
    return {
        "opening": {"heading": t["opening"]["heading"], "caption": short_title(title)},
        "deadline": {"heading": t["deadline"]["heading"],
                     "caption": t["deadline"]["caption"] if chosen["deadline"] else t["deadline"]["none_caption"]},
        "eligibility": {"heading": t["eligibility"]["heading"],
                        "caption": t["eligibility"]["caption"] if chosen["eligibility"] else t["eligibility"]["none_caption"]},
        "closing": {"heading": t["closing"]["heading"], "caption": t["closing"]["caption"]},
    }


def build_template(style, title, facts_doc):
    chosen = pick(facts_doc)
    warnings = []
    if chosen["skipped_unverified"]:
        warnings.append("未驗證、沒有放進字卡的重點：" + "、".join(chosen["skipped_unverified"]))
    return assemble(style, title, chosen, plan_lines(style, chosen), template_texts(style, title, chosen), "template",
                    warnings, category(title, facts_doc))
