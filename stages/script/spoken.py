"""Turn display text into what the voice model should read (AGENTS.md 第 9 節「語音與文字」).

Both voice models read Arabic digits badly, so dates, times, money, percentages and plain numbers
are converted to Chinese readings here, and brackets are removed (their content is kept).
"""
import re
import unicodedata

DIGITS = "零一二三四五六七八九"
WEEKDAYS = "一二三四五六日天"


def _section(n):
    """0 < n < 10000."""
    out, zero = "", False
    for value, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        d = n // value % 10
        if d == 0:
            zero = zero or bool(out)
        else:
            if zero:
                out += "零"
                zero = False
            out += DIGITS[d] + unit
    return out


def zh_number(n):
    """Integer to Chinese reading: 12 -> 十二, 115 -> 一百一十五, 10000 -> 一萬, 10010 -> 一萬零一十."""
    if n == 0:
        return "零"
    groups = []
    while n:
        groups.append(n % 10000)
        n //= 10000
    out, need_zero = "", False
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if g == 0:
            need_zero = bool(out)
            continue
        if out and (g < 1000 or need_zero):
            out += "零"
        out += _section(g) + ("", "萬", "億", "兆")[idx]
        need_zero = False
    return out[1:] if out.startswith("一十") else out


def _digits(s):
    return "".join(DIGITS[int(c)] for c in s)


def _num(s):
    s = s.replace(",", "")
    if len(s) > 1 and s.startswith("0"):  # codes such as 090A are read digit by digit
        return _digits(s)
    return zh_number(int(s))


def _int(s):  # parts of dates and times: 02 is read 二, not 零二
    return zh_number(int(s))


def _date(y, m, d):
    return f"{_int(y)}年{_int(m)}月{_int(d)}日"


def _time(h, mi):
    return f"{_int(h)}點" + ("" if int(mi) == 0 else f"{_int(mi)}分")


def to_spoken(text):
    s = unicodedata.normalize("NFKC", text)
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[○●◎•◆◇■□▪・※]", "", s)  # 項目符號不念
    s = re.sub(r"(^|[，。：；、,:;])\d{1,2}[.、)）](?!\d)", r"\1", s)  # 句首編號（3.）不念
    # weekday in brackets right after a date: 115/12/11(五) -> ...星期五
    s = re.sub(rf"(?<=[\d日])\(([{WEEKDAYS}])\)", lambda m: "星期" + m.group(1), s)
    s = re.sub(r"(\d{2,4})/(\d{1,2})/(\d{1,2})日?", lambda m: _date(*m.groups()), s)
    s = re.sub(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])日?", lambda m: f"{_int(m.group(1))}月{_int(m.group(2))}日", s)
    s = re.sub(r"(?<=\d)[-~～](?=\d{1,2}月)", "到", s)  # 1-6月 -> 一到六月
    s = re.sub(r"(\d{1,2}):(\d{2})", lambda m: _time(*m.groups()), s)
    s = re.sub(r"(\d[\d,]*(?:\.\d+)?)%", lambda m: "百分之" + _decimal(m.group(1)), s)
    s = re.sub(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+", lambda m: _decimal(m.group(0)), s)
    s = s.replace("~", "到").replace("/", "、")
    s = re.sub(r"[()\[\]{}（）【】「」『』〔〕《》<>]", "", s)
    # 星期幾後面直接接時間時補逗號：「星期三十七點」會被聽成「星期三十七」或「三十七點」
    s = re.sub(rf"(星期[{WEEKDAYS}])(?=[零一二兩三四五六七八九十]|上午|下午|中午|晚上|早上|凌晨)", r"\1，", s)
    s = s.translate(str.maketrans({",": "，", ";": "；", ":": "：", "!": "！", "?": "？"}))
    s = re.sub(r"([，。、；：！？])\1+", r"\1", s)
    return s


def _decimal(s):
    s = s.replace(",", "")
    if "." in s:
        whole, frac = s.split(".", 1)
        return _num(whole) + "點" + _digits(frac)
    return _num(s)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    for t in sys.argv[1:] or ["即日起至115年12月11日(星期五)止受理收件", "115/11/2 (一) 0:00 至 115/12/11 (五) 23:59。",
                              "A類組每生每月新臺幣8,000元;B類組每生每月新臺幣10,000元。", "班排名前30％（含）以內，操行成績達80分",
                              "「090A 畢業離校手續單」", "英檢、深耕登記截止日 116/02/12，最遲於 2/19 完成。", "10:00 至 16:00"]:
        print(t, "->", to_spoken(t))
