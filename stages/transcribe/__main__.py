"""transcribe 段：把 <風格>/voice.wav 轉回文字，寫 <風格>/transcript.json（AGENTS.md 第 5、6 節）。

用學校 AIR 平台的 whisper-large-v3-turbo（金鑰從環境變數 MERCURY_API_KEY 讀）。
text 是工具輸出的原文；normalized 直接呼叫 check 段的 normalize_speech，寫法統一規則只有一份。

python -m stages.transcribe <工作資料夾> --style formal|meme
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))
from stages.check.speech_check import normalize_speech  # noqa: E402

BASE_URL = "https://air.cgu.edu.tw/mercuryapi/v1"
MODEL = os.environ.get("TRANSCRIBE_MODEL", "whisper-large-v3-turbo")
# 提示詞讓辨識結果用繁體中文，不加任何內容進文字稿
PROMPT = "以下是台灣繁體中文的校園公告旁白。"


class TranscribeError(Exception):
    pass


def transcribe(wav: Path) -> str:
    key = os.environ.get("MERCURY_API_KEY")
    if not key:
        raise TranscribeError("沒有設定環境變數 MERCURY_API_KEY")
    boundary = uuid.uuid4().hex
    fields = {"model": MODEL, "language": "zh", "prompt": PROMPT, "response_format": "json", "temperature": "0"}
    body = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
        for k, v in fields.items()
    ) + (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
         "Content-Type: audio/wav\r\n\r\n").encode("utf-8") + wav.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(BASE_URL + "/audio/transcriptions", data=body, method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    last = None
    for _ in range(2):  # 網路或平台偶爾失敗，重試一次
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                data = json.loads(response.read().decode("utf-8"))
            text = (data.get("text") or "").strip()
            if text:
                return text
            last = "AIR 回了空白的文字稿"
        except urllib.error.HTTPError as e:
            last = f"AIR 回應 HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:200]}"
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            last = f"連不上 AIR 或回應格式錯誤：{e}"
    raise TranscribeError(last)


def transcribe_by_line(wav: Path, timings_path: Path) -> str:
    import shutil
    import subprocess
    import tempfile
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TranscribeError("找不到 FFmpeg，沒辦法把語音切成一句一句")
    lines = json.loads(timings_path.read_text(encoding="utf-8")).get("lines", [])
    if not lines:
        return transcribe(wav)
    texts = []
    with tempfile.TemporaryDirectory() as tmp:
        for index, line in enumerate(lines):
            start = max(0.0, float(line["start"]) - 0.1)
            end = float(line["end"]) + 0.2
            clip = Path(tmp) / f"line{index}.wav"
            result = subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
                                     "-i", str(wav), "-ac", "1", "-ar", "16000", str(clip)], capture_output=True)
            if result.returncode != 0 or not clip.is_file():
                raise TranscribeError(f"切第 {index + 1} 句語音失敗")
            texts.append(transcribe(clip))
    return "".join(texts)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m stages.transcribe")
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--style", required=True, choices=("formal", "meme"))
    args = parser.parse_args(argv)
    job = args.job_dir.resolve()
    log_path = job / "logs" / "transcribe.log"

    def log(status, message):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] style={args.style} {status} {message}\n")

    try:
        wav = job / args.style / "voice.wav"
        if not wav.is_file():
            raise TranscribeError(f"找不到 {args.style}/voice.wav（要先跑 voice 段）")
        started = time.perf_counter()
        timings = job / args.style / "timings.json"
        # 整段長音檔送進 Whisper 會陷入重複（實測輸出一長串「達達達…」），所以照時間檔一句一句切開轉，再接起來
        text = transcribe_by_line(wav, timings) if timings.is_file() else transcribe(wav)
        seconds = round(time.perf_counter() - started, 3)
        transcript = {"text": text, "normalized": normalize_speech(text), "seconds": seconds, "model": MODEL}
        out = job / args.style / "transcript.json"
        out.write_text(json.dumps(transcript, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log("ok", f"{seconds}s，{len(text)} 字")
        print(f"transcribe ok: {out}（{seconds} 秒）")
        return 0
    except TranscribeError as e:
        log("failed", str(e))
        print(f"transcribe failed: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # 非預期錯誤也要留下原因
        log("failed", f"程式錯誤：{type(e).__name__}: {e}")
        print(f"transcribe failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
