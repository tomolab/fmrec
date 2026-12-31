#!/usr/bin/env python3
"""
make_icons.py : Podcast用のカバーアート(ラジオアイコン)を生成する。
FM用・radiko用・統合用の3種類を、オリジナルのSVGから1400x1400のPNGで出力。
著作権フリー(このスクリプトが生成するオリジナル図形)。

使い方: ./make_icons.py [出力先ディレクトリ]
  省略時はカレントディレクトリに podcast_fm.png / podcast_radiko.png /
  podcast.png を生成する。
"""

import sys
from pathlib import Path

try:
    import cairosvg
except ImportError:
    sys.exit("cairosvg が必要です: pip install cairosvg --break-system-packages")


def radio_svg(bg1, bg2, dark, accent, label="", y_offset=0, scale=1):
    """fmrec のロゴ(ラジオ。スピーカーが赤い録音の丸になっている)のSVGを返す。
    bg1/bg2: 背景の左上と右下の色、dark: スピーカーと目盛りの濃い色、
    accent: アンテナの先とつまみの色、label: 下部の文字(空なら出さない)。
    y_offset / scale: ラジオの縦の移動量(負で上へ)と大きさ。文字や局ロゴが
    下に入るときに使う"""
    text = (f'<text x="256" y="462" font-family="Arial, sans-serif" '
            f'font-size="68" font-weight="bold" fill="#ffffff" '
            f'text-anchor="middle">{label}</text>' if label else "")
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1400" height="1400" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="{bg1}"/>
      <stop offset="1" stop-color="{bg2}"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" fill="url(#bg)"/>
  <g transform="translate({256 - 256 * scale:.1f},{256 - 256 * scale + y_offset:.1f}) scale({scale})">
  <!-- アンテナ -->
  <line x1="176" y1="180" x2="356" y2="88" stroke="#ffffff" stroke-width="20" stroke-linecap="round"/>
  <circle cx="356" cy="88" r="20" fill="{accent}"/>
  <!-- 本体 -->
  <rect x="76" y="172" width="360" height="250" rx="52" fill="#ffffff"/>
  <!-- スピーカー = 録音の丸 -->
  <circle cx="194" cy="297" r="78" fill="{dark}"/>
  <circle cx="194" cy="297" r="40" fill="#ff4d3d"/>
  <!-- 目盛りとつまみ -->
  <g stroke="{dark}" stroke-width="18" stroke-linecap="round">
    <line x1="312" y1="240" x2="388" y2="240"/>
    <line x1="312" y1="297" x2="388" y2="297"/>
    <line x1="312" y1="354" x2="388" y2="354"/>
  </g>
  <circle cx="378" cy="297" r="22" fill="{accent}" stroke="#ffffff" stroke-width="8"/>
  </g>
  {text}
</svg>'''


ICONS = {
    # ファイル名: (背景の左上, 背景の右下, 濃い色, 差し色, 文字, 縦の移動, 大きさ)
    "podcast.png": ("#7c4dff", "#3a1fa8", "#2a1670", "#ffb03a", "", 0, 1),   # 統合・アプリ
    "podcast_fm.png": ("#2f8bff", "#0f3f9e", "#0c2a66", "#ffb03a", "FM",
                       -46, .88),
    "podcast_radiko.png": ("#17b890", "#075e54", "#063f3a", "#ffb03a",
                           "radiko", -46, .88),
    # 局別フィード用の土台。fetch_logos.py が下部に局ロゴを合成する
    "podcast_base.png": ("#7c4dff", "#3a1fa8", "#2a1670", "#ffb03a", "",
                         -54, .88),
}


def main():
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, (bg1, bg2, dark, accent, label, y_off, size) in ICONS.items():
        svg = radio_svg(bg1, bg2, dark, accent, label, y_off, size)
        png_path = out_dir / fname
        cairosvg.svg2png(bytestring=svg.encode("utf-8"),
                         write_to=str(png_path),
                         output_width=1400, output_height=1400)
        print(f"生成: {png_path}")


if __name__ == "__main__":
    main()
