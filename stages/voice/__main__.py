import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


PROJECT = Path(__file__).resolve().parents[2]
JOBS = PROJECT / "jobs"
HOST = "127.0.0.1"
PORT = 8766
URL = f"http://{HOST}:{PORT}"
STYLES = ("formal", "meme")
SAMPLE_RATE = 22050
LEAD_FRAMES = round(SAMPLE_RATE * 0.30)
GAP_FRAMES = round(SAMPLE_RATE * 0.45)
TARGET_LOUDNESS = "I=-14:TP=-1.5:LRA=11"
BRACKETS = str.maketrans("", "", "()（）[]［］【】〔〕{}｛｝")
PIECE = 30                                  # 一次送給 BreezyVoice 的最多字數（實測 29 字正常、58 字會卡住）
PIECE_GAP_FRAMES = round(SAMPLE_RATE * 0.12)  # 同一句拆開的小段之間的停頓
PIECE_BREAKS = "，、；：,;:"


JOINERS = ("不含", "包括", "以及", "並且", "或是", "且", "或", "及", "並", "但", "至")


ENDINGS = ("之限制", "限制", "規定", "資格者", "條件")


def best_cut(text, limit):
    """沒有標點可切時，在連接詞前面或「限制、規定」這類詞後面切，不要把詞切斷（例如「不含延修生」）。"""
    for cut in range(min(limit, len(text) - 1), limit // 3, -1):
        if text.startswith(JOINERS, cut) or text[:cut].endswith(ENDINGS):
            return cut
    return limit


def split_spoken(spoken):
    """在標點處把長句拆成小段；每段句尾改成句號（BreezyVoice 只在句號、問號、驚嘆號斷句）。"""
    parts = [p for p in re.findall(rf"[^{PIECE_BREAKS}。！？!?]*[{PIECE_BREAKS}。！？!?]?", spoken) if p]
    pieces, current = [], ""
    for part in parts:
        while len(part) > PIECE:
            if current:
                pieces.append(current)
                current = ""
            cut = best_cut(part, PIECE)
            pieces.append(part[:cut])
            part = part[cut:]
        if current and len(current) + len(part) > PIECE:
            pieces.append(current)
            current = part
        else:
            current += part
    if current:
        pieces.append(current)
    finished = []
    for piece in pieces:
        piece = piece.rstrip(PIECE_BREAKS)
        if piece and piece[-1] not in "。！？!?":
            piece += "。"
        if re.search(r"[一-鿿]", piece):
            finished.append(piece)
    return finished or [spoken]


def required_environment(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"缺少環境變數 {name}")
    return value


def environment_path(name, directory=False):
    path = Path(required_environment(name)).expanduser().resolve()
    exists = path.is_dir() if directory else path.is_file()
    if not exists:
        raise ValueError(f"{name} 找不到：{path}")
    return path


def validate_job(raw, style):
    if style not in STYLES:
        raise ValueError("style 必須是 formal 或 meme")
    job = Path(raw).expanduser().resolve()
    if job == JOBS or not job.is_relative_to(JOBS) or not job.is_dir():
        raise ValueError(f"工作資料夾必須位於 {JOBS} 下：{job}")
    return job


def job_dir(job, name):
    path = job / name
    if path.resolve() != path:
        raise ValueError(f"工作子資料夾不可以是連結：{path}")
    return path


def log(job, style, message):
    folder = job_dir(job, "logs")
    folder.mkdir(exist_ok=True)
    path = folder / "voice.log"
    if path.resolve() != path:
        raise ValueError(f"紀錄檔不可以是連結：{path}")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} [{style}] {message}\n")


def read_object(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"無法讀取 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 必須是 JSON 物件")
    return data


def field(data, key, kind, location):
    if not isinstance(data, dict) or key not in data:
        raise ValueError(f"缺少欄位 {location}.{key}")
    value = data[key]
    if not isinstance(value, kind) or (kind is str and not value.strip()):
        raise ValueError(f"{location}.{key} 的格式錯誤")
    return value


def line_text(spoken, location):
    text = " ".join(spoken.translate(BRACKETS).split())
    if any(char.isdecimal() for char in text):
        raise ValueError(f"{location} 的數字須先轉成國字念法")
    if not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0003134f]", text):
        raise ValueError(f"{location} 須包含中文字")
    if text[-1] not in "。？！.!?":
        text += "。"
    return text


def script_lines(path, style):
    script = read_object(path)
    location = str(path)
    if field(script, "style", str, location) != style:
        raise ValueError(f"{location}.style 必須與 {style} 一致")
    result = []
    card_ids, line_ids = set(), set()
    for index, card in enumerate(field(script, "cards", list, location)):
        card_path = f"{location}.cards[{index}]"
        card_id = field(card, "id", str, card_path)
        if card_id in card_ids:
            raise ValueError(f"{card_path}.id 重複：{card_id}")
        card_ids.add(card_id)
        for line_index, line in enumerate(field(card, "lines", list, card_path)):
            line_path = f"{card_path}.lines[{line_index}]"
            line_id = field(line, "id", str, line_path)
            if line_id in line_ids:
                raise ValueError(f"{line_path}.id 重複：{line_id}")
            line_ids.add(line_id)
            spoken = line_text(field(line, "spoken", str, line_path), f"{line_path}.spoken")
            result.append((card_id, line_id, spoken))
    if not result:
        raise ValueError(f"{location}.cards[].lines 找不到台詞")
    return result


def theme_settings(style, log_message):
    names = (style,) if style == "formal" else (style, "formal")
    rate, reference = None, None
    for name in names:
        path = PROJECT / "themes" / name / "theme.json"
        try:
            theme = read_object(path)
        except ValueError as exc:
            log_message(str(exc))
            continue
        if rate is None:
            value = theme.get("speech_rate")
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                rate = float(value)
            else:
                log_message(f"{path}.speech_rate 缺漏或無效，採用預設語速")
        if reference is None and "voice_ref" in theme:
            value = theme["voice_ref"]
            location = f"{path}.voice_ref"
            reference = field(value, "file", str, location), field(value, "transcript", str, location)
    return 1.0 if rate is None else rate, reference


def run_ffmpeg(executable, arguments, *, input_audio=None):
    result = subprocess.run(
        [executable, "-hide_banner", "-nostats", *arguments], input=input_audio,
        stdin=subprocess.DEVNULL if input_audio is None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=180,
    )
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"FFmpeg 失敗（{result.returncode}）：{reason}")
    return result


def apply_tempo(executable, samples, rate):
    if rate == 1.0:
        return samples
    factors = []
    while rate > 2.0:
        factors.append(2.0)
        rate /= 2.0
    while rate < 0.5:
        factors.append(0.5)
        rate *= 2.0
    filters = ",".join(f"atempo={part:.12g}" for part in [*factors, rate])
    result = run_ffmpeg(executable, [
        "-loglevel", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
        "-af", filters, "-f", "s16le", "pipe:1",
    ], input_audio=samples)
    if not result.stdout or len(result.stdout) % 2:
        raise ValueError("FFmpeg 調整語速後未輸出有效的 PCM 取樣")
    return result.stdout


def normalize_wav(executable, source, output, frame_count):
    first = run_ffmpeg(executable, [
        "-i", str(source), "-af", f"loudnorm={TARGET_LOUDNESS}:print_format=json", "-f", "null", "-",
    ])
    diagnostics = first.stderr.decode("utf-8", errors="replace")
    match = re.search(r'\{\s*"input_i"[^{}]*\}', diagnostics, re.DOTALL)
    if not match:
        raise ValueError("FFmpeg loudnorm 第一遍未提供量測資料")
    measured = json.loads(match[0])
    options = []
    for source_key, filter_key in (
        ("input_i", "measured_I"), ("input_tp", "measured_TP"), ("input_lra", "measured_LRA"),
        ("input_thresh", "measured_thresh"), ("target_offset", "offset"),
    ):
        value = float(field(measured, source_key, str, "FFmpeg loudnorm"))
        if not math.isfinite(value):
            raise ValueError(f"FFmpeg loudnorm 欄位 {source_key} 沒有可用的量測值")
        options.append(f"{filter_key}={value}")
    parameters = ":".join([TARGET_LOUDNESS, *options, "linear=true"])
    filters = f"loudnorm={parameters},aresample={SAMPLE_RATE},apad=whole_len={frame_count},atrim=end_sample={frame_count}"
    run_ffmpeg(executable, [
        "-loglevel", "error", "-y", "-i", str(source), "-af", filters,
        "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(output),
    ])
    with wave.open(str(output), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes()) != (SAMPLE_RATE, 1, 2, frame_count):
            raise ValueError("正規化後的聲音格式或長度與排程不一致")


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def publish(folder, temporary, names):
    backups, published = [], []
    try:
        for name in names:
            destination = folder / name
            if destination.exists() or destination.is_symlink():
                backup = temporary / f".previous-{name}"
                destination.replace(backup)
                backups.append((destination, backup))
        for name in names:
            destination = folder / name
            (temporary / name).replace(destination)
            published.append(destination)
    except OSError:
        for path in reversed(published):
            path.unlink()
        for destination, backup in reversed(backups):
            backup.replace(destination)
        raise


class BreezyVoice:
    def __init__(self):
        started = time.perf_counter()
        self.ffmpeg = shutil.which("ffmpeg")
        if not self.ffmpeg:
            raise ValueError("找不到 FFmpeg，請確認主機上的 PATH")
        source = environment_path("BREEZYVOICE_DIR", directory=True)
        model = environment_path("BREEZYVOICE_MODEL_DIR", directory=True)
        shims = environment_path("BREEZYVOICE_SHIMS_DIR", directory=True)
        self.default_reference = environment_path("BREEZYVOICE_REF_AUDIO"), required_environment("BREEZYVOICE_REF_TEXT")
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        os.chdir(source)
        sys.path[:0] = [str(shims), str(source)]

        import single_inference

        self.torch = single_inference.torch
        if not self.torch.cuda.is_available():
            raise ValueError("BreezyVoice 語音環境找不到 CUDA 顯示卡")
        self.load_wav = single_inference.load_wav
        print("BreezyVoice：載入模型", flush=True)
        self.model = single_inference.CustomCosyVoice(str(model))
        self.load_seconds = round(time.perf_counter() - started, 3)
        self.references = {}
        self.reference_features(None)

    def health(self):
        return {
            "ready": True, "model": "breezyvoice", "pid": os.getpid(),
            "model_load_seconds": self.load_seconds, "model_load_count": 1,
        }

    def reference_features(self, override):
        if override is None:
            path, transcript = self.default_reference
        else:
            file_name, transcript = override
            directory = self.default_reference[0].parent
            path = (directory / file_name).resolve()
            if not path.is_relative_to(directory) or not path.is_file():
                raise ValueError(f"theme.json.voice_ref.file 找不到參考錄音：{path}")
        key = path, transcript
        if key not in self.references:
            frontend = self.model.frontend
            with self.torch.inference_mode():
                reference_text = frontend.text_normalize_new(transcript, split=False)
                reference_audio = self.load_wav(str(path), 16000)
                features = frontend.frontend_zero_shot("測試。", reference_text, reference_audio)
            del features["text"], features["text_len"]
            self.references[key] = features
        return self.references[key]

    def synthesize(self, spoken, features):
        """長句一次送進去，模型可能生成停不下來、塞滿顯卡記憶體（實測 75 字卡住 5 分鐘）。
        所以在標點處拆成不超過 PIECE 字的小段，每段以句號結尾分開合成，再接回同一句。"""
        pieces = split_spoken(spoken)
        if len(pieces) == 1:
            return self._synthesize_once(pieces[0], features)
        gap = bytes(2 * PIECE_GAP_FRAMES)
        return gap.join(self._synthesize_once(piece, features) for piece in pieces)

    def _synthesize_once(self, spoken, features):
        with self.torch.inference_mode():
            text, text_len = self.model.frontend._extract_text_token(spoken)
            result = self.model.model.inference(text=text, text_len=text_len, **features)
            audio = result["tts_speech"].detach().cpu()
            if audio.ndim != 2 or audio.shape[0] != 1 or audio.shape[1] == 0:
                raise ValueError("BreezyVoice 未回傳有效的單聲道語音")
            if not bool(self.torch.isfinite(audio).all()):
                raise ValueError("BreezyVoice 語音含無效取樣")
            samples = audio.clamp(-1, 1).mul(32767).round().to(self.torch.int16).contiguous()
            return samples.numpy().tobytes()

    def run_job(self, job, style):
        started = time.perf_counter()
        folder = job_dir(job, style)
        lines = script_lines(folder / "script.json", style)

        def progress(message):
            log(job, style, message)
            print(f"[{job.name}/{style}] {message}", flush=True)

        rate, reference = theme_settings(style, progress)
        features = self.reference_features(reference)
        progress(f"開始合成 {len(lines)} 句，語速 {rate:g}，PID {os.getpid()}")
        with tempfile.TemporaryDirectory(prefix=".voice-", dir=folder) as staging:
            temporary = Path(staging)
            source = temporary / "raw.wav"
            timings, statistics = [], []
            offset = LEAD_FRAMES
            with wave.open(str(source), "wb") as audio:
                audio.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                audio.writeframesraw(bytes(2 * LEAD_FRAMES))
                for index, (card_id, line_id, spoken) in enumerate(lines):
                    if index:
                        audio.writeframesraw(bytes(2 * GAP_FRAMES))
                        offset += GAP_FRAMES
                    line_started = time.perf_counter()
                    try:
                        samples = apply_tempo(self.ffmpeg, self.synthesize(spoken, features), rate)
                    except Exception as exc:
                        raise ValueError(f"{folder / 'script.json'} 的台詞 {line_id} 合成失敗：{exc}") from exc
                    frames = len(samples) // 2
                    audio.writeframesraw(samples)
                    interval = {"id": line_id, "card_id": card_id,
                                "start": round(offset / SAMPLE_RATE, 6),
                                "end": round((offset + frames) / SAMPLE_RATE, 6)}
                    offset += frames
                    timings.append(interval)
                    seconds = round(time.perf_counter() - line_started, 3)
                    statistics.append({**interval, "seconds": seconds, "audio_seconds": round(frames / SAMPLE_RATE, 6)})
                    progress(f"{line_id} 已合成，耗時 {seconds:g} 秒，語音 {frames / SAMPLE_RATE:.2f} 秒")
            normalize_wav(self.ffmpeg, source, temporary / "voice.wav", offset)
            duration = round(offset / SAMPLE_RATE, 6)
            save_json(temporary / "timings.json", {"duration": duration, "voice_model": "breezyvoice", "lines": timings})
            stats = {
                "seconds": round(time.perf_counter() - started, 3), "load_seconds": self.load_seconds,
                "pid": os.getpid(), "model_load_count": 1, "voice_model": "breezyvoice",
                "duration": duration, "speech_rate": rate, "lines": statistics,
            }
            save_json(temporary / "voice_stats.json", stats)
            publish(folder, temporary, ("voice.wav", "voice_stats.json", "timings.json"))
        progress(f"完成，語音 {duration:.2f} 秒，合計 {stats['seconds']:.2f} 秒")
        return stats


class VoiceRequest(BaseHTTPRequestHandler):
    def reply(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, self.server.voice.health())
        else:
            self.reply(404, {"error": "找不到路徑"})

    def do_POST(self):
        if self.path != "/synthesize":
            self.reply(404, {"error": "找不到路徑"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384 or self.headers.get_content_type() != "application/json":
                raise ValueError("請求必須是 JSON 物件")
            body = json.loads(self.rfile.read(size))
            style = field(body, "style", str, "request")
            job = validate_job(field(body, "job_dir", str, "request"), style)
        except (OSError, ValueError) as exc:
            self.reply(400, {"error": str(exc)})
            return
        with self.server.generation_lock:
            try:
                stats = self.server.voice.run_job(job, style)
            except Exception as exc:
                message = str(exc)
                try:
                    log(job, style, f"失敗：{message}")
                except (OSError, ValueError) as problem:
                    message += f"；紀錄檔無法寫入：{problem}"
                self.reply(500, {"error": message})
                return
        self.reply(200, stats)


def serve():
    with ThreadingHTTPServer((HOST, PORT), VoiceRequest) as server:
        server.generation_lock = threading.Lock()
        server.voice = BreezyVoice()
        print(f"BreezyVoice 已就緒：{URL}（PID {os.getpid()}）", flush=True)
        server.serve_forever()


def request_voice(job, style):
    data = json.dumps({"job_dir": str(job), "style": style}).encode("utf-8")
    request = Request(f"{URL}/synthesize", data=data, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=1800) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            message = json.load(exc).get("error", str(exc))
        except (OSError, ValueError):
            message = str(exc)
        raise ValueError(message) from exc
    except (URLError, TimeoutError) as exc:
        message = f"無法連線至 BreezyVoice 語音服務 {URL}：{exc}"
        log(job, style, message)
        raise ValueError(message) from exc
    print(f"語音：{job / style / 'voice.wav'}（{result['duration']:.2f} 秒，PID {result['pid']}）")


def main():
    parser = argparse.ArgumentParser(description="使用常駐 BreezyVoice 服務產生語音與時間檔")
    parser.add_argument("job_dir", nargs="?")
    parser.add_argument("--style", choices=STYLES)
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    if args.serve and (args.job_dir is not None or args.style is not None):
        parser.error("--serve 不接受工作資料夾或 --style")
    if not args.serve and (args.job_dir is None or args.style is None):
        parser.error("必須提供工作資料夾與 --style，或指定 --serve")
    try:
        if args.serve:
            serve()
        else:
            request_voice(validate_job(args.job_dir, args.style), args.style)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"voice：{exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
