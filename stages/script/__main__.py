"""python -m stages.script <工作資料夾> --style formal|meme

讀 facts.json、document.json，寫 <風格>/script.json。原因寫在 logs/script.log。
環境變數：
  SCRIPT_MODE   template（固定句型）| ai（AI 版，失敗就結束碼非 0）| auto（預設：有金鑰就先試 AI，失敗退回固定句型）
  SCRIPT_MODEL  AI 用的模型，預設 gpt-6.2-sol
  MERCURY_API_KEY  AIR 平台金鑰（不要寫進程式或 GitHub）
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import core

STAGE = "script"


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="python -m stages.script")
    ap.add_argument("job_dir")
    ap.add_argument("--style", required=True, choices=core.STYLES)
    args = ap.parse_args(argv)
    job = Path(args.job_dir)
    log_path = job / "logs" / f"{STAGE}.log"
    log_lines = []

    def log(msg):
        log_lines.append(msg)

    def flush(status):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] style={args.style} {status}\n")
            for m in log_lines:
                fh.write(f"  {m}\n")

    try:
        if not job.is_dir():
            raise core.ScriptError(f"找不到工作資料夾 {job}")
        facts_doc = read_json(job / "facts.json")
        document = read_json(job / "document.json")
        core.check_facts(facts_doc)
        request = {}
        if (job / "request.json").is_file():
            request = read_json(job / "request.json")
        title = document.get("title") or facts_doc.get("title") or request.get("title") or ""
        if not title:
            log("document.json 沒有 title 欄，開場說明改用「公告重點」")

        mode = os.environ.get("SCRIPT_MODE", "auto").lower()
        script = None
        if mode in ("ai", "auto") and (mode == "ai" or os.environ.get("MERCURY_API_KEY")):
            from . import ai
            try:
                script = ai.build_ai(args.style, title, facts_doc, log)
            except ai.AIError as e:
                if mode == "ai":
                    raise core.ScriptError(f"AI 版失敗：{e}")
                log(f"AI 版失敗，改用固定句型版：{e}")
        elif mode == "auto":
            log("沒有設定 MERCURY_API_KEY，用固定句型版")
        if script is None:
            script = core.build_template(args.style, title, facts_doc)

        # 聯絡窗口要保留（AGENTS.md 第 3 節）：結尾字卡沒有的話，從原文找承辦人、分機、信箱
        closing = next((c for c in script["cards"] if c["id"] == "closing"), None)
        if closing is not None and not closing.get("quote"):
            contact = next((f for f in facts_doc["facts"] if f.get("label") == "聯絡窗口" and f.get("verified")), None)
            found = (contact["text"], core.page_label(contact)) if contact else core.find_contact(document)
            if found:
                closing["quote"], closing["page_label"] = found
                closing["caption"] = "聯絡窗口"
                log("結尾字卡放上聯絡窗口：" + found[0][:40])
        out_dir = job / args.style
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / "script.json.tmp"
        tmp.write_text(json.dumps(script, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out_dir / "script.json")
        for w in script["warnings"]:
            log("注意：" + w)
        n = sum(len(c["lines"]) for c in script["cards"])
        log(f"寫出 {args.style}/script.json：origin={script['origin']}，{len(script['cards'])} 張字卡，{n} 句台詞")
        flush("ok")
        print(f"script ok: {out_dir / 'script.json'} (origin={script['origin']})")
        return 0
    except core.ScriptError as e:
        log(str(e))
        flush("failed")
        print(f"script failed: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # unexpected: still leave a reason in the log
        log(f"程式錯誤：{type(e).__name__}: {e}")
        flush("failed")
        print(f"script failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


def read_json(path):
    if not path.is_file():
        raise core.ScriptError(f"找不到 {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise core.ScriptError(f"{path.name} 不是合法的 JSON：{e}")


if __name__ == "__main__":
    sys.exit(main())
