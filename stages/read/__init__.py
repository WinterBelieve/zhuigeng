"""讀公告內文與同網域 PDF 附件，輸出逐頁文字與附件處理狀態。"""

import argparse
import hashlib
from http.client import HTTPException
import json
import logging
import math
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

from pypdf import PdfReader
from pypdf.errors import PyPdfError


DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_PAGES = 200
DEFAULT_TIMEOUT = 20.0


class UnsupportedAttachment(ValueError):
    """附件已取得，但內容類型或文字格式不適用。"""


def http_url(value: str) -> urllib.parse.SplitResult:
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise ValueError
        if parsed.username is not None or parsed.password is not None:
            raise ValueError
        if any(character.isspace() for character in value):
            raise ValueError
        parsed.port
    except ValueError:
        raise ValueError("網址必須是沒有帳號密碼的完整 HTTP 或 HTTPS 網址。") from None
    return parsed


def domain(parsed: urllib.parse.SplitResult) -> str:
    return parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()


def checked_attachment_url(value: str, announcement_url: str) -> str:
    origin = http_url(announcement_url)
    target = http_url(value)
    if domain(origin) != domain(target):
        raise ValueError("附件或轉址的主機名稱與公告不同，未下載。")
    if origin.scheme.lower() == "https" and target.scheme.lower() != "https":
        raise ValueError("HTTPS 公告的附件不可降級為 HTTP。")
    hostname = domain(target)
    if ":" in hostname:
        hostname = f"[{hostname}]"
    netloc = hostname + (f":{target.port}" if target.port is not None else "")
    path = urllib.parse.quote(target.path, safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(target.query, safe="%/?@!$&'()*+,;=:-._~")
    return urllib.parse.urlunsplit((target.scheme.lower(), netloc, path, query, ""))


class SameDomainRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, announcement_url: str):
        self.announcement_url = announcement_url
        self.redirects = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.redirects += 1
        if self.redirects > 5:
            raise ValueError("附件轉址超過 5 次，停止下載。")
        safe_url = checked_attachment_url(newurl, self.announcement_url)
        if req.type == "https" and urllib.parse.urlsplit(safe_url).scheme != "https":
            raise ValueError("附件轉址不可從 HTTPS 降級為 HTTP。")
        return super().redirect_request(req, fp, code, msg, headers, safe_url)


def download_pdf(url: str, announcement_url: str, max_bytes: int, timeout: float) -> bytes:
    safe_url = checked_attachment_url(url, announcement_url)
    opener = urllib.request.build_opener(SameDomainRedirect(announcement_url))
    request = urllib.request.Request(safe_url, headers={"User-Agent": "Zhuigeng/1.0"})
    deadline = time.monotonic() + timeout
    with opener.open(request, timeout=timeout) as response:
        checked_attachment_url(response.geturl(), announcement_url)
        media_type = response.headers.get_content_type().lower()
        if media_type not in ("application/pdf", "application/x-pdf"):
            raise UnsupportedAttachment(f"回應類型是 {media_type}，不是 PDF；不依副檔名判斷。")
        try:
            declared_size = int(response.headers.get("Content-Length", ""))
        except ValueError:
            declared_size = None
        if declared_size is not None and declared_size > max_bytes:
            raise ValueError(f"附件宣告大小超過 {max_bytes} bytes 上限。")
        data = bytearray()
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("附件下載超過時間上限。")
            chunk = response.read1(min(64 * 1024, max_bytes - len(data) + 1))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > max_bytes:
                raise ValueError(f"附件實際大小超過 {max_bytes} bytes 上限。")
        if time.monotonic() > deadline:
            raise TimeoutError("附件下載超過時間上限。")
        if declared_size is not None and len(data) != declared_size:
            raise ValueError("附件下載不完整，實際大小與 Content-Length 不符。")
        return bytes(data)


def pdf_text(path: Path, max_pages: int) -> tuple[list[str], list[str]]:
    with path.open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnsupportedAttachment("PDF 已加密且需要密碼，未讀取文字。")
        if len(reader.pages) > max_pages:
            raise UnsupportedAttachment(f"PDF 超過 {max_pages} 頁處理上限。")
        texts = [(page.extract_text() or "") for page in reader.pages]
    if not texts or not any(text.strip() for text in texts):
        raise UnsupportedAttachment("PDF 沒有可擷取文字，可能是掃描影像或空白頁；此版本沒有 OCR。")
    warnings = [f"第 {number} 頁沒有可擷取文字，請檢查是否為掃描頁或空白頁。"
                for number, text in enumerate(texts, 1) if not text.strip()]
    return texts, warnings


def process_attachment(attachment: dict, index: int, announcement_url: str,
                       job: Path, max_bytes: int, timeout: float, max_pages: int) -> tuple[dict, list]:
    record = {"name": attachment["name"], "url": attachment["url"], "file": None, "status": "failed"}
    try:
        content = download_pdf(attachment["url"], announcement_url, max_bytes, timeout)
        folder = job / "attachments"
        folder.mkdir(exist_ok=True)
        if not folder.resolve().is_relative_to(job.resolve()):
            raise ValueError("附件儲存目錄超出工作資料夾。")
        digest = hashlib.sha256(attachment["url"].encode("utf-8")).hexdigest()[:12]
        # 原始附件名稱僅作顯示，不直接拿來當磁碟路徑。
        path = folder / f"{index:03d}-{digest}.pdf"
        if path.is_symlink():
            raise ValueError("附件儲存位置不可是符號連結。")
        path.write_bytes(content)
        record["file"] = path.relative_to(job).as_posix()
        texts, warnings = pdf_text(path, max_pages)
        record["status"] = "ok"
        if warnings:
            record["warnings"] = warnings
            for warning in warnings:
                logging.warning("附件 %s：%s", attachment["name"], warning)
        return record, [{"source": attachment["name"], "page": number, "text": text}
                        for number, text in enumerate(texts, 1)]
    except UnsupportedAttachment as error:
        record["status"] = "unsupported"
        record["error"] = str(error)
    except (OSError, ValueError, HTTPException, PyPdfError, NotImplementedError, RecursionError) as error:
        record["error"] = f"{type(error).__name__}: {error}"
    logging.warning("附件 %s 處理狀態 %s：%s", record["name"], record["status"], record["error"])
    return record, []


def read_request(path: Path) -> dict:
    request = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(request, dict):
        raise ValueError("request.json 的最外層必須是物件。")
    required = ("url", "title", "body_text", "attachments", "style", "force")
    missing = [name for name in required if name not in request]
    if missing:
        raise ValueError("request.json 缺少欄位：" + ", ".join(missing))
    for name in ("url", "title", "body_text"):
        if not isinstance(request[name], str):
            raise ValueError(f"request.json 的 {name} 必須是文字。")
    if not isinstance(request["attachments"], list):
        raise ValueError("request.json 的 attachments 必須是陣列。")
    if request["style"] not in ("formal", "meme"):
        raise ValueError("request.json 的 style 必須是 formal 或 meme。")
    if not isinstance(request["force"], bool):
        raise ValueError("request.json 的 force 必須是 true 或 false。")
    names = set()
    for index, attachment in enumerate(request["attachments"]):
        if not isinstance(attachment, dict):
            raise ValueError(f"attachments[{index}] 必須是物件。")
        for name in ("name", "url"):
            if name not in attachment:
                raise ValueError(f"attachments[{index}] 缺少欄位：{name}")
            if not isinstance(attachment[name], str) or not attachment[name].strip():
                raise ValueError(f"attachments[{index}] 的 {name} 必須是非空白文字。")
        if attachment["name"] in names or attachment["name"] == "內文":
            raise ValueError("附件名稱不可重複，也不可使用保留名稱「內文」。")
        names.add(attachment["name"])
    if request["attachments"]:
        http_url(request["url"])
    return request


def make_document(request: dict, job: Path, *, max_bytes: int = DEFAULT_MAX_BYTES,
                  timeout: float = DEFAULT_TIMEOUT, max_pages: int = DEFAULT_MAX_PAGES) -> dict:
    if max_bytes <= 0 or not math.isfinite(timeout) or timeout <= 0 or max_pages <= 0:
        raise ValueError("大小、時間與頁數上限必須大於 0。")
    document = {"pages": [{"source": "內文", "page": 0, "text": request["body_text"]}], "attachments": []}
    for index, attachment in enumerate(request["attachments"], 1):
        record, pages = process_attachment(attachment, index, request["url"], job, max_bytes, timeout, max_pages)
        document["attachments"].append(record)
        document["pages"].extend(pages)
    return document


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_dir", type=Path, help="含有 request.json 的工作資料夾")
    parser.add_argument("--style", choices=("formal", "meme"), default="formal")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="單一附件大小上限，預設 10 MiB")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="下載逾時秒數，預設 20 秒")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, help="單一 PDF 頁數上限，預設 200 頁")
    args = parser.parse_args()
    job_dir = args.job_dir.resolve()
    if not job_dir.is_dir():
        parser.error(f"工作資料夾不存在：{job_dir}")

    log_dir = job_dir / "logs"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=log_dir / "read.log",
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        force=True,
    )
    output = job_dir / "document.json"
    temporary = job_dir / "document.json.tmp"
    try:
        request = read_request(job_dir / "request.json")
        document = make_document(request, job_dir, max_bytes=args.max_bytes,
                                 timeout=args.timeout, max_pages=args.max_pages)
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(output)
        good = sum(a["status"] == "ok" for a in document["attachments"])
        skipped = len(document["attachments"]) - good
        logging.info("read 完成：%d 頁，附件成功 %d 個，未完成 %d 個。", len(document["pages"]), good, skipped)
        print(f"完成：{output}")
        print(f"共 {len(document['pages'])} 頁；附件成功 {good} 個，未完成 {skipped} 個。")
        return 0
    except (OSError, ValueError) as error:
        logging.error("read 失敗：%s", error)
        # 必要輸入錯誤時使舊結果失效，避免下一段誤用上次的 document。
        output.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        print(f"read 失敗：{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
