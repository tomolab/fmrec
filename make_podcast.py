#!/usr/bin/env python3
"""
make_podcast.py
録音済みの m4a をスキャンして Podcast の RSS フィード(feed.xml)を生成する。
録音完了後やcronで定期実行する。生成したfeed.xmlと録音ファイルを
Webサーバー(またはTailscale経由)で配信し、スマホのPodcastアプリで購読する。

設定は fmrec.conf から読み込む:
  OUTPUT_DIR       : 録音ファイルの場所(= 配信ディレクトリ)
  PODCAST_BASE_URL : 配信URLのベース (例: http://raspberrypi.local:8080)
  PODCAST_TITLE    : フィードのタイトル(任意)

局ごとに分けたい場合は PODCAST_SPLIT_BY_STATION="yes" で
局名ごとの feed_<局名>.xml も生成する。
"""

import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

BASE_DIR = Path(__file__).resolve().parent
CONF_PATH = Path(os.environ.get("FMREC_CONF", BASE_DIR / "fmrec.conf"))
# メタデータ読み取りにffprobeを使う
import subprocess
import json


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def load_conf(path):
    if not path.exists():
        die(f"設定ファイルがありません: {path}")
    conf = {}
    pat = re.compile(
        r'^([A-Z_][A-Z0-9_]*)=(?:"([^"]*)"|(\S*))\s*(?:#.*)?$')
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = pat.match(line)
        if m:
            conf[m.group(1)] = m.group(2) if m.group(2) is not None \
                else m.group(3)
    return conf


def ffprobe_meta(path):
    """m4aから長さ・タイトル・アーティスト・アルバムを取得"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", str(path)],
            capture_output=True, timeout=30,
        ).stdout
        data = json.loads(out)
        fmt = data.get("format", {})
        tags = fmt.get("tags", {})
        # タグはキーの大小が環境で異なるので正規化
        tags = {k.lower(): v for k, v in tags.items()}
        return {
            "duration": float(fmt.get("duration", 0) or 0),
            "title": tags.get("title", ""),
            "artist": tags.get("artist", ""),
            "album": tags.get("album", ""),
            "comment": tags.get("comment", ""),
        }
    except Exception:
        return {"duration": 0, "title": "", "artist": "", "album": "",
                "comment": ""}


def fmt_duration(sec):
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def build_feed(title, base_url, items, image_url=""):
    """items: list of dict(title, url, guid, pubdate, length, duration,
       author, album, desc)
       image_url: カバーアート(Podcastアイコン)のURL。空なら省略。"""
    now = format_datetime(datetime.now(timezone.utc))
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" '
        'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">',
        '<channel>',
        f'<title>{escape(title)}</title>',
        f'<link>{escape(base_url)}</link>',
        '<description>FM/radiko 録音アーカイブ</description>',
        '<language>ja</language>',
        f'<lastBuildDate>{now}</lastBuildDate>',
        '<itunes:explicit>false</itunes:explicit>',
    ]
    # カバーアート(アプリの番組一覧・再生画面に表示される)
    if image_url:
        parts += [
            f'<itunes:image href="{escape(image_url)}"/>',
            '<image>',
            f'<url>{escape(image_url)}</url>',
            f'<title>{escape(title)}</title>',
            f'<link>{escape(base_url)}</link>',
            '</image>',
        ]
    for it in items:
        parts += [
            '<item>',
            f'<title>{escape(it["title"])}</title>',
            f'<itunes:author>{escape(it["author"])}</itunes:author>',
            f'<itunes:subtitle>{escape(it["album"])}</itunes:subtitle>',
            # 改行を <br> に変換して HTML として入れる(CDATA)。生の改行は
            # 多くの Podcast アプリで無視され1行につながってしまうため。
            # 連結録音では各パートの説明が並ぶので、行が分かれると読みやすい
            f'<description><![CDATA[{escape(it["desc"]).replace(chr(10), "<br><br>")}]]></description>',
        ]
        if it.get("art"):
            # エピソード個別アートワーク(番組画像)。iOS純正Podcast等は
            # m4a埋め込みでなくこのタグを表示に使う
            parts.append(f'<itunes:image href="{escape(it["art"])}"/>')
        parts += [
            f'<enclosure url="{escape(it["url"])}" '
            f'length="{it["length"]}" type="audio/mp4"/>',
            f'<guid isPermaLink="false">{escape(it["guid"])}</guid>',
            f'<pubDate>{it["pubdate"]}</pubDate>',
            f'<itunes:duration>{fmt_duration(it["duration"])}'
            '</itunes:duration>',
            '</item>',
        ]
    parts += ['</channel>', '</rss>']
    return "\n".join(parts)


def parse_air_datetime(name):
    """ファイル名から放送日時(datetime)を抽出する。
    「...2026年08月28日(金)19時17分...」「...2026年08月28日17時00分...」
    のような表記に対応。曜日カッコの有無は問わない。
    抽出できない場合は None を返す(呼び出し側でmtimeにフォールバック)。"""
    m = re.search(
        r"(\d{4})年(\d{2})月(\d{2})日(?:\([^)]*\))?(\d{2})時(\d{2})分", name)
    if not m:
        # 時分が無い場合は日付だけでも拾う
        m2 = re.search(r"(\d{4})年(\d{2})月(\d{2})日", name)
        if not m2:
            return None
        y, mo, d = map(int, m2.groups())
        try:
            return datetime(y, mo, d)
        except ValueError:
            return None
    y, mo, d, h, mi = map(int, m.groups())
    try:
        return datetime(y, mo, d, h, mi)
    except ValueError:
        return None


def url_quote(name):
    from urllib.parse import quote
    return quote(name)


def parse_filename(name):
    """録音ファイル名から (録音方式, 番組キー) を推定する。
    ファイル名は「番組名_局名_(FM周波数MHz|radiko)_日時.m4a」形式。
    録音方式: 'fm' か 'radiko'。番組キー: FM/radikoで同じ値になるよう
    番組名と放送日時(日+時)だけで構成する(局名・方式・分を除去)。"""
    stem = name[:-4] if name.lower().endswith(".m4a") else name
    # 連番ガードの _2, _3 を除去(同名回避で付く末尾)
    stem = re.sub(r"_\d+$", "", stem)

    if "_radiko_" in stem:
        method = "radiko"
        prog = stem.split("_")[0]           # 番組名(先頭要素)
        rest = stem
    else:
        m = re.search(r"_FM[\d.]+MHz_", stem)
        if m:
            method = "fm"
            prog = stem.split("_")[0]
            rest = stem
        else:
            return ("other", stem)

    # 日時部分を抽出(YYYY年MM月DD日 ... HH時)。曜日カッコの有無は無視。
    dt = re.search(r"(\d{4}年\d{2}月\d{2}日).*?(\d{2}時)", rest)
    when = f"{dt.group(1)}{dt.group(2)}" if dt else ""
    # キー = 番組名 + 放送日+時(局名・方式・分・曜日を含めない)
    key = f"{prog}|{when}"
    return (method, key)


def program_stem(title):
    """番組名(またはファイル名の番組部分)から分割の可変部分を除いた幹。
    make_podcast側では簡易版。schedule_programs.pyの同名関数に準じる。"""
    import re as _re
    t = (title or "").strip()
    # schedule_programs.py の program_stem と同じ除去パターン。
    # ファイル名(空白が _ に置換済み)から呼ばれることもあるため、
    # 区切りは空白と _ の両方を許容する
    sp = r'[\s_]*'
    pats = [
        r'[（(]\s*(?:PART\s*)?\d+\s*[）)]\s*$',
        sp + r'(?:PART|Part|part)\s*\.?\s*\d+\s*$',
        sp + r'(?:HOUR|Hour|hour)\s*\.?\s*\d+\s*$',
        sp + r'[①-⑳]\s*$',
        sp + r'[０-９\d]{1,2}時(?:[０-９\d]{1,2}分)?' + sp + r'[～~].*$',  # 8時～9時
        sp + r'[０-９\d]{1,2}時台\s*$',                              # 1時台
        sp + r'[０-９\d]{1,2}時(?:[０-９\d]{1,2}分)?\s*$',           # 末尾 17時50
        sp + r'[（(].*?[）)]\s*$',                                    # 末尾括弧
        r'_\d+$',   # ファイル名末尾の連番/枝番(_1 _2)
        # 録音スクリプトがtitleメタデータに付ける放送日時
        # 「2026年09月01日(火)17時30分」(曜日あり/なし両対応)
        sp + r'\d{4}年\d{2}月\d{2}日.*$',   # 他パターンで一部削られた後でも残骸ごと除去
        # NHK系の表記: 「▽サブタイトル」以降、「(曜日)N時台(前半/後半)…」以降
        # (マイあさ！は「５時台ニュース・気象情報／…」のように時台の後に
        #  その日の内容が続くため、時台以降を丸ごと除去する)
        r'[\s_　]*▽.*$',
        r'[\s_　]*(?:[月火水木金土日]曜(?:日)?)?[\s_　]*[０-９\d]{1,2}時台.*$',
        sp + r'[月火水木金土日]曜(?:日)?' + sp + r'[０-９\d]{1,2}時台\s*$',
        sp + r'[月火水木金土日]曜(?:日)?\s*$',
    ]
    prev = None
    while prev != t:
        prev = t
        for pat in pats:
            t = _re.sub(pat, '', t).strip()
    return t.rstrip('　_').strip()


def prog_key(name):
    """ファイル名から番組の識別キー(幹)を返す。局名・方式・日時は除く。"""
    stem = name[:-4] if name.lower().endswith(".m4a") else name
    prog = stem.split("_")[0]
    return program_stem(prog)


def dedup_fm_priority(files_meta):
    """FM優先の重複排除。2段階で行う:
    (1) FM録音がカバーする時間帯に含まれる同一番組のradiko録音を除外
        (FM連結版1本 と radiko分割版3本 のような粒度差に対応)
    (2) 残ったFM/radikoで、番組名+開始時が一致するペアはFM優先
        (FMが途中切れなら尺の長いradikoを採用)
    files_meta: list of (Path, meta_dict)。返り値も同形式。
    parse_air_datetime と duration から各録音の [開始, 終了] を求める。"""
    def span(p, meta):
        air = parse_air_datetime(p.name)
        if air is None:
            return None
        dur = meta.get("duration", 0) or 0
        return (air, air + timedelta(seconds=dur))

    fm_list = []
    rk_list = []
    other = []
    for p, meta in files_meta:
        method, _ = parse_filename(p.name)
        if method == "fm":
            fm_list.append((p, meta))
        elif method == "radiko":
            rk_list.append((p, meta))
        else:
            other.append((p, meta))

    # (1) FMがカバーする時間帯内の同一番組radikoを除外
    fm_spans = []
    for p, meta in fm_list:
        s = span(p, meta)
        if s:
            fm_spans.append((prog_key(p.name), s[0], s[1]))

    kept_rk = []
    for p, meta in rk_list:
        s = span(p, meta)
        covered = False
        if s:
            rk_start, rk_end = s
            rkey = prog_key(p.name)
            margin = timedelta(minutes=5)
            for fkey, fstart, fend in fm_spans:
                # 同一番組(幹一致) かつ radikoの時間帯がFMに実際に含まれる。
                # FMが途中切れ(fendがradiko終了まで届かない)場合は除外せず、
                # 完全なradikoを残す。
                if fkey and rkey and fkey == rkey \
                        and fstart - margin <= rk_start \
                        and rk_end <= fend + margin:
                    covered = True
                    break
        if not covered:
            kept_rk.append((p, meta))

    # (2) 残りで番組名+開始時が一致するFM/radikoペアはFM優先
    def keyf(p):
        method, k = parse_filename(p.name)
        return k
    groups = {}
    for p, meta in fm_list + kept_rk:
        groups.setdefault(keyf(p), {"fm": [], "radiko": []})
        method, _ = parse_filename(p.name)
        groups[keyf(p)][method if method in ("fm", "radiko")
                         else "fm"].append((p, meta))

    chosen = []
    for k, bm in groups.items():
        fm = bm["fm"]
        radiko = bm["radiko"]
        if fm and not radiko:
            chosen.extend(fm)
        elif radiko and not fm:
            chosen.extend(radiko)
        elif fm and radiko:
            fm_best = max(fm, key=lambda x: x[1]["duration"])
            rk_best = max(radiko, key=lambda x: x[1]["duration"])
            if rk_best[1]["duration"] > 0 \
                    and fm_best[1]["duration"] < rk_best[1]["duration"] * 0.85:
                chosen.append(rk_best)
            else:
                chosen.append(fm_best)
    chosen.extend(other)
    return chosen


def load_keyword_feeds(path, stations_path):
    """keywords.txt を読み、キーワード別フィード用の定義を返す。
    schedule_programs.py と同じ書式(@局 / -除外 / !共通除外 / time=)を解釈する。
    once は予約時の重複回避なのでフィードでは無視。
    追加トークン: nofeed=この行のフィードを作らない(feed は旧版互換で無視)。
    戻り値: (defs, global_nots)
      defs: [dict(kw, stations(set|None), nots, times, force, suppress), ...]
    @局 は局ID・局名のどちらでも書けるので、stations.conf から ID→局名 を引いて
    録音ファイルの局名(album)と照合できるようにする。"""
    defs, global_nots = [], []
    if not path.is_file():
        return defs, global_nots
    id2name = {}
    if stations_path.is_file():
        for line in stations_path.read_text(encoding="utf-8").splitlines():
            t = line.split("#", 1)[0].split()
            if len(t) >= 3:
                id2name[t[0]] = t[2]
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            if line[1:].strip():
                global_nots.append(line[1:].strip())
            continue
        stations, nots, times, parts = None, [], [], []
        force = suppress = False
        for tok in line.split():
            low = tok.lower()
            if tok.startswith("@") and len(tok) > 1:
                stations = set()
                for x in tok[1:].split(","):
                    x = x.strip()
                    if x:
                        stations.add(x)
                        if x in id2name:
                            stations.add(id2name[x])
            elif tok.startswith("-") and len(tok) > 1:
                nots.append(tok[1:])
            elif low == "once":
                pass
            elif low == "feed":
                force = True
            elif low == "nofeed":
                suppress = True
            elif low.startswith("time="):
                for rng in tok[5:].split(","):
                    mm = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})",
                                      rng.strip())
                    if mm:
                        h1, m1, h2, m2 = map(int, mm.groups())
                        times.append(((h1 * 60 + m1) % 1440,
                                      (h2 * 60 + m2) % 1440))
            else:
                parts.append(tok)
        kw = " ".join(parts).strip()
        if kw:
            defs.append({"kw": kw, "stations": stations, "nots": nots,
                         "times": times, "force": force,
                         "suppress": suppress})
    return defs, global_nots


def keyword_hit(d, global_nots, text, station, air):
    """1エピソードがキーワード定義 d にマッチするか。
    text: タイトル・出演者・番組説明を連結したもの。air: 放送開始(datetime|None)"""
    if any(ng in text for ng in global_nots):
        return False
    if d["stations"] is not None and station not in d["stations"]:
        return False
    if d["kw"] not in text:
        return False
    if any(ng in text for ng in d["nots"]):
        return False
    if d["times"] and air is not None:
        t = air.hour * 60 + air.minute
        def _in(r):
            a, b = r
            return (a <= t < b) if a <= b else (t >= a or t < b)
        if not any(_in(r) for r in d["times"]):
            return False
    return True


def main():
    conf = load_conf(CONF_PATH)
    # 録音スクリプト群と同様、EXTRA_PATH のツール(自前ビルドの
    # ffmpeg/ffprobe等)を優先する。systemdやcron経由の実行では
    # ~/bin 等がPATHに入らないため、ここで揃える。
    extra_path = conf.get("EXTRA_PATH", "")
    if extra_path:
        os.environ["PATH"] = f"{extra_path}:{os.environ.get('PATH', '')}"
    out_dir = Path(conf.get("OUTPUT_DIR", ""))
    if not out_dir.is_dir():
        die(f"OUTPUT_DIR が存在しません: {out_dir}")
    base_url = conf.get("PODCAST_BASE_URL", "").rstrip("/")
    if not base_url:
        die("PODCAST_BASE_URL が未設定です (例: http://raspberrypi.local:8080)")
    feed_title = conf.get("PODCAST_TITLE", "FM/radiko 録音")
    split = conf.get("PODCAST_SPLIT_BY_STATION", "no").lower() == "yes"
    # FM/radiko の二重録音を1つにまとめるか(FM優先)
    dedup = conf.get("PODCAST_DEDUP", "yes").lower() == "yes"

    # カバーアート(Podcastアイコン)。配信フォルダに置いた画像を使う。
    # フィード種別ごとに対応ファイルがあればそれを、無ければ統合用、
    # それも無ければ conf の PODCAST_IMAGE を使う。
    def icon_url(*candidates):
        for name in candidates:
            if name and (out_dir / name).is_file():
                return f"{base_url}/{url_quote(name)}"
        conf_img = conf.get("PODCAST_IMAGE", "")
        if conf_img:
            # 絶対URLならそのまま、ファイル名なら配信URL基準
            if conf_img.startswith("http"):
                return conf_img
            if (out_dir / conf_img).is_file():
                return f"{base_url}/{url_quote(conf_img)}"
        return ""

    img_main = icon_url("podcast.png")
    img_fm = icon_url("podcast_fm.png", "podcast.png")
    img_radiko = icon_url("podcast_radiko.png", "podcast.png")

    # 完成した m4a のみ対象
    # 除外: 録音中(.recording.*)、一時ファイル(.tmp.*)、
    #       macのAppleDoubleファイル(._*)、隠しファイル(先頭ドット)
    def sort_key(p):
        # 放送日時(ファイル名)優先。取れなければファイル更新時刻。
        air = parse_air_datetime(p.name)
        return air.timestamp() if air else p.stat().st_mtime

    files = sorted(
        [p for p in out_dir.glob("*.m4a")
         if not p.name.startswith(".")           # 隠し/._ ファイル
         and not p.name.endswith(".recording.m4a")
         and ".tmp." not in p.name],
        key=sort_key,
        reverse=True,   # 新しい放送が先
    )

    # メタデータを先に取得
    files_meta_all = [(p, ffprobe_meta(p)) for p in files]

    # FM/radiko の二重録音を1つにまとめる(FM優先、FM途中切れ時radiko)
    if dedup:
        keep = {id(p) for p, _ in dedup_fm_priority(files_meta_all)}
        files_meta = [(p, m) for p, m in files_meta_all if id(p) in keep]
    else:
        files_meta = files_meta_all

    def to_item(p, meta):
        st = p.stat()
        # pubDate は放送日時(ファイル名)を優先。取れなければ更新時刻。
        air = parse_air_datetime(p.name)
        if air:
            # ファイル名の日時はローカル時刻(JST等)。ローカルTZを付与する。
            local_tz = datetime.now().astimezone().tzinfo
            pub_dt = air.replace(tzinfo=local_tz)
        else:
            pub_dt = datetime.fromtimestamp(st.st_mtime, timezone.utc)
        pubdate = format_datetime(pub_dt)
        desc_parts = []
        if meta["artist"]:
            desc_parts.append(f"出演: {meta['artist']}")
        if meta["comment"]:
            desc_parts.append(meta["comment"])
        description = "\n".join(desc_parts) or (meta["title"] or p.stem)
        # 録音と同名の .jpg(番組画像、録音スクリプトが保存)があれば
        # エピソード個別のアートワークとして使う
        art = p.with_suffix(".jpg")
        art_url = (f"{base_url}/{url_quote(art.name)}"
                   if art.is_file() else "")
        return {
            "title": meta["title"] or p.stem,
            "url": f"{base_url}/{url_quote(p.name)}",
            "guid": p.name,
            "pubdate": pubdate,
            "length": st.st_size,
            "duration": meta["duration"],
            "author": meta["artist"],
            "album": meta["album"],
            "desc": description,
            "art": art_url,
        }

    all_items = []
    by_station = {}
    for p, meta in files_meta:
        item = to_item(p, meta)
        all_items.append(item)
        station = meta["album"] or "その他"
        by_station.setdefault(station, []).append(item)

    # FM録音のみ / radiko録音のみ のフィード(重複排除せず全ファイルから)
    fm_items = []
    radiko_items = []
    for p, meta in files_meta_all:
        method, _ = parse_filename(p.name)
        if method == "fm":
            fm_items.append(to_item(p, meta))
        elif method == "radiko":
            radiko_items.append(to_item(p, meta))

    # 全体フィード
    feed_path = out_dir / "feed.xml"
    feed_path.write_text(
        build_feed(feed_title, base_url, all_items, img_main),
        encoding="utf-8")
    print(f"生成: {feed_path} ({len(all_items)}件)")
    print(f"購読URL: {base_url}/feed.xml")

    # FM録音のみ / radiko録音のみ のフィード
    if fm_items:
        fp = out_dir / "feed_fm.xml"
        fp.write_text(
            build_feed(f"{feed_title} (FM)", base_url, fm_items, img_fm),
            encoding="utf-8")
        print(f"生成: {fp} ({len(fm_items)}件) "
              f"購読URL: {base_url}/feed_fm.xml")
    if radiko_items:
        fp = out_dir / "feed_radiko.xml"
        fp.write_text(
            build_feed(f"{feed_title} (radiko)", base_url, radiko_items,
                       img_radiko),
            encoding="utf-8")
        print(f"生成: {fp} ({len(radiko_items)}件) "
              f"購読URL: {base_url}/feed_radiko.xml")

    # 局別フィード
    station_feeds = []
    if split:
        for station, items in by_station.items():
            safe = re.sub(r'[^\w\-]', '_', station)
            # 局ロゴ(fetch_logos.pyで取得したもの)があれば使う。
            # 無ければ統合用アイコンにフォールバック。
            img_station = icon_url(f"logo_{safe}.png") or img_main
            fp = out_dir / f"feed_{safe}.xml"
            fp.write_text(
                build_feed(f"{feed_title} - {station}", base_url, items,
                           img_station),
                encoding="utf-8")
            print(f"生成: {fp} ({len(items)}件) "
                  f"購読URL: {base_url}/feed_{safe}.xml")
            station_feeds.append((station, f"feed_{safe}.xml", len(items)))

    # 番組別フィード(自動生成・設定不要)
    # 番組名の幹(program_stem: 時刻範囲や分割番号を除いたもの)で
    # グルーピングし、録音が存在する番組すべてに feed_p_<番組名>.xml を作る。
    # カバーは その番組の最新エピソードの番組画像 → 局ロゴ → 統合アイコン。
    # 新しいキーワードで新番組を録れば、次回生成時に自動で現れる。
    program_feeds = []
    by_program = {}      # 正規化キー -> items
    display_name = {}    # 正規化キー -> 表示名(最新エピソード由来を優先)
    for it in all_items:
        stem = program_stem(it["title"]) or it["title"]
        # NHKのニュース系(「ニュース　正午のＮＨＫニュース」「ニュース・気象情報・
        # 交通情報（関東甲信越）」等)は内容違いで別タイトルだが、1つの
        # 「NHKニュース」フィードにまとめる。他局の「ニュース」は別のまま
        if "NHK" in (it["album"] or "").upper() and stem.startswith("ニュース"):
            stem = "NHKニュース"
        # 古い録音はメタデータの空白が _ になっている(ファイル名用の表記を
        # そのまま使っていた)ため、空白と _ を同一視してまとめる。
        # 表示名は先に来た(=新しい)エピソードの表記を使う
        key = re.sub(r"[\s_　]+", "_", stem).strip("_")
        by_program.setdefault(key, []).append(it)
        display_name.setdefault(key, stem)
    for key, items in by_program.items():
        stem = display_name[key]
        safe = re.sub(r'[^\w\-]', '_', stem).strip("_")[:80] or "program"
        # カバー: 最新エピソードの番組画像
        img_prog = ""
        for it in items:  # itemsは放送日時の降順(新しい順)
            if it.get("art"):
                img_prog = it["art"]
                break
        if not img_prog:
            st_safe = re.sub(r'[^\w\-]', '_', items[0]["album"] or "")
            img_prog = icon_url(f"logo_{st_safe}.png") or img_main
        fp = out_dir / f"feed_p_{safe}.xml"
        fp.write_text(
            build_feed(stem, base_url, items, img_prog), encoding="utf-8")
        program_feeds.append((stem, f"feed_p_{safe}.xml", len(items)))
    if program_feeds:
        print(f"番組別フィード: {len(program_feeds)}番組 "
              f"(一覧は {base_url}/index.html)")

    # キーワード別フィード(keywords.txt の各行ごと)
    # 番組がいくつ当たるかに関係なく、録音が1件以上ある行はすべて作る
    # (今は1番組でも、将来その語を含む別番組を録れば自動でそこに加わる)。
    # PODCAST_KEYWORD_FEEDS="no" で作らない。行に nofeed を書けばその行だけ作らない。
    # 1つのエピソードが複数のキーワードに当たれば、それぞれのフィードに入る
    # (予約は先にマッチした行だけだが、フィードは「この語を含む回すべて」)
    kw_mode = conf.get("PODCAST_KEYWORD_FEEDS", "yes").lower()

    # キーワード別フィードのアイコン。
    #   1. OUTPUT_DIR に keyword_<キーワード>.png / .jpg があればそれを使う(差し替え用)
    #   2. 無ければ keyword_icon.py で icon_k_<キーワード>.png を自動生成
    #      (キーワードを大きく描いたもの。既にあれば作り直さない。
    #       keyword_icon.py を更新したときだけ作り直す)
    #   3. 生成できなければ(Pillow や日本語フォントが無い)統合アイコン
    icon_font = conf.get("PODCAST_ICON_FONT", "")
    kw_icons_used = set()
    kw_icon_warned = []

    def keyword_icon_url(kw, safe):
        for ext in ("png", "jpg", "jpeg"):
            name = f"keyword_{safe}.{ext}"
            if (out_dir / name).is_file():
                return f"{base_url}/{url_quote(name)}"
        name = f"icon_k_{safe}.png"
        path = out_dir / name
        kw_icons_used.add(name)
        gen = BASE_DIR / "keyword_icon.py"
        stale = (not path.is_file() or
                 (gen.is_file() and gen.stat().st_mtime > path.stat().st_mtime))
        if stale:
            ok = False
            try:
                sys.path.insert(0, str(BASE_DIR))
                from keyword_icon import make_keyword_icon
                ok = make_keyword_icon(kw, path, icon_font)
            except Exception as e:   # 生成に失敗してもフィードは作る
                if not kw_icon_warned:
                    kw_icon_warned.append(1)
                    print(f"警告: キーワードアイコン生成失敗 ({kw}): {e}\n"
                          "      統合アイコンで代用します", file=sys.stderr)
            if not ok and not kw_icon_warned:
                kw_icon_warned.append(1)
                print("注意: キーワード別アイコンを作れないため統合アイコンで代用"
                      "(pip install pillow / sudo apt install fonts-noto-cjk)",
                      file=sys.stderr)
        if path.is_file():
            return f"{base_url}/{url_quote(name)}"
        return img_main
    keyword_feeds = []
    made = set()
    if kw_mode != "no":
        kw_path = Path(conf.get("KEYWORD_FILE") or BASE_DIR / "keywords.txt")
        st_path = Path(os.environ.get("FMREC_STATIONS",
                                      BASE_DIR / "stations.conf"))
        defs, gnots = load_keyword_feeds(kw_path, st_path)
        texts = []
        for p, meta in files_meta:
            texts.append((f"{meta['title']} {meta['artist']} {meta['comment']}",
                          meta["album"] or "", parse_air_datetime(p.name)))
        for d in defs:
            if d["suppress"]:
                continue
            items = [it for it, (tx, stn, air) in zip(all_items, texts)
                     if keyword_hit(d, gnots, tx, stn, air)]
            if not items:
                continue
            safe = re.sub(r'[^\w\-]', '_', d["kw"]).strip("_")[:80] or "kw"
            fname = f"feed_k_{safe}.xml"
            if fname in made:      # 同じ語の行が複数(局違い等)なら最初の行
                continue
            made.add(fname)
            img_kw = keyword_icon_url(d["kw"], safe)
            (out_dir / fname).write_text(
                build_feed(f"{d['kw']}(キーワード)", base_url, items,
                           img_kw), encoding="utf-8")
            keyword_feeds.append((d["kw"], fname, len(items)))
        if keyword_feeds:
            print(f"キーワード別フィード: {len(keyword_feeds)}件")
    # keywords.txt から消えた(または条件を外れた)キーワードの古いフィードと
    # 自動生成アイコンを削除(手で置いた keyword_*.png は消さない)
    stale_files = [p for p in out_dir.glob("feed_k_*.xml") if p.name not in made]
    stale_files += [p for p in out_dir.glob("icon_k_*.png")
                    if p.name not in kw_icons_used]
    for old in stale_files:
        try:
            old.unlink()
        except OSError:
            pass

    # 購読用の一覧ページ(index.html)。スマホのブラウザで開き、
    # 「Podcastで購読」リンクをタップすると純正Podcastアプリに登録できる
    write_index(out_dir, base_url, feed_title,
                [("すべて", "feed.xml", len(all_items)),
                 ("FM録音のみ", "feed_fm.xml", len(fm_items)),
                 ("radiko録音のみ", "feed_radiko.xml", len(radiko_items))],
                station_feeds, program_feeds, keyword_feeds)


# index.html の配色とレイアウト。色は意味ごとに決めた変数で指定する
#   青=操作 / 緑=予約済み・成功 / 赤=取消・警告 / 紫=個別指定 / 橙=放送中
# iPhone などがダークモードのときは暗い配色に切り替える
PAGE_CSS = """
:root{
 --bg:#f3f5f8; --card:#ffffff; --text:#1d2530; --muted:#5b6675; --faint:#8a94a3;
 --line:#dde2e8; --line2:#eef1f4;
 --primary:#1f6feb; --primary-text:#ffffff; --primary-weak:#e7f0ff;
 --ok:#1a7f37; --ok-weak:#dcf5e3;
 --danger:#cf222e; --danger-weak:#ffebe9;
 --accent:#8250df; --accent-weak:#f1e8ff;
 --onair:#bc4c00; --onair-weak:#fff1e5;
 --code-bg:#eef1f4; --term-bg:#1d2530; --term-text:#e6edf3;
}
@media (prefers-color-scheme: dark){
 :root{
  --bg:#0f141a; --card:#171d25; --text:#e6edf3; --muted:#9aa6b4; --faint:#6e7a88;
  --line:#2c3440; --line2:#222a34;
  --primary:#4c8dff; --primary-text:#0b1220; --primary-weak:#13284a;
  --ok:#3fb950; --ok-weak:#12301c;
  --danger:#ff6b6b; --danger-weak:#3a1618;
  --accent:#b18cff; --accent-weak:#2a1d48;
  --onair:#ff9a4a; --onair-weak:#3b2410;
  --code-bg:#222a34; --term-bg:#0b0f14; --term-text:#d6dde5;
 }
}
*{box-sizing:border-box}
body{font-family:-apple-system,"Hiragino Sans",sans-serif;margin:0 1.1em 2em;line-height:1.7;
 background:var(--bg);color:var(--text);-webkit-text-size-adjust:100%}
a{color:var(--primary)}
h1{font-size:1.25em} h2{font-size:1.05em;margin:1.4em 0 .5em;color:var(--text);
 padding-bottom:.25em;border-bottom:1px solid var(--line)}
.hint{font-size:.85em;color:var(--muted)}
code{background:var(--code-bg);color:var(--text);padding:0 .3em;border-radius:.25em;font-size:.9em}

/* 上部のタブ */
header.top{position:sticky;top:0;z-index:10;background:var(--bg);margin:0 -1.1em;
 padding:.5em 1.1em 0;border-bottom:1px solid var(--line)}
header.top h1{margin:.15em 0 .25em}
nav.tabs{display:flex}
nav.tabs a{flex:1;text-align:center;padding:.55em .05em;text-decoration:none;color:var(--muted);
 font-size:.88em;border-bottom:3px solid transparent;white-space:nowrap}
nav.tabs a.on{color:var(--primary);border-color:var(--primary);font-weight:700}
nav.tabs .dot{display:none;color:#fff;background:var(--danger);border-radius:1em;font-size:.7em;
 padding:0 .45em;margin-left:.2em;vertical-align:.1em}
nav.tabs .dot.on{display:inline}
section.tab{display:none} section.tab.on{display:block}
section.tab > h2:first-child{margin-top:.9em}

/* ボタン共通 */
button{font:inherit;cursor:pointer}
.btns{margin:.7em 0} .btns button{background:var(--primary);color:var(--primary-text);border:0;
 padding:.55em 1.1em;border-radius:.5em;font-size:.95em;font-weight:600;margin:0 .5em .3em 0}
.btns button:disabled,button:disabled{background:var(--line)!important;color:var(--faint)!important;
 border-color:var(--line)!important;cursor:default}
button.reload{background:var(--card);color:var(--primary);border:1px solid var(--primary);
 border-radius:.5em;font-size:.8rem;font-weight:600;padding:.4em 1em;margin-left:.6em;
 vertical-align:middle}
button.reload:active{background:var(--primary);color:var(--primary-text)}
.msg{font-size:.9em;min-height:1.3em}
.msg.ok{color:var(--ok)} .msg.err{color:var(--danger)}
pre.term{background:var(--term-bg);color:var(--term-text);font-size:.75em;padding:.7em;
 border-radius:.5em;white-space:pre-wrap;max-height:16em;overflow:auto}
pre.term:empty{display:none}

/* Podcast 一覧 */
ul{list-style:none;padding:0;margin:0;background:var(--card);border:1px solid var(--line);
 border-radius:.6em;overflow:hidden}
li{padding:.6em .8em;border-bottom:1px solid var(--line2)} li:last-child{border-bottom:0}
.name{font-weight:700} .n{color:var(--faint);font-size:.85em;margin:0 .6em}
.sub{display:inline-block;background:var(--primary);color:var(--primary-text);padding:.2em .8em;
 border-radius:1em;text-decoration:none;font-size:.85em;font-weight:600;margin-top:.2em}
button.copy{background:var(--card);color:var(--primary);border:1px solid var(--primary);
 padding:.15em .8em;border-radius:1em;font-size:.8em;font-weight:600}
button.copy.done{background:var(--ok);border-color:var(--ok);color:#fff}
.url{display:block;color:var(--faint);font-size:.75em;text-decoration:none;margin-top:.15em;
 overflow-wrap:anywhere}
details.howto{font-size:.85em;color:var(--muted);margin:.2em 0 .6em}
details.howto summary{cursor:pointer;color:var(--primary);font-weight:600}

/* 予約状況 */
#st-out{background:var(--card);color:var(--text);font-size:.78em;padding:.7em;border-radius:.5em;
 white-space:pre-wrap;line-height:1.5;border:1px solid var(--line)}
#st-out.warn{background:var(--danger-weak);border:2px solid var(--danger)}

/* キーワード */
#kw-box textarea{width:100%;font:.95em/1.55 ui-monospace,Menlo,monospace;padding:.6em;
 background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.5em}
#kw-box textarea:focus{outline:2px solid var(--primary);border-color:transparent}

/* 番組表 */
.gd-ctl select{font-size:1em;padding:.35em .4em;margin:.2em .4em .4em 0;background:var(--card);
 color:var(--text);border:1px solid var(--line);border-radius:.4em}
.gd-ctl label{font-size:.85em;color:var(--muted);white-space:nowrap}
#gd{width:100%;border-collapse:collapse;font-size:.9em;background:var(--card);
 border:1px solid var(--line);border-radius:.6em;overflow:hidden}
#gd td{border-bottom:1px solid var(--line2);padding:.55em .45em;vertical-align:top}
#gd tr:last-child td{border-bottom:0}
#gd td.tm{white-space:nowrap;color:var(--muted);width:6.3em;font-variant-numeric:tabular-nums}
#gd .tt{cursor:pointer;font-weight:600}
#gd .tt.has:after{content:" ▾";color:var(--primary);font-size:.8em}
#gd .tt.has.open:after{content:" ▴"}
#gd .pfm{display:block;color:var(--muted);font-size:.85em}
#gd .bd{display:inline-block;font-size:.75em;font-weight:600;padding:.05em .55em;border-radius:.8em;
 margin:.25em .3em 0 0}
#gd .bk{background:var(--ok-weak);color:var(--ok)}
#gd .mn{background:var(--accent-weak);color:var(--accent)}
#gd .sk{background:var(--line2);color:var(--faint)}
#gd .oa{background:var(--onair-weak);color:var(--onair)}
#gd .rc{background:var(--danger-weak);color:var(--danger)}
#gd .why{display:block;font-size:.78em;color:var(--muted);margin-top:.25em;line-height:1.5}
#gd .why b{color:var(--accent);font-weight:600}
#gd .why .snip{display:block;color:var(--faint);overflow-wrap:anywhere}
#gd tr.recording td{background:var(--danger-weak)}
#gd tr.recording td.tm{color:var(--danger);font-weight:700}
#gd tr.past td{opacity:.5}
#gd tr.skipped .tt{text-decoration:line-through;color:var(--faint)}
#gd td.act{white-space:nowrap;text-align:right}
#gd td.act button{background:var(--primary);color:var(--primary-text);border:1px solid var(--primary);
 padding:.3em .75em;border-radius:.45em;font-size:.85em;font-weight:600;margin:.1em 0 .1em .3em}
#gd td.act button.sub{background:var(--card);color:var(--primary)}
#gd td.act button.cancel{background:var(--card);color:var(--danger);border-color:var(--danger)}
#gd td.act button.undo{background:var(--card);color:var(--muted);border-color:var(--line)}
#gd tr.det td{background:var(--primary-weak);padding:.7em .8em;font-size:.92em;line-height:1.65}
#gd tr.det img{float:right;width:min(240px,45%);height:auto;border-radius:.4em;
 margin:0 0 .4em .7em}
#gd tr.det .d-pfm{font-weight:700;margin-bottom:.3em}
#gd tr.det .d-desc{white-space:pre-wrap;word-break:break-word}
#gd tr.det .d-link{display:inline-block;margin-top:.5em;font-weight:600}
#gd tr.det .d-meta{color:var(--muted);font-size:.85em;margin-top:.3em}
/* 聴く */
#lv-player{display:none;position:fixed;left:0;right:0;bottom:0;z-index:30;background:var(--card);
 border-top:2px solid var(--onair);box-shadow:0 -2px 10px rgba(0,0,0,.12);
 padding:.45em max(1.1em,env(safe-area-inset-right)) calc(.45em + env(safe-area-inset-bottom)) max(1.1em,env(safe-area-inset-left))}
#lv-player.on{display:block}
body.playing{padding-bottom:9.5em}
#lv-toast{display:none;position:fixed;left:50%;transform:translateX(-50%);z-index:31;
 bottom:calc(1em + env(safe-area-inset-bottom));max-width:min(30em,92vw);padding:.5em 1em;
 border-radius:.5em;background:var(--text);color:var(--bg);font-size:.9em;box-shadow:0 2px 10px rgba(0,0,0,.2)}
#lv-toast.on{display:block} #lv-toast.err{background:var(--danger);color:#fff}
body.playing #lv-toast{bottom:calc(9.5em + env(safe-area-inset-bottom))}
#lv-player .in{max-width:60em;margin:0 auto}
#lv-player .nowbox{flex:1;min-width:0;text-decoration:none;color:var(--text);line-height:1.35}
/* 左に番組画像、右に番組名と再生の操作盤。画像は左端へ寄せる(余白 1.1em のうち .8em を詰める) */
#lv-player .top{display:flex;gap:.6em;align-items:center}
#lv-player .rt{flex:1;min-width:0}
#lv-player #lv-art{display:none;width:auto;height:auto;max-width:min(34vw,9em);max-height:5.7em;border-radius:.35em;flex:none;margin-left:-.8em}
#lv-player #lv-art.on{display:block}
#lv-player .now{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;font-weight:700;overflow:hidden;overflow-wrap:anywhere}
#lv-player .sub2{display:block;color:var(--muted);font-size:.8em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#lv-player audio{display:none}
#lv-player .ctl{display:flex;align-items:center;gap:.7em;margin-top:.35em}
#lv-player #lv-play{width:2.6em;height:2.6em;padding:0;border-radius:50%;flex:none;display:flex;align-items:center;justify-content:center;
 background:var(--primary);border-color:var(--primary);color:var(--primary-text)}
#lv-play svg{width:1.4em;height:1.4em;fill:currentColor}
#lv-time{flex:1;min-width:0;font-size:.9em;font-variant-numeric:tabular-nums;white-space:nowrap}
#lv-player #lv-air{display:none;flex:none;padding:.25em .4em;color:var(--muted);border-color:transparent;background:none;line-height:0}
#lv-player #lv-air.on{display:block} #lv-player #lv-air.act{color:var(--primary)}
#lv-air svg{width:1.5em;height:1.5em;fill:currentColor}
@media(max-width:560px){#lv-player #lv-air.on + #lv-volbox{display:none}}
#lv-volbox{display:flex;align-items:center;gap:.2em;flex:none;color:var(--muted)} #lv-volbox.off{display:none}
#lv-volbox svg{width:1.2em;height:1.2em;fill:currentColor} #lv-vol{width:4.5em;accent-color:var(--muted)}
#lv-player .row{display:flex;gap:.6em;align-items:center}
#lv .np{display:block;font-size:.85em;color:var(--text);overflow-wrap:anywhere}
#lv .np .end{color:var(--muted);margin-left:.4em;white-space:nowrap}
#lv-player button{background:var(--card);color:var(--danger);border:1px solid var(--danger);
 padding:.3em .9em;border-radius:.45em;font-size:.85em;font-weight:600}
#lv-seek{display:none;align-items:center;gap:.4em;margin-top:.35em}
#lv-seek.on{display:flex}
#lv-seek input{flex:1;min-width:0;accent-color:var(--primary)}
#lv-player #lv-seek button{color:var(--primary);border-color:var(--primary);padding:.3em .5em;white-space:nowrap}
body.playing.seeking{padding-bottom:12em}
#lv li{display:flex;align-items:center;gap:.6em}
#lv .bt{display:flex;flex-direction:column;gap:.3em}
#lv .lt{flex:1;min-width:0}
#lv .fq{color:var(--faint);font-size:.85em;margin-left:.4em;font-variant-numeric:tabular-nums}
#lv .st{display:block;font-size:.8em;color:var(--muted)}
#lv .st.rec{color:var(--onair);font-weight:600} #lv .st.ls{color:var(--ok);font-weight:600}
#lv button{background:var(--primary);color:var(--primary-text);border:1px solid var(--primary);
 padding:.35em 1em;border-radius:.45em;font-size:.88em;font-weight:600;white-space:nowrap}
#lv li.playing{background:var(--onair-weak)}
"""

# 再生中のプレーヤー。どのタブを見ていても画面の下に出す(タブの外に置く)
PLAYER_HTML = r"""
<div id="lv-player"><div class="in"><div class="top">
<img id="lv-art" alt="">
<div class="rt"><div class="row">
<a class="nowbox" href="#live" title="聴くタブを開く"><span class="now" id="lv-now"></span>
<span class="sub2" id="lv-sub"></span></a>
<button id="lv-stop">止める</button></div>
<div class="ctl"><button id="lv-play" aria-label="再生"><svg viewBox="0 0 24 24" aria-hidden="true"><path id="lv-icon" d="M7 4l13 8-13 8z"/></svg></button>
<span id="lv-time"></span>
<button id="lv-air" title="AirPlay で出力先を選ぶ" aria-label="AirPlay"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4h18v13h-4l-1.7-2H19V6H5v9h3.7L7 17H3zM12 14l6 7H6z"/></svg></button>
<label id="lv-volbox" title="音量"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9v6h4l5 5V4L8 9zM16 8a5 5 0 0 1 0 8z"/></svg><input type="range" id="lv-vol" min="0" max="1" step="0.05" value="1" aria-label="音量"></label></div>
<audio id="lv-audio" playsinline x-webkit-airplay="allow"></audio></div></div>
<div id="lv-seek"><button id="lv-back" title="30秒戻る">-30秒</button>
<input type="range" id="lv-pos" min="0" max="1" step="1" value="0" aria-label="再生位置">
<button id="lv-fwd" title="30秒進む">+30秒</button>
<button id="lv-tolive" title="いまの放送に切り替える">放送中へ</button></div></div></div>
<div id="lv-toast"></div>
"""

LIVE_SECTION = r"""
<h2>いま放送中 <button id="lv-reload" class="reload">↻ 更新</button></h2>
<details class="howto"><summary>使い方</summary>FM で受信できる局と、いま放送中の番組が並びます。番組表の放送中の行にある「聴く」からも再生できます。再生中は画面の下にプレーヤーが出て、ほかのタブを見ながら聴けます。別の局の「聴く」を押すと、前の局は止まって切り替わります。<br>録音中の局は、その録音の音を少し遅れて(20〜30秒ほど)聴けます。録音には影響しません。「最初から聴く」を押すと、録音の頭から聴けます。下のつまみで好きな位置に動かせ(時刻は「いまの位置 / 録音済みの長さ」)、録音が終わっても続きを聴けます。「放送中へ」でいまの放送に切り替わります。<br>録音していない局は、空いているチューナーで受信して聴きます。次の録音の少し前に自動で止まり、録音が優先されます。聴き終わったら「止める」を押してください(閉じたままでも数分で自動で止まります)。</details>
<div id="lv-msg" class="msg"></div>
<ul id="lv"></ul>
<script>
(function(){
  const list=document.getElementById('lv'), msg=document.getElementById('lv-msg'),
        player=document.getElementById('lv-player'), audio=document.getElementById('lv-audio'),
        nowEl=document.getElementById('lv-now'), subEl=document.getElementById('lv-sub'),
        stopBtn=document.getElementById('lv-stop');
  let cur=null, hls=null, waitTimer=null, S=null;
  function say(t,err){ msg.textContent=t; msg.className='msg '+(err?'err':'ok');
    // 聴くタブ以外(番組表など)から操作したときは、画面の下に短く出す
    if(t&&!document.getElementById('tab-live').classList.contains('on')){
      const ts=document.getElementById('lv-toast'); ts.textContent=t;
      ts.className='on'+(err?' err':''); clearTimeout(say.tm);
      say.tm=setTimeout(()=>{ ts.className=''; },err?6000:2500); } }
  function el(tag,cls,text){ const e=document.createElement(tag); if(cls) e.className=cls;
    if(text!==undefined) e.textContent=text; return e; }
  function hm(epoch){ const d=new Date(epoch*1000);
    return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2); }
  function untilHm(min){ return hm(Date.now()/1000+min*60); }
  // Safari(iPhone の Chrome なども中身は Safari)は標準で HLS を再生できる。
  // パソコンの Chrome などは「できるかも」と答えても再生できないことがあるので hls.js を使う
  function native(){ return audio.canPlayType('application/vnd.apple.mpegurl')!==''
    && !/Chrome\/|Chromium|Firefox|Edg\//.test(navigator.userAgent); }
  function loadHlsJs(){ return new Promise((ok,ng)=>{
    if(window.Hls) return ok();
    const sc=document.createElement('script');
    sc.src='https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js';
    sc.onload=ok; sc.onerror=()=>ng(new Error('hls.js を読み込めません')); document.head.appendChild(sc); }); }
  function detach(){ if(hls){ hls.destroy(); hls=null; } audio.pause(); audio.removeAttribute('src'); audio.load(); }
  async function attach(url,full){
    detach();
    if(native()){ audio.src=url;
      if(full) audio.addEventListener('loadedmetadata',()=>{
        if(audio.seekable.length&&audio.currentTime>audio.seekable.start(0)+5) audio.currentTime=audio.seekable.start(0); },{once:true}); }
    else{ await loadHlsJs();
      if(!window.Hls.isSupported()) throw new Error('このブラウザでは再生できません');
      // 最新から3つ(約6秒)後ろを再生し、少しの遅れでは途切れないようにする
      // (最初から聴くときは、遅れていても最新へ飛ばさない)
      hls=new window.Hls(full?{startPosition:0,maxBufferLength:60}
        :{liveSyncDurationCount:3,liveMaxLatencyDurationCount:10,maxBufferLength:30});
      hls.loadSource(url); hls.attachMedia(audio);
      // 途切れて止まったら、最新の少し後ろから再開する
      hls.on(window.Hls.Events.ERROR,(ev,d)=>{ if(d.fatal){
        if(d.type===window.Hls.ErrorTypes.NETWORK_ERROR) hls.startLoad(); else hls.recoverMediaError(); } }); }
    try{ await audio.play(); }catch(e){ say('▶ を押して再生してください'); }
  }
  // プレイリストができる(=音が届き始める)まで待ってから再生する
  function waitReady(url, n){
    clearTimeout(waitTimer);
    fetch(url,{credentials:'include',cache:'no-store'}).then(r=>r.ok?r.text():'').then(t=>{
      // 区切り(約2秒)が4つ以上たまってから再生する。始めてすぐ再生すると
      // 手元に音が足りず、最初の数秒で途切れやすい
      const segs=(t.match(/#EXTINF/g)||[]).length;
      if(cur&&cur.url===url&&segs>=(cur.full?1:4)){ subEl.textContent=cur.sub;
        attach(url,cur.full).catch(e=>say(e.message,true)); }
      else if(cur&&cur.url===url){
        if(n>40){ say('音が届きません。しばらくして「更新」を押してください',true); return; }
        subEl.textContent='受信を始めています…('+(n*2)+'秒)';
        waitTimer=setTimeout(()=>waitReady(url,n+1),2000); }
    }).catch(()=>{ waitTimer=setTimeout(()=>waitReady(url,n+1),2000); });
  }
  // 再生中の番組を、ページの題名・アイコン・OS の「再生中」表示に出す
  const favEl=document.getElementById('favicon'), favBase=favEl?favEl.getAttribute('href'):'';
  const playSvg='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#d92d20"/><path d="M24 17 L49 32 L24 47 Z" fill="#fff"/></svg>');
  // プレーヤー左の画像: 番組の画像 → 無い・読めないときは局のロゴ → それも無ければ出さない
  const artEl=document.getElementById('lv-art'); let artList=[], artKey='';
  function artNext(){ const u=artList.shift();
    if(u) artEl.src=u; else { artEl.classList.remove('on'); artEl.removeAttribute('src'); } }
  artEl.onload=()=>artEl.classList.add('on');
  artEl.onerror=()=>{ if(artEl.getAttribute('src')) artNext(); };
  function setArt(list){ list=list.filter(u=>u); const k=list.join(' ');
    if(k===artKey) return; artKey=k; artList=list; artNext(); }
  function nowPlaying(){
    const st=cur&&S&&S.stations.find(x=>x.sid===cur.sid);
    if(!cur){ window.fmrecPlaying=false; setArt([]);
      if(window.fmrecBaseTitle) document.title=window.fmrecBaseTitle;
      if(favEl) favEl.setAttribute('href',favBase);
      if('mediaSession' in navigator) navigator.mediaSession.metadata=null; return; }
    if(!st) return;
    // 最初から聴いているときは、放送が次の番組に進んでも録音の番組名のまま
    const prog=cur.full?cur.title:(st.now&&st.now.title?st.now.title:'');
    window.fmrecPlaying=true;
    const img=cur.full?cur.img:(st.now&&st.now.img);
    setArt([/^https?:/.test(img||'')?img:'', st.logo]);
    document.title='▶ '+(prog?prog+' - ':'')+st.name;
    if(favEl) favEl.setAttribute('href', st.logo||playSvg);
    nowEl.textContent=(prog?prog+' - ':'')+st.name+' '+st.freq.toFixed(1)+'MHz';
    if('mediaSession' in navigator && window.MediaMetadata){
      const art=[]; if(img) art.push({src:img});
      if(st.logo) art.push({src:st.logo});
      try{ navigator.mediaSession.metadata=new MediaMetadata({
        title: prog||st.name, artist: st.name+(st.now&&st.now.pfm?' / '+st.now.pfm:''),
        album: 'fmrec ライブ', artwork: art }); }catch(e){}
    }
  }
  function play(st, url, mode, tuner, sub, full, title){
    clearTimeout(waitTimer); detach();
    cur={sid:st.sid, url:url, mode:mode, tuner:tuner, sub:sub, full:!!full, title:title||'',
      img:st.now&&st.now.img||''};
    seekBox.classList.toggle('on',!!full); document.body.classList.toggle('seeking',!!full);
    posEl.value=0; posEl.max=1; timeEl.textContent='';
    nowEl.textContent=st.name+'  '+st.freq.toFixed(1)+'MHz';
    stopBtn.textContent=(mode==='listen')?'止める':'閉じる';
    player.classList.add('on'); document.body.classList.add('playing'); say('');
    // ユーザー操作の中で一度 play() を呼んでおく(iPhone の自動再生制限のため)
    audio.play().catch(()=>{});
    waitReady(url,0); render(); nowPlaying();
  }
  // 再生位置のつまみ(最初から聴くとき)。iPhone の標準の操作盤には、
  // 配信中の音だと位置のつまみが出ないので自前で用意する
  const seekBox=document.getElementById('lv-seek'), posEl=document.getElementById('lv-pos'),
        timeEl=document.getElementById('lv-time');
  let dragging=false;
  function clock(s){ s=Math.max(0,Math.floor(s)); const h=Math.floor(s/3600), m=Math.floor(s/60)%60;
    return (h?h+':'+('0'+m).slice(-2):m)+':'+('0'+s%60).slice(-2); }
  function range(){ const k=audio.seekable; return k.length?[k.start(0),k.end(k.length-1)]:null; }
  // 再生ボタンなどは自前で出す。ブラウザ標準の操作盤は、録音の頭から聴いていても
  // 「ライブブロードキャスト」と表示するなど紛らわしいため使わない
  const playBtn=document.getElementById('lv-play'), iconEl=document.getElementById('lv-icon'),
        volEl=document.getElementById('lv-vol');
  function drawPlay(){ const p=audio.paused;
    iconEl.setAttribute('d',p?'M7 4l13 8-13 8z':'M6 4h4v16H6zM14 4h4v16h-4z');
    playBtn.setAttribute('aria-label',p?'再生':'一時停止'); }
  ['play','pause','ended','emptied'].forEach(e=>audio.addEventListener(e,drawPlay));
  playBtn.onclick=()=>{
    if(!audio.paused){ audio.pause(); return; }
    // いまの放送を聴いているときは、一時停止していた分を飛ばして最新に戻る
    const r=range();
    if(cur&&!cur.full&&r&&r[1]-audio.currentTime>12) audio.currentTime=Math.max(r[0],r[1]-6);
    say(''); audio.play().catch(()=>{}); };
  volEl.oninput=()=>{ audio.volume=+volEl.value; };
  // iPhone / iPad は画面から音量を変えられない(本体のボタンで変える)ので出さない
  const isIOS=/iPhone|iPad|iPod/.test(navigator.userAgent)||(/Macintosh/.test(navigator.userAgent)&&navigator.maxTouchPoints>1);
  // AirPlay: Mac の Safari だけ。使える機器が見つかったときに出す
  // (iPhone / iPad はコントロールセンターから選べるので、幅を優先して出さない)
  if(window.WebKitPlaybackTargetAvailabilityEvent&&!isIOS){
    const airBtn=document.getElementById('lv-air');
    audio.addEventListener('webkitplaybacktargetavailabilitychanged',
      e=>airBtn.classList.toggle('on',e.availability==='available'));
    audio.addEventListener('webkitcurrentplaybacktargetiswirelesschanged',
      ()=>airBtn.classList.toggle('act',!!audio.webkitCurrentPlaybackTargetIsWireless));
    airBtn.onclick=()=>audio.webkitShowPlaybackTargetPicker();
  }
  if(isIOS)
    document.getElementById('lv-volbox').classList.add('off');
  function drawPos(){
    if(!cur) return;
    if(!cur.full){ timeEl.textContent=audio.currentSrc&&audio.readyState>1?(audio.paused?'一時停止中':'● 放送中'):''; return; }
    const r=range(); if(!r) return;
    posEl.max=Math.max(1,Math.floor(r[1]-r[0]));
    if(!dragging) posEl.value=Math.floor(audio.currentTime-r[0]);
    timeEl.textContent=clock(+posEl.value)+' / '+clock(r[1]-r[0]);
  }
  function seekTo(sec){ const r=range(); if(!r) return;
    audio.currentTime=Math.min(Math.max(r[0]+sec,r[0]),Math.max(r[0],r[1]-5)); drawPos(); }
  posEl.addEventListener('input',()=>{ dragging=true; drawPos(); });
  posEl.addEventListener('change',()=>{ dragging=false; seekTo(+posEl.value); });
  function skip(d){ const r=range(); if(r) seekTo(audio.currentTime-r[0]+d); }
  document.getElementById('lv-back').onclick=()=>skip(-30);
  document.getElementById('lv-fwd').onclick=()=>skip(30);
  // 最初から聴いている途中で、いまの放送に切り替える(録音が終わっていれば
  // 空いているチューナーで受信する。空きが無ければ案内だけ出て再生は続く)
  document.getElementById('lv-tolive').onclick=()=>{
    const st=cur&&S&&S.stations.find(x=>x.sid===cur.sid); if(st) start(st); };
  audio.addEventListener('timeupdate',drawPos);
  setInterval(drawPos,1000);
  async function start(st, full){
    const fs=full&&st.stream&&st.stream.full_url?st.stream:null;
    if(full&&!fs){ say('この録音は最初から聴けません',true); return; }
    say(st.name+' を準備中…');
    // 別の局を空きチューナーで聴いていたら、先にそちらを止める(チューナーを空ける)
    if(cur&&cur.mode==='listen'&&cur.sid!==st.sid){
      const c=cur; cur=null; clearTimeout(waitTimer); detach();
      try{ await fetch('api/live/stop',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:c.tuner})}); }catch(e){}
    }
    if(fs){ play(st,fs.full_url,'rec',fs.tuner,'録音の最初から聴いています(tuner'+fs.tuner+')',true,fs.title); load(true); return; }
    try{
      const r=await fetch('api/live/start',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({sid:st.sid})});
      const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); load(true); return; }
      const sub=d.mode==='rec'?'録音中の音を聴いています(tuner'+d.tuner+')'
        :'tuner'+d.tuner+' で受信'+(d.minutes&&d.minutes<1440?'('+untilHm(d.minutes)+' まで)':'');
      play(st,d.url,d.mode,d.tuner,sub); load(true);
    }catch(e){ say(String(e),true); }
  }
  stopBtn.onclick=async function(){
    if(!cur) return;
    const c=cur; cur=null; clearTimeout(waitTimer); detach(); player.classList.remove('on');
    document.body.classList.remove('playing','seeking'); nowPlaying();
    if(c.mode==='listen'){
      say('止めています…');
      try{ await fetch('api/live/stop',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:c.tuner})}); }catch(e){}
      say('止めました');
    }
    load(true);
  };
  audio.addEventListener('ended',()=>{ if(cur) subEl.textContent='配信が終わりました'; });
  function render(){
    if(!S) return;
    list.innerHTML='';
    if(!S.stations.length){ list.appendChild(el('li','','FMで受信できる局がありません')); return; }
    S.stations.forEach(st=>{
      const li=el('li'), lt=el('div','lt');
      lt.appendChild(el('span','name',st.name)); lt.appendChild(el('span','fq',st.freq.toFixed(1)+'MHz'));
      if(st.now&&st.now.title){
        // いま放送中の番組(番組表から)
        const np=el('span','np',st.now.title);
        if(st.now.end) np.appendChild(el('span','end','〜'+st.now.end.slice(8,10)+':'+st.now.end.slice(10,12)));
        lt.appendChild(np);
      }
      let label, cls='st', can=true;
      if(st.stream){
        const x=st.stream;
        if(x.mode==='rec'){ label='録音中「'+(x.title||'')+'」'+(x.until?' 〜'+hm(x.until):''); cls+=' rec'; }
        else { label='受信中(tuner'+x.tuner+')'+(x.until&&x.until-Date.now()/1000<86400?' 〜'+hm(x.until):''); cls+=' ls'; }
      } else if(st.free){ const f=st.free;
        label='tuner'+f.tuner+'('+f.type+') で '
          +(f.stop==='none'?'聴けます(止めるまで)':untilHm(f.minutes)+' まで'
          +(f.stop==='rec'?'(このあと録音があるため)':'(1回の上限 '+Math.round(f.minutes/60*10)/10+'時間)')); }
      else { can=false; label=S.streams.some(x=>x.mode==='listen')
        ?'チューナーは他の局で使用中(そちらを止めると聴けます)'
        :'空いているチューナーがありません(録音中か、まもなく予約あり)'; }
      lt.appendChild(el('span',cls,label)); li.appendChild(lt);
      const here=cur&&cur.sid===st.sid, playing=here&&!cur.full;
      if(here) li.classList.add('playing');
      const b=el('button','',playing?'再生中':'聴く'); b.disabled=!can||playing;
      b.onclick=()=>start(st);
      const bt=el('div','bt'); bt.appendChild(b);
      if(st.stream&&st.stream.full_url){
        const on=here&&cur.full&&cur.url===st.stream.full_url;
        const f=el('button','',on?'再生中':'最初から聴く'); f.disabled=on;
        f.onclick=()=>start(st,true); bt.appendChild(f); }
      li.appendChild(bt); list.appendChild(li);
    });
  }
  async function load(keepMsg){
    try{
      const r=await fetch('api/live',{credentials:'include',cache:'no-store'}); const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); return; }
      S=d; if(!keepMsg&&!cur) say('');
      // 聴いていた配信が無くなった(録音のために止められた等)
      if(cur&&cur.mode==='listen'&&!d.streams.some(x=>x.tuner===cur.tuner)
         &&!d.stations.some(x=>x.stream&&x.stream.tuner===cur.tuner)){
        subEl.textContent='配信が終わりました(録音が始まったか、時間になりました)';
      }
      render(); nowPlaying();
    }catch(e){ say(String(e),true); }
  }
  document.getElementById('lv-reload').onclick=()=>load();
  // 番組表の「聴く」から: 聴くタブに切り替えて、その局を再生する
  window.fmrecLivePlay=async function(sid, full){
    // iPhone はタップの直後でないと再生できないので、先に一度 play() しておく
    audio.play().catch(()=>{});
    // 番組表などから: タブはそのままで、画面下のプレーヤーで再生する
    await load(true);
    const st=S&&S.stations.find(x=>x.sid===sid);
    if(!st){ say('この局は FM で聴けません',true); return; }
    if(cur&&cur.sid===sid&&!full&&!cur.full) return;
    if(full&&cur&&cur.full&&st.stream&&cur.url===st.stream.full_url) return;
    start(st,full);
  };
  let loaded=false;
  window.fmrecLiveTab=function(){ if(!loaded){ loaded=true; load(); } else load(true); };
  // 聴くタブを開いているとき、または再生中(番組が変わったら題名を更新するため)
  setInterval(()=>{ if(cur||document.getElementById('tab-live').classList.contains('on')) load(true); },30000);
})();
</script>
"""


GUIDE_SECTION = """
<h2>番組表から予約 <button id="gd-reload" class="reload">↻ 更新</button></h2>
<div class="gd-ctl">
<select id="gd-st"></select><select id="gd-day"></select>
<label><input type="checkbox" id="gd-past"> 放送済みも表示</label>
</div>
<details class="howto"><summary>使い方</summary>番組名をタップすると詳細が開きます。<br>「録音」はその回だけ、「毎週」は番組名と局をキーワードに1行足します。<br>「取消」はその回だけ録らないようにします(キーワードはそのまま)。<br>押すと予約の更新が走るので、数十秒かかります。番組表は予約の更新のたびに新しくなります。</details>
<div id="gd-msg" class="msg"></div>
<table id="gd"></table>
<pre id="gd-out" class="term"></pre>
<script>
(function(){
  const selSt=document.getElementById('gd-st'), selDay=document.getElementById('gd-day'),
        chkPast=document.getElementById('gd-past'), tbl=document.getElementById('gd'),
        msg=document.getElementById('gd-msg'), out=document.getElementById('gd-out');
  let G=null, busy=false;
  const WD='日月火水木金土';
  function say(t,err){ msg.textContent=t; msg.className='msg '+(err?'err':'ok'); }
  function hm(s){ return s.slice(8,10)+':'+s.slice(10,12); }
  function dayLabel(d){
    const dt=new Date(+d.slice(0,4), +d.slice(4,6)-1, +d.slice(6,8));
    return (+d.slice(4,6))+'/'+(+d.slice(6,8))+'('+WD[dt.getDay()]+')';
  }
  function el(tag, cls, text){ const e=document.createElement(tag);
    if(cls) e.className=cls; if(text!==undefined) e.textContent=text; return e; }
  async function load(keepMsg){
    if(!keepMsg) say('番組表を読み込み中…');
    try{
      const r=await fetch('api/guide',{credentials:'include'}); const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true);
        // 認証なしの運用(設定APIが無効)なら、最初の画面を Podcast にする
        if(r.status===403&&!location.hash&&window.fmrecShowTab) window.fmrecShowTab('podcast');
        return; }
      G=d; if(!keepMsg) say('');
      const keepSt=selSt.value;
      selSt.innerHTML='';
      const sids=new Set(G.programs.map(g=>g.sid));
      G.stations.filter(s=>sids.has(s.sid)).forEach(s=>{
        const o=el('option','',s.name+' ('+s.sid+')'); o.value=s.sid; selSt.appendChild(o); });
      if(keepSt && sids.has(keepSt)) selSt.value=keepSt;
      fillDays(true);
    }catch(e){ say('読み込み失敗: '+e,true); }
  }
  function fillDays(keep){
    const keepDay=keep?selDay.value:'';
    const days=[...new Set(G.programs.filter(g=>g.sid===selSt.value).map(g=>g.day))].sort();
    selDay.innerHTML='';
    days.forEach(d=>{ const o=el('option','',dayLabel(d)); o.value=d; selDay.appendChild(o); });
    // 既定は「まだ終わっていない番組がある最初の日」
    const first=days.find(d=>G.programs.some(g=>g.sid===selSt.value&&g.day===d&&!g.past));
    selDay.value=(keepDay&&days.includes(keepDay))?keepDay:(first||days[0]||'');
    render();
  }
  function render(){
    tbl.innerHTML='';
    const list=G.programs.filter(g=>g.sid===selSt.value&&g.day===selDay.value
                                 &&(chkPast.checked||!g.past));
    if(!list.length){ const tr=el('tr'); tr.appendChild(el('td','',
      chkPast.checked?'番組がありません':'この日はすべて放送済みです(「放送済みも表示」で表示)'));
      tbl.appendChild(tr); return; }
    list.forEach(g=>{
      const tr=el('tr', (g.past?'past ':'')+(g.skipped?'skipped ':'')
        +((g.recording||[]).length?'recording':''));
      tr.appendChild(el('td','tm',hm(g.start)+'-'+hm(g.end)));
      const td=el('td'); const tt=el('span','tt'+(g.has_detail?' has':''),g.title);
      tt.onclick=()=>toggleDetail(tr,g,tt); td.appendChild(tt);
      if(g.pfm) td.appendChild(el('span','pfm',g.pfm));
      const rec=(g.recording||[]);
      if(rec.length) td.appendChild(el('span','bd rc','● 録音中 '+rec.join(' / ')));
      else if(g.onair) td.appendChild(el('span','bd oa','放送中'));
      if(g.skipped) td.appendChild(el('span','bd sk','取消済み'));
      else if(g.booked.length&&!rec.length) td.appendChild(el('span','bd bk','予約済み '+g.booked.join(' / ')));
      if(g.manual&&!g.skipped) td.appendChild(el('span','bd mn','個別に指定'+(g.booked.length?'':'(反映待ち)')));
      // なぜ予約されたか(どのキーワードが、どの欄に当たったか)
      if(g.why&&g.why.kw&&!g.skipped){
        const w=el('span','why'); w.appendChild(el('b','','キーワード「'+g.why.kw+'」'));
        w.appendChild(document.createTextNode(' が'+g.why.where+'に一致'));
        if(g.why.snip) w.appendChild(el('span','snip',g.why.snip));
        td.appendChild(w);
      } else if('why' in g && !g.why && g.own && !g.manual && !g.past && !g.skipped){
        // 予約はあるが、いまの番組表ではどのキーワードにも当たらない
        td.appendChild(el('span','why','いまはどのキーワードにも当たっていません(以前の予約が残っています。次の予約の更新で取り消されます)'));
      }
      tr.appendChild(td);
      const ta=el('td','act');
      const btn=(label,cls,fn,dis,tip)=>{ const b=el('button',cls,label); b.onclick=fn;
        if(dis){ b.disabled=true; } if(tip) b.title=tip; ta.appendChild(b); };
      const canListen=window.fmrecLivePlay&&(G.fm||[]).indexOf(g.sid)>=0;
      if(rec.some(k=>k.indexOf('tuner')===0)&&canListen){
        // FM で録音中なら、その場で追いかけて聴ける。録音の頭からも聴ける
        btn('聴く','',()=>window.fmrecLivePlay(g.sid));
        if((G.full||[]).indexOf(g.sid)>=0) btn('最初から','sub',()=>window.fmrecLivePlay(g.sid,true));
      }else if(g.onair&&canListen){
        // 放送中: 空いているチューナーで聴ける(録音・取消のボタンも並べる)
        btn('聴く','',()=>window.fmrecLivePlay(g.sid));
        if(g.skipped) btn('取消を戻す','undo',()=>act('clear',g));
        else if(g.booked.length||g.manual) btn('取消','cancel',()=>{ if(confirm('「'+g.title+'」('+dayLabel(g.day)+' '+hm(g.start)+
          ')の録音を取り消しますか?\\nキーワードはそのまま残ります。')) act('skip',g); });
        else btn('録音','sub',()=>act('add',g));
      }else if(g.skipped){
        btn('取消を戻す','undo',()=>act('clear',g));
      }else if(g.booked.length||g.manual){
        btn('取消','cancel',()=>{ if(confirm('「'+g.title+'」('+dayLabel(g.day)+' '+hm(g.start)+
          ')の録音を取り消しますか?\\nキーワードはそのまま残ります。')) act('skip',g); });
      }else{
        const noTf=g.past&&g.ts_ng;
        btn('録音','',()=>act('add',g), noTf, noTf?'タイムフリー配信が無いため録れません':'');
        btn('毎週','sub',()=>weekly(g));
      }
      tr.appendChild(ta); tbl.appendChild(tr);
    });
  }
  // 番組名をタップすると、その下に詳細(出演者・番組内容・画像・番組サイト)を開く
  async function toggleDetail(tr,g,tt){
    const nx=tr.nextElementSibling;
    if(nx&&nx.classList.contains('det')){ nx.remove(); tt.classList.remove('open'); return; }
    tt.classList.add('open');
    const row=el('tr','det'), td=el('td'); td.colSpan=3; row.appendChild(td);
    tr.after(row);
    const meta=dayLabel(g.day)+' '+hm(g.start)+'-'+hm(g.end)+
      (g.ts_ng?' / タイムフリー配信なし':'');
    if(!g.has_detail){ td.appendChild(el('div','d-meta',meta+' / 番組の詳細情報はありません')); return; }
    td.appendChild(el('div','d-meta','読み込み中…'));
    try{
      const r=await fetch('api/program?pid='+encodeURIComponent(g.pid),{credentials:'include'});
      const d=await r.json(); td.innerHTML='';
      if(!r.ok||d.error){ td.appendChild(el('div','d-meta',d.error||('HTTP '+r.status))); return; }
      if(d.img){ const im=el('img'); im.src=d.img; im.alt=''; im.loading='lazy';
        im.onerror=()=>im.remove(); td.appendChild(im); }
      if(d.pfm) td.appendChild(el('div','d-pfm',d.pfm));
      if(d.desc) td.appendChild(el('div','d-desc',d.desc));
      if(d.url){ const a=el('a','d-link','番組サイトを開く ↗'); a.href=d.url;
        a.target='_blank'; a.rel='noopener noreferrer'; td.appendChild(a); }
      td.appendChild(el('div','d-meta',meta));
    }catch(e){ td.innerHTML=''; td.appendChild(el('div','d-meta','取得失敗: '+e)); }
  }
  async function post(path, body){
    if(busy){ say('処理中です。少し待ってください',true); return; }
    busy=true; tbl.querySelectorAll('button').forEach(b=>b.disabled=true);
    say('予約を更新中(数十秒かかります)…'); out.textContent='';
    try{
      const r=await fetch(path,{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); }
      else{ out.textContent=d.output||''; say(d.ok?'予約を更新しました':'予約処理でエラー',!d.ok); }
    }catch(e){ say('失敗: '+e,true); }
    busy=false;
    await load(true);
    if(window.fmrecReloadStatus) window.fmrecReloadStatus();
    if(window.fmrecReloadKeywords) window.fmrecReloadKeywords();
  }
  function act(op,g){ return post('api/manual',{op:op,pid:g.pid}); }
  function weekly(g){
    const kw=prompt('毎週録音するキーワード(番組名・出演者に部分一致)。\\n'+
      '局は「'+selSt.options[selSt.selectedIndex].text+'」に限定します。必要なら直してください。', g.kw);
    if(kw&&kw.trim()) return post('api/weekly',{sid:g.sid,kw:kw.trim()});
  }
  selSt.onchange=()=>fillDays(false); selDay.onchange=render; chkPast.onchange=render;
  document.getElementById('gd-reload').onclick=()=>load(false);
  load();
})();
</script>
"""

def write_index(out_dir, base_url, feed_title, main_feeds, station_feeds,
                program_feeds, keyword_feeds=()):
    """フィード一覧の index.html を生成する。"""
    def podcast_link(fname):
        # podcast:// スキームは iOS/macOS の純正Podcastアプリを直接開く
        http = f"{base_url}/{fname}"
        pod = re.sub(r"^https?://", "podcast://", http)
        # podcast:// はアプリ側で http:// に置き換えられる(macOS で確認)。
        # https で配信している場合に備えて、URL をコピーするボタンも付ける
        return (f'<a class="sub" href="{escape(pod)}">Podcastで購読</a> '
                f'<button class="copy" data-url="{escape(http)}">URLをコピー</button> '
                f'<a class="url" href="{escape(http)}">{escape(fname)}</a>')

    def section(title, feeds):
        if not feeds:
            return ""
        rows = "".join(
            f"<li><span class=\"name\">{escape(name)}</span>"
            f"<span class=\"n\">{n}件</span> {podcast_link(fname)}</li>"
            for name, fname, n in feeds if n > 0)
        return f"<h2>{escape(title)}</h2><ul>{rows}</ul>"

    # ページ題名(タブ名を後ろに付ける)を JS に渡す。f-string の {} の中に
    # バックスラッシュを書けない(Python 3.8)ので先に作っておく
    title_js = json.dumps(feed_title, ensure_ascii=False).replace("</", "<\\/")
    html = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(feed_title)}</title>
<link rel="icon" id="favicon" href="podcast.png">
<link rel="apple-touch-icon" href="podcast.png">
<style>{PAGE_CSS}</style></head><body>
{PLAYER_HTML}
<header class="top">
<h1>{escape(feed_title)}</h1>
<nav class="tabs">
<a href="#guide" data-tab="guide">番組表</a>
<a href="#keywords" data-tab="keywords">キーワード</a>
<a href="#live" data-tab="live">聴く</a>
<a href="#status" data-tab="status">予約状況<span class="dot" id="st-dot">!</span></a>
<a href="#podcast" data-tab="podcast">Podcast</a>
</nav>
</header>

<section class="tab" id="tab-guide">
{GUIDE_SECTION}
</section>

<section class="tab" id="tab-live">
{LIVE_SECTION}
</section>

<section class="tab" id="tab-status">
<h2>録音・予約の状況 <button id="st-reload" class="reload">↻ 更新</button></h2>
<pre id="st-out">読み込み中…</pre>
</section>

<section class="tab" id="tab-podcast">
<p class="hint">「Podcastで購読」をタップすると純正Podcastアプリに登録されます。登録した番組が更新されない・開けないときは、「URLをコピー」で<code>https://</code> のURLをコピーし、Podcastアプリに直接貼り付けて登録してください(Mac: メニューの「ファイル」→「URLで番組をフォロー」/ iPhone: ライブラリ右上の「…」→「URLで番組をフォロー」)。「Podcastで購読」はアプリ側で<code>http://</code> に置き換えられることがあり、その場合は届きません。</p>
{section("まとめて聴く", main_feeds)}
{section("キーワード別", keyword_feeds)}
{section("番組別", sorted(program_feeds))}
{section("放送局別", sorted(station_feeds))}

<h2>フィードの再生成</h2>
<div class="btns">
<button id="pc-run">フィードを再生成</button>
<span id="pc-msg" class="msg"></span>
</div>
<p class="hint">録音完了時に自動更新されますが、局ロゴやアイコンを変えたとき、ファイルを手で消したときなどに手動で作り直せます。生成後はこのページを再読み込みしてください。</p>
<pre id="pc-out" class="term"></pre>
</section>

<section class="tab" id="tab-keywords">
<h2>録音キーワード</h2>
<div id="kw-box">
<p class="hint">1行1キーワード(番組名・出演者・番組内容に部分一致)。<code>@局ID</code> で局限定、<code>-語</code> で除外、行頭 <code>!</code> は全体除外、<code>once</code> で1日1回(再放送除外)、<code>time=06:00-07:00</code> で時間帯、<code>nofeed</code> でキーワード別フィードを作らない、行頭 <code>#</code> はコメント。</p>
<textarea id="kw" rows="16" spellcheck="false" placeholder="読み込み中…"></textarea>
<div class="btns">
<button id="kw-save">保存</button>
<button id="kw-sched">保存して予約を更新</button>
<span id="kw-msg" class="msg"></span>
</div>
<pre id="kw-out" class="term"></pre>
</div>
</section>
<script>
// タブ切り替え。URL の #guide などで開くタブを決める(ブックマーク可)。
// 既定は番組表。設定API(Basic認証)が使えない運用では Podcast を既定にする
(function(){{
  const tabs=[...document.querySelectorAll('nav.tabs a')];
  function show(name){{
    if(!document.getElementById('tab-'+name)) name='guide';
    tabs.forEach(a=>a.classList.toggle('on', a.dataset.tab===name));
    document.querySelectorAll('section.tab').forEach(s=>
      s.classList.toggle('on', s.id==='tab-'+name));
    if(name==='live'&&window.fmrecLiveTab) window.fmrecLiveTab();
    // タブの題名(再生中は「聴く」側が再生中の番組名で上書きする)
    const a=tabs.find(x=>x.dataset.tab===name);
    window.fmrecBaseTitle={title_js}
      +(a?' - '+a.firstChild.textContent:'');
    if(!window.fmrecPlaying) document.title=window.fmrecBaseTitle;
  }}
  window.fmrecShowTab=show;
  window.addEventListener('hashchange', ()=>show(location.hash.slice(1)));
  show(location.hash.slice(1)||'guide');
}})();
// 「URLをコピー」: クリップボードへ。使えない環境では選択状態にして表示
document.querySelectorAll('button.copy').forEach(function(b){{
  b.addEventListener('click', function(){{
    const url=b.dataset.url;
    const done=function(){{ b.textContent='コピーしました'; b.classList.add('done');
      setTimeout(function(){{ b.textContent='URLをコピー'; b.classList.remove('done'); }}, 2000); }};
    const fallback=function(){{
      const t=document.createElement('textarea'); t.value=url;
      t.style.position='fixed'; t.style.opacity='0'; document.body.appendChild(t);
      t.select(); let ok=false; try{{ ok=document.execCommand('copy'); }}catch(e){{}}
      document.body.removeChild(t);
      if(ok) done(); else window.prompt('このURLをコピーしてください', url);
    }};
    if(navigator.clipboard && window.isSecureContext){{
      navigator.clipboard.writeText(url).then(done, fallback);
    }} else {{ fallback(); }}
  }});
}});
(function(){{
  const ta=document.getElementById('kw'), msg=document.getElementById('kw-msg'),
        out=document.getElementById('kw-out');
  const api=p=>fetch('api/'+p, {{credentials:'include'}});
  function say(t,err){{ msg.textContent=t; msg.className='msg '+(err?'err':'ok'); }}
  const st=document.getElementById('st-out');
  async function loadStatus(){{
    st.textContent='読み込み中…';
    try{{ const r=await api('status'); const d=await r.json();
      st.textContent=d.error||d.text||'(出力なし)';
      // 録音失敗の警告行(!!!)があれば目立たせる
      const warn=/!!!/.test(st.textContent);
      st.classList.toggle('warn', warn);
      document.getElementById('st-dot').classList.toggle('on', warn); }}
    catch(e){{ st.textContent='取得失敗: '+e; }}
  }}
  document.getElementById('st-reload').onclick=loadStatus;
  window.fmrecReloadStatus=loadStatus;
  loadStatus();
  const pmsg=document.getElementById('pc-msg'), pout=document.getElementById('pc-out');
  document.getElementById('pc-run').onclick=async()=>{{
    pmsg.textContent='生成中…'; pmsg.className='msg ok'; pout.textContent='';
    try{{
      const r=await fetch('api/podcast',{{method:'POST',credentials:'include'}});
      const d=await r.json();
      if(!r.ok||d.error){{ pmsg.textContent=d.error||('HTTP '+r.status); pmsg.className='msg err'; return; }}
      pout.textContent=d.output||'(出力なし)';
      pmsg.textContent=d.ok?'生成しました(ページを再読み込みすると一覧が更新されます)':'生成でエラー';
      pmsg.className='msg '+(d.ok?'ok':'err');
    }}catch(e){{ pmsg.textContent='失敗: '+e; pmsg.className='msg err'; }}
  }};
  function loadKeywords(){{
    return api('keywords').then(r=>r.json()).then(d=>{{
      if(d.error){{ ta.value=''; ta.placeholder=d.error; ta.disabled=true;
        document.querySelectorAll('.btns button').forEach(b=>b.disabled=true); return; }}
      ta.value=d.text||'';
    }}).catch(e=>say('読み込み失敗: '+e,true));
  }}
  window.fmrecReloadKeywords=loadKeywords;
  loadKeywords();
  async function save(){{
    say('保存中…');
    const r=await fetch('api/keywords',{{method:'POST',credentials:'include',
      headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{text:ta.value}})}});
    const d=await r.json();
    if(!r.ok||d.error){{ say(d.error||('HTTP '+r.status),true); return false; }}
    say('保存しました'); return true;
  }}
  document.getElementById('kw-save').onclick=save;
  document.getElementById('kw-sched').onclick=async()=>{{
    if(!await save()) return;
    say('予約を更新中(番組表取得に数十秒かかります)…'); out.textContent='';
    const r=await fetch('api/schedule',{{method:'POST',credentials:'include'}});
    const d=await r.json();
    if(!r.ok||d.error){{ say(d.error||('HTTP '+r.status),true); return; }}
    out.textContent=d.output||'(出力なし)'; say(d.ok?'予約を更新しました':'予約処理でエラー',!d.ok);
    loadStatus();
  }};
}})();
</script>
</body></html>"""
    (out_dir / "index.html").write_text(html, encoding="utf-8")


if __name__ == "__main__":
    main()
