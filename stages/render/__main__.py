import argparse
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from time import perf_counter


HYPERFRAMES = "hyperframes@0.9.70"
WIDTH = 1080
HEIGHT = 1920
FPS = 30
TARGET_LUFS = -14.0
# 留一些餘裕給 AAC 編碼造成的峰值變化。
NORMALIZE_PEAK = -2.0
MAX_TRUE_PEAK = -1.4
LOUDNESS_TOLERANCE = 0.5
DURATION_TOLERANCE = 0.1
LOG = logging.getLogger("render")


class Composition(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = None
        self.has_audio = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.root is None and "data-composition-id" in attributes:
            self.root = attributes
        if tag == "audio" and attributes.get("src"):
            self.has_audio = True


def composition_info(index):
    if not index.is_file():
        raise ValueError(f"缺少字卡網頁：{index}")
    composition = Composition()
    composition.feed(index.read_text(encoding="utf-8-sig"))
    composition.close()
    try:
        duration = float((composition.root or {})["data-duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("video/index.html 的外層 composition 缺少有效的 data-duration") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("video/index.html 的 data-duration 必須是有限的正數")
    return duration, composition.has_audio


def stop_process_tree(process):
    if os.name == "nt":
        if process.poll() is None:
            try:
                killed = subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                if process.poll() is None:
                    process.kill()
                raise ValueError(f"無法停止逾時的程序樹 PID {process.pid}：{exc}") from exc
            if killed.returncode and process.poll() is None:
                LOG.error("無法停止程序樹 PID %d：%s", process.pid, killed.stderr.strip())
                process.kill()
                raise ValueError("無法完整停止逾時的程序樹")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run(command, *, cwd, timeout, env=None):
    LOG.info("執行 %s", subprocess.list2cmdline(command))
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    ) as process:
        try:
            output, errors = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            stop_process_tree(process)
            try:
                output, errors = process.communicate(timeout=15)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("逾時的程序仍佔用輸出，無法安全重試") from exc
            LOG.info("終止程序輸出\n%s\n%s", output.rstrip(), errors.rstrip())
            raise
    if output.strip():
        LOG.info("%s", output.rstrip())
    if errors.strip():
        LOG.info("%s", errors.rstrip())
    if process.returncode:
        raise ValueError(f"{Path(command[0]).name} 結束碼 {process.returncode}，詳見上方工具輸出")
    return output, errors


def require_tool(name):
    executable = shutil.which(name)
    if executable is None:
        raise ValueError(f"在 PATH 找不到 {name}")
    return executable


def render_video(npx, style_dir, raw, duration, env):
    timeout = max(300, math.ceil(duration * 15))
    command = [
        npx, "--yes", HYPERFRAMES, "render", "video",
        "--output", str(raw.relative_to(style_dir)), "--fps", str(FPS),
        "--quality", "standard", "--workers", "2", "--strict",
    ]
    for attempt in (1, 2):
        LOG.info("影片輸出第 %d 次，逾時上限 %d 秒", attempt, timeout)
        try:
            run(command, cwd=style_dir, timeout=timeout, env=env)
        except subprocess.TimeoutExpired as exc:
            raw.unlink(missing_ok=True)
            if attempt == 2:
                raise ValueError(f"HyperFrames 兩次輸出均逾時（每次 {timeout} 秒）") from exc
            LOG.warning("HyperFrames 輸出逾時，使用相同設定再執行一次")
            continue
        if not raw.is_file() or raw.stat().st_size == 0:
            raise ValueError("HyperFrames 結束後找不到有效的暫存 MP4")
        return attempt


def measure_loudness(ffmpeg, media, style_dir, timeout):
    filter_spec = f"loudnorm=I={TARGET_LUFS}:TP={NORMALIZE_PEAK}:LRA=11:print_format=json"
    _, errors = run([
        ffmpeg, "-hide_banner", "-nostdin", "-i", str(media), "-map", "0:a:0",
        "-af", filter_spec, "-f", "null", "-",
    ], cwd=style_dir, timeout=timeout)
    try:
        start = errors.rfind("{")
        if start < 0:
            raise ValueError("找不到 JSON")
        report, _ = json.JSONDecoder().raw_decode(errors[start:])
        fields = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
        measured = {key: float(report[key]) for key in fields}
        if not all(math.isfinite(value) for value in measured.values()):
            raise ValueError("量測值非有限數字，音軌可能沒有聲音")
        return measured
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"FFmpeg loudnorm 量測失敗：{exc}") from exc


def normalize_audio(ffmpeg, raw, final, style_dir, timeout):
    measured = measure_loudness(ffmpeg, raw, style_dir, timeout)
    filter_spec = (
        f"loudnorm=I={TARGET_LUFS}:TP={NORMALIZE_PEAK}:LRA=11"
        f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}:linear=true"
    )
    run([
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(raw),
        "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-af", filter_spec,
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
        str(final),
    ], cwd=style_dir, timeout=timeout)


def verify_video(ffmpeg, ffprobe, final, expected, has_audio, style_dir, timeout):
    output, _ = run([
        ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(final),
    ], cwd=style_dir, timeout=timeout)
    try:
        probe = json.loads(output)
        streams = probe["streams"]
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
        width, height = video["width"], video["height"]
        fps = Fraction(video["avg_frame_rate"])
        duration = float(probe["format"]["duration"])
        video_duration = float(video["duration"])
        video_codec = video["codec_name"]
        audio_codec = audio["codec_name"] if audio is not None else None
    except StopIteration as exc:
        raise ValueError("MP4 缺少影像軌") from exc
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"無法讀取 ffprobe 的影片資訊：{exc}") from exc
    if (video_codec, width, height, fps) != ("h264", WIDTH, HEIGHT, FPS):
        raise ValueError(f"影像規格錯誤：{video_codec} {width}×{height} {fps} fps")
    if has_audio and audio_codec != "aac":
        raise ValueError(f"有旁白的 MP4 必須包含 AAC 音軌，實際為 {audio_codec or '無音軌'}")
    if any(not math.isfinite(value) or abs(value - expected) > DURATION_TOLERANCE
           for value in (duration, video_duration)):
        raise ValueError(f"影片長度與字卡不符：容器 {duration:.3f} 秒，影像 {video_duration:.3f} 秒，字卡 {expected:.3f} 秒")

    run([
        ffmpeg, "-v", "error", "-xerror", "-nostdin", "-i", str(final),
        "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-",
    ], cwd=style_dir, timeout=timeout)
    lufs = true_peak = None
    if has_audio:
        measured = measure_loudness(ffmpeg, final, style_dir, timeout)
        lufs, true_peak = measured["input_i"], measured["input_tp"]
        if abs(lufs - TARGET_LUFS) > LOUDNESS_TOLERANCE or true_peak > MAX_TRUE_PEAK:
            raise ValueError(f"AAC 音量驗證失敗：{lufs:.2f} LUFS、{true_peak:.2f} dBTP")
    return {
        "duration": duration, "lufs": lufs, "true_peak": true_peak,
        "audio_codec": audio_codec, "video_codec": video_codec,
        "width": width, "height": height, "fps": int(fps),
        "audio_status": "normalized" if has_audio else "silent-fallback",
    }


def publish(style_dir, final, stats, temp):
    stats_path = style_dir / "render_stats.json"
    previous_stats = temp / "previous_stats.json"
    if stats_path.is_file():
        shutil.copyfile(stats_path, previous_stats)
    new_stats = temp / "render_stats.json"
    new_stats.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(new_stats, stats_path)
    try:
        os.replace(final, style_dir / "video.mp4")
    except OSError:
        if previous_stats.is_file():
            os.replace(previous_stats, stats_path)
        else:
            stats_path.unlink(missing_ok=True)
        raise


def execute(style_dir):
    started = perf_counter()
    duration, has_audio = composition_info(style_dir / "video" / "index.html")
    node = require_tool("node")
    npx = require_tool("npx.cmd" if os.name == "nt" else "npx")
    ffmpeg = require_tool("ffmpeg")
    ffprobe = require_tool("ffprobe")
    version, _ = run([node, "--version"], cwd=style_dir, timeout=15)
    major = re.match(r"v(\d+)\.", version.strip())
    if not major or int(major[1]) < 22:
        raise ValueError(f"HyperFrames 需要 Node.js 22 以上，目前為 {version.strip()}")

    env = os.environ.copy()
    browser = env.get("HYPERFRAMES_BROWSER_PATH")
    if not browser or not Path(browser).is_file():
        raise ValueError("HYPERFRAMES_BROWSER_PATH 必須指到主機上的 Chrome 執行檔")
    env["HYPERFRAMES_BROWSER_PATH"] = str(Path(browser).resolve())
    env["npm_config_offline"] = "true"

    media_timeout = max(120, math.ceil(duration * 5))
    with tempfile.TemporaryDirectory(prefix=".render-", dir=style_dir) as directory:
        temp = Path(directory)
        raw, final = temp / "rendered.mp4", temp / "normalized.mp4"
        render_started = perf_counter()
        attempts = render_video(npx, style_dir, raw, duration, env)
        normalize_started = perf_counter()
        if has_audio:
            normalize_audio(ffmpeg, raw, final, style_dir, media_timeout)
        else:
            LOG.info("字卡未宣告旁白，輸出無語音版")
            final = raw
        verify_started = perf_counter()
        stats = verify_video(ffmpeg, ffprobe, final, duration, has_audio, style_dir, media_timeout)
        finished = perf_counter()
        stats.update({
            "style": style_dir.name,
            "seconds": round(finished - started, 3),
            "render_seconds": round(normalize_started - render_started, 3),
            "normalize_seconds": round(verify_started - normalize_started, 3),
            "verify_seconds": round(finished - verify_started, 3),
            "attempts": attempts,
        })
        publish(style_dir, final, stats, temp)
    LOG.info("影片驗證完成 %s", json.dumps(stats, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="輸出並驗證 HyperFrames 的直式短影片")
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--style", required=True, choices=("formal", "meme"))
    args = parser.parse_args()
    job_dir = args.job_dir.resolve()
    style_dir = job_dir / args.style
    if not job_dir.is_dir():
        print(f"render：工作資料夾不存在：{job_dir}", file=sys.stderr)
        return 1
    try:
        logs = job_dir / "logs"
        logs.mkdir(exist_ok=True)
        logging.basicConfig(filename=logs / "render.log", encoding="utf-8", filemode="w", level=logging.INFO)
        execute(style_dir)
    except (OSError, ValueError, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        reason = "已中止影片輸出" if isinstance(exc, KeyboardInterrupt) else str(exc)
        LOG.error("%s", reason)
        print(f"render：{reason}", file=sys.stderr)
        return 1
    print(style_dir / "video.mp4")
    return 0


if __name__ == "__main__":
    sys.exit(main())
