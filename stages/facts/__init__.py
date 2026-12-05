"""使用 AIR 找公告重點，再核對原句是否出現在指定頁面。"""

import argparse
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import unicodedata
import urllib.error
import urllib.request

from .answer_table import TYPES, announcement_url, default_answers_path, read_json, select_answers


PROJECT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)
AUDIENCES = {"local", "international", "all", "unspecified"}
PROMPT = """請從公告頁面找出 deadline、eligibility、amount、documents、other，回傳 JSON：{"facts":[{"type":"deadline|eligibility|amount|documents|other","text":"逐字引句","source":"頁面的 source","page":0,"audience":"local|international|all|unspecified","language":"zh-Hant|en","context_note":""}],"missing":[]}。所有 text 必須逐字來自頁面。"""


def normalized(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text) if not c.isspace())


def original_quote(page_text: str, quote: str) -> str | None:
    """允許比對時忽略空白與全半形，寫出時仍搬回原文的連續字串。"""
    if not normalized(quote):
        return None
    if quote in page_text:
        return quote
    characters = []
    positions = []
    for index, character in enumerate(page_text):
        for converted in unicodedata.normalize("NFKC", character):
            if not converted.isspace():
                characters.append(converted)
                positions.append(index)
    needle = normalized(quote)
    start = "".join(characters).find(needle)
    if start == -1:
        return None
    result = page_text[positions[start]:positions[start + len(needle) - 1] + 1]
    return result if normalized(result) == needle else None


def validate_pages(document: dict) -> dict:
    if not isinstance(document, dict) or not isinstance(document.get("pages"), list):
        raise ValueError("document.json 缺少 pages 陣列。")
    pages = {}
    for index, page in enumerate(document["pages"]):
        if not isinstance(page, dict):
            raise ValueError(f"pages[{index}] 必須是物件。")
        for name in ("source", "page", "text"):
            if name not in page:
                raise ValueError(f"pages[{index}] 缺少欄位：{name}")
        if not isinstance(page["source"], str) or not isinstance(page["text"], str):
            raise ValueError(f"pages[{index}] 的 source 與 text 必須是文字。")
        if type(page["page"]) is not int or page["page"] < 0:
            raise ValueError(f"pages[{index}] 的 page 必須是非負整數。")
        key = (page["source"], page["page"])
        if key in pages:
            raise ValueError(f"來源與頁碼重複：{key}")
        pages[key] = page["text"]
    if not pages:
        raise ValueError("document.json 沒有可用頁面。")
    return pages


def extract_with_air(document: dict, model: str) -> tuple[dict, dict]:
    key = os.environ.get("MERCURY_API_KEY")
    if not key:
        raise ValueError("缺少 MERCURY_API_KEY 環境變數。")
    payload = {
        "model": model,
        "input": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": json.dumps({"pages": document["pages"]}, ensure_ascii=False)},
        ],
        "text": {"format": {"type": "json_object"}},
        "max_output_tokens": 12000,
    }
    request = urllib.request.Request(
        "https://air.cgu.edu.tw/mercuryapi/v1/responses",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=200) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        raise ValueError(f"AIR 回傳 HTTP {error.code}；請確認金鑰、模型或服務狀態。") from None
    except json.JSONDecodeError:
        raise ValueError("AIR HTTP 回應不是有效 JSON。") from None
    except urllib.error.URLError as error:
        raise ValueError(f"AIR 連線失敗：{type(error.reason).__name__}") from None
    return parse_air_response(result)


def parse_air_response(result: object) -> tuple[dict, dict]:
    if not isinstance(result, dict):
        raise ValueError("AIR 回應必須是 JSON 物件。")
    status = result.get("status")
    if status == "failed":
        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if code in ("server_error", "rate_limit_exceeded", "invalid_prompt", "service_paused"):
            raise ValueError(f"AIR 回應失敗（status=failed，code={code}）。")
        raise ValueError("AIR 回應失敗（status=failed）。")
    if status == "incomplete":
        details = result.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        if reason == "max_output_tokens":
            raise ValueError("AIR 回應未完成（max_output_tokens）。")
        if reason == "content_filter":
            raise ValueError("AIR 回應未完成（content_filter）。")
        raise ValueError("AIR 回應未完成（status=incomplete）。")
    if status not in (None, "completed"):
        raise ValueError("AIR 未回傳已完成的回應。")

    output = result.get("output")
    if not isinstance(output, list):
        raise ValueError("AIR 回覆缺少 output 陣列。")
    pieces = [
        part["text"]
        for item in output
        if isinstance(item, dict) and item.get("type") == "message"
        and isinstance(item.get("content"), list)
        for part in item["content"]
        if isinstance(part, dict) and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    ]
    if not any(piece.strip() for piece in pieces):
        raise ValueError("AIR 沒有回傳文字結果。")

    try:
        candidates = json.loads("".join(pieces))
    except json.JSONDecodeError as error:
        raise ValueError(f"AIR 回傳的擷取結果不是有效 JSON（第 {error.lineno} 行，第 {error.colno} 欄）。") from None
    if not isinstance(candidates, dict):
        raise ValueError("AIR 回傳的擷取結果必須是 JSON 物件。")
    usage = result.get("usage")
    return candidates, usage if isinstance(usage, dict) else {}


def build_facts(candidates: dict, document: dict, source_url: str, *,
                origin: str = "ai") -> tuple[dict, list]:
    pages = validate_pages(document)
    if not isinstance(candidates, dict) or not isinstance(candidates.get("facts"), list):
        raise ValueError("AI 回覆缺少 facts 陣列。")
    if not isinstance(candidates.get("missing"), list):
        raise ValueError("AI 回覆缺少 missing 陣列。")
    facts, context, seen = [], [], set()
    for index, candidate in enumerate(candidates["facts"]):
        if not isinstance(candidate, dict):
            raise ValueError(f"AI facts[{index}] 必須是物件。")
        for name in ("type", "text", "source", "page"):
            if name not in candidate:
                raise ValueError(f"AI facts[{index}] 缺少欄位：{name}")
        kind, quote, source, page_number = (candidate[k] for k in ("type", "text", "source", "page"))
        if not isinstance(kind, str) or kind not in TYPES:
            raise ValueError(f"AI facts[{index}] 的 type 不合法。")
        if not isinstance(quote, str) or not normalized(quote) or not isinstance(source, str):
            raise ValueError(f"AI facts[{index}] 的 text 或 source 不合法。")
        if type(page_number) is not int or page_number < 0:
            raise ValueError(f"AI facts[{index}] 的 page 不合法。")
        restored = original_quote(pages.get((source, page_number), ""), quote)
        final_text = restored if restored is not None else quote
        unique = (kind, source, page_number, normalized(final_text))
        if unique in seen:
            continue
        seen.add(unique)
        url = source_url if source == "內文" else ""
        for attachment in document.get("attachments", []):
            if isinstance(attachment, dict) and attachment.get("name") == source:
                url = str(attachment.get("url", ""))
                break
        fact_id = f"F{len(facts) + 1}"
        facts.append({"id": fact_id, "type": kind, "text": final_text, "source": source,
                      "source_url": url, "page": page_number,
                      "verified": restored is not None, "origin": origin})
        audience = candidate.get("audience", "unspecified")
        context.append({"fact_id": fact_id, "audience": audience if isinstance(audience, str) and audience in AUDIENCES else "unspecified",
                        "language": str(candidate.get("language", "unspecified")),
                        "context_note": str(candidate.get("context_note", ""))})
    if not facts and not candidates["missing"]:
        raise ValueError("AI 未擷取到任何重點。")
    covered = {fact["type"] for fact in facts}
    missing = list(dict.fromkeys(name for name in candidates["missing"]
                                if isinstance(name, str) and name in TYPES - {"other"} and name not in covered))
    return {"facts": facts, "missing": missing}, context


def answer_candidates(table: dict) -> dict:
    candidates = {"facts": [], "missing": []}
    for index, row in enumerate(table["items"]):
        if not isinstance(row, dict) or not {"type", "text", "source", "page"} <= row.keys():
            raise ValueError(f"答案表的 items[{index}] 缺少 type、text、source 或 page。")
        if row["text"] is None:
            candidates["missing"].append(row["type"])
        else:
            candidates["facts"].append(row)
    return candidates


def write_facts(path: Path, result: dict) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_review(path: Path, facts: dict, context: list) -> None:
    labels = {"local": "本國生", "international": "境外生", "all": "所有對象", "unspecified": "對象待確認"}
    lines = ["公告重點", "", "原句核對的依據是這次讀取得到的內文與附件。", ""]
    for fact, detail in zip(facts["facts"], context):
        lines += [f"{fact['id']}｜{fact['type']}｜{labels[detail['audience']]}｜{detail['language']}",
                  fact["text"],
                  "擷取方式：" + ("答案表備援" if fact["origin"] == "answer_table" else "AI 擷取"),
                  "原句核對：" + ("有在指定頁面找到" if fact["verified"] else "找不到出處，不可放進字卡或台詞"),
                  f"出處：{fact['source']}，第 {fact['page']} 頁；網址：{fact['source_url'] or '待確認'}",
                  "適用對象說明：" + detail["context_note"], ""]
    lines += ["列為原文未載明的資訊：" + ("、".join(facts["missing"]) or "無"),
              "缺少資訊的判斷仍需人工複核。"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--style", choices=("formal", "meme"), default="formal")
    parser.add_argument("--model", default=os.environ.get("MERCURY_MODEL") or "gpt-6.1-sol",
                        help="可透過 MERCURY_MODEL 設定，或用此參數覆寫")
    parser.add_argument("--source-url", default="", help="確認版本一致後才提供的公告原文網址")
    parser.add_argument("--answers", type=Path, help="指定備援答案表")
    parser.add_argument("--mode", choices=("air", "air-with-fallback", "answers"),
                        default="air", help="指定擷取模式")
    args = parser.parse_args()
    job = args.job_dir.resolve()
    if not job.is_dir():
        parser.error(f"工作資料夾不存在：{job}")
    logs = job / "logs"
    logs.mkdir(exist_ok=True)
    handler = logging.FileHandler(logs / "facts.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    output = job / "facts.json"
    try:
        document = read_json(job / "document.json")
        validate_pages(document)
        request_url = announcement_url(job)
        source_url = args.source_url or request_url
        origin, usage = "ai", {}
        if args.mode != "answers":
            logger.info("開始 AIR 擷取，模型 %s", args.model)
            print("正在請 AIR 找公告重點……", flush=True)
            try:
                candidates, usage = extract_with_air(document, args.model)
                result, context = build_facts(candidates, document, source_url)
                if args.mode == "air-with-fallback" and result["facts"] and not any(
                    item["verified"] for item in result["facts"]
                ):
                    raise ValueError("AIR 找到的項目都無法核對原句。")
            except (OSError, ValueError, TypeError, HTTPException) as error:
                if args.mode == "air":
                    raise
                logger.warning("AIR 擷取未完成，改用指定的答案表：%s", error)
                origin = "answer_table"
                usage = {}
        else:
            origin = "answer_table"
        if origin == "answer_table":
            path = args.answers or default_answers_path(job, PROJECT)
            table = select_answers(path, request_url)
            result, context = build_facts(answer_candidates(table), document, source_url, origin=origin)
        (job / "facts_context.json").write_text(json.dumps({
            "origin": origin, "model": args.model if origin == "ai" else None, "usage": usage,
            "items": context, "source_url_pending": not bool(source_url),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        write_review(job / "facts_review.txt", result, context)
        write_facts(output, result)
        verified = sum(item["verified"] for item in result["facts"])
        logger.info("完成，共 %d 項，原句核對通過 %d 項。", len(result["facts"]), verified)
        if not source_url:
            logger.warning("公告原文網址待確認，內文的 source_url 留空。")
        print(f"完成：{job / 'facts.json'}")
        print(f"共 {len(result['facts'])} 項重點，其中 {verified} 項在指定頁面找到原句。")
        return 0
    except (OSError, ValueError, TypeError, HTTPException) as error:
        logger.error("facts 失敗：%s", error)
        output.unlink(missing_ok=True)
        (job / "facts_context.json").unlink(missing_ok=True)
        (job / "facts_review.txt").unlink(missing_ok=True)
        print(f"facts 失敗：{error}")
        return 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous_level)


if __name__ == "__main__":
    raise SystemExit(main())
