"""以台詞與語音辨識文字核對重點，不讀取音檔。"""

from collections import Counter, defaultdict
import math
import re
import unicodedata


DIGITS = dict(zip("零〇一二兩两三四五六七八九", (0, 0, 1, 2, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
UNITS = {"十": 10, "百": 100, "千": 1000}
NUMBER = r"[0-9零〇一二兩两三四五六七八九十百千萬万]+"
CLOCK = re.compile(
    rf"(?<![0-9])(?:(上午|下午|早上|晚上|凌晨|中午)\s*)?"
    rf"({NUMBER})\s*(?::\s*([0-9]{{1,2}})(?![0-9])"
    rf"|[點点時时](?:\s*({NUMBER})\s*分|(半)|(?!(?:[0-9]|[零〇一二三四五六七八九十]))))"
)
QUANTITY = re.compile(rf"({NUMBER})(?=\s*(?:年|月|日|號|号|元|塊|块|樓|楼|名|人|份|件|個|个|分|秒|點|点))")


def number_value(value: str) -> int:
    if all(char not in UNITS and char not in "萬万" for char in value):
        return int("".join(str(DIGITS[char]) if char in DIGITS else char for char in value))
    total = section = digit = 0
    for char in value:
        if char in UNITS:
            section += (digit or 1) * UNITS[char]
            digit = 0
        elif char in "萬万":
            total += (section + digit or 1) * 10_000
            section = digit = 0
        else:
            digit = DIGITS[char] if char in DIGITS else int(char)
    return total + section + digit


def normalize_speech(text: str) -> str:
    """統一中文日期、整數與時刻的常見寫法，保留數字差異。"""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"日\s*\(([一二三四五六日天])\)", r"日星期\1", text)
    text = re.sub(r"(?:星期|週|周)([一二三四五六日天])",
                  lambda match: f"星期{DIGITS.get(match[1], 7)} ", text)

    def clock(match: re.Match) -> str:
        period, hour_text, colon_minute, spoken_minute, half = match.groups()
        hour = number_value(hour_text)
        minute = number_value(colon_minute or spoken_minute or ("30" if half else "0"))
        if hour > 23 or minute > 59 or (period and not 1 <= hour <= 12):
            return match[0]
        if period in ("下午", "晚上", "中午"):
            hour = hour % 12 + 12
        elif period and hour == 12:
            hour = 0
        return f"{hour}點{minute}分"

    text = CLOCK.sub(clock, text)
    text = QUANTITY.sub(lambda match: str(number_value(match[1])), text)
    text = re.sub(r"(?<=[0-9])\s*[-–—~]\s*(?=[0-9])", "至", text)
    text = re.sub(r"(?<=分)\s*[-–—~]\s*(?=[0-9]+點)", "至", text)
    # 小數點和負號是數值的一部分，其他標點不參與比對。
    text = re.sub(r"(?<=\d)\.(?=\d)", "小數點", text)
    text = re.sub(r"(?<!\d)[-−](?=\d)", "負", text)
    return "".join(char for char in text if not char.isspace() and
                   not unicodedata.category(char).startswith("P"))


def character_scores(reference: str, candidate: str) -> tuple[float, float]:
    """回傳字元 BLEU（最多四階、無平滑）及 ROUGE-L F1。"""
    if not reference or not candidate:
        return 0.0, 0.0
    if reference == candidate:
        return 1.0, 1.0
    precisions = []
    for order in range(1, min(4, len(candidate)) + 1):
        ref = Counter(reference[index:index + order] for index in range(len(reference) - order + 1))
        hyp = Counter(candidate[index:index + order] for index in range(len(candidate) - order + 1))
        precisions.append(sum((ref & hyp).values()) / hyp.total())
    brevity = math.exp(min(0.0, 1 - len(reference) / len(candidate)))
    bleu = (brevity * math.exp(sum(map(math.log, precisions)) / len(precisions))
            if all(precisions) else 0.0)

    if len(candidate) > len(reference):
        reference, candidate = candidate, reference
    previous = [0] * (len(candidate) + 1)
    for char in reference:
        current = [0]
        for index, other in enumerate(candidate, 1):
            current.append(previous[index - 1] + 1 if char == other else max(previous[index], current[-1]))
        previous = current
    return bleu, 2 * previous[-1] / (len(reference) + len(candidate))


def transcript_text(transcript: dict | None) -> str:
    if transcript is None:
        return ""
    if not isinstance(transcript, dict):
        raise ValueError("transcript.json 最外層必須是物件。")
    if not {"text", "normalized"} & transcript.keys():
        raise ValueError("transcript.json 缺少 text 或 normalized。")
    for field in ("text", "normalized"):
        if field in transcript and not isinstance(transcript[field], str):
            raise ValueError(f"transcript.json 的 {field} 必須是文字。")
    return normalize_speech(transcript.get("text", transcript.get("normalized", "")))


def check_speech(facts: dict, script: dict | None, transcript: dict | None) -> dict:
    result = {"status": "未比對", "bleu": None, "rouge_l": None, "items": {},
              "reason": "尚未提供 transcript.json。", "simulated": False}
    if transcript is None:
        return result
    heard = transcript_text(transcript)
    result["simulated"] = transcript.get("simulated") is True
    if not heard:
        return dict(result, reason="語音辨識稿沒有可比對的文字。")
    if script is None:
        return dict(result, reason="尚未提供 script.json。")

    by_id = {fact["id"]: fact for fact in facts["facts"]}
    referenced_ids = dict.fromkeys(fact_id for card in script["cards"] for fact_id in card["fact_ids"])
    line_groups = defaultdict(list)
    all_spoken = []
    for card in script["cards"]:
        fact_ids = tuple(dict.fromkeys(card["fact_ids"]))
        for line in card["lines"]:
            spoken = line.get("spoken")
            if not isinstance(spoken, str):
                return dict(result, reason=f"台詞 {line['id']} 缺少可比對的 spoken 文字。")
            spoken = normalize_speech(spoken)
            if not spoken:
                continue
            all_spoken.append(spoken)
            template = line.get("template", "")
            tokens = set(re.findall(r"\{([^{}]+)\}", template)) if isinstance(template, str) else set()
            displayed = "".join(line["text"].split())
            linked_ids = [fact_id for fact_id in fact_ids if fact_id in tokens or
                          (quote := "".join(by_id[fact_id]["text"].split())) and quote in displayed]
            for fact_id in linked_ids:
                line_groups[fact_id].append((spoken, len(linked_ids) == 1))

    if not all_spoken:
        return dict(result, reason="沒有可比對的台詞 spoken 文字。")
    bleu, rouge_l = character_scores("".join(all_spoken), heard)
    for fact_id in referenced_ids:
        groups = line_groups[fact_id]
        matched = []
        for spoken, is_dedicated in groups:
            # 明確保留數值邊界，例如 300 元不應在 1300 元中命中。
            left = r"(?<![0-9負])(?<!小數點)" if spoken[0].isascii() and spoken[0].isdigit() else ""
            right = r"(?![0-9])" if spoken[-1].isascii() and spoken[-1].isdigit() else ""
            matched.append((re.search(left + re.escape(spoken) + right, heard) is not None, is_dedicated))
        if not matched:
            in_speech = None
        elif all(found for found, _ in matched):
            in_speech = True
        elif any(dedicated and not found for found, dedicated in matched):
            in_speech = False
        else:
            in_speech = None  # 共用台詞不相符時，無法定位到單一重點。
        result["items"][fact_id] = in_speech
    return dict(result, status="已比對", bleu=bleu, rouge_l=rouge_l,
                reason="比較台詞 spoken 與語音辨識稿的文字。")
