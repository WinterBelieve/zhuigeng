"""核對公告重點、台詞原句與語音辨識稿。"""

import argparse
from collections import Counter
from difflib import SequenceMatcher
import html
import json
import logging
from pathlib import Path
import re
import unicodedata

from .answer_table import TYPES, announcement_url, default_answers_path, select_answers
from .speech_check import character_scores, check_speech, normalize_speech, transcript_text


STATUSES = ("一致", "不一致", "未放進影片", "原文沒有寫", "找不到出處", "未驗證")
PROJECT = Path(__file__).resolve().parents[2]


def normalized(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text) if not c.isspace())


def language_of(text: str) -> str:
    return "zh-Hant" if re.search(r"[\u3400-\u9fff]", text) else "en"


def validate_inputs(facts: dict, answers: dict) -> None:
    if not isinstance(facts, dict) or not isinstance(facts.get("facts"), list):
        raise ValueError("facts.json 缺少 facts 陣列。")
    if not isinstance(facts.get("missing"), list):
        raise ValueError("facts.json 缺少 missing 陣列。")
    if not isinstance(answers, dict) or not isinstance(answers.get("items"), list):
        raise ValueError("答案表缺少 items 陣列。")
    ids = set()
    for index, fact in enumerate(facts["facts"]):
        if not isinstance(fact, dict):
            raise ValueError(f"facts[{index}] 必須是物件。")
        for name in ("id", "type", "text", "source", "page", "verified", "origin"):
            if name not in fact:
                raise ValueError(f"facts[{index}] 缺少欄位：{name}")
        if not isinstance(fact["id"], str) or fact["id"] in ids:
            raise ValueError("重點 id 必須是文字且不可重複。")
        ids.add(fact["id"])
        if not isinstance(fact["type"], str) or fact["type"] not in TYPES:
            raise ValueError(f"facts[{index}] 的 type 不合法。")
        if not isinstance(fact["text"], str) or not isinstance(fact["source"], str):
            raise ValueError(f"facts[{index}] 的 text 與 source 必須是文字。")
        if type(fact["page"]) is not int or fact["page"] < 0 or type(fact["verified"]) is not bool:
            raise ValueError(f"facts[{index}] 的 page 或 verified 不合法。")
        if fact["origin"] not in ("ai", "answer_table"):
            raise ValueError(f"facts[{index}] 的 origin 不合法。")
    answer_ids = set()
    for index, answer in enumerate(answers["items"]):
        if not isinstance(answer, dict):
            raise ValueError(f"answers.items[{index}] 必須是物件。")
        for name in ("answer_id", "label", "type", "text", "source", "page", "language"):
            if name not in answer:
                raise ValueError(f"answers.items[{index}] 缺少欄位：{name}")
        if not isinstance(answer["answer_id"], str) or answer["answer_id"] in answer_ids:
            raise ValueError("答案 answer_id 必須是文字且不可重複。")
        answer_ids.add(answer["answer_id"])
        if not isinstance(answer["type"], str) or answer["type"] not in TYPES:
            raise ValueError(f"answers.items[{index}] 的 type 不合法。")
        if answer["text"] is not None and not isinstance(answer["text"], str):
            raise ValueError(f"answers.items[{index}] 的 text 必須是文字或 null。")
        if not isinstance(answer["source"], str) or type(answer["page"]) is not int or answer["page"] < 0:
            raise ValueError(f"answers.items[{index}] 的 source 或 page 不合法。")


def accepted_places(answer: dict) -> list:
    """答案表承認的出處：主位置，加上 also_in 裡「同一句」的位置。

    also_in 沒寫 text（或 text 和主句相同）表示同一句也出現在那裡；
    寫了不同 text 的是另一種寫法，不算同一句，不在這裡承認。
    """
    places = [(answer["source"], answer["page"])]
    for extra in answer.get("also_in") or []:
        if not isinstance(extra, dict) or not isinstance(extra.get("source"), str) or type(extra.get("page")) is not int:
            continue
        text = extra.get("text")
        if text is None or (answer["text"] is not None and normalized(text) == normalized(answer["text"])):
            places.append((extra["source"], extra["page"]))
    return places


def closest_fact(answer: dict, facts: list, *, exact_only: bool = False) -> dict | None:
    pool = [fact for fact in facts if fact["type"] == answer["type"]
            and (answer["language"] == "any" or language_of(fact["text"]) == answer["language"])]
    if not pool:
        return None
    expected = normalized(answer["text"])
    if exact_only:
        pool = [fact for fact in pool if normalized(fact["text"]) == expected]
        if not pool:
            return None
    def rank(fact):
        text = normalized(fact["text"])
        exact = text == expected
        ratio = SequenceMatcher(None, expected, text, autojunk=False).ratio()
        correct_source = (fact["source"], fact["page"]) in accepted_places(answer)
        return exact, ratio, correct_source, fact["verified"], fact["origin"] == "ai"
    chosen = max(pool, key=rank)
    # 相似度只用來找出可能對應的那一項，絕不用來宣告內容一致。
    if SequenceMatcher(None, expected, normalized(chosen["text"]), autojunk=False).ratio() < 0.45:
        return None
    return chosen


def without_whitespace(text: str) -> str:
    """原句保留依規格只去空白，不改日期、標點、數字或全半形。"""
    return "".join(character for character in text if not character.isspace())


def check_script_preservation(facts: dict, script: dict | None) -> dict:
    if script is None:
        return {"status": "未比對", "preserved": None, "total": None, "items": [],
                "missing_fact_ids": [], "unverified_fact_ids": [], "reason": "尚未提供 script.json。"}
    if not isinstance(script, dict) or not isinstance(script.get("cards"), list):
        raise ValueError("script.json 缺少 cards 陣列。")
    by_id = {fact["id"]: fact for fact in facts["facts"]}
    used_ids, card_ids, line_ids, texts = [], set(), set(), []
    for index, card in enumerate(script["cards"]):
        if not isinstance(card, dict):
            raise ValueError(f"script.cards[{index}] 必須是物件。")
        for name in ("id", "fact_ids", "lines"):
            if name not in card:
                raise ValueError(f"script.cards[{index}] 缺少欄位：{name}")
        if not isinstance(card["id"], str) or not card["id"].strip() or card["id"] in card_ids:
            raise ValueError("字卡 id 必須是非空白文字且不可重複。")
        card_ids.add(card["id"])
        if not isinstance(card["fact_ids"], list) or not isinstance(card["lines"], list):
            raise ValueError(f"字卡 {card['id']} 的 fact_ids 與 lines 必須是陣列。")
        for fact_id in card["fact_ids"]:
            if not isinstance(fact_id, str) or fact_id not in by_id:
                raise ValueError(f"字卡 {card['id']} 引用了不存在的 fact_id：{fact_id}")
            if fact_id not in used_ids:
                used_ids.append(fact_id)
        for line_index, line in enumerate(card["lines"]):
            if not isinstance(line, dict):
                raise ValueError(f"字卡 {card['id']} 的 lines[{line_index}] 必須是物件。")
            for name in ("id", "text"):
                if name not in line:
                    raise ValueError(f"字卡 {card['id']} 的 lines[{line_index}] 缺少欄位：{name}")
            if not isinstance(line["id"], str) or not line["id"].strip() or line["id"] in line_ids:
                raise ValueError("台詞 id 必須是非空白文字且不可重複。")
            if not isinstance(line["text"], str):
                raise ValueError(f"台詞 {line['id']} 的 text 必須是文字。")
            line_ids.add(line["id"])
            texts.append(line["text"])
    combined = without_whitespace("".join(texts))
    items = []
    for fact_id in used_ids:
        fact = by_id[fact_id]
        expected = without_whitespace(fact["text"])
        items.append({"fact_id": fact_id, "expected": fact["text"],
                      "preserved": bool(expected) and expected in combined,
                      "source_verified": fact["verified"]})
    return {"status": "已比對" if used_ids else "未引用重點",
            "preserved": sum(item["preserved"] for item in items), "total": len(items),
            "items": items,
            "missing_fact_ids": [item["fact_id"] for item in items if not item["preserved"]],
            "unverified_fact_ids": [item["fact_id"] for item in items if not item["source_verified"]],
            "reason": "只核對台詞 text；不把標題、原文框或 spoken 算成台詞原句。"}


def score_against_source(reference: str, candidate: str) -> dict:
    if not reference or not candidate:
        return {"status": "未比對", "bleu": None, "rouge_l": None}
    bleu, rouge_l = character_scores(reference, candidate)
    return {"status": "已比對", "bleu": bleu, "rouge_l": rouge_l}


def make_report(facts: dict, answers: dict, script: dict | None = None,
                transcript: dict | None = None) -> dict:
    validate_inputs(facts, answers)
    script_score = check_script_preservation(facts, script)
    speech_score = check_speech(facts, script, transcript)
    used_ids = {item["fact_id"] for item in script_score["items"]}
    missing_ids = set(script_score["missing_fact_ids"])
    # 先配對原句完全相同的項目，再為剩下的項目找可能的對應。
    # 同一個擷取結果只能配對一次，避免一項重點掩蓋另一項遺漏。
    remaining = facts["facts"].copy()
    matches = {}
    for exact_only in (True, False):
        for answer in answers["items"]:
            answer_id = answer["answer_id"]
            if answer["text"] is None or answer_id in matches:
                continue
            match = closest_fact(answer, remaining, exact_only=exact_only)
            if match is not None:
                matches[answer_id] = match
                remaining.remove(match)
    items = []
    for answer in answers["items"]:
        fact = None
        if answer["text"] is None:
            absent = answer["type"] in facts["missing"] and not any(
                f["type"] == answer["type"] for f in facts["facts"])
            status = "原文沒有寫" if absent else "不一致"
            note = answer.get("note", "") if absent else "參考表列為原文未載明，但擷取結果未明確列入 missing，或另有該類重點。"
        else:
            fact = matches.get(answer["answer_id"])
            if fact is None:
                status, note = "不一致", "作品尚未找出這一項，或沒有可明確對應的重點。"
            elif fact["origin"] == "answer_table":
                status, note = "未驗證", "以答案表提供重點，不計入 AI 擷取一致項數。"
            elif not fact["verified"]:
                status, note = "找不到出處", "facts 的 verified 是 false，不能放入字卡或台詞。"
            elif (fact["source"], fact["page"]) not in accepted_places(answer):
                status, note = "找不到出處", "重點的來源或頁碼與參考表不同。"
            elif normalized(fact["text"]) == normalized(answer["text"]):
                status, note = "一致", "原句、來源與頁碼符合答案表。"
                if (fact["source"], fact["page"]) != (answer["source"], answer["page"]):
                    where = "內文" if fact["page"] == 0 else f"{fact['source']} 第 {fact['page']} 頁"
                    note = f"原句符合答案表；同一句也出現在{where}（答案表 also_in 有列）。"
            else:
                status, note = "不一致", "找到可能對應的項目，但原句不同；請逐字對照，尤其是日期與條件。"
            if script is not None and fact is not None:
                if status == "一致" and fact["id"] not in used_ids:
                    status, note = "未放進影片", "原句符合參考表，但本次字卡 fact_ids 沒有引用這一項。"
                elif fact["id"] in missing_ids:
                    note += " 此項原句未完整出現在台詞 text，請看上方台詞核對結果。"
        items.append({
            "answer_id": answer["answer_id"], "label": answer["label"],
            "fact_id": fact["id"] if fact else None,
            "expected": answer["text"], "found": fact["text"] if fact else None,
            "source": fact["source"] if fact else answer["source"],
            "page": fact["page"] if fact else answer["page"],
            "status": status, "in_speech": speech_score["items"].get(fact["id"]) if fact else None,
            "note": note,
        })
    counts = Counter(item["status"] for item in items)
    source = normalize_speech("".join(item["expected"] for item in script_score["items"]))
    script_text = normalize_speech("".join(
        line["text"] for card in (script or {}).get("cards", []) for line in card["lines"]
    ))
    script_text_score = score_against_source(source, script_text)
    script_score.update(bleu=script_text_score["bleu"], rouge_l=script_text_score["rouge_l"])
    speech_source_score = score_against_source(source, transcript_text(transcript))
    return {
        "practice_only": answers.get("practice_only") is True, "title": answers.get("title", "公告"),
        "style": (script or {}).get("style"), "source_url": answers.get("url"),
        "reference_origin": answers.get("reference_origin"),
        "reference_review_status": answers.get("review_status"),
        "reference_scope": answers.get("scope"),
        "items": items,
        "summary": {"total": len(items), "counts": {name: counts[name] for name in STATUSES}},
        "bleu": speech_score["bleu"], "rouge_l": speech_score["rouge_l"],
        "reference": speech_score["reason"],
        "scores": {
            "speech_vs_script": speech_score,
            "script_vs_source": script_score,
            "speech_vs_source": speech_source_score,
        },
    }


def render_html(report: dict) -> str:
    def escaped(value):
        return html.escape("—" if value is None else str(value))
    speech_lines = report["scores"]["speech_vs_script"].get("lines") or {}
    fact_lines = report["scores"]["speech_vs_script"].get("fact_lines") or {}

    def speech_cell(item):
        if item["in_speech"] is not False:
            return {True: "有對到", None: "未比對"}[item["in_speech"]]
        heard = "／".join(speech_lines[line_id]["heard"] for line_id in fact_lines.get(item["fact_id"], [])
                         if line_id in speech_lines and not speech_lines[line_id]["matched"])
        return '<span class="status bad">未對到</span>' + (f"<small>辨識稿：{escaped(heard)}</small>" if heard else "")

    rows = []
    for item in report["items"]:
        css = "ok" if item["status"] == "一致" else "bad" if item["status"] == "不一致" else "neutral"
        source_label = item["source"] if item["page"] == 0 else f"{item['source']} · 第 {item['page']} 頁"
        cells = [f"<strong>{escaped(item['label'])}</strong><small>{escaped(item['answer_id'])} / {escaped(item['fact_id'])}</small>",
                 escaped(item["expected"]), escaped(item["found"]),
                 f'<span class="status {css}">{escaped(item["status"])}</span>',
                 speech_cell(item),
                 escaped(item["note"]) + f"<small>{escaped(source_label)}</small>"]
        rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    counts = report["summary"]["counts"]
    summary = "　".join(f"{name} {counts[name]}" for name in STATUSES)
    speech = report["scores"]["speech_vs_script"]
    speech_summary = (
        f"語音對台詞　BLEU {speech['bleu']:.3f}　ROUGE-L {speech['rouge_l']:.3f}"
        if speech["status"] == "已比對" else f"語音對台詞：未比對（{speech['reason']}）"
    )
    unmatched_speech = [fact_id for fact_id, matched in speech["items"].items() if matched is False]
    speech_details = ""
    if speech["simulated"]:
        speech_details += '<p><strong>模擬辨識稿練習</strong></p>'
    if unmatched_speech:
        speech_details += '<p class="problem">辨識稿未對到的重點　' + escaped("、".join(unmatched_speech)) + '</p>'
    score = report["scores"]["script_vs_source"]
    if score["status"] == "已比對":
        script_summary = f"台詞對原文：重點原句整段保留 {score['preserved']}／{score['total']}"
    elif score["status"] == "未引用重點":
        script_summary = "台詞對原文：未引用任何重點，沒有可核對的項目"
    else:
        script_summary = "台詞對原文：未比對（尚未提供 script.json）"
    script_details = ""
    if score["missing_fact_ids"]:
        script_details += '<p class="problem">未完整保留：' + escaped("、".join(score["missing_fact_ids"])) + '</p>'
    if score["unverified_fact_ids"]:
        script_details += '<p class="problem">引用了找不到出處的重點：' + escaped("、".join(score["unverified_fact_ids"])) + '</p>'
    if score["items"]:
        script_details += '<ul class="script-items">'
        for item in score["items"]:
            state = "完整保留" if item["preserved"] else "未完整保留"
            css = "ok" if item["preserved"] else "bad"
            script_details += '<li>' + escaped(item["fact_id"]) + f' <span class="status {css}">' + state + '</span></li>'
        script_details += '</ul>'
    label = report.get("case_label") or {"formal": "正經版", "meme": "迷因版"}.get(report.get("style"), "")
    reference_note = report.get("reference_review_status") or ""
    if not reference_note and report.get("practice_only"):
        reference_note = "這份測試答案表供練習使用。"
    scope = report.get("reference_scope") or ""
    return """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>公告重點核對</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5fa;color:#15243b;font:16px/1.65 system-ui,"Microsoft JhengHei",sans-serif}
main{max-width:1440px;margin:32px auto;padding:28px;background:white;border:1px solid #dce3ee;border-radius:16px}
h1{margin:0 0 8px;font-size:28px}h2{font-size:20px}.muted{color:#53657d}.notice{padding:16px;background:#eef4ff;border-radius:10px}
.scores{padding:16px;background:#f4f6f9;margin:20px 0;border-radius:10px}.scores p{margin:4px 0}.table-wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:900px;table-layout:fixed}th,td{padding:14px 12px;text-align:left;vertical-align:top;border-bottom:1px solid #dce3ee}
th{background:#f4f6f9}td{white-space:pre-wrap;overflow-wrap:anywhere}th:nth-child(1){width:13%}th:nth-child(2),th:nth-child(3){width:25%}th:nth-child(4){width:9%}th:nth-child(5){width:8%}th:nth-child(6){width:20%}
small{display:block;color:#687992}strong{font-weight:650}.status{display:inline-block;padding:2px 8px;border:1px solid;border-radius:20px;white-space:nowrap;font-size:14px}
.ok{color:#06724f;background:#edfbf5;border-color:#9cdcc5}.bad{color:#a61d2d;background:#fff0f1;border-color:#ecadb4}.neutral{color:#5c6474;background:#f4f5f8;border-color:#cbd1db}
.problem{color:#a61d2d;font-weight:650}.script-items{margin:10px 0;padding-left:24px}.script-items li{margin:5px 0}
@media(max-width:700px){main{margin:12px;padding:16px}h1{font-size:23px}}@media print{body{background:white}main{border:0;margin:0;padding:0}.table-wrap{overflow:visible}table{min-width:0;font-size:11px}}
</style></head><body><main>
<h1>核對結果　""" + escaped(report["title"]) + """</h1>
<p><strong>""" + escaped(label) + """</strong></p>
""" + (f'<p class="muted">{escaped(scope)}</p>' if scope else "") + """
""" + (f'<div class="notice">{escaped(reference_note)}</div>' if reference_note else "") + """
<div class="scores"><p><strong>""" + escaped(speech_summary) + """</strong></p>
""" + speech_details + """
<p><strong>""" + escaped(script_summary) + """</strong></p>
""" + script_details + """
<p class="muted">語音分數反映整段文字的相似度。請查看逐項結果確認截止日與資格。</p>
<p class="muted">「有沒有念到」：台詞裡的數字（日期、時間、金額）要全部依序出現在辨識稿；其餘文字容許辨識的同音字，整句相似度至少 0.6。</p></div>
<h2>逐項核對</h2><p>""" + escaped(summary) + """</p>
<p class="muted">「未放進影片」依腳本的字卡引用判斷。</p>
<div class="table-wrap"><table><thead><tr><th>項目</th><th>參考表原句</th><th>作品找到的</th><th>狀態</th><th>有沒有念到</th><th>備註</th></tr></thead><tbody>
""" + "\n".join(rows) + """</tbody></table></div>
</main></body></html>"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--style", choices=("formal", "meme"), default="formal")
    parser.add_argument("--answers", type=Path, help="覆寫工作資料夾或專案的答案表")
    parser.add_argument("--case-label", help="報告中的測試案例標示")
    args = parser.parse_args()
    job = args.job_dir.resolve()
    if not job.is_dir():
        parser.error(f"工作資料夾不存在：{job}")
    logs = job / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(filename=logs / "check.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", force=True)
    output = job / args.style
    try:
        facts = json.loads((job / "facts.json").read_text(encoding="utf-8-sig"))
        url = announcement_url(job)
        answers = select_answers(args.answers or default_answers_path(job, PROJECT), url)
        script_path = output / "script.json"
        script = None
        if script_path.is_file():
            script = json.loads(script_path.read_text(encoding="utf-8-sig"))
            if not isinstance(script, dict):
                raise ValueError("script.json 最外層必須是物件。")
            if "style" in script and script["style"] != args.style:
                raise ValueError("script.json 的 style 與這次檢查的風格不同。")
        transcript_path = output / "transcript.json"
        transcript = None
        if transcript_path.is_file():
            transcript = json.loads(transcript_path.read_text(encoding="utf-8-sig"))
            if not isinstance(transcript, dict):
                raise ValueError("transcript.json 最外層必須是物件。")
        report = make_report(facts, answers, script, transcript)
        report["style"] = args.style
        report["source_url"] = answers.get("url") or url or None
        report["case_label"] = args.case_label
        output.mkdir(exist_ok=True)
        (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (output / "report.html").write_text(render_html(report), encoding="utf-8")
        logging.info("核對完成：%s", report["summary"])
        print(f"完成：{output / 'report.html'}")
        print(json.dumps(report["summary"], ensure_ascii=False))
        print("台詞原句保留：" + json.dumps(report["scores"]["script_vs_source"], ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError) as error:
        logging.error("check 失敗：%s", error)
        (output / "report.json").unlink(missing_ok=True)
        (output / "report.html").unlink(missing_ok=True)
        print(f"check 失敗：{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
