#!/usr/bin/env python3
"""
keyword_icon.py : キーワード別Podcastフィード用のアイコン(1400x1400 PNG)を作る。

キーワードを大きく描き、左上に電波マークを添えるデザイン(文字が主役)。
背景色はキーワードの文字列から決まるので、同じキーワードは毎回同じ色になる。
make_podcast.py から呼ばれる。単体でも試せる:

  ./keyword_icon.py 伊集院光 /tmp/test.png

必要: Pillow(pip install pillow)と日本語フォント(sudo apt install fonts-noto-cjk)。
フォントは fmrec.conf の PODCAST_ICON_FONT でも指定できる(.ttf/.otf/.ttc)。
"""

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

# 背景グラデーション(上, 下)。白文字が読める濃さの色だけを並べる
PALETTE = [
    ("#2b4c7e", "#14233d"),  # 紺
    ("#7a2e3a", "#3d141b"),  # 臙脂
    ("#2e6b4f", "#123324"),  # 緑
    ("#6b4a8a", "#2e1d40"),  # 紫
    ("#9a5b1e", "#4a2a0b"),  # 茶
    ("#2f6f78", "#11343a"),  # 青緑
    ("#5a5f2a", "#2a2d10"),  # オリーブ
    ("#8a3a6b", "#40162f"),  # 赤紫
]
ACCENT = "#ffd166"
SIZE = 1400

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKjp-Bold.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/ipaexfont-gothic/ipaexg.ttf",
    "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
]


def find_font(preferred=""):
    """日本語の太字フォントのパスを返す。見つからなければ ""。"""
    if preferred and Path(preferred).is_file():
        return preferred
    for p in FONT_CANDIDATES:
        if Path(p).is_file():
            return p
    if shutil.which("fc-match"):
        try:
            out = subprocess.run(
                ["fc-match", "-f", "%{file}", ":lang=ja:weight=bold"],
                capture_output=True, text=True, timeout=10).stdout.strip()
            if out and Path(out).is_file():
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def _colors(kw):
    h = int(hashlib.sha1(kw.encode("utf-8")).hexdigest(), 16)
    return PALETTE[h % len(PALETTE)]


def _hex(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


class _Fonts:
    """.ttc の中から日本語(JP)の書体を選んでサイズ違いを返す"""

    def __init__(self, path):
        from PIL import ImageFont
        self.ImageFont = ImageFont
        self.path = path
        self.index = 0
        if path.lower().endswith(".ttc"):
            for i in range(12):
                try:
                    name = ImageFont.truetype(path, 20, index=i).getname()[0]
                except (OSError, IOError):
                    break
                if "JP" in name:
                    self.index = i
                    break

    def get(self, size):
        return self.ImageFont.truetype(self.path, size, index=self.index)


def _bbox(draw, text, font):
    """文字列の描画範囲 (left, top, right, bottom)。
    Pillow 8 以降は textbbox、古い Pillow(Ubuntu 20.04 は 7.0)は getsize/getoffset"""
    if hasattr(draw, "textbbox"):
        return draw.textbbox((0, 0), text, font=font)
    w, h = font.getsize(text)
    ox, oy = font.getoffset(text)
    return (ox, oy, w, h)


def _text(draw, xy, text, font, fill, align="center"):
    """xy を基準に文字を置く。align="center" は中心、"right" は右端を xy に合わせる
    (縦はどちらも中心)。古い Pillow には anchor 引数が無いので自前で位置を計算"""
    l, t, r, b = _bbox(draw, text, font)
    x, y = xy
    x -= r if align == "right" else (l + r) / 2
    y -= (t + b) / 2
    draw.text((x, y), text, font=font, fill=fill)


def _kind(c):
    o = ord(c)
    if 0x30A0 <= o <= 0x30FF:
        return "K"   # カタカナ
    if 0x3040 <= o <= 0x309F:
        return "H"   # ひらがな
    if 0x4E00 <= o <= 0x9FFF:
        return "C"   # 漢字
    return "A"       # 英数など


def _fit(draw, fonts, text, w, h, max_size, one_line_min):
    """1行で max_size〜one_line_min に収まればそのまま。小さくなりすぎるなら
    自然な切れ目(空白・「の」の後・文字種の変わり目)で2行に割る。
    切れ目が無ければ1行のまま縮める。戻り値: (行のリスト, フォント)"""
    def width(t, f):
        b = _bbox(draw, t, f)
        return b[2] - b[0]

    for s in range(max_size, one_line_min - 1, -4):
        f = fonts.get(s)
        if width(text, f) <= w and s <= h:
            return [text], f
    n = len(text)
    cands = [i for i in range(1, n)
             if text[i - 1] in " 　の・" or
             (_kind(text[i - 1]) != _kind(text[i]) and _kind(text[i]) != "H")]
    cands = [i for i in cands if 0.25 <= i / n <= 0.75]
    if cands:
        mid = min(cands, key=lambda i: abs(i - n / 2))
        lines = [text[:mid].strip(), text[mid:].strip()]
        for s in range(max_size, 40, -4):
            f = fonts.get(s)
            if all(width(l, f) <= w for l in lines) and s * 2.3 <= h:
                return lines, f
    for s in range(max_size, 30, -4):
        f = fonts.get(s)
        if width(text, f) <= w:
            return [text], f
    return [text], fonts.get(30)


def make_keyword_icon(kw, out_path, font_path=""):
    """キーワード kw のアイコンを out_path に書く。成功で True。
    Pillow や日本語フォントが無ければ False(呼び出し側は統合アイコンで代用)"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False
    fpath = find_font(font_path)
    if not fpath:
        return False
    fonts = _Fonts(fpath)
    bg1, bg2 = (_hex(c) for c in _colors(kw))

    im = Image.new("RGB", (SIZE, SIZE), bg2)
    d = ImageDraw.Draw(im)
    for y in range(SIZE):          # 縦グラデーション
        t = y / (SIZE - 1)
        d.line([(0, y), (SIZE, y)],
               fill=tuple(int(a * (1 - t) + b * t) for a, b in zip(bg1, bg2)))

    # 左上の電波マーク
    cx, cy = 150, 260
    for r in (90, 160, 230):
        d.arc([cx - r, cy - r, cx + r, cy + r], -60, 60, fill=ACCENT, width=22)
    d.ellipse([cx - 20, cy - 20, cx + 20, cy + 20], fill=ACCENT)
    _text(d, (1250, 260), "KEYWORD", fonts.get(70), (255, 255, 255),
          align="right")

    # キーワード本体
    lines, f = _fit(d, fonts, kw, 1180, 700, 330, 230)
    lh = f.size * 1.18
    y = 760 - lh * len(lines) / 2
    for line in lines:
        _text(d, (700, y + lh / 2), line, f, (255, 255, 255))
        y += lh

    # 下の線と署名
    d.line([(110, 1180), (1290, 1180)], fill=ACCENT, width=10)
    _text(d, (700, 1265), "fmrec", fonts.get(70), (235, 235, 235))

    out_path = Path(out_path)
    tmp = out_path.with_name(out_path.name + ".tmp.png")
    im.save(tmp, "PNG", optimize=True)
    tmp.replace(out_path)
    return True


def main():
    if len(sys.argv) < 3:
        sys.exit(f"使い方: {sys.argv[0]} キーワード 出力.png [フォント]")
    font = sys.argv[3] if len(sys.argv) > 3 else ""
    if not make_keyword_icon(sys.argv[1], sys.argv[2], font):
        sys.exit("作成できませんでした: Pillow(pip install pillow)と日本語フォント"
                 "(sudo apt install fonts-noto-cjk)を確認してください")
    print(f"作成: {sys.argv[2]}")


if __name__ == "__main__":
    main()
