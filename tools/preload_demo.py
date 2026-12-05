"""把事先做好的 demo 影片放進後端的工作資料夾（jobs/<公告網址算出的編號>/），按下產生時就會直接沿用。

python tools/preload_demo.py jobs/video_scholarship jobs/video_course jobs/video_graduation
"""
import json
import shutil
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from server.__main__ import job_id_for  # noqa: E402

SHARED = ("request.json", "document.json", "facts.json", "answers.json")
PER_STYLE = ("script.json", "timings.json", "voice.wav", "video.mp4", "transcript.json", "report.json",
             "report.html", "voice_stats.json", "render_stats.json")

for source in map(Path, sys.argv[1:]):
    request = json.loads((source / "request.json").read_text(encoding="utf-8"))
    job_id = job_id_for(request["url"])
    target = PROJECT / "jobs" / job_id
    target.mkdir(parents=True, exist_ok=True)
    for name in SHARED:
        if (source / name).is_file():
            shutil.copyfile(source / name, target / name)
    for style in ("formal", "meme"):
        if not (source / style / "video.mp4").is_file():
            print(f"{source.name}/{style}: 還沒有 video.mp4，略過")
            continue
        (target / style).mkdir(exist_ok=True)
        for name in PER_STYLE:
            if (source / style / name).is_file():
                shutil.copyfile(source / style / name, target / style / name)
        (target / style / "status.json").unlink(missing_ok=True)  # 讓後端依影片判斷為完成
        print(f"{source.name}/{style} -> jobs/{job_id}/{style}")
