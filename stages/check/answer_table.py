"""依公告網址選取答案表。支援單則公告與多則公告。"""

import json
from pathlib import Path


TYPES = {"deadline", "eligibility", "amount", "documents", "other"}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def announcement_url(job: Path) -> str:
    path = job / "request.json"
    if not path.exists():
        return ""
    request = read_json(path)
    if not isinstance(request, dict) or not isinstance(request.get("url"), str):
        raise ValueError("request.json 的 url 必須是文字。")
    return request["url"].strip()


def select_answers(path: Path, url: str) -> dict:
    table = read_json(path)
    if not isinstance(table, dict):
        raise ValueError("answers.json 最外層必須是物件。")
    if "announcements" in table:
        entries = table["announcements"]
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("url"), str)
            or not entry["url"].strip() for entry in entries
        ):
            raise ValueError("answers.json 的 announcements 必須是物件陣列，每則都需要非空白 url。")
        matched = [entry for entry in entries if entry["url"] == url]
        if len(matched) != 1:
            raise ValueError("答案表必須有且僅有一則公告符合 request.json 的 url。")
        table = matched[0]
    elif table.get("url") and table["url"] != url:
        raise ValueError("答案表的 url 與 request.json 不符。")
    if not isinstance(table.get("items"), list):
        raise ValueError("answers.json 缺少 items 陣列。")
    return table


def default_answers_path(job: Path, project: Path) -> Path:
    local = job / "answers.json"
    return local if local.is_file() else project / "data/answers.json"
