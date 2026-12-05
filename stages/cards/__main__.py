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
from time import perf_counter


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
TEXT_SPACE = {
    "title": (800, 144),
    "description": (800, 132),
    "quote": (790, 390),
    "source": (790, 80),
    "caption": (810, 270),
}
MIN_ELIGIBILITY_SIZE = 32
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


def fitted_size(text, preferred, role):
    width, height = TEXT_SPACE[role]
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


JUSTIFY_FROM = 45  # 原文框 45 字以上才左右對齊（三行以上的段落）
CAPTION_CHUNK = 28  # 字幕一次最多顯示的字數（約兩行），整句照念、分段顯示
BREAK_AFTER = "，。；：、！？,;:!?"


def char_weight(char):
    """估計念這個字要多久：數字會被念成好幾個國字，標點幾乎不佔時間。"""
    if char.isdigit():
        return 1.6
    if char.isspace() or unicodedata.category(char).startswith("P"):
        return 0.3
    return 1.0


def bad_cut(text, cut):
    """不要在數字、日期、括號中間切開。"""
    before, after = text[cut - 1], text[cut]
    return before.isdigit() or after.isdigit() or after in "年月日時分)）%％" or before in "(（"


def display_text(text):
    """字幕只在畫面上拿掉項目符號（○）和句首編號（3.），台詞檔的原文不動。"""
    text = re.sub(r"[○●◎•◆◇■□▪・※]\s*", "", text)
    return re.sub(r"(^|[，。：；、,:;])\s*\d{1,2}[.、)）](?!\d)\s*", r"\1", text)


TIME_COLON = "\ue000"  # 0:00、23:59 的冒號不當斷句點，分段後再換回來


def caption_chunks(text, limit=CAPTION_CHUNK):
    chunks = _caption_chunks(re.sub(r"(?<=[0-9０-９])[:：](?=[0-9０-９])", TIME_COLON, display_text(text)), limit)
    return [c.replace(TIME_COLON, ":").strip() for c in chunks]


def _caption_chunks(text, limit):
    parts = [p for p in re.findall(rf"[^{BREAK_AFTER}]*[{BREAK_AFTER}]?", text) if p]
    chunks, current = [], ""
    for part in parts:
        while len(part) > limit:
            pieces = -(-len(part) // limit)  # ceil
            target = -(-len(part) // pieces)
            # 先找目標附近的自然斷點：括號開頭前、空白後
            natural = [c for c in range(max(4, target - 7), min(limit, len(part) - 2, target + 7) + 1)
                       if part[c] in "（(「『【" or part[c - 1] == " "]
            cut = min(natural, key=lambda c: abs(c - target)) if natural else target
            while cut > limit // 2 and (bad_cut(part, cut) or part[cut - 1] in "（(「『【" or part[cut] in "）)」』】"):
                cut -= 1
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part[:cut])
            part = part[cut:]
        if current and len(current) + len(part) > limit:
            chunks.append(current)
            current = part
        else:
            current += part
    if current:
        chunks.append(current)
    return chunks


def timed_captions(lines, line_times, card_start, card_end):
    """回傳 [開始, 結束, 字幕片段]。有時間檔就照每句實際念的時間切，沒有就平均分配。"""
    def weight(text):
        return Decimal(str(sum(char_weight(c) for c in text) or 1))

    spans = []
    timed = bool(line_times) and all(line["id"] in line_times for line in lines)
    if timed:
        for line in lines:
            start, end = line_times[line["id"]]
            chunks = caption_chunks(line["text"])
            total = sum(weight(c) for c in chunks)
            at = start
            for chunk in chunks:
                length = (end - start) * weight(chunk) / total
                spans.append([at, at + length, chunk])
                at += length
    else:
        chunks = [c for line in lines for c in caption_chunks(line["text"])]
        total = sum(weight(c) for c in chunks) or 1
        at = Decimal(card_start)
        for chunk in chunks:
            length = (Decimal(card_end) - Decimal(card_start)) * weight(chunk) / total
            spans.append([at, at + length, chunk])
            at += length
    if not spans:
        return []
    # 沒有空檔、不重疊：第一段從字卡開始，每段顯示到下一段開始，最後一段到字卡結束
    spans[0][0] = card_start
    for index in range(len(spans) - 1):
        spans[index][1] = spans[index + 1][0]
    spans[-1][1] = card_end
    return spans


def caption_clips(card, interval, sizes, line_times):
    start, duration = interval
    spans = timed_captions(card["lines"], line_times, start, start + duration)
    if not spans:
        return ""
    size = min(fitted_size(chunk, sizes["caption"], "caption") for _, _, chunk in spans)
    return "\n".join(
        f'<p class="clip caption caption-chunk" data-start="{begin:f}" data-duration="{end - begin:f}" '
        f'data-track-index="2" style="font-size:{size}px">{html.escape(chunk.strip())}</p>'
        for begin, end, chunk in spans if end > begin
    )


def card_html(card, number, interval, sizes, images):
    start, duration = interval
    heading = tag("h1", card["heading"], size=fitted_size(card["heading"], sizes["title"], "title"))
    description = tag(
        "p", card["caption"], css_class="description",
        size=fitted_size(card["caption"], sizes["description"], "description"),
    )
    # 第 2、3 張放截止日與資格原文；第 4 張（結尾）有聯絡窗口時也用原文框顯示
    quote = card.get("quote") if number in (2, 3, 4) else ""
    if quote:  # 行首的項目符號或編號（○、1.）只在畫面上拿掉，原文其他字不動
        quote = re.sub(r"^\s*(?:[○●◎•◆◇■□▪・※]|\d{1,2}[.、)）])\s*", "", quote)
    page = card.get("page_label") if number in (2, 3, 4) else ""
    caption = "\n".join(line["text"] for line in card["lines"])
    quote_size = fitted_size(quote or "", sizes["quote"], "quote")
    if quote and number == 3 and quote_size < min(MIN_ELIGIBILITY_SIZE, sizes["quote"]):
        quote = source_notice(page)
        quote_size = fitted_size(quote, sizes["quote"], "quote")
    justify = " justify" if len(quote or "") >= JUSTIFY_FROM else ""
    quotation = tag("blockquote", quote, css_class="quote" + justify, size=quote_size)
    quotation = re.sub(
        r"(?<![0-9０-９])(?:[0-9０-９]{1,4}\s*年\s*)?[0-9０-９]{1,2}\s*月\s*[0-9０-９]{1,2}\s*日"
        r"|[（(](?:星期[一二三四五六日天]|含)[）)]|(?<![0-9０-９])[0-9０-９]{1,4}[％%]"
        r"|(?<![0-9０-９])[0-9]{2,4}/[0-9]{1,2}(?:/[0-9]{1,2})?"
        r"|(?<![0-9０-９])[0-9]{1,2}:[0-9]{2}|[（(][一二三四五六日天][）)]",
        r'<span class="keep-together">\g<0></span>',
        quotation,
    )
    source_size = fitted_size(page or "", max(1, round(sizes["description"] * 0.84)), "source")
    source = tag("p", page, css_class="source", size=source_size)
    quote_panel = f'<div class="quote-panel">{quotation}{source}</div>' if quote else ""
    # 字幕改由 caption_clips 分段顯示；這裡只留位置，讓版面高度不變
    subtitles = '<div class="caption-space" aria-hidden="true"></div>' if caption else ""
    card_kind = ("opening", "deadline", "eligibility", "closing")[number - 1]
    return (
        f'<section class="clip card" id="card-{number}" data-card-kind="{card_kind}" data-start="{start:f}" '
        f'data-duration="{duration:f}" data-track-index="0">\n'
        f'  {images}<div class="scene-content"><div class="main-content">\n'
        f'    {heading}{description}{quote_panel}\n'
        f'  </div>{subtitles}</div>\n'
        '</section>'
    )


def luminance(color):
    channels = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def heading_color(colors):
    foregrounds = (colors["text"], colors["quote_background"])
    accent = luminance(colors["accent"])

    def contrast(color):
        low, high = sorted((luminance(color), accent))
        return (high + 0.05) / (low + 0.05)

    return max(foregrounds, key=contrast)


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
    properties.append(f"--heading-text: {heading_color(colors)};")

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

    line_times = {}
    timings_path = video_dir.parent / "timings.json"
    if voice and timings_path.is_file():
        _, line_times = read_timings(timings_path, cards)

    sections = []
    captions = []
    for number, (card, interval) in enumerate(zip(cards, intervals), 1):
        card_id = card["id"]
        background_key = card.get("image")
        if background_key is not None and not isinstance(background_key, str):
            raise ValueError(f"script.json.cards[{number - 1}].image 必須是字串或空值")
        background_keys = (background_key, card_id) if background_key and background_key != card_id else (card_id,)
        # 角色先找「公告類型_字卡」（例如 scholarship_opening），找不到再用字卡 id
        character_keys = (f"{background_key}_{card_id}", card_id) if background_key else (card_id,)
        images = copy_image(
            style, current_images["images"], formal_images["images"], "images", background_keys, number, assets_dir,
        )
        images += copy_image(
            style, current_images["character"], formal_images["character"], "character", character_keys, number, assets_dir,
        )
        sections.append(card_html(card, number, interval, sizes, images))
        captions.append(caption_clips(card, interval, sizes, line_times))
    sections.extend(c for c in captions if c)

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
    lint_started = perf_counter()
    run_tool([*command, "lint", "."], video_dir, 120)
    lint_seconds = perf_counter() - lint_started
    at = ",".join(f"{start + hold / 2:f}" for start, hold in intervals)
    shots_dir.mkdir(exist_ok=True)
    snapshot_started = perf_counter()
    run_tool([*command, "snapshot", ".", "--at", at, "--no-end", "--output", "../shots"], video_dir, 180)
    return lint_seconds, perf_counter() - snapshot_started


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
    started = perf_counter()
    try:
        log_path.parent.mkdir(exist_ok=True)
        logging.basicConfig(filename=log_path, encoding="utf-8", filemode="w", level=logging.INFO)
        style_dir = job_dir / args.style
        stats_path = style_dir / "cards_stats.json"
        stats_path.unlink(missing_ok=True)
        cards = read_script(style_dir / "script.json", args.style)
        voice_path = style_dir / "voice.wav"
        voice = voice_path if voice_path.is_file() else None
        if voice is None:
            LOG.info("沒有 voice.wav，使用每張 %s 秒的無語音版", SILENT_CARD_SECONDS)
        intervals = card_intervals(style_dir, cards, voice is not None)
        video_dir = style_dir / "video"
        shots_dir = style_dir / "shots"
        html_started = perf_counter()
        write_video(video_dir, voice, args.style, cards, intervals)
        html_seconds = perf_counter() - html_started
        lint_seconds, snapshot_seconds = capture(video_dir, shots_dir, intervals)
        stats = {
            "seconds": round(perf_counter() - started, 3),
            "html_seconds": round(html_seconds, 3),
            "lint_seconds": round(lint_seconds, 3),
            "snapshot_seconds": round(snapshot_seconds, 3),
        }
        stats_path.write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        print(f"cards：{exc}", file=sys.stderr)
        return 1
    print(f"字卡：{video_dir / 'index.html'}\n截圖：{shots_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
