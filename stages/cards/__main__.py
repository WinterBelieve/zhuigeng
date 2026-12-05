import argparse
import html
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import unicodedata
from decimal import Decimal
from pathlib import Path
from string import Template


PROJECT = Path(__file__).resolve().parents[2]
TEMPLATE = Path(__file__).with_name("composition.html")
HYPERFRAMES = "hyperframes@0.9.70"
SILENT_CARD_SECONDS = Decimal(5)
REQUIRED_ASSETS = ("NotoSansTC.ttf", "gsap.min.js")
COLOR_DEFAULTS = {
    "background": "#2B3144",
    "text": "#1C2B45",
    "accent": "#F2C94C",
    "quote_background": "#FFFFFF",
}
SIZE_DEFAULTS = {"title": 64, "description": 44, "quote": 64, "caption": 46}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".avif"}
LOG = logging.getLogger("cards")


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"無法讀取 {path.name}：{exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 必須是 JSON 物件")
    return value


def field(data, name, kind, location):
    if not isinstance(data, dict):
        raise ValueError(f"{location} 必須是 JSON 物件")
    if name not in data:
        raise ValueError(f"缺少欄位 {location}.{name}")
    value = data[name]
    if not isinstance(value, kind):
        raise ValueError(f"{location}.{name} 的型別錯誤")
    return value


def read_script(path, style):
    script = read_object(path)
    if field(script, "style", str, path.name) != style:
        raise ValueError(f"{path.name}.style 必須是 {style}")
    cards = field(script, "cards", list, path.name)
    if len(cards) != 4:
        raise ValueError(f"{path.name}.cards 必須有四張字卡")

    card_ids = set()
    line_ids = set()
    for index, card in enumerate(cards):
        location = f"{path.name}.cards[{index}]"
        card_id = field(card, "id", str, location)
        if not card_id or card_id in card_ids:
            raise ValueError(f"{location}.id 必須是唯一且非空的字串")
        card_ids.add(card_id)
        field(card, "heading", str, location)
        field(card, "caption", str, location)
        if index in (1, 2):
            quote = field(card, "quote", (str, type(None)), location)
            page_label = field(card, "page_label", (str, type(None)), location)
            if quote and not page_label:
                raise ValueError(f"{location}.page_label 必須標示原文出處")
        for line_index, line in enumerate(field(card, "lines", list, location)):
            line_location = f"{location}.lines[{line_index}]"
            line_id = field(line, "id", str, line_location)
            if not line_id or line_id in line_ids:
                raise ValueError(f"{line_location}.id 必須是唯一且非空的字串")
            line_ids.add(line_id)
            field(line, "text", str, line_location)
    return cards


def seconds(data, name, location):
    value = field(data, name, (int, Decimal), location)
    if isinstance(value, bool) or not Decimal(value).is_finite() or value < 0:
        raise ValueError(f"{location}.{name} 必須是有限且非負的秒數")
    return Decimal(value)


def read_timings(path, cards):
    data = read_object(path)
    duration = seconds(data, "duration", path.name)
    if duration <= 0:
        raise ValueError(f"{path.name}.duration 必須大於 0")
    script_lines = {line["id"]: card["id"] for card in cards for line in card["lines"]}
    timings = {}
    for index, row in enumerate(field(data, "lines", list, path.name)):
        location = f"{path.name}.lines[{index}]"
        line_id = field(row, "id", str, location)
        card_id = field(row, "card_id", str, location)
        if script_lines.get(line_id) != card_id or line_id in timings:
            raise ValueError(f"{location} 的 id/card_id 重複或無法和 script.json 對應")
        start = seconds(row, "start", location)
        end = seconds(row, "end", location)
        if not start < end <= duration:
            raise ValueError(f"{location} 的時間須符合 start < end <= duration")
        timings[line_id] = (start, end)
    return duration, timings


def card_intervals(style_dir, cards, has_voice):
    timings_path = style_dir / "timings.json"
    if not has_voice:
        if timings_path.exists():
            try:
                read_timings(timings_path, cards)
            except ValueError as exc:
                LOG.warning("無語音版略過無法使用的時間檔：%s", exc)
        return [
            (index * SILENT_CARD_SECONDS, SILENT_CARD_SECONDS) for index in range(len(cards))
        ]

    duration, timings = read_timings(timings_path, cards)
    starts = []
    previous_end = Decimal(0)
    for index, card in enumerate(cards):
        spans = []
        for line in card["lines"]:
            line_id = line["id"]
            if line_id not in timings:
                raise ValueError(f"timings.json.lines 缺少台詞 {line_id} 的時間")
            spans.append(timings[line_id])
        if not spans:
            continue
        first_start = min(start for start, _ in spans)
        if first_start < previous_end:
            raise ValueError(f"timings.json.lines 的字卡 {card['id']} 時間與前一張重疊")
        fill_silent_starts(starts, index, previous_end, first_start)
        starts.append(Decimal(0) if index == 0 else first_start)
        previous_end = max(end for _, end in spans)
    fill_silent_starts(starts, len(cards), previous_end, duration)
    ends = starts[1:] + [duration]
    return [(start, end - start) for start, end in zip(starts, ends)]


def fill_silent_starts(starts, next_index, gap_start, gap_end):
    count = next_index - len(starts)
    if count:
        if gap_end <= gap_start:
            raise ValueError(f"timings.json 未預留第 {len(starts) + 1} 張無台詞字卡的時間")
        hold = (gap_end - gap_start) / count
        starts.extend(gap_start + hold * index for index in range(count))


def load_theme(style):
    directory = PROJECT / "themes" / style
    try:
        return read_object(directory / "theme.json")
    except ValueError as exc:
        LOG.warning("%s 主題無法載入，改用正經版預設值：%s", style, exc)
        return {}


def is_color(value):
    return isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) is not None


def is_font_size(value):
    return type(value) is int and 1 <= value <= 180


def theme_fields(theme, group, defaults, valid, style):
    section = theme.get(group)
    if not isinstance(section, dict):
        section = {}
    result = {}
    for name, fallback in defaults.items():
        value = section.get(name)
        if not valid(value):
            LOG.warning("%s 主題的 %s.%s 缺漏或格式錯誤，改用正經版預設值", style, group, name)
            value = fallback
        result[name] = value
    return result


def theme_images(theme, group, style):
    images = theme.get(group, {} if group == "character" else None)
    if isinstance(images, dict):
        return images
    LOG.warning("%s 主題的 %s 缺漏或格式錯誤，改用正經版預設值", style, group)
    return {}


def theme_image(style, images, group, keys):
    directory = (PROJECT / "themes" / style).resolve()
    for key in keys:
        filename = images.get(key)
        if filename in (None, ""):
            continue
        if isinstance(filename, str):
            path = (directory / filename).resolve()
            if path.is_relative_to(directory) and path.suffix.lower() in IMAGE_EXTENSIONS and path.is_file():
                return path
        LOG.warning("%s 主題的 %s.%s 無法讀取，將使用可用的預設值", style, group, key)
    return None


def copy_image(style, current, formal, group, keys, number, assets_dir):
    source = theme_image(style, current, group, keys)
    if source is None and style != "formal":
        source = theme_image("formal", formal, group, keys)
    if source is None:
        return ""
    name = f"{group}-{number}{source.suffix.lower()}"
    shutil.copyfile(source, assets_dir / name)
    css_class = "background" if group == "images" else "character"
    return f'<img class="{css_class}" src="assets/{name}" alt="">'


def text_height(text, size, width):
    columns = width / size
    rows = 0
    for line in text.split("\n"):
        units = sum(1 if unicodedata.east_asian_width(char) in "FW" else 0.65 for char in line)
        rows += max(1, math.ceil(units / columns))
    return rows * size * 1.48


def fitted_size(text, preferred, width, height):
    size = preferred
    while size > 1 and text_height(text, size, width) > height:
        size -= 1
    return size


def tag(name, text, *, css_class="", size=None):
    if not text:
        return ""
    css = f' class="{css_class}"' if css_class else ""
    sizing = f' style="font-size:{size}px"' if size else ""
    return f"<{name}{css}{sizing}>{html.escape(text)}</{name}>"


def source_notice(page_label):
    match = re.fullmatch(r"附件\s*第\s*(\d+)\s*頁", page_label or "")
    return f"詳見原文第 {match[1]} 頁" if match else "詳見公告內文"


def card_html(card, number, interval, sizes, images):
    start, duration = interval
    heading = tag("h1", card["heading"])
    description = tag("p", card["caption"], css_class="description")
    quote = card.get("quote") if number in (2, 3) else ""
    page = card.get("page_label") if number in (2, 3) else ""
    caption = "\n".join(line["text"] for line in card["lines"])
    quote_size = sizes["quote"]
    if quote and number == 3 and text_height(quote, quote_size, 770) > 590:
        notice = source_notice(page)
        caption = caption.replace(quote, notice)
        quote = notice
    if quote:
        quote_size = fitted_size(quote, quote_size, 770, 590)
    quotation = tag("blockquote", quote, css_class="quote", size=quote_size)
    quotation = re.sub(
        r"(?:[0-9０-９]+年)?[0-9０-９]+月[0-9０-９]+日|[（(](?:星期[一二三四五六日天]|含)[）)]|[0-9０-９]+[％%]",
        r'<span class="keep-together">\g<0></span>',
        quotation,
    )
    source = tag("p", page, css_class="source")
    quote_panel = f'<div class="quote-panel">{quotation}{source}</div>' if quote else ""
    caption_size = fitted_size(caption, sizes["caption"], 790, 315)
    subtitles = tag("p", caption, css_class="caption", size=caption_size)
    card_kind = ("opening", "deadline", "eligibility", "closing")[number - 1]
    return (
        f'<section class="clip card" id="card-{number}" data-card-kind="{card_kind}" data-start="{start:f}" '
        f'data-duration="{duration:f}" data-track-index="0">\n'
        f'  {images}<div class="scene-content"><div class="main-content">\n'
        f'    {heading}{description}{quote_panel}\n'
        f'  </div>{subtitles}</div>\n'
        '</section>'
    )


def write_video(video_dir, voice, style, cards, intervals):
    formal = load_theme("formal")
    theme = formal if style == "formal" else load_theme(style)
    colors = theme_fields(formal, "colors", COLOR_DEFAULTS, is_color, "formal")
    sizes = theme_fields(formal, "font_sizes", SIZE_DEFAULTS, is_font_size, "formal")
    if style != "formal":
        colors = theme_fields(theme, "colors", colors, is_color, style)
        sizes = theme_fields(theme, "font_sizes", sizes, is_font_size, style)
    groups = ("images", "character")
    formal_images = {group: theme_images(formal, group, "formal") for group in groups}
    current_images = formal_images if style == "formal" else {
        group: theme_images(theme, group, style) for group in groups
    }
    properties = [f"--{key.replace('_', '-')}: {value};" for key, value in colors.items()]
    properties.extend(f"--{key}-size: {value}px;" for key, value in sizes.items())

    assets_dir = video_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    for name in REQUIRED_ASSETS:
        source = PROJECT / "assets" / name
        if not source.is_file():
            raise ValueError(f"缺少共用素材 assets/{name}")
        shutil.copyfile(source, assets_dir / name)

    duration = sum(hold for _, hold in intervals)
    audio = ""
    audio_file = assets_dir / "voice.wav"
    if voice:
        shutil.copyfile(voice, audio_file)
        audio = (
            '<audio class="clip" id="narration" src="assets/voice.wav" data-start="0" '
            f'data-duration="{duration:f}" data-track-index="1" data-volume="1"></audio>'
        )
    else:
        audio_file.unlink(missing_ok=True)

    sections = []
    for number, (card, interval) in enumerate(zip(cards, intervals), 1):
        card_id = card["id"]
        background_key = card.get("image")
        if background_key is not None and not isinstance(background_key, str):
            raise ValueError(f"script.json.cards[{number - 1}].image 必須是字串或空值")
        background_keys = (background_key, card_id) if background_key and background_key != card_id else (card_id,)
        images = copy_image(
            style, current_images["images"], formal_images["images"], "images", background_keys, number, assets_dir,
        )
        images += copy_image(
            style, current_images["character"], formal_images["character"], "character", (card_id,), number, assets_dir,
        )
        sections.append(card_html(card, number, interval, sizes, images))

    composition = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        theme_css="\n      ".join(properties), duration=f"{duration:f}",
        cards="\n".join(sections), audio=audio,
    )
    (video_dir / "index.html").write_text(composition, encoding="utf-8")


def run_tool(command, cwd, timeout):
    LOG.info("執行 %s", subprocess.list2cmdline(command))
    try:
        result = subprocess.run(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        if exc.stdout:
            LOG.error("%s", exc.stdout.decode("utf-8", errors="replace").rstrip())
        raise ValueError(f"{Path(command[0]).name} {command[-1]} 執行逾時") from exc
    output = result.stdout.strip()
    if output:
        LOG.info("%s", output)
    if result.returncode:
        raise ValueError(f"{subprocess.list2cmdline(command)} 失敗（結束碼 {result.returncode}），見上方紀錄")
    return output


def capture(video_dir, shots_dir, intervals):
    node = shutil.which("node")
    npx = shutil.which("npx.cmd" if sys.platform == "win32" else "npx")
    if not node or not npx:
        raise ValueError(f"找不到 {'Node.js' if not node else 'npx'}，無法執行 HyperFrames")
    version = run_tool([node, "--version"], video_dir, 15)
    major_version = re.search(r"^v(\d+)\.", version, re.MULTILINE)
    if not major_version or int(major_version[1]) < 22:
        raise ValueError(f"HyperFrames 需要 Node.js 22 以上，目前版本為 {version}")
    command = [npx, "--yes", HYPERFRAMES]
    run_tool([*command, "lint", "."], video_dir, 120)
    at = ",".join(f"{start + hold / 2:f}" for start, hold in intervals)
    shots_dir.mkdir(exist_ok=True)
    run_tool([*command, "snapshot", ".", "--at", at, "--no-end", "--output", "../shots"], video_dir, 180)


def main():
    parser = argparse.ArgumentParser(description="將台詞與時間檔寫成 HyperFrames 字卡並擷取截圖")
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--style", choices=("formal", "meme"), required=True)
    args = parser.parse_args()
    job_dir = args.job_dir.resolve()
    log_path = job_dir / "logs" / "cards.log"
    if not job_dir.is_dir():
        print(f"cards：工作資料夾不存在：{job_dir}", file=sys.stderr)
        return 1
    try:
        log_path.parent.mkdir(exist_ok=True)
        logging.basicConfig(filename=log_path, encoding="utf-8", filemode="w", level=logging.INFO)
        style_dir = job_dir / args.style
        cards = read_script(style_dir / "script.json", args.style)
        voice_path = style_dir / "voice.wav"
        voice = voice_path if voice_path.is_file() else None
        if voice is None:
            LOG.info("沒有 voice.wav，使用每張 %s 秒的無語音版", SILENT_CARD_SECONDS)
        intervals = card_intervals(style_dir, cards, voice is not None)
        video_dir = style_dir / "video"
        shots_dir = style_dir / "shots"
        write_video(video_dir, voice, args.style, cards, intervals)
        capture(video_dir, shots_dir, intervals)
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        print(f"cards：{exc}", file=sys.stderr)
        return 1
    print(f"字卡：{video_dir / 'index.html'}\n截圖：{shots_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
