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
        'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:fmrec="https://github.com/tomolab/fmrec">',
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
            f'<title>{escape(it.get("mark", "") + it["title"])}</title>',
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
        ]
        # 同じ回を FM と radiko の両方で録っていれば、もう片方(画面の「再生」タブで選べる。
        # Podcast アプリは知らない要素として無視する)
        for a in it.get("alt", []):
            parts.append(f'<fmrec:alt url="{escape(a["url"])}" guid="{escape(a["guid"])}" '
                         f'duration="{fmt_duration(a["duration"])}" art="{escape(a.get("art", ""))}"/>')
        parts.append('</item>')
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
    schedule_programs.py と同じ書式(@局 / -除外 / !共通除外 / time= / in=)を解釈する。
    once は予約時の重複回避なのでフィードでは無視。
    追加トークン: nofeed=この行のフィードを作らない(feed は旧版互換で無視)。
    戻り値: (defs, global_nots)
      defs: [dict(kw, stations(set|None), nots, times, fields, force, suppress), ...]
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
        fields = ("title", "cast", "desc")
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
            elif low.startswith("in="):
                # 当てる欄(番組名 / 出演者 / 番組説明)。知らない名前があれば無視
                names = {x.strip() for x in low[3:].split(",") if x.strip()}
                if names and names <= {"title", "cast", "desc"}:
                    fields = tuple(x for x in ("title", "cast", "desc")
                                   if x in names)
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
                         "times": times, "fields": fields, "force": force,
                         "suppress": suppress})
    return defs, global_nots


def keyword_hit(d, global_nots, info, station, air):
    """1エピソードがキーワード定義 d にマッチするか。
    info: {"title": 番組名, "cast": 出演者, "desc": 番組説明}。air: 放送開始(datetime|None)"""
    if any(ng in " ".join(info.values()) for ng in global_nots):
        return False
    text = " ".join(info[x] for x in d["fields"])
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

    # FM の録音が本当に録れたかを確かめる(fm_watch.py)。調べられなくても
    # フィードはいつもどおり作る
    fm_miss, fw = [], None
    try:
        sys.path.insert(0, str(BASE_DIR))
        import fm_watch as fw
        import schedule_programs as sp
        fm_miss = fw.check(
            sp.load_schedule(),
            sp.load_stations(Path(os.environ.get(
                "FMREC_STATIONS", BASE_DIR / "stations.conf"))),
            [(p.name, parse_air_datetime(p.name), m["duration"])
             for p, m in files_meta_all])
    except (Exception, SystemExit) as e:
        print(f"注意: FM 録音の確認ができませんでした: {e}", file=sys.stderr)

    # FM/radiko の二重録音を1つにまとめる(FM優先、FM途中切れ時radiko)
    if dedup:
        keep = {id(p) for p, _ in dedup_fm_priority(files_meta_all)}
        files_meta = [(p, m) for p, m in files_meta_all if id(p) in keep]
    else:
        files_meta = files_meta_all

    # 同じ回の FM 録音と radiko 録音を結びつける。局が同じで、放送時間が重なり、
    # 番組名が同じか片方がもう片方の頭と一致するもの(radiko の番組表では
    # 「〇〇_8時～9時」のように1時間ごとの別番組になっていることがある)。
    # radiko は分かれて録れることがあるので、FM 1本に radiko 数本が付くこともある
    def name_parts(p):
        m = re.match(r"(.*)_([^_]+)_(?:radiko|FM[\d.]+MHz)_", p.stem)
        return (m.group(1), m.group(2)) if m else (p.stem, "")
    def same_prog(a, b):
        return a == b or a.startswith(b + "_") or b.startswith(a + "_")
    pairs = {}
    for p, meta in files_meta_all:
        method, _ = parse_filename(p.name)
        air = parse_air_datetime(p.name)
        if method in ("fm", "radiko") and air:
            end = air + timedelta(seconds=meta.get("duration", 0) or 0)
            pt, st_ = name_parts(p)
            pairs.setdefault(st_, []).append((p, meta, method, air, end, pt))

    def alt_of(p):
        pt0, st0 = name_parts(p)
        mine = next((x for x in pairs.get(st0, []) if x[0] == p), None)
        if not mine:
            return []
        _, _, k0, s0, e0, _ = mine
        out = []
        for q, m, k, s1, e1, pt in pairs[st0]:
            if q == p or k == k0 or not same_prog(pt0, pt):
                continue
            # 開始が同じか、片方の開始がもう片方の放送中に入る
            if s1 == s0 or s0 <= s1 < e0 or s1 <= s0 < e1:
                out.append((s1, q, m))
        return [(q, m) for _, q, m in sorted(out, key=lambda x: x[0])]

    def to_item(p, meta, with_alt=True):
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
        d = {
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
        # Podcast で聴いていても、FM が録れていないと気づけるように印を付ける
        x = fw.find(fm_miss, p.name, air) if fm_miss else None
        if x:
            if x["kind"] == "none":
                d["mark"] = "【FM録れず】"
                note = "FM の録音がありません。これは radiko の録音です。"
            else:
                d["mark"] = "【FM途中まで】"
                note = f"FM の録音は途中まで({x['min']}/{x['want']}分)です。"
                if "_radiko_" in p.name:
                    note += "これは radiko の録音です。"
            d["desc"] = note + "\n" + description
        if with_alt:
            alt = [to_item(q, m, False) for q, m in alt_of(p)]
            if alt:
                d["alt"] = alt
        return d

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
            texts.append(({"title": meta["title"] or "",
                           "cast": meta["artist"] or "",
                           "desc": meta["comment"] or ""},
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

    # 番組表の局を選ぶボタンに使う、局ロゴの小さな画像
    logos = station_thumbs(out_dir, Path(os.environ.get(
        "FMREC_STATIONS", BASE_DIR / "stations.conf")))

    # 購読用の一覧ページ(index.html)。スマホのブラウザで開き、
    # 「Podcastで購読」リンクをタップすると純正Podcastアプリに登録できる
    write_index(out_dir, base_url, feed_title,
                [("すべて", "feed.xml", len(all_items)),
                 ("FM録音のみ", "feed_fm.xml", len(fm_items)),
                 ("radiko録音のみ", "feed_radiko.xml", len(radiko_items))],
                station_feeds, program_feeds, keyword_feeds,
                app_name=conf.get("PODCAST_APP_NAME", "") or "fmrec",
                logos=logos)


def station_thumbs(out_dir, stations_path):
    """番組表の局ボタンに使う局ロゴを選ぶ。
    1. radiko の元の画像 stationlogo_<局名>.png(fetch_logos.py が保存)があればそれ
    2. 無ければ、Podcast 用の logo_<局名>.png(ラジオの絵と合成した 1400px の正方形)
       からロゴの部分だけを切り出した小さな画像 stlogo_<局名>.png を作る
       (元が新しくなったときだけ作り直す)
    返り値: {局ID: 画像のファイル名}(ロゴが無い局は含めない)"""
    try:
        from PIL import Image
    except ImportError:
        Image = None
    res = {}
    if not stations_path.is_file():
        return res
    for line in stations_path.read_text(encoding="utf-8").splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) < 3:
            continue
        sid, name = parts[0], parts[2]
        safe = re.sub(r'[^\w\-]', '_', name)
        if (out_dir / f"stationlogo_{safe}.png").is_file():
            res[sid] = f"stationlogo_{safe}.png"
            continue
        src, dst = out_dir / f"logo_{safe}.png", out_dir / f"stlogo_{safe}.png"
        if not src.is_file():
            continue
        if Image is None:          # Pillow が無ければ大きいまま使う
            res[sid] = src.name
            continue
        try:
            if not dst.is_file() or dst.stat().st_mtime < src.stat().st_mtime:
                im = Image.open(src).convert("RGB")
                w, h = im.size
                # ラジオの絵と合成したもの(角が白でない)は、下の白いパネルを切り出す
                if im.getpixel((w // 20, h // 20)) != (255, 255, 255):
                    im = im.crop((int(w * .13), int(h * .72), int(w * .87), int(h * .935)))
                # 余白の白を詰める(少しだけ残す)
                bg = Image.new("RGB", im.size, (255, 255, 255))
                from PIL import ImageChops
                box = ImageChops.difference(im, bg).convert("L").point(
                    lambda v: 255 if v > 24 else 0).getbbox()
                if box:
                    m = max(4, (box[3] - box[1]) // 10)
                    im = im.crop((max(0, box[0] - m), max(0, box[1] - m),
                                  min(im.width, box[2] + m), min(im.height, box[3] + m)))
                im.thumbnail((320, 96), Image.LANCZOS)
                im.save(dst, "PNG", optimize=True)
            res[sid] = dst.name
        except Exception as e:     # 作れなくても番組表は使える(文字だけのボタン)
            print(f"注意: 局ロゴの縮小に失敗 ({name}): {e}", file=sys.stderr)
    return res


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
 --listen:#0f7b4f; --listen-text:#fff; --accent:#8250df; --accent-weak:#f1e8ff;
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
  --listen:#4cc38a; --listen-text:#06281a; --accent:#b18cff; --accent-weak:#2a1d48;
  --onair:#ff9a4a; --onair-weak:#3b2410;
  --code-bg:#222a34; --term-bg:#0b0f14; --term-text:#d6dde5;
 }
}
*{box-sizing:border-box}
body{font-family:-apple-system,"Hiragino Sans",sans-serif;
 margin:0 max(1.1em,env(safe-area-inset-right)) 2em max(1.1em,env(safe-area-inset-left));line-height:1.7;
 background:var(--bg);color:var(--text);-webkit-text-size-adjust:100%}
a{color:var(--primary)}
h1{font-size:1.25em} h2{font-size:1.05em;margin:1.4em 0 .5em;color:var(--text);
 padding-bottom:.25em;border-bottom:1px solid var(--line)}
.hint{font-size:.85em;color:var(--muted)}
code{background:var(--code-bg);color:var(--text);padding:0 .3em;border-radius:.25em;font-size:.9em}

/* 上部のタブ */
header.top{position:sticky;top:0;z-index:10;background:var(--bg);margin:0 -1.1em;
 padding:calc(.5em + env(safe-area-inset-top)) 1.1em 0;border-bottom:1px solid var(--line)}
header.top h1{margin:.1875rem 0 .3125rem;height:2.125rem;display:flex;align-items:center;gap:.4em;font-size:1.45em;font-weight:800;letter-spacing:-.02em;line-height:1.3}
header.top h1 img{width:2rem;height:2rem;border-radius:.45rem;flex:none}
nav.tabs{display:flex}
nav.tabs a{flex:1;text-align:center;padding:.55em .05em;text-decoration:none;color:var(--muted);
 font-size:.88em;border-bottom:3px solid transparent;white-space:nowrap}
nav.tabs a.on{color:var(--primary);border-color:var(--primary);font-weight:700}
nav.tabs .dot{display:none;color:#fff;background:var(--danger);border-radius:1em;font-size:.7em;
 padding:0 .45em;margin-left:.2em;vertical-align:.1em}
nav.tabs .dot.on{display:inline}
nav.tabs svg{display:none;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
section.tab{display:none} section.tab.on{display:block}
section.tab > h2:first-child{margin-top:.9em}

/* ボタン共通 */
button{font:inherit;cursor:pointer}
.btns{margin:.7em 0} .btns button{background:var(--primary);color:var(--primary-text);border:0;
 padding:.55em 1.1em;border-radius:.5em;font-size:.95em;font-weight:600;margin:0 .5em .3em 0}
.btns button:disabled,button:disabled{background:var(--line)!important;color:var(--faint)!important;
 border-color:var(--line)!important;cursor:default}
button.reload{background:var(--card);color:var(--primary);border:1px solid var(--primary);
 border-radius:.5em;font-size:.8rem;font-weight:600;padding:.4em 1em;margin:0 0 0 .6em;
 vertical-align:middle}
/* 更新ボタンは右端にそろえる */
h2.hd{display:flex;align-items:center;justify-content:space-between;gap:.6em}
.gd-ctl{display:flex;flex-wrap:wrap;align-items:center}
.gd-ctl #gd-reload{margin-left:auto}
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
#st-msg:empty{display:none}
#st-sum{color:var(--muted);font-size:.9em;margin:.2em 0 .7em}
#st-new h3{font-size:.95em;margin:1.3em 0 .45em}
.st-box{background:var(--card);border:1px solid var(--line);border-radius:.6em;overflow:hidden}
.st-warn{background:var(--danger-weak);border:1px solid var(--danger);border-radius:.6em;padding:.6em .8em;margin:0 0 .7em;font-size:.9em}
.st-warn b{color:var(--danger)} .st-warn div{overflow-wrap:anywhere}
.st-now{border-color:var(--danger);padding:.7em .8em;margin-bottom:.6em}
.st-now .hd1{display:flex;align-items:center;gap:.5em;flex-wrap:wrap;font-size:.85em}
.st-now .left{margin-left:auto} .st-now .st-mt{font-size:.85em;margin:.2em 0 .3em;font-variant-numeric:tabular-nums}
.st-now .ti{font-weight:700;margin:.3em 0;line-height:1.45;overflow-wrap:anywhere}
.st-bar{height:5px;border-radius:3px;background:var(--line);overflow:hidden} .st-bar i{display:block;height:100%;background:var(--danger)}
.st-tn{display:flex;gap:.7em;align-items:baseline;padding:.5em .8em;border-bottom:1px solid var(--line2);font-size:.9em}
.st-tn:last-child{border-bottom:0} .st-tn .nm{font-weight:600;flex:none;width:6.2em}
.st-tn .v{flex:1;min-width:0;color:var(--muted)} .st-tn .v small{display:block}
.st-tn .v b{color:var(--ok);font-weight:600} .st-tn .v b.r{color:var(--danger)}
details.st-day{margin-top:.6em}
details.st-day summary{cursor:pointer;padding:.55em .8em;font-weight:700}
details.st-day summary span{color:var(--muted);font-weight:500;font-size:.85em;margin-left:.6em}
.st-it{display:flex;gap:.7em;padding:.6em .8em;border-top:1px solid var(--line2);align-items:flex-start}
.st-it .tm{flex:none;width:2.9em;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.4}
.st-it .tm small{display:block;font-weight:400;color:var(--muted)}
.st-it .bd1{flex:1;min-width:0}
.st-it .ti{font:inherit;font-weight:600;line-height:1.4;display:block;width:100%;text-align:left;background:none;border:0;padding:0;color:var(--text);overflow-wrap:anywhere}
.st-it .ti:after{content:"▼";display:inline-block;margin-left:.4em;color:var(--primary);font-size:.95em;line-height:1} .st-it.op .ti:after{content:"▲"}
.st-it.sk .ti{text-decoration:line-through;color:var(--faint)}
.st-mt{display:flex;flex-wrap:wrap;align-items:center;gap:.35em;margin-top:.3em;font-size:.78em;color:var(--muted)}
.st-lg{background:#fff;height:1.7em;padding:1px 3px;border-radius:.25em;display:inline-flex;align-items:center} .st-lg img{height:100%;max-width:5.5em;object-fit:contain}
.st-tag{border-radius:.8em;padding:.05em .6em;font-weight:600;background:var(--ok-weak);color:var(--ok)}
.st-tag.rk{background:var(--primary-weak);color:var(--primary)} .st-tag.no{background:var(--onair-weak);color:var(--onair)}
.st-tag.rec{background:var(--danger-weak);color:var(--danger)}
.st-kw{font-size:.78em;color:var(--muted);margin-top:.25em;line-height:1.5;overflow-wrap:anywhere} .st-kw b{color:var(--accent);font-weight:600}
.st-dt{display:none;margin-top:.45em;font-size:.82em;color:var(--muted);line-height:1.6;overflow-wrap:anywhere} .st-it.op .st-dt{display:block}
.st-dt .pt{display:flex;gap:.5em;align-items:center;border-top:1px solid var(--line2);padding:.35em 0} .st-dt .pt span{flex:1;min-width:0}
.st-b{flex:none;background:var(--card);color:var(--danger);border:1px solid var(--danger);border-radius:.45em;padding:.25em .75em;font-size:.82rem;font-weight:600;white-space:nowrap}
.st-b.go{background:var(--listen);color:var(--listen-text);border-color:var(--listen)} .st-b.un{color:var(--muted);border-color:var(--line)}
.st-now .bs{display:flex;gap:.5em;margin-top:.6em}
#st-raw{margin:1.2em 0} #st-raw summary{cursor:pointer;color:var(--primary);font-size:.85em;font-weight:600}
#st-out{background:var(--card);color:var(--text);font-size:.78em;padding:.7em;border-radius:.5em;
 white-space:pre-wrap;line-height:1.5;border:1px solid var(--line)}
#rk-pause{display:none;margin:.6em 0;padding:.6em .8em;border-radius:.5em;font-size:.9em;
 background:var(--danger-weak);border:1px solid var(--danger)} #rk-pause.on{display:block}
#rk-pause details{margin-top:.2em} #rk-pause .fm{margin-top:.5em} #rk-pause b+.fm{margin-top:0}
#rk-pause .ok{float:right;margin-left:.6em;background:var(--card);color:var(--primary);border:1px solid var(--primary);
 border-radius:1em;padding:.2em .8em;font-size:.9em;font-weight:600}
#rk-pause ul{margin:.3em 0 0;padding-left:1.2em}
#st-out.warn{background:var(--danger-weak);border:2px solid var(--danger)}

/* 時間割 */
#tt-list{margin:.4em 0} #tt-list li{display:flex;align-items:center;gap:.6em}
#tt-list .tx{flex:1;min-width:0;overflow-wrap:anywhere} #tt-list .tx b{display:block} #tt-list small{color:var(--muted);display:block}
#tt-form{background:var(--card);border:1px solid var(--line);border-radius:.5em;padding:.7em .8em}
#tt-form .r{display:flex;flex-wrap:wrap;gap:.4em;align-items:center;margin:.35em 0}
#tt-form input,#tt-form select{font-size:16px;padding:.35em .4em;background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.4em;max-width:100%}
#tt-form input[type=text]{flex:1;min-width:9em}
#tt-form .d{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.4em;padding:.4em 0;width:2.4em;font-weight:600}
#tt-form .d.on{background:var(--primary);color:#fff;border-color:var(--primary)}
.tt-del{background:var(--card);color:var(--danger);border:1px solid var(--danger);border-radius:.4em;padding:.3em .8em;font-weight:600;white-space:nowrap}

/* キーワード */
.kw-add{display:flex;gap:.5em;margin:.2em 0 .5em}
.kw-add input,.kw-ed input,.kw-ed select{font-size:16px;padding:.5em .65em;background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.55em;min-width:0}
.kw-add input{flex:1} .kw-add input:focus,.kw-ed input:focus{outline:2px solid var(--primary);border-color:transparent}
.kw-add button{flex:none;background:var(--primary);color:var(--primary-text);border:0;border-radius:.55em;font-weight:700;padding:.5em 1.1em}
.kw-c{border-top:1px solid var(--line2)} .kw-c:first-child{border-top:0}
.kw-h{display:flex;gap:.7em;align-items:flex-start;width:100%;text-align:left;background:none;border:0;color:var(--text);padding:.65em .8em}
.kw-h .no{flex:none;width:1.75em;height:1.75em;border-radius:50%;background:var(--accent-weak);color:var(--accent);font-size:.8em;font-weight:700;display:flex;align-items:center;justify-content:center;margin-top:.05em}
.kw-h .bd1{flex:1;min-width:0} .kw-h .wd{display:block;font-weight:700;line-height:1.45;overflow-wrap:anywhere}
.kw-h .wd:after{content:"▼";display:inline-block;margin-left:.4em;color:var(--primary);font-size:.95em;line-height:1} .kw-c.op .wd:after{content:"▲"}
.kw-h .nx{display:block;font-size:.78em;color:var(--muted);margin-top:.25em;line-height:1.45;overflow-wrap:anywhere}
.kw-h .ct{flex:none;font-size:.8em;font-weight:700;border-radius:1em;padding:.1em .75em;background:var(--ok-weak);color:var(--ok);white-space:nowrap}
.kw-h .ct.z{background:var(--line2);color:var(--faint)}
.kw-tg{display:flex;flex-wrap:wrap;gap:.35em;align-items:center;margin-top:.3em;font-size:.78em} .kw-tg:empty{display:none}
.kw-tg .t{border-radius:.8em;padding:.05em .65em;font-weight:600;background:var(--primary-weak);color:var(--primary)} .kw-tg .t.x{background:var(--danger-weak);color:var(--danger)}
.kw-c.pz .wd{color:var(--faint)} .kw-c.pz .no{background:var(--line2);color:var(--faint)}
.kw-ed{display:none;padding:.2em .8em .9em;font-size:.9em} .kw-c.op .kw-ed{display:block} .kw-c.op{background:var(--bg)}
.kw-ed .f{margin-top:.75em} .kw-ed .f>b{display:block;font-size:.85em;color:var(--muted);font-weight:600;margin-bottom:.25em}
.kw-ed input[type=text]{width:100%}
.kw-sts{display:flex;flex-wrap:wrap;gap:.4em} .kw-sts button{background:var(--card);color:var(--muted);border:1px solid var(--line);border-radius:1em;padding:.2em .8em;font-size:.88em}
.kw-sts button.on{background:var(--primary);color:var(--primary-text);border-color:var(--primary);font-weight:700}
.kw-ed label{display:flex;align-items:center;gap:.55em;padding:.25em 0} .kw-ed input[type=checkbox]{width:1.25em;height:1.25em;accent-color:var(--primary);flex:none}
.kw-ed input[type=time]{color-scheme:light dark}
.kw-ops{display:flex;flex-wrap:wrap;gap:.45em;margin-top:.9em} .kw-ops button{background:var(--card);color:var(--primary);border:1px solid var(--primary);border-radius:.45em;padding:.3em .8em;font-size:.9em;font-weight:600}
.kw-ops button.d{color:var(--danger);border-color:var(--danger);margin-left:auto}
#kw-ng{display:flex;flex-wrap:wrap;gap:.4em;margin:.3em 0 .6em} #kw-ng:empty{display:none}
#kw-ng button{background:var(--danger-weak);color:var(--danger);border:0;border-radius:1em;padding:.2em .8em;font-size:.88em;font-weight:600}
#kw-box h3{font-size:.95em;margin:1.4em 0 .3em}
#kw-bar{display:none;position:sticky;bottom:calc(var(--tabs-h,0px) + .5em);z-index:5;margin-top:.8em;padding:.6em .8em;align-items:center;gap:.5em;flex-wrap:wrap;
 background:var(--card);border:2px solid var(--primary);border-radius:.7em;box-shadow:0 3px 12px rgba(0,0,0,.18)} #kw-bar.on{display:flex}
body.playing #kw-bar{bottom:calc(var(--tabs-h,0px) + 10em)}
#kw-bar b{flex:1 1 auto;font-size:.9em} #kw-bar button{border-radius:.5em;padding:.5em .9em;font-size:.9em;font-weight:700;border:1px solid var(--primary);background:var(--primary);color:var(--primary-text)}
#kw-bar button.s{background:var(--card);color:var(--muted);border-color:var(--line)}
#kw-raw,#kw-res,#tt-new{margin:1em 0} #kw-raw>summary,#kw-res>summary,#tt-new>summary{cursor:pointer;color:var(--primary);font-size:.9em;font-weight:600}
#tt-new[open]>summary{margin-bottom:.5em}
#kw-box textarea{width:100%;font:.95em/1.55 ui-monospace,Menlo,monospace;padding:.6em;
 background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:.5em}
#kw-box textarea:focus{outline:2px solid var(--primary);border-color:transparent}

/* 番組表 */
.gd-ctl select{font-size:1em;padding:.35em .4em;margin:.2em .4em .4em 0;background:var(--card);
 color:var(--text);border:1px solid var(--line);border-radius:.4em}
.gd-ctl label{font-size:.85em;color:var(--muted);white-space:nowrap}
/* 番組表の局ボタン(局ロゴ)。多いときは横にずらして選ぶ */
#gd-sts{display:flex;gap:.45em;overflow-x:auto;padding:.15em .1em .45em;margin-top:.8em;-webkit-overflow-scrolling:touch;scrollbar-width:thin}
#gd-sts button{flex:none;width:6.6em;padding:2px;background:transparent;color:var(--muted);
 border:2px solid transparent;border-radius:0;display:flex;flex-direction:column;align-items:center;gap:.2em;
 font-size:.75rem;font-weight:600;line-height:1.25}
#gd-sts .lg{width:100%;height:2.4rem;background:#fff;display:flex;align-items:center;
 justify-content:center;overflow:hidden;color:#1d2530;font-size:.85rem;font-weight:700}
#gd-sts .lg img{max-width:100%;max-height:100%;object-fit:contain}
#gd-sts .nm{max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#gd-sts button.on{border-color:var(--primary);color:var(--primary)}
#gd-st{display:none}
#gd-nowbox{display:none;margin:.1em 0 .45em;gap:.5em;align-items:stretch} #gd-nowbox.on{display:flex}
#gd-nowrk{background:var(--card);color:var(--listen);border:1px solid var(--listen);border-radius:.5em;
 font-weight:700;padding:.5em 1em;flex:none}
#gd-now{background:var(--listen);color:var(--listen-text);border:1px solid var(--listen);border-radius:.5em;
 padding:.45em 1em;font-size:.95em;font-weight:700;max-width:100%;text-align:left;line-height:1.35}
#gd-now .np{display:block;font-weight:500;font-size:.85em;opacity:.9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#gd{width:100%;border-collapse:collapse;font-size:.9em;background:var(--card);
 border:1px solid var(--line);border-radius:.6em;overflow:hidden}
#gd td{border-bottom:1px solid var(--line2);padding:.55em .45em;vertical-align:top}
#gd tr:last-child td{border-bottom:0}
#gd td.tm{white-space:nowrap;color:var(--muted);width:6.3em;font-variant-numeric:tabular-nums}
#gd .tt{cursor:pointer;font-weight:600}
#gd .tt.has:after{content:"▼";display:inline-block;margin-left:.4em;color:var(--primary);font-size:.95em;line-height:1}
#gd .tt.has.open:after{content:"▲"}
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
#gd td.act button.listen{background:var(--listen);color:var(--listen-text);border-color:var(--listen)}
#gd td.act button.listen2{background:var(--card);color:var(--listen);border-color:var(--listen)}
#gd td.act button.cancel{background:var(--card);color:var(--danger);border-color:var(--danger)}
#gd td.act button.undo{background:var(--card);color:var(--muted);border-color:var(--line)}
#gd tr.det td{background:var(--primary-weak);padding:.7em .8em;font-size:.92em;line-height:1.65}
#gd tr.det img{float:right;width:min(240px,45%);height:auto;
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
#lv-player #lv-art{display:none;width:auto;height:auto;max-width:min(34vw,9em);max-height:5.7em;flex:none;margin-left:-.8em}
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
#lv-seek.live #lv-fwd,#lv-seek.live #lv-tolive{display:none}
#lv-seek input{flex:1;min-width:0;accent-color:var(--primary)}
#lv-player #lv-seek button{color:var(--primary);border-color:var(--primary);padding:.3em .5em;white-space:nowrap}
body.playing.seeking{padding-bottom:12em}
#lv li{display:flex;align-items:center;gap:.6em}
#lv .bt{display:flex;flex-direction:column;gap:.3em}
#lv .lt{flex:1;min-width:0}
#lv img.pic{width:5.4em;height:3.4em;object-fit:cover;flex:none;background:var(--line2)}
#lv .fq{color:var(--faint);font-size:.85em;margin-left:.4em;font-variant-numeric:tabular-nums}
#lv .st{display:block;font-size:.8em;color:var(--muted)}
#lv .st.rec{color:var(--onair);font-weight:600} #lv .st.ls{color:var(--ok);font-weight:600}
#lv button{background:var(--listen);color:var(--listen-text);border:1px solid var(--listen);
 padding:.35em 1em;border-radius:.45em;font-size:.88em;font-weight:600;white-space:nowrap}
#lv button.from{background:var(--card);color:var(--listen)}
#lv button.stop{background:var(--card);color:var(--danger);border-color:var(--danger)}
#lv li.playing{background:var(--onair-weak)}
/* 録音(録音済みのファイルを選んで聴く) */
#lv-seek.file #lv-tolive{display:none}
.rc-ctl{display:flex;flex-wrap:wrap;gap:.5em;margin:.2em 0 .5em}
.rc-ctl select,.rc-ctl input{font-size:1rem;padding:.4em .5em;background:var(--card);color:var(--text);
 border:1px solid var(--line);border-radius:.4em;min-width:0;flex:1 1 13em;max-width:100%}
#rc li{display:flex;flex-wrap:wrap;align-items:center;gap:.3em .7em}
#rc img,#rc .noimg{width:4.6em;height:3.2em;object-fit:cover;flex:none;background:var(--line2)}
#rc .lt{flex:1;min-width:0;line-height:1.4;cursor:pointer}
#rc .tt{display:block;font-weight:700;overflow-wrap:anywhere}
#rc .in2{display:block;font-size:.8em;color:var(--muted)}
#rc .src{display:inline-block;font-size:.85em;font-weight:700;line-height:1.3;padding:0 .45em;margin-right:.45em;
 border-radius:.3em;border:1px solid;vertical-align:.05em}
#rc .src.fm{color:var(--listen);border-color:var(--listen)}
#rc .src.miss{background:var(--danger);border-color:var(--danger);color:#fff}
#rc .src.rk{color:var(--primary);border-color:var(--primary)}
#rc .pg{color:var(--listen);font-weight:600}
#rc li.done .tt{color:var(--muted);font-weight:600}
#rc .ds{flex-basis:100%;font-size:.85em;color:var(--muted);white-space:pre-wrap;overflow-wrap:anywhere}
#rc li.playing{background:var(--onair-weak)}
#rc button{background:var(--listen);color:var(--listen-text);border:1px solid var(--listen);
 padding:.35em .9em;border-radius:.45em;font-size:.88em;font-weight:600;white-space:nowrap}
#rc .bts{display:flex;flex-direction:column;gap:.35em;flex:none}
#rc .bts button{width:100%}
#rc button small.dl{display:block;font-size:.78em;font-weight:500;opacity:.85}
#rc button.alt{background:var(--card);color:var(--listen)}
#rc button.alt:disabled{background:var(--line)}
#rc:empty{display:none}
#rc-more{display:none;margin:.8em auto} #rc-more.on{display:block}
button.hear{background:var(--listen);color:var(--listen-text);border:1px solid var(--listen);
 padding:.15em .8em;border-radius:1em;font-size:.85em;font-weight:600}

/* スマホの幅: タブを画面の下に置く(片手で届くように)。プレーヤーはその上 */
@media (max-width:600px){
 :root{--tabs-h:calc(4.2rem + env(safe-area-inset-bottom))}
 header.top{padding-bottom:.2em}
 nav.tabs{position:fixed;left:0;right:0;bottom:0;background:var(--card);
  border-top:1px solid var(--line);height:var(--tabs-h);
  padding:0 env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)}
 nav.tabs a{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:.2rem;min-width:0;border-bottom:0;border-top:3px solid transparent;padding:0;line-height:1.2;
  font-size:min(.84rem,3.2vw);font-weight:600;-webkit-tap-highlight-color:transparent}
 nav.tabs a svg{display:block;order:-1;width:1.8rem;height:1.8rem}
 nav.tabs a:active{background:var(--primary-weak)}
 nav.tabs .dot{position:absolute;top:.15rem;left:calc(50% + .6rem);margin:0;font-size:.75rem}
 nav.tabs a.on{border-color:var(--primary)}
 body{padding-bottom:var(--tabs-h)}
 body.playing{padding-bottom:calc(9.5em + var(--tabs-h))}
 body.playing.seeking{padding-bottom:calc(12em + var(--tabs-h))}
 #lv-player{bottom:var(--tabs-h);padding-bottom:.45em}
 #lv-toast{bottom:calc(1em + var(--tabs-h))}
 body.playing #lv-toast{bottom:calc(9.5em + var(--tabs-h))}
 body.playing.seeking #lv-toast{bottom:calc(12em + var(--tabs-h))}
}
"""

# 再生中のプレーヤー。どのタブを見ていても画面の下に出す(タブの外に置く)
PLAYER_HTML = r"""
<div id="lv-player"><div class="in"><div class="top">
<img id="lv-art" alt="">
<div class="rt"><div class="row">
<a class="nowbox" href="#live" title="この番組のタブを開く"><span class="now" id="lv-now"></span>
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
<h2 class="hd">いま放送中<button id="lv-reload" class="reload">↻ 更新</button></h2>
<details class="howto"><summary>使い方</summary>FM で受信できる局と radiko の局、いま放送中の番組が並びます。FM が使えるときは FM で、チューナーが空いていないときや FM の無い局は radiko で聴きます。FM の局も「radiko」ボタンで radiko を選べます。radiko はチューナーを使わないので、録音中でも聴けます(放送より少し遅れます)。番組表の放送中の行にある「聴く」からも再生できます。再生中は画面の下にプレーヤーが出て、ほかのタブを見ながら聴けます。別の局の「聴く」を押すと、前の局は止まって切り替わります。<br>録音中の局は、その録音の音を少し遅れて(20〜30秒ほど)聴けます。録音には影響しません。「最初から聴く」を押すと、録音の頭から聴けます。下のつまみで好きな位置に動かせ(時刻は「いまの位置 / 録音済みの長さ」)、録音が終わっても続きを聴けます。「放送中へ」でいまの放送に切り替わります。<br>録音していない局は、空いているチューナーで受信して聴きます。次の録音の少し前に自動で止まり、録音が優先されます。聴き終わったら「止める」を押してください(閉じたままでも数分で自動で止まります)。</details>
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
    // 放送中タブ以外(番組表など)から操作したときは、画面の下に短く出す
    if(t&&!document.getElementById('tab-live').classList.contains('on')){
      const ts=document.getElementById('lv-toast'); ts.textContent=t;
      ts.className='on'+(err?' err':''); clearTimeout(say.tm);
      say.tm=setTimeout(()=>{ ts.className=''; },err?6000:2500); } }
  function el(tag,cls,text){ const e=document.createElement(tag); if(cls) e.className=cls;
    if(text!==undefined) e.textContent=text; return e; }
  function hm(epoch){ const d=new Date(epoch*1000);
    return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2); }
  function untilHm(min){ return hm(Date.now()/1000+min*60); }
  // 聴いている経路の表示: FM は周波数、radiko は「radiko」
  function where(st,src){ return src==='radiko'||st.freq==null?'radiko':st.freq.toFixed(1)+'MHz'; }
  // Safari(iPhone の Chrome なども中身は Safari)は標準で HLS を再生できる。
  // パソコンの Chrome などは「できるかも」と答えても再生できないことがあるので hls.js を使う
  function native(){ return audio.canPlayType('application/vnd.apple.mpegurl')!==''
    && !/Chrome\/|Chromium|Firefox|Edg\//.test(navigator.userAgent); }
  function loadHlsJs(){ return new Promise((ok,ng)=>{
    if(window.Hls) return ok();
    const sc=document.createElement('script');
    sc.src='https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js';
    sc.onload=ok; sc.onerror=()=>ng(new Error('hls.js を読み込めません')); document.head.appendChild(sc); }); }
  // 残してある音の頭(back があれば いまの放送から back 秒前)から鳴り始めるまで見張る。
  // iPhone は、いったん頭に合わせても、あとから最新の位置へ動かしてしまうことがある
  let holdTm=null;
  function holdOff(){ clearInterval(holdTm); holdTm=null; }
  function hold(back){
    holdOff(); let goal=null, ok=0, last=-1, n=0;
    holdTm=setInterval(()=>{
      if(audio.paused&&goal!==null) return;   // ▶ を押すまで待つ
      if(++n>120){ holdOff(); return; }       // 約30秒であきらめる
      const k=audio.seekable; if(!k.length||audio.readyState<1||audio.seeking) return;
      const s=k.start(0), e=k.end(k.length-1), t=audio.currentTime;
      // 残してある音の終わりは、いまの放送より10秒ほど遅れている
      if(goal===null) goal=back?Math.max(s,e-Math.max(0,back-10)):s;
      if(goal<s) goal=s;
      if(t<goal-3||t>goal+12){ ok=0; last=-1; audio.currentTime=goal; return; }
      // 目的の位置で2秒ほど鳴り続けたら終わり
      if(last>=0&&t>last&&++ok>=8) holdOff();
      last=t;
    },250);
  }
  function detach(){ holdOff(); if(hls){ hls.destroy(); hls=null; } audio.pause(); audio.removeAttribute('src'); audio.load(); }
  // back: いまの放送から何秒前を再生するか(つまみで戻ったとき)
  async function attach(url,full,back){
    detach();
    if(native()) audio.src=url;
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
    if(full) hold(back);
    try{ await audio.play(); }catch(e){ say('▶ を押して再生してください'); }
  }
  // プレイリストができる(=音が届き始める)まで待ってから再生する
  function waitReady(url, t0){
    clearTimeout(waitTimer);
    fetch(url,{credentials:'include',cache:'no-store'}).then(r=>r.ok?r.text():'').then(t=>{
      // 区切り(約2秒)が3つ以上たまってから再生する。始めてすぐ再生すると
      // 手元に音が足りず、最初の数秒で途切れやすい
      const segs=(t.match(/#EXTINF/g)||[]).length;
      if(cur&&cur.url===url&&segs>=(cur.full?1:3)){ subEl.textContent=cur.sub;
        attach(url,cur.full).catch(e=>say(e.message,true)); }
      else if(cur&&cur.url===url){
        const sec=Math.round((Date.now()-t0)/1000);
        if(sec>80){ say('音が届きません。しばらくして「更新」を押してください',true); return; }
        subEl.textContent='受信を始めています…('+sec+'秒)';
        waitTimer=setTimeout(()=>waitReady(url,t0),400); }
    }).catch(()=>{ waitTimer=setTimeout(()=>waitReady(url,t0),1000); });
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
    document.querySelector('#lv-player .nowbox').setAttribute('href',cur&&cur.file?'#rec':'#live');
    if(window.fmrecRecMark) window.fmrecRecMark();
    if(!cur){ window.fmrecPlaying=false; setArt([]);
      if(window.fmrecBaseTitle) document.title=window.fmrecBaseTitle;
      if(favEl) favEl.setAttribute('href',favBase);
      if('mediaSession' in navigator) navigator.mediaSession.metadata=null; return; }
    if(cur.file){
      window.fmrecPlaying=true; setArt([cur.img]);
      document.title='▶ '+cur.title; if(favEl) favEl.setAttribute('href',playSvg);
      nowEl.textContent=cur.title;
      if('mediaSession' in navigator && window.MediaMetadata){
        try{ navigator.mediaSession.metadata=new MediaMetadata({title:cur.title,artist:cur.sub,
          album:'fmrec 録音',artwork:cur.img?[{src:new URL(cur.img,location.href).href}]:[]}); }catch(e){} }
      return; }
    if(!st) return;
    // 最初から聴いているときは、放送が次の番組に進んでも録音の番組名のまま
    const prog=cur.full?cur.title:(st.now&&st.now.title?st.now.title:'');
    window.fmrecPlaying=true;
    const img=cur.full?cur.img:(st.now&&st.now.img);
    setArt([/^https?:/.test(img||'')?img:'', st.logo]);
    document.title='▶ '+(prog?prog+' - ':'')+st.name;
    if(favEl) favEl.setAttribute('href', st.logo||playSvg);
    nowEl.textContent=(prog?prog+' - ':'')+st.name+' '+where(st,cur.src);
    if('mediaSession' in navigator && window.MediaMetadata){
      const art=[]; if(img) art.push({src:img});
      if(st.logo) art.push({src:st.logo});
      try{ navigator.mediaSession.metadata=new MediaMetadata({
        title: prog||st.name, artist: st.name+(st.now&&st.now.pfm?' / '+st.now.pfm:''),
        album: 'fmrec ライブ', artwork: art }); }catch(e){}
    }
  }
  // その局を FM で聴くときに使うチューナー。自分がチューナーで聴いているときは、
  // それを止めて替えるので、止めたあとに使うチューナー(サーバーの swap)
  // 局を替えている途中(前の受信を止めている間)も、止めているチューナーを基準にする
  let swapFrom=null;
  function fmFree(st){
    const t=cur&&cur.mode==='listen'&&cur.src!=='radiko'?cur.tuner:swapFrom;
    const sw=t!=null&&S&&S.swap&&S.swap[String(t)];
    return sw||st.free||null; }
  // この端末で始めた受信(チューナーで受信 / radiko)。ページを開き直しても覚えておき、
  // 別の局を聴くときや「閉じる」で止める(止めないとチューナーがふさがったまま残る)
  function mine(v){ try{ if(v===undefined) return JSON.parse(localStorage.getItem('fmrecMyListen')||'null');
    if(v) localStorage.setItem('fmrecMyListen',JSON.stringify(v)); else localStorage.removeItem('fmrecMyListen'); }catch(e){ return null; } }
  function stopMine(except){ const m=mine(); if(!m) return Promise.resolve();
    if(except&&((m.key&&m.key===except.key)||(!m.key&&!except.key&&m.tuner===except.tuner))) return Promise.resolve();
    mine(null);
    return fetch('api/live/stop',{method:'POST',credentials:'include',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:m.tuner,key:m.key})}).catch(()=>{}); }
  // ex: radiko のときは {src:'radiko', key:'rk-<局ID>'}
  function play(st, url, mode, tuner, sub, full, title, ex){
    clearTimeout(waitTimer); detach();
    cur={sid:st.sid, url:url, mode:mode, tuner:tuner, sub:sub, full:!!full, title:title||'',
      img:st.now&&st.now.img||'', src:ex&&ex.src||'', key:ex&&ex.key||''};
    if(mode==='listen') mine({tuner:tuner,key:cur.key});
    showSeek(!!full,false);
    // 残してある音ができるころに読み直して、つまみを出す
    if(!full) [15000,45000].forEach(ms=>setTimeout(()=>{ if(cur&&!cur.full) load(true); },ms));
    posEl.value=0; posEl.max=1; timeEl.textContent='';
    nowEl.textContent=st.name+'  '+where(st,cur.src);
    stopBtn.textContent=(mode==='listen')?'止める':'閉じる';
    player.classList.add('on'); document.body.classList.add('playing'); say('');
    // ユーザー操作の中で一度 play() を呼んでおく(iPhone の自動再生制限のため)
    audio.play().catch(()=>{});
    waitReady(url,Date.now()); render(); nowPlaying();
  }
  // 再生位置のつまみ(最初から聴くとき)。iPhone の標準の操作盤には、
  // 配信中の音だと位置のつまみが出ないので自前で用意する
  const seekBox=document.getElementById('lv-seek'), posEl=document.getElementById('lv-pos'),
        timeEl=document.getElementById('lv-time');
  let dragging=false;
  function clock(s){ s=Math.max(0,Math.floor(s)); const h=Math.floor(s/3600), m=Math.floor(s/60)%60;
    return (h?h+':'+('0'+m).slice(-2):m)+':'+('0'+s%60).slice(-2); }
  function range(){ if(cur&&cur.file) return isFinite(audio.duration)&&audio.duration>0?[0,audio.duration]:null;
    const k=audio.seekable; return k.length?[k.start(0),k.end(k.length-1)]:null; }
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
  // いまの放送を聴いているときも、音が残っていればつまみで戻れる
  function kept(){ const st=cur&&S&&S.stations.find(x=>x.sid===cur.sid);
    const x=st&&(cur.src==='radiko'?st.radiko&&st.radiko.stream:st.stream);
    return x&&x.full_url&&(cur.src==='radiko'||x.tuner===cur.tuner)?x:null; }
  function keptSec(x){ const t=Date.now()/1000+(S.skew||0)-x.started;
    return Math.max(0,x.mode==='listen'?Math.min(t,3*3600-30):t); }
  function showSeek(on,live){ seekBox.classList.toggle('on',on); seekBox.classList.toggle('live',!!live);
    seekBox.classList.toggle('file',!!(cur&&cur.file));
    document.body.classList.toggle('seeking',on); }
  function rewind(back){ const x=kept(); if(!x||back<20){ drawPos(); return; }
    const st=S.stations.find(y=>y.sid===cur.sid);
    clearTimeout(waitTimer);
    cur.full=true; cur.url=x.full_url; cur.sub='戻って聴いています('+(cur.src==='radiko'?'radiko':'tuner'+x.tuner)+')';
    cur.title=x.mode==='rec'?x.title:(st.now&&st.now.title||'');
    subEl.textContent=cur.sub; audio.play().catch(()=>{});
    attach(x.full_url,true,back).catch(e=>say(e.message,true)); render(); nowPlaying(); }
  function drawPos(){
    if(!cur) return;
    if(!cur.full){ timeEl.textContent=audio.currentSrc&&audio.readyState>1?(audio.paused?'一時停止中':'● 放送中'):'';
      const x=kept(), t=x?keptSec(x):0, on=t>40&&audio.readyState>1; if(!dragging) showSeek(on,true);
      if(on){ posEl.max=Math.floor(t); if(!dragging) posEl.value=posEl.max;
        else if(posEl.max-posEl.value>=20) timeEl.textContent=clock(posEl.max-posEl.value)+' 前'; }
      return; }
    showSeek(true,false);
    const r=range(); if(!r) return;
    posEl.max=Math.max(1,Math.floor(r[1]-r[0]));
    if(!dragging) posEl.value=Math.floor(audio.currentTime-r[0]);
    timeEl.textContent=clock(+posEl.value)+' / '+clock(r[1]-r[0]);
  }
  function seekTo(sec){ const r=range(); if(!r) return; holdOff();
    audio.currentTime=Math.min(Math.max(r[0]+sec,r[0]),Math.max(r[0],r[1]-5)); drawPos(); }
  posEl.addEventListener('input',()=>{ dragging=true; drawPos(); });
  posEl.addEventListener('change',()=>{ dragging=false; if(!cur) return;
    if(cur.full) seekTo(+posEl.value); else rewind(posEl.max-posEl.value); });
  function skip(d){ if(cur&&!cur.full){ if(d<0&&kept()) rewind(8-d); return; }
    const r=range(); if(r) seekTo(audio.currentTime-r[0]+d); }
  document.getElementById('lv-back').onclick=()=>skip(-30);
  document.getElementById('lv-fwd').onclick=()=>skip(30);
  // 最初から聴いている途中で、いまの放送に切り替える(録音が終わっていれば
  // 空いているチューナーで受信する。空きが無ければ案内だけ出て再生は続く)
  document.getElementById('lv-tolive').onclick=()=>{
    const st=cur&&S&&S.stations.find(x=>x.sid===cur.sid); if(st) start(st,false,cur.src); };
  audio.addEventListener('timeupdate',drawPos);
  setInterval(drawPos,1000);
  // 録音済みのファイルの、聴いた位置(この端末だけで覚える)。[秒, 長さ, 覚えた時刻]。
  // 最後まで聴いたものは秒を -1 にする
  let POS={}; try{ POS=JSON.parse(localStorage.getItem('fmrecPos'))||{}; }catch(e){}
  window.fmrecPos=id=>POS[id];
  function savePos(end){
    if(!cur||!cur.file||!cur.ready) return;
    const d=audio.duration, t=audio.currentTime; if(!isFinite(d)||!(d>0)) return;
    POS[cur.id]=[end||t>d-15?-1:Math.floor(t),Math.floor(d),Date.now()];
    const k=Object.keys(POS);
    if(k.length>500) k.sort((a,b)=>POS[a][2]-POS[b][2]).slice(0,k.length-500).forEach(x=>delete POS[x]);
    try{ localStorage.setItem('fmrecPos',JSON.stringify(POS)); }catch(e){}
  }
  setInterval(()=>{ if(!audio.paused) savePos(); },5000);
  audio.addEventListener('pause',()=>savePos());
  window.addEventListener('pagehide',()=>savePos());
  let seq=0;   // 準備中に別のものを選んだら、先に選んだほうは鳴らさない
  window.fmrecFileNow=()=>cur&&cur.file?cur.id:null;
  // it: {id,url,title,sub,img}
  window.fmrecFilePlay=function(it){
    if(cur&&cur.file&&cur.id===it.id){ audio.play().catch(()=>{}); return; }
    seq++; savePos(); clearTimeout(waitTimer);
    const c=cur; cur=null; detach(); stopMine(c&&c.mode==='listen'?c:null);
    // 空きチューナーで聴いていたら止める(チューナーを空ける)
    if(c&&c.mode==='listen') fetch('api/live/stop',{method:'POST',credentials:'include',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:c.tuner,key:c.key})}).catch(()=>{});
    const me=cur={file:true,full:true,id:it.id,mode:'file',url:it.url,title:it.title,sub:it.sub,img:it.img};
    posEl.value=0; posEl.max=1; timeEl.textContent='読み込み中…'; showSeek(true,false);
    subEl.textContent=it.sub; stopBtn.textContent='閉じる';
    player.classList.add('on'); document.body.classList.add('playing'); say('');
    const p=POS[it.id], from=p&&p[0]>10?p[0]-3:0;
    audio.addEventListener('loadedmetadata',()=>{ if(cur!==me) return;
      if(from) audio.currentTime=from; me.ready=true; drawPos(); },{once:true});
    audio.src=it.url;
    audio.play().catch(()=>{ if(cur===me&&!audio.error) say('▶ を押して再生してください'); });
    render(); nowPlaying();
  };
  audio.addEventListener('error',()=>{ if(cur&&cur.file&&audio.getAttribute('src'))
    say('再生できません(ファイルが消されたか、通信が切れています)',true); });
  // src: 'radiko' なら radiko で聴く。空なら FM(チューナーが無ければ radiko に切り替える)
  async function start(st, full, src){
    src=src||''; const q=++seq; savePos();
    const fs=full&&st.stream&&st.stream.full_url?st.stream:null;
    if(full&&!fs){ say('この録音は最初から聴けません',true); return; }
    say(st.name+' を準備中…');
    // 別の局を空きチューナーで聴いていたら、先にそちらを止める(チューナーを空ける)
    if(cur&&cur.mode==='listen'&&(cur.sid!==st.sid||cur.src!==src||full)){
      const c=cur; cur=null; clearTimeout(waitTimer); detach(); mine(null);
      if(c.src!=='radiko') swapFrom=c.tuner;
      try{ await fetch('api/live/stop',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:c.tuner,key:c.key})}); }catch(e){}
      finally{ setTimeout(()=>{ swapFrom=null; },1500); }
      if(q!==seq) return;
    }
    // ページを開き直す前に始めた受信が残っていれば止める
    await stopMine(); if(q!==seq) return;
    if(fs){ play(st,fs.full_url,'rec',fs.tuner,'録音の最初から聴いています(tuner'+fs.tuner+')',true,fs.title); load(true); return; }
    try{
      const r=await fetch('api/live/start',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({sid:st.sid,src:src})});
      const d=await r.json();
      if(q!==seq){ // 待っているあいだに録音済みの再生などを選んだ。受信を始めていたら止める
        if(r.ok&&d.mode==='listen'&&!(cur&&(d.key?cur.key===d.key:cur.tuner===d.tuner))) fetch('api/live/stop',{method:'POST',credentials:'include',
          headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:d.tuner,key:d.key})}).catch(()=>{});
        return; }
      // FM のチューナーが空いていなければ radiko で聴く
      if(!r.ok&&!src&&st.radiko){ say((r.status===409?'チューナーが空いていない':'FM で受信できない')+'ので radiko で聴きます'); return start(st,false,'radiko'); }
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); load(true); return; }
      const sub=d.src==='radiko'?'radiko で受信(放送より少し遅れます)':d.mode==='rec'?'録音中の音を聴いています(tuner'+d.tuner+')'
        :'tuner'+d.tuner+' で受信'+(d.minutes&&d.minutes<1440?'('+untilHm(d.minutes)+' まで)':'');
      play(st,d.url,d.mode,d.tuner,sub,false,'',{src:d.src||'',key:d.key||''}); load(true);
    }catch(e){ say(String(e),true); }
  }
  stopBtn.onclick=async function(){
    if(!cur) return;
    savePos(); const c=cur; cur=null; clearTimeout(waitTimer); detach(); player.classList.remove('on');
    if(c.mode==='listen') mine(null);
    document.body.classList.remove('playing','seeking'); nowPlaying();
    if(c.mode==='listen'){
      say('止めています…');
      try{ await fetch('api/live/stop',{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({tuner:c.tuner,key:c.key})}); }catch(e){}
      say('止めました');
    }
    load(true);
  };
  audio.addEventListener('ended',()=>{ if(!cur) return;
    if(cur.file){ savePos(true); if(window.fmrecRecMark) window.fmrecRecMark(); }
    subEl.textContent=cur.file?'最後まで聴きました':'配信が終わりました'; });
  function render(){
    if(!S) return;
    list.innerHTML='';
    if(!S.stations.length){ list.appendChild(el('li','','聴ける局がありません')); return; }
    S.stations.forEach(st=>{
      const li=el('li'), lt=el('div','lt');
      const pics=[st.now&&/^https?:/.test(st.now.img||'')?st.now.img:'', st.logo].filter(u=>u);
      if(pics.length){ const im=el('img','pic'); im.alt=''; im.loading='lazy'; im.src=pics.shift();
        im.onerror=()=>{ const u=pics.shift(); if(u) im.src=u; else im.remove(); }; li.appendChild(im); }
      lt.appendChild(el('span','name',st.name)); lt.appendChild(el('span','fq',where(st)));
      if(st.now&&st.now.title){
        // いま放送中の番組(番組表から)
        const np=el('span','np',st.now.title);
        if(st.now.end) np.appendChild(el('span','end','〜'+st.now.end.slice(8,10)+':'+st.now.end.slice(10,12)));
        lt.appendChild(np);
      }
      let label, cls='st', can=true;
      const rk=st.radiko, rks=rk&&rk.stream;
      // 自分がチューナーで聴いているときは、それを止めて替えたときに使うチューナーを出す
      if(rks&&!st.stream){ label='radiko で受信中'; cls+=' ls'; }
      else if(!st.fm){ label='radiko で聴けます'; }
      else if(st.stream){
        const x=st.stream;
        if(x.mode==='rec'){ label='録音中「'+(x.title||'')+'」'+(x.until?' 〜'+hm(x.until):''); cls+=' rec'; }
        else { label='受信中(tuner'+x.tuner+')'+(x.until&&x.until-Date.now()/1000<86400?' 〜'+hm(x.until):''); cls+=' ls'; }
      } else if(fmFree(st)){ const f=fmFree(st);
        label='tuner'+f.tuner+'('+f.type+') で '
          +(f.stop==='none'?'聴けます(止めるまで)':untilHm(f.minutes)+' まで'
          +(f.stop==='rec'?'(このあと録音があるため)':'(1回の上限 '+Math.round(f.minutes/60*10)/10+'時間)')); }
      else if(rk){ label='チューナーが空いていないので radiko で聴きます'; }
      else { can=false; label=S.streams.some(x=>x.mode==='listen')
        ?'チューナーは他の局で使用中(そちらを止めると聴けます)'
        :'空いているチューナーがありません(録音中か、まもなく予約あり)'; }
      lt.appendChild(el('span',cls,label)); li.appendChild(lt);
      const here=cur&&cur.sid===st.sid;
      // 「聴く」は FM が使えれば FM、使えなければ radiko
      const viaFM=st.fm&&!!(st.stream||fmFree(st)), main=viaFM?'':'radiko';
      const playing=here&&!cur.full&&cur.src===main;
      if(here) li.classList.add('playing');
      const b=el('button','',playing?'再生中':'▶︎ 聴く'); b.disabled=!can||playing;
      b.onclick=()=>start(st,false,main);
      const bt=el('div','bt'); bt.appendChild(b);
      // FM でも radiko でも聴ける局は、radiko を選ぶボタンも出す
      if(viaFM&&rk){ const on=here&&!cur.full&&cur.src==='radiko';
        const r=el('button','from',on?'再生中':'radiko'); r.disabled=on; r.title='radiko で聴く';
        r.onclick=()=>start(st,false,'radiko'); bt.appendChild(r); }
      // このページで聴いていない受信(ほかの端末、または取り残されたもの)は、ここで止められる
      const other=[];
      if(st.stream&&st.stream.mode==='listen'&&!(cur&&cur.src!=='radiko'&&cur.tuner===st.stream.tuner)) other.push({tuner:st.stream.tuner});
      if(rks&&!(cur&&cur.key===rks.key)) other.push({key:rks.key});
      other.forEach(o=>{ const x=el('button','stop','止める'); x.title='この受信を止める(ほかの端末で聴いていれば、そちらも止まります)';
        x.onclick=async()=>{ x.disabled=true; say('止めています…');
          try{ await fetch('api/live/stop',{method:'POST',credentials:'include',
            headers:{'Content-Type':'application/json'},body:JSON.stringify(o)}); say('止めました'); }catch(e){ say(String(e),true); }
          load(true); };
        bt.appendChild(x); });
      if(st.stream&&st.stream.full_url&&st.stream.mode==='rec'){
        const on=here&&cur.full&&cur.url===st.stream.full_url;
        const f=el('button','from',on?'再生中':'最初から聴く'); f.disabled=on;
        f.onclick=()=>start(st,true); bt.appendChild(f); }
      li.appendChild(bt); list.appendChild(li);
    });
  }
  async function load(keepMsg){
    try{
      const r=await fetch('api/live',{credentials:'include',cache:'no-store'}); const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); return; }
      S=d; S.skew=(d.epoch||Date.now()/1000)-Date.now()/1000; if(!keepMsg&&!cur) say('');
      // 聴いていた配信が無くなった(録音のために止められた等)
      if(cur&&cur.mode==='listen'&&!cur.full&&(cur.src==='radiko'
         ?!d.streams.some(x=>x.key===cur.key)&&!d.stations.some(x=>x.radiko&&x.radiko.stream&&x.radiko.stream.key===cur.key)
         :!d.streams.some(x=>x.tuner===cur.tuner)&&!d.stations.some(x=>x.stream&&x.stream.tuner===cur.tuner))){
        subEl.textContent='配信が終わりました(録音が始まったか、時間になりました)';
      }
      render(); nowPlaying();
    }catch(e){ say(String(e),true); }
  }
  document.getElementById('lv-reload').onclick=()=>load();
  // 番組表の「聴く」から: 放送中タブに切り替えて、その局を再生する
  // src: 'radiko' なら radiko で聴く(番組表の「radiko」ボタン)
  window.fmrecLivePlay=async function(sid, full, src){
    // iPhone はタップの直後でないと再生できないので、先に一度 play() しておく
    audio.play().catch(()=>{});
    // 番組表などから: タブはそのままで、画面下のプレーヤーで再生する
    // (局の一覧がもうあれば、読み直しを待たずに始める。空きの確認はサーバー側でする)
    if(full||!S) await load(true);
    const st=S&&S.stations.find(x=>x.sid===sid);
    if(!st){ say('この局は聴けません',true); return; }
    if(src==='radiko'){
      if(!st.radiko){ say('この局は radiko で聴けません',true); return; }
      if(cur&&cur.sid===sid&&cur.src==='radiko'&&!cur.full) return;
      start(st,false,'radiko'); return; }
    if(cur&&cur.sid===sid&&!full&&!cur.full) return;
    // FM で聴けなければ radiko(録音中の「最初から」は FM の録音だけ)
    if(!full&&!(st.fm&&(st.stream||fmFree(st)))&&st.radiko){ start(st,false,'radiko'); return; }
    if(full&&cur&&cur.full&&st.stream&&cur.url===st.stream.full_url) return;
    start(st,full);
  };
  let loaded=false;
  window.fmrecLiveTab=function(){ if(!loaded){ loaded=true; load(); } else load(true); };
  // 放送中タブを開いているとき、または再生中(番組が変わったら題名を更新するため)
  setInterval(()=>{ if((cur&&!cur.file)||document.getElementById('tab-live').classList.contains('on')) load(true); },30000);
})();
</script>
"""


# 「キーワード」タブの下の、時間割で録る枠(timetable.txt)
TIMETABLE_SECTION = r"""<h2>時間割で録る</h2>
<p class="hint">曜日(または日付)・時間帯・局を決めて録ります。番組表が無くても、いつも録ります。同じ時間にキーワードで録る番組があれば、そちらを使います。</p>
<ul id="tt-list"></ul>
<details id="tt-new"><summary>＋ 時間割を足す</summary>
<div id="tt-form">
<div class="r"><select id="tt-kind" aria-label="くり返し"><option value="w">毎週</option><option value="d">1回だけ</option></select>
<span id="tt-days"></span><input type="date" id="tt-date" aria-label="日付" style="display:none"></div>
<div class="r"><input type="time" id="tt-s" aria-label="開始"> 〜 <input type="time" id="tt-e" aria-label="終了"><select id="tt-st" aria-label="局"></select></div>
<div class="r"><input type="text" id="tt-name" list="tt-progs" placeholder="番組名(今ある番組は候補から選べます)" autocomplete="off"><datalist id="tt-progs">@@PROGS@@</datalist></div>
<div class="r"><input type="text" id="tt-pfm" placeholder="出演者(空でもかまいません)" autocomplete="off"></div>
<div id="tt-feeds" class="hint"></div>
<div class="r btns"><button id="tt-add">この枠を足す</button><span id="tt-hint" class="hint"></span></div>
</div>
</details>
<div id="tt-msg" class="msg"></div>
<script>(()=>{
  const $=i=>document.getElementById('tt-'+i), WD='月火水木金土日', msg=$('msg'); let busy=false, loaded=false;
  const el=(n,c,t)=>{ const e=document.createElement(n); if(c) e.className=c; if(t!==undefined) e.textContent=t; return e; };
  const say=(t,err)=>{ msg.textContent=t; msg.className='msg '+(err?'err':'ok'); };
  const nx=x=>{ const d=new Date(+x.slice(0,4),+x.slice(4,6)-1,+x.slice(6,8)); return (d.getMonth()+1)+'/'+d.getDate()+'('+'日月火水木金土'[d.getDay()]+') '+x.slice(8,10)+':'+x.slice(10,12); };
  [...WD].forEach(c=>{ const b=el('button','d',c); b.type='button'; b.onclick=()=>{ b.classList.toggle('on'); hint(); }; $('days').append(b,' '); });
  const days=()=>[...$('days').querySelectorAll('.on')].map(b=>b.textContent).join('');
  // 午前0時〜4時台は「その日の深夜」と取り違えやすいので、いつ始まるかを文で示す
  function hint(){ const s=$('s').value, e=$('e').value, w=$('kind').value==='w', d=days(); let t='';
    if(s&&(w?d:$('date').value)){ if(+s.slice(0,2)<5&&w) t=[...d].map(c=>WD[(WD.indexOf(c)+6)%7]+'曜の深夜').join('・')+'('+[...d].join('・')+'曜の午前'+(+s.slice(0,2))+'時台)に始まります';
      else if(e&&e<=s) t='日をまたいで、翌日の'+e+'に終わります'; } $('hint').textContent=t; }
  ['s','e','date'].forEach(i=>$(i).onchange=hint);
  $('kind').onchange=()=>{ const w=$('kind').value==='w'; $('days').style.display=w?'':'none'; $('date').style.display=w?'none':''; hint(); };
  function draw(d){ const u=$('list'); u.textContent='';
    if(!d.slots.length&&!d.bad.length) u.append(el('li','','まだありません'));
    d.slots.forEach(x=>{ const l=el('li'), t=el('div','tx'); t.append(el('b','',x.title));
      t.append(el('small','',(x.once||x.when==='毎日'?'':'毎週 ')+x.when+' '+x.span+' '+x.station+(x.pfm?' / '+x.pfm:'')));
      t.append(el('small','',x.next?'次回 '+nx(x.next):'終わりました'));
      const b=el('button','tt-del','消す'); b.onclick=()=>{ if(confirm('「'+x.title+'」の枠を消しますか?(録音したものは残ります)')) send('del',x.line); }; l.append(t,b); u.append(l); });
    d.bad.forEach(x=>{ const l=el('li'), t=el('div','tx'); t.append(el('b','','使えない行: '+x.line),el('small','',x.error)); const b=el('button','tt-del','消す'); b.onclick=()=>send('del',x.line); l.append(t,b); u.append(l); });
    const st=$('st'), v=st.value; st.textContent=''; d.stations.filter(x=>x.fm).concat(d.stations.filter(x=>!x.fm)).forEach(x=>{ const o=el('option','',x.name+(x.fm?'':'(radiko のみ)')); o.value=x.sid; st.append(o); }); if(v) st.value=v; }
  async function load(){ try{ const r=await fetch('api/timetable',{credentials:'include',cache:'no-store'}), d=await r.json(); if(!r.ok) throw new Error(d.error||'HTTP '+r.status); draw(d); loaded=true; }catch(e){ say('時間割を読めません: '+e.message,true); } }
  async function send(op,line){ if(busy) return false; busy=true; $('add').disabled=true; say('予約を更新中…(数十秒かかります)');
    try{ const r=await fetch('api/timetable',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:op,line:line})}), d=await r.json();
      if(r.status===400){ say(d.error,true); return false; }
      await load(); const ng=(d.output||'').split('\n').filter(x=>/^警告: 全チューナー/.test(x)&&op==='add');
      if(!r.ok||d.ok===false) say('時間割は変えましたが、予約の更新に失敗しました: '+(d.error||'予約状況タブを見てください'),true);
      else say((op==='add'?'足しました。':'消しました。')+(ng.length?'ただし受信機の空きがない回があります(上の知らせを見てください)':''),!!ng.length);
      if(window.fmrecReloadStatus) window.fmrecReloadStatus(); return true;
    }catch(e){ say('失敗しました: '+e.message,true); return false; } finally{ busy=false; $('add').disabled=false; } }
  const clean=s=>s.replace(/[#\s]+/g,' ').trim();
  const line=()=>{ const w=$('kind').value==='w', wh=w?days():$('date').value, p=clean($('pfm').value);
    return (wh||'毎日')+' '+($('s').value||'00:00')+'-'+($('e').value||'00:30')+' '+$('st').value+' '+clean($('name').value)+(p?' / '+p:''); };
  // どのフィードに入るかを、足す前に見せる
  let tm=null, no=0;
  const feeds=()=>{ clearTimeout(tm); const f=$('feeds'), me=++no; if(!clean($('name').value)||!$('st').value){ f.textContent=''; return; }
    tm=setTimeout(async()=>{ try{ const r=await fetch('api/timetable',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify({op:'check',line:line()})}), d=await r.json();
      if(me!==no) return; if(!r.ok){ f.textContent=''; return; }
      f.textContent='入るフィード: '; f.append(el('b','',d.program),'(番組別'+(d.new?'・新しいフィードができます':'')+')'); d.keywords.forEach(k=>f.append('、',el('b','',k),'(キーワード別)')); }catch(e){ if(me===no) f.textContent=''; } },400); };
  ['name','pfm'].forEach(i=>$(i).addEventListener('input',feeds)); ['st','s','date','kind'].forEach(i=>$(i).addEventListener('change',feeds));
  $('add').onclick=async()=>{ const w=$('kind').value==='w', wh=w?days():$('date').value, s=$('s').value, e=$('e').value, n=clean($('name').value);
    if(!wh) return say(w?'曜日を選んでください':'日付を選んでください',true); if(!s||!e) return say('開始と終了の時刻を入れてください',true); if(!n) return say('番組名を入れてください',true);
    if(await send('add',line())){ $('name').value=''; $('pfm').value=''; $('feeds').textContent=''; } };
  const tab=()=>{ if(location.hash==='#keywords'&&!busy) load(); }; window.addEventListener('hashchange',tab); tab();
})();</script>"""

# FM が録れていないとき・radiko 録音が止められたときの知らせ(ふだんは何も出ない)
RADIKO_PAUSE = r"""<div id="rk-pause" role="status"></div>
<script>(()=>{
  const box=document.getElementById('rk-pause'), KEY='fmrecFmSeen';
  const t=x=>+x.slice(4,6)+'/'+(+x.slice(6,8))+' '+x.slice(8,10)+':'+x.slice(10,12);
  const d=x=>x?(+x.slice(5,7))+'/'+(+x.slice(8,10))+' '+x.slice(11,16):'';
  const el=(n,s,c)=>{ const e=document.createElement(n); if(s) e.textContent=s; if(c) e.className=c; return e; };
  const seen=()=>{ try{ return JSON.parse(localStorage.getItem(KEY))||[]; }catch(e){ return []; } };
  const list=(head,a,f)=>{ const w=el('details'); w.append(el('summary',head+' '+a.length+'本'));
    const u=el('ul'); for(const x of a.slice(0,20)) u.append(el('li',f(x)));
    if(a.length>20) u.append(el('li','ほか '+(a.length-20)+'本')); w.append(u); return w; };
  const load=async()=>{
    let s; try{ const r=await fetch('api/radiko',{credentials:'include',cache:'no-store'}); if(!r.ok) return; s=await r.json(); }catch(e){ return; }
    const no=new Set(seen()), miss=(s.miss||[]).filter(x=>!no.has(x.pid)), next=(s.nofm||[]).filter(x=>!no.has(x.pid));
    const gd=s.guide, dk=s.disk;
    box.textContent=''; box.classList.toggle('on',!!(s.paused||miss.length||next.length||gd||dk));
    if(dk){ const w=el('div','','fm'); w.append(el('b','録音先の空きが少なくなっています'));
      w.append(el('div','残り '+dk.free+'GB'+(dk.days===null?'':'(この2週間のペースで、あと約'+dk.days+'日分)')+'。いっぱいになると録音できません。要らないファイルを消すか、録音先を移してください。'));
      box.append(w); }
    if(miss.length||next.length){
      const w=el('div','','fm'), b=el('button','確認した','ok');
      b.onclick=()=>{ try{ localStorage.setItem(KEY,JSON.stringify([...seen(),...miss,...next].map(x=>x.pid||x).slice(-300))); }catch(e){} load(); };
      w.append(b);
      if(miss.length){ w.append(el('b','FM が録れていない番組があります'));
        const l=list('この7日で',miss,x=>t(x.start)+' '+x.title+'('+x.station+')… '+(x.kind==='none'?'FM なし':'FM は途中まで '+x.min+'/'+x.want+'分')+(x.radiko?'、radiko はあり':'、radiko もなし'));
        l.open=miss.length<=3; w.append(l); }
      if(next.length){ if(!miss.length) w.append(el('b','これから FM で録れない番組があります'));
        const l=list(s.off?'録れない予定(radiko は使わない設定)':'受信機の空きがなく、radiko だけで録る予定',next,x=>t(x.start)+' '+x.title+'('+x.station+(s.off?'・'+x.why:'')+')'); l.open=next.length<=3; w.append(l); }
      box.append(w);
    }
    if(gd){ const w=el('div','','fm'); w.append(el('b','番組表を radiko から取れません'));
      w.append(el('div',(gd.last?t(gd.last)+' に取った番組表':'前の番組表')+'('+gd.old+'日分)と、いつもの時間割('+gd.weekly+'日分)で予約しています。特番や時間の変更は反映されません。'));
      box.append(w); }
    if(!s.paused) return;
    const w=el('div','','fm'); w.append(el('b','radiko 録音は停止中、FM のみ'));
    w.append(el('div',d(s.paused)+' から。1日1回試し、録れるようになれば自動で戻ります。'+(s.last_probe&&s.last_probe!==s.paused?'(最後に試したのは '+d(s.last_probe)+')':'')));
    if(s.lost&&s.lost.length){ const l=list('FM では録れない番組',s.lost,x=>t(x.start)+' '+x.title+'('+x.station+'・'+x.why+')'); l.open=true; w.append(l); }
    box.append(w);
  };
  load(); document.addEventListener('visibilitychange',()=>{ if(!document.hidden) load(); });
})();</script>"""

# ほかのアプリ(VLC、Apple TV など)で聴くための、局の一覧の URL
RADIO_SECTION = r"""
<details class="howto" id="rdo"><summary>いまの放送をほかのアプリで聴く(VLC・Apple TV など)</summary>
<p>下の URL を VLC の「ネットワークストリームを開く」に入れると、FM と radiko の局が一覧で出ます。選ぶと受信が始まり、数秒から8秒ほどで音が出ます。局名の後ろに (radiko) と付いた局は受信機を使わないので、録音中でも聴けます。</p>
<p><code id="rdo-url" style="overflow-wrap:anywhere;user-select:all">読み込み中…</code></p>
<p><button class="copy" id="rdo-copy" data-url="" hidden>URLをコピー</button></p>
<p>番組表(XMLTV)の URL です。番組表に対応したアプリは、上の一覧から自動で読み込みます。出ないときだけ、アプリの番組表(EPG)の欄に入れてください。</p>
<p><code id="rdo-gurl" style="overflow-wrap:anywhere;user-select:all"></code></p>
<p><button class="copy" id="rdo-gcopy" data-url="" hidden>番組表のURLをコピー</button></p>
<div id="rdo-tail" hidden><p>外出先で聴くとき(Tailscale)の URL です。聴く端末で Tailscale をオンにしておきます。家の中でも、Tailscale がオンならこの URL だけで使えます。番組表も一緒に出ます。</p>
<p><code id="rdo-turl" style="overflow-wrap:anywhere;user-select:all"></code></p>
<p><button class="copy" id="rdo-tcopy" data-url="">Tailscale用のURLをコピー</button></p></div>
<p>使えるのは家の中のネットワークと、自分の Tailscale の端末だけです。URL には専用の鍵が入っているので、人に見せないでください。FM の局は、録音が始まるときは録音を優先して止まります。</p>
</details>
<script>(()=>{ const d=document.getElementById('rdo'), u=document.getElementById('rdo-url'), c=document.getElementById('rdo-copy');
  d.addEventListener('toggle',async()=>{ if(!d.open||c.dataset.url) return;
    try{ const r=await fetch('api/radio',{credentials:'include',cache:'no-store'}), j=await r.json(); if(!r.ok||!j.url) throw new Error(j.error||'HTTP '+r.status);
      u.textContent=j.url; c.dataset.url=j.url; c.hidden=false;
      const g=document.getElementById('rdo-gurl'), gc=document.getElementById('rdo-gcopy');
      if(j.guide){ g.textContent=j.guide; gc.dataset.url=j.guide; gc.hidden=false; }
      if(j.tail){ document.getElementById('rdo-turl').textContent=j.tail; document.getElementById('rdo-tcopy').dataset.url=j.tail; document.getElementById('rdo-tail').hidden=false; } }catch(e){ u.textContent='読み込めません: '+e.message; } }); })();</script>
"""

GUIDE_SECTION = """
<div id="gd-sts" role="tablist" aria-label="局"></div>
<div id="gd-nowbox"><button id="gd-now" class="listen"></button><button id="gd-nowrk" class="listen2">radiko</button></div>
<div class="gd-ctl">
<select id="gd-st"></select><select id="gd-day"></select>
<label><input type="checkbox" id="gd-past"> 放送済みも表示</label>
<button id="gd-reload" class="reload">↻ 更新</button>
</div>
<details class="howto"><summary>使い方</summary>番組名をタップすると詳細が開きます。<br>「録音」はその回だけ、「毎週」は番組名と局をキーワードに1行足します。<br>「取消」はその回だけ録らないようにします(キーワードはそのまま)。<br>ボタンの色は、緑が聴く、青が録音の予約、赤が取消・停止です。<br>「録音停止」は録音中の番組を止めます。ここまでの録音は残ります。<br>押すと予約の更新が走るので、数十秒かかります。番組表は予約の更新のたびに新しくなります。</details>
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
  window.fmrecReloadGuide=()=>{ if(!busy) load(true); };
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
      else{ try{ const k=localStorage.getItem('fmrecGuideSt'); if(k&&sids.has(k)) selSt.value=k; }catch(e){} }
      drawSts(); fillDays(true);
    }catch(e){ say('読み込み失敗: '+e,true); }
  }
  // 局のボタン(局ロゴ)。押すと、隠してある選択欄を切り替える
  const sts=document.getElementById('gd-sts');
  function drawSts(){
    sts.innerHTML='';
    [...selSt.options].forEach(o=>{
      const b=el('button'); b.type='button'; b.dataset.sid=o.value; b.title=o.text;
      b.setAttribute('role','tab');
      const lg=el('span','lg'), f=(window.fmrecLogos||{})[o.value], nm=o.text.replace(/ \([^)]*\)$/,'');
      if(f){ const im=el('img'); im.alt=''; im.src=f; im.onerror=()=>{ im.remove(); lg.textContent=nm; }; lg.appendChild(im); }
      else lg.textContent=nm;
      b.appendChild(lg);   // 局名はロゴで分かるので出さない(ロゴが無い局はロゴの代わりに局名)
      b.onclick=()=>{ if(selSt.value===o.value) return; selSt.value=o.value; selSt.onchange(); };
      sts.appendChild(b); });
    markSt(true);
  }
  // 選んだ局を、いま聴くボタン。FM か radiko で聴ける局だけ
  const nowBox=document.getElementById('gd-nowbox'), nowBtn=document.getElementById('gd-now'), nowRk=document.getElementById('gd-nowrk');
  function drawNow(){
    const sid=selSt.value, can=G&&window.fmrecLivePlay&&((G.fm||[]).indexOf(sid)>=0||(G.radiko||[]).indexOf(sid)>=0);
    nowBox.classList.toggle('on',!!can); if(!can) return;
    const o=selSt.options[selSt.selectedIndex], nm=o?o.text.replace(/ \([^)]*\)$/,''):sid;
    const ts=new Date(), p2=n=>('0'+n).slice(-2);
    const nowS=''+ts.getFullYear()+p2(ts.getMonth()+1)+p2(ts.getDate())+p2(ts.getHours())+p2(ts.getMinutes())+'00';
    const g=G.programs.find(x=>x.sid===sid&&x.start<=nowS&&nowS<x.end);
    nowBtn.innerHTML=''; nowBtn.appendChild(document.createTextNode('▶︎ '+nm+' をいま聴く'));
    if(g) nowBtn.appendChild(el('span','np',g.title));
    nowBtn.onclick=()=>window.fmrecLivePlay(sid);
    const both=(G.fm||[]).indexOf(sid)>=0&&(G.radiko||[]).indexOf(sid)>=0;
    nowRk.style.display=both?'':'none'; nowRk.onclick=()=>window.fmrecLivePlay(sid,false,'radiko');
  }
  function markSt(scroll){
    drawNow();
    sts.querySelectorAll('button').forEach(b=>{ const on=b.dataset.sid===selSt.value;
      b.classList.toggle('on',on); b.setAttribute('aria-selected',on);
      if(on&&scroll){ const l=b.offsetLeft-sts.offsetLeft;
        if(l<sts.scrollLeft||l+b.offsetWidth>sts.scrollLeft+sts.clientWidth) sts.scrollLeft=l-8; } });
  }
  function fillDays(keep){
    const keepDay=keep?selDay.value:'';
    const days=[...new Set(G.programs.filter(g=>g.sid===selSt.value).map(g=>g.day))].sort();
    selDay.innerHTML='';
    days.forEach(d=>{ const o=el('option','',dayLabel(d)); o.value=d; selDay.appendChild(o); });
    // 既定は「まだ終わっていない番組がある最初の日」
    const first=days.find(d=>G.programs.some(g=>g.sid===selSt.value&&g.day===d&&!g.past));
    const alive=d=>chkPast.checked||G.programs.some(g=>g.sid===selSt.value&&g.day===d&&!g.past);
    selDay.value=(keepDay&&days.includes(keepDay)&&alive(keepDay))?keepDay:(first||days[0]||'');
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
      if(g.why&&g.why.where==='時間割で指定'&&!g.skipped){ const w=el('span','why'); w.appendChild(el('b','','時間割で指定した枠')); td.appendChild(w);
      } else if(g.why&&g.why.kw&&!g.skipped){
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
      const canListen=window.fmrecLivePlay&&((G.fm||[]).indexOf(g.sid)>=0||(G.radiko||[]).indexOf(g.sid)>=0);
      // FM と radiko の両方で聴ける局は「radiko」ボタンも出す
      const canRk=window.fmrecLivePlay&&(G.fm||[]).indexOf(g.sid)>=0&&(G.radiko||[]).indexOf(g.sid)>=0;
      if(rec.length){
        // 録音中でも聴ける(FM は録音の音、radiko は radiko から)。FM の録音は頭からも聴ける
        if(canListen) btn('▶︎ 聴く','listen',()=>window.fmrecLivePlay(g.sid));
        if(canRk) btn('radiko','listen2',()=>window.fmrecLivePlay(g.sid,false,'radiko'));
        if((G.full||[]).indexOf(g.sid)>=0) btn('最初から','listen2',()=>window.fmrecLivePlay(g.sid,true));
        btn('録音停止','cancel',()=>{ if(confirm('「'+g.title+'」の録音('+rec.join(' と ')+
          ')をここで止めますか?\\nここまでの録音は残ります。この回の続きは録りません。')) post('api/record/stop',{pid:g.pid},'録音を止めています(1分ほどかかることがあります)…','録音を止めました'); });
      }else if(g.onair&&canListen){
        // 放送中: 空いているチューナーで聴ける(録音・取消のボタンも並べる)
        btn('▶︎ 聴く','listen',()=>window.fmrecLivePlay(g.sid));
        if(canRk) btn('radiko','listen2',()=>window.fmrecLivePlay(g.sid,false,'radiko'));
        if(g.skipped) btn('取消を戻す','undo',()=>act('clear',g));
        else if(g.booked.length||g.manual) btn('取消','cancel',()=>{ if(confirm('「'+g.title+'」('+dayLabel(g.day)+' '+hm(g.start)+
          ')の録音を取り消しますか?\\nキーワードはそのまま残ります。')) act('skip',g); });
        else btn('録音','',()=>act('add',g));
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
      // 3つ以上並ぶと番組名の列が狭くなるので、2つずつの段にする
      const bs=ta.querySelectorAll('button');
      if(bs.length>2) bs[1].after(el('br'));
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
  async function post(path, body, doing, done){
    if(busy){ say('処理中です。少し待ってください',true); return; }
    busy=true; tbl.querySelectorAll('button').forEach(b=>b.disabled=true);
    say(doing||'予約を更新中(数十秒かかります)…'); out.textContent='';
    try{
      const r=await fetch(path,{method:'POST',credentials:'include',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const d=await r.json();
      if(!r.ok||d.error){ say(d.error||('HTTP '+r.status),true); }
      else{ out.textContent=d.output||''; say(d.ok?(done||'予約を更新しました'):(done?'停止か予約の更新でエラー(下の内容を見てください)':'予約処理でエラー'),!d.ok); }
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
  selSt.onchange=()=>{ markSt(false); try{ localStorage.setItem('fmrecGuideSt',selSt.value); }catch(e){} fillDays(false); }; selDay.onchange=render; chkPast.onchange=render;
  document.getElementById('gd-reload').onclick=()=>load(false);
  load();
})();
</script>
"""

# キーワードタブ。keywords.txt の1行を1枚のカードにする。中身はいつも文字の欄(#kw)に
# あり、カードはそれを読み書きするだけ。触っていない行は書いてあるとおりに残す
KEYWORD_SECTION = r"""<h2 class="hd">録音キーワード<button type="button" id="kw-upd" class="reload">↻ 予約を更新</button></h2>
<div id="kw-box">
<p class="hint">番組名・出演者・番組説明のどれかに入っていれば録ります(探すところは選べます)。上にあるものほど優先です。</p>
<div class="kw-add"><input type="text" id="kw-new" placeholder="番組名・出演者" aria-label="足すキーワード" autocomplete="off" enterkeyhint="done"><button type="button" id="kw-addb">追加</button></div>
<div id="kw-msg" class="msg" role="status"></div>
<div id="kw-list" class="st-box"></div>
<h3>録らない言葉</h3>
<p class="hint" style="margin:0">この言葉が入っている番組は、どのキーワードでも録りません。押すと消えます。</p>
<div id="kw-ng"></div>
<div class="kw-add"><input type="text" id="kw-ngnew" placeholder="例: 再放送" aria-label="録らない言葉" autocomplete="off" enterkeyhint="done"><button type="button" id="kw-ngb">追加</button></div>
<div id="kw-bar"><b>未保存</b><button type="button" class="s" id="kw-undo">元に戻す</button><button type="button" id="kw-sched">保存して予約を更新</button></div>
<details id="kw-res" hidden><summary>予約の更新の結果を見る</summary><pre id="kw-out" class="term"></pre></details>
<details id="kw-raw"><summary>文字でまとめて編集</summary>
<p class="hint">1行に1つ。<code>@局ID</code> で局を限定、<code>-語</code> で除外、<code>once</code> で1日1回、<code>time=06:00-07:00</code> で始まる時刻、<code>in=title</code> で番組名だけを見る(<code>title</code>=番組名、<code>cast</code>=出演者、<code>desc</code>=番組説明。<code>in=title,cast</code> のように並べられます)、<code>nofeed</code> で専用の Podcast を作らない。行頭の <code>!</code> は録らない言葉、<code>#</code> はメモ(すぐ後ろに語を続けると休止中のキーワード)。</p>
<textarea id="kw" rows="14" spellcheck="false" placeholder="読み込み中…"></textarea>
<div class="btns"><button type="button" id="kw-save">保存だけする</button></div>
<p class="hint">「保存だけ」のときは、次の予約の更新(毎朝)で反映します。</p>
</details>
</div>
<script>(()=>{
  const $=i=>document.getElementById('kw'+(i?'-'+i:'')), ta=$(''), list=$('list'), ng=$('ng'), msg=$('msg'), WD='日月火水木金土';
  let base='', cur=-1, busy=false, ready=false;     // cur: 開いている行の番号
  const el=(n,c,t)=>{ const e=document.createElement(n); if(c) e.className=c; if(t!==undefined) e.textContent=t; if(n==='button') e.type='button'; return e; };
  const say=(t,err)=>{ msg.textContent=t; msg.className='msg '+(err?'err':'ok'); };
  const lines=()=>ta.value.split('\n'), dirty=()=>ta.value!==ta.defaultValue;
  const FS=['title','cast','desc'], FN={title:'番組名',cast:'出演者',desc:'番組説明'}, isAll=k=>k.fs.length===3;
  const RNG=/^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$/, p2=n=>('0'+n).slice(-2);
  // 1行を読む(schedule_programs.py の load_keywords と同じ決まり)。キーワードでなければ null
  function parse(l){ l=l.trim(); let off=false;
    if(/^#[^\s#]/.test(l)){ off=true; l=l.slice(1); }
    if(!l||l[0]==='#'||l[0]==='!') return null;
    const k={off:off,sids:[],nots:[],once:false,nofeed:false,times:[],fs:FS,bad:[]}, w=[];
    l.split(/\s+/).forEach(t=>{ const o=t.toLowerCase();
      if(t[0]==='@'&&t.length>1) k.sids=t.slice(1).split(',').map(x=>x.trim()).filter(Boolean);
      else if(t[0]==='-'&&t.length>1) k.nots.push(t.slice(1));
      else if(o==='once') k.once=true; else if(o==='nofeed') k.nofeed=true; else if(o==='feed') return;
      else if(o.startsWith('in=')){ const a=o.slice(3).split(',').map(x=>x.trim()).filter(Boolean); if(a.length&&a.every(x=>FN[x])) k.fs=FS.filter(x=>a.includes(x)); else k.bad.push(t); }
      else if(o.startsWith('time=')) t.slice(5).split(',').forEach(r=>{ const m=RNG.exec(r.trim()); if(m) k.times.push(p2(m[1]%24)+':'+m[2]+'-'+p2(m[3]%24)+':'+m[4]); else k.bad.push(r); });
      else w.push(t); });
    k.kw=w.join(' '); return k.kw?k:null; }
  const build=k=>(k.off?'#':'')+k.kw+(k.sids.length?' @'+k.sids.join(','):'')+k.nots.map(x=>' -'+x).join('')+(k.once?' once':'')+(k.times.length?' time='+k.times.join(','):'')+(isAll(k)?'':' in='+k.fs.join(','))+(k.nofeed?' nofeed':'');
  // 予約の理由に書かれる形(match_reason と同じ)
  const label=k=>k.kw+(k.sids.length?' @'+[...new Set(k.sids)].sort().join(','):'')+k.nots.map(x=>' -'+x).join('')+(k.once?' once':'')+(k.times.length?' time='+k.times.join(','):'')+(isAll(k)?'':' in='+k.fs.join(','));
  const stn=()=>(window.fmrecStatus||{}).stations||{};
  function hits(k){ const D=window.fmrecStatus; if(!D) return null; const n=label(k); return D.items.filter(x=>x.parts.some(p=>p.why&&p.why.kw===n)); }
  const when=s=>(+s.slice(4,6))+'/'+(+s.slice(6,8))+'('+WD[new Date(+s.slice(0,4),+s.slice(4,6)-1,+s.slice(6,8)).getDay()]+') '+s.slice(8,10)+':'+s.slice(10,12);
  function put(a){ ta.value=a.join('\n'); bar(); }
  function bar(){ $('bar').classList.toggle('on',ready&&dirty()); }
  function head(k,no,i){
    const h=el('button','kw-h'); h.setAttribute('aria-expanded',cur===i);
    h.append(el('span','no',k.off?'休':no)); const b=el('span','bd1'); b.append(el('span','wd',k.kw));
    const g=el('span','kw-tg'), t=(x,c)=>g.append(el('span','t '+(c||''),x));
    if(!isAll(k)) t(k.fs.map(x=>FN[x]).join('と')+'だけ見る'); k.sids.forEach(x=>t((stn()[x]||x)+' だけ')); if(k.once) t('1日1回'); k.times.forEach(x=>t(x.replace('-','〜')+' に開始')); if(k.nofeed) t('専用 Podcast なし');
    k.nots.forEach(x=>t('「'+x+'」を除く','x')); k.bad.forEach(x=>t('書き方が違います: '+x,'x')); b.append(g);
    const f=k.off?null:hits(k); if(f&&f.length) b.append(el('span','nx','次は '+when(f[0].start)+' '+f[0].title));
    h.append(b); if(k.off) h.append(el('span','ct z','休止中')); else if(f) h.append(el('span','ct'+(f.length?'':' z'),f.length?'予約 '+f.length+'件':'予約なし'));
    h.onclick=()=>{ cur=cur===i?-1:i; draw(); };
    return h; }
  function editor(c,k,no,i){
    const d=el('div','kw-ed'), fld=(t,...e)=>{ const f=el('div','f'); f.append(el('b','',t),...e); d.append(f); };
    const save=()=>{ const a=lines(); a[i]=build(k); put(a); c.replaceChild(head(k,no,i),c.firstChild); };
    const txt=(v,ph,nm)=>{ const e=el('input'); e.type='text'; e.value=v; e.placeholder=ph; e.setAttribute('aria-label',nm); e.autocomplete='off'; return e; };
    const w=txt(k.kw,'','キーワード');
    w.oninput=()=>{ const v=w.value.replace(/^[#!\s]+/,'').split(/\s+/).filter(x=>x&&!/^[@-]./.test(x)&&!/^(once|feed|nofeed|time=.*|in=.*)$/i.test(x)).join(' '); if(v){ k.kw=v; save(); } };
    fld('キーワード',w);
    const fs=el('div','kw-sts'), pf=()=>{ fs.textContent=''; FS.forEach(x=>{ const b=el('button',k.fs.includes(x)?'on':'',FN[x]); b.setAttribute('aria-pressed',k.fs.includes(x));
      b.onclick=()=>{ const a=FS.filter(y=>y===x?!k.fs.includes(x):k.fs.includes(y)); if(!a.length) return say('どれか1つは選んでください',true); k.fs=a; k.bad=[]; save(); pf(); }; fs.append(b); }); };
    pf(); fld('探すところ(除く言葉も、ここで選んだ所だけを見ます)',fs);
    const s=el('div','kw-sts'), S=stn(), ids=[...new Set(Object.keys(S).concat(k.sids))];
    const paint=()=>{ s.textContent=''; const all=el('button',k.sids.length?'':'on','全部の局'); all.onclick=()=>{ k.sids=[]; save(); paint(); }; s.append(all);
      ids.forEach(x=>{ const b=el('button',k.sids.includes(x)?'on':'',S[x]||x); b.onclick=()=>{ k.sids=k.sids.includes(x)?k.sids.filter(y=>y!==x):k.sids.concat(x); save(); paint(); }; s.append(b); }); };
    paint(); fld('録る局',s);
    const n=txt(k.nots.join(' '),'空白で区切って、いくつでも','除く言葉'); n.oninput=()=>{ k.nots=n.value.split(/[\s、,]+/).map(x=>x.replace(/^-+/,'')).filter(Boolean); save(); }; fld('この言葉が入っていたら除く',n);
    if(k.times.length>1){ const m=txt(k.times.join(','),'06:00-07:00,18:00-19:00','時間帯'); m.onchange=()=>{ k.times=m.value.split(',').map(x=>x.trim()).filter(x=>RNG.test(x)); k.bad=[]; save(); }; fld('始まる時刻',m); }
    else { const r=el('div'), a=el('input'), b=el('input'), o=(k.times[0]||'-').split('-'); a.type=b.type='time'; a.value=o[0]; b.value=o[1]; a.setAttribute('aria-label','ここから'); b.setAttribute('aria-label','ここまで');
      a.onchange=b.onchange=()=>{ k.times=a.value&&b.value?[a.value.slice(0,5)+'-'+b.value.slice(0,5)]:[]; k.bad=[]; save(); }; r.append(a,' 〜 ',b); fld('始まる時刻(両方空なら、いつでも)',r); }
    const chk=(t,v,fn)=>{ const l=el('label'), x=el('input'); x.type='checkbox'; x.checked=v; x.onchange=()=>{ fn(x.checked); save(); }; l.append(x,t); return l; };
    fld('そのほか',chk('1日1回だけ録る(同じ日の再放送は録らない)',k.once,v=>k.once=v),chk('専用の Podcast を作る',!k.nofeed,v=>k.nofeed=!v));
    const ops=el('div','kw-ops'), op=(t,fn,c)=>{ const b=el('button',c||'',t); b.onclick=fn; ops.append(b); return b; };
    const mv=q=>{ const a=lines(); let j=i+q; while(a[j]!==undefined&&!parse(a[j])) j+=q; if(a[j]===undefined) return; const x=a[i]; a[i]=a[j]; a[j]=x; cur=j; put(a); draw(); };
    op('↑ 優先を上げる',()=>mv(-1)); op('↓ 下げる',()=>mv(1)); op(k.off?'再開する':'休止する',()=>{ k.off=!k.off; save(); draw(); });
    op('削除',()=>{ const a=lines(); a.splice(i,1); cur=-1; put(a); draw(); say('「'+k.kw+'」を外しました。保存すると決まります'); },'d');
    d.append(ops); return d; }
  function draw(){
    list.textContent=''; ng.textContent=''; let no=0;
    lines().forEach((l,i)=>{ const v=l.trim();
      if(v[0]==='!'&&v.slice(1).trim()){ const b=el('button','',v.slice(1).trim()+' ×'); b.setAttribute('aria-label',v.slice(1).trim()+' を消す'); b.onclick=()=>{ const a=lines(); a.splice(i,1); cur=-1; put(a); draw(); }; ng.append(b); return; }
      const k=parse(l); if(!k) return; if(!k.off) no++;
      const c=el('div','kw-c'+(k.off?' pz':'')+(cur===i?' op':'')); c.append(head(k,no,i)); if(cur===i) c.append(editor(c,k,no,i)); list.append(c); });
    if(!list.firstChild) list.append(el('div','kw-h',ready?'まだありません。上の欄に番組名か出演者を入れて「追加」を押してください':'読み込み中…'));
    bar(); }
  function add(inp,pre){ const v=inp.value.replace(/\s+/g,' ').trim().replace(/^[#!]+\s*/,''); if(!v||!ready) return;
    if(!pre&&!parse(v)) return say('キーワードになる言葉を入れてください',true);
    const a=lines(); while(a.length&&!a[a.length-1].trim()) a.pop();
    if(a.some(x=>x.trim()===pre+v)) return say('「'+v+'」はもうあります',true);
    a.push(pre+v,''); cur=pre?-1:a.length-2; put(a); inp.value=''; draw(); say('「'+v+'」を足しました。保存すると決まります');
    if(!pre) list.lastChild.scrollIntoView({block:'center'}); }
  [['new','addb',''],['ngnew','ngb','!']].forEach(([i,b,p])=>{ $(b).onclick=()=>add($(i),p); $(i).onkeydown=e=>{ if(e.key==='Enter'&&!e.isComposing&&e.keyCode!==229){ e.preventDefault(); add($(i),p); } }; });
  ta.oninput=()=>{ cur=-1; draw(); };
  const get=async()=>{ const r=await fetch('api/keywords',{credentials:'include',cache:'no-store'}), d=await r.json(); if(!r.ok||d.error) throw new Error(d.error||'HTTP '+r.status); return d.text||''; };
  async function load(force){
    if(ready&&dirty()&&force!==true) return;      // 書きかけは消さない
    try{ const t=await get(); base=t; ta.value=t; ta.defaultValue=ta.value; ready=true; cur=-1; draw(); }
    catch(e){ if(!ready){ ta.disabled=true; document.querySelectorAll('#kw-box button,#kw-box input').forEach(b=>b.disabled=true); list.textContent=''; } say('読み込めません: '+e.message,true); } }
  async function save(){
    say('保存中…');
    try{
      if(await get()!==base&&!confirm('この画面を開いたあとに、キーワードがほかで変わっています(番組表の「毎週」など)。\nこの画面の内容で上書きしますか?')){ say('保存していません。「元に戻す」で新しい内容を読み込めます',true); return false; }
      const t=ta.value, r=await fetch('api/keywords',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})}), d=await r.json();
      if(!r.ok||d.error) throw new Error(d.error||'HTTP '+r.status);
      base=t&&!t.endsWith('\n')?t+'\n':t; ta.defaultValue=t; bar(); say('保存しました'); return true;
    }catch(e){ say('保存できません: '+e.message,true); return false; } }
  async function run(fn){ if(busy||!ready) return; busy=true; const b=[$('upd'),$('sched'),$('save'),$('undo')]; b.forEach(x=>x.disabled=true); try{ await fn(); } finally{ busy=false; b.forEach(x=>x.disabled=false); } }
  $('save').onclick=()=>run(save);
  $('undo').onclick=()=>run(async()=>{ await load(true); say('元に戻しました'); });
  // 変更があれば保存してから、予約を更新する
  $('sched').onclick=$('upd').onclick=()=>run(async()=>{
    const ch=dirty(); if(ch&&!await save()) return;
    cur=-1; draw(); say((ch?'保存しました。':'')+'予約を更新中(数十秒かかります)…'); msg.scrollIntoView({block:'center'});
    try{ const r=await fetch('api/schedule',{method:'POST',credentials:'include'}), d=await r.json();
      if(!r.ok||d.error) throw new Error(d.error||'HTTP '+r.status);
      $('out').textContent=d.output||'(出力なし)'; $('res').hidden=false; $('res').open=!d.ok;
      say(d.ok?'予約を更新しました':'予約の更新でエラー(下の結果を見てください)',!d.ok); }
    catch(e){ say((ch?'保存はできましたが、':'')+'予約を更新できません: '+e.message,true); }
    if(window.fmrecReloadStatus) window.fmrecReloadStatus(); if(window.fmrecReloadGuide) window.fmrecReloadGuide(); });
  // 予約のデータが新しくなったら件数を書き直す(編集を開いているあいだは触らない)
  document.addEventListener('fmrec-status',()=>{ if(ready&&cur<0) draw(); });
  window.fmrecReloadKeywords=load; draw(); load();
})();</script>"""

# 予約状況タブ。/api/status(tuner_status.py --json)のデータを番組ごとに並べる。
# データが無いとき(配信サーバーの再起動前など)は、文字の表示だけを出す
STATUS_SECTION = r"""<h2 class="hd">録音・予約の状況<button id="st-reload" class="reload">↻ 更新</button></h2>
<p id="st-msg" class="msg"></p>
<div id="st-new"></div>
<details id="st-raw"><summary>文字で見る(くわしい状態)</summary><pre id="st-out">読み込み中…</pre></details>
<script>
(function(){
  const box=document.getElementById('st-new'), raw=document.getElementById('st-raw'), pre=document.getElementById('st-out'),
        msg=document.getElementById('st-msg'), tab=document.getElementById('tab-status'), WD='日月火水木金土';
  let D=null, busy=false, loading=false, last=0;
  const open=new Set(), days={};      // 開いている番組と、日ごとの開閉(更新しても保つ)
  function el(t,c,x){ const e=document.createElement(t); if(c) e.className=c; if(x!==undefined) e.textContent=x; return e; }
  function say(t,err){ msg.textContent=t; msg.className='msg '+(err?'err':'ok'); }
  const dt=s=>new Date(+s.slice(0,4),+s.slice(4,6)-1,+s.slice(6,8),+s.slice(8,10),+s.slice(10,12),+s.slice(12,14));
  const hm=s=>s.slice(8,10)+':'+s.slice(10,12), md=s=>(+s.slice(4,6))+'/'+(+s.slice(6,8))+'('+WD[dt(s).getDay()]+')';
  const ymd=d=>d.getFullYear()+('0'+(d.getMonth()+1)).slice(-2)+('0'+d.getDate()).slice(-2);
  const dev=t=>({airspy:'Airspy',shark:'radioSHARK',rtlsdr:'RTL-SDR'})[t]||t;
  function tname(no){ const t=D.tuners.find(x=>String(x.no)===String(no)); if(!t) return 'FM';
    const same=D.tuners.filter(x=>x.type===t.type).length>1; return dev(t.type)+(same?' '+t.no:''); }
  const rname=r=>r.tuner==='R'?'radiko':r.tuner==='RT'?'radiko(放送後に取得)':'FM '+tname(r.tuner);
  const recOn=x=>x.recs.some(r=>r.on);
  function dayName(k){ const n=dt(D.now), t=new Date(n.getFullYear(),n.getMonth(),n.getDate()+1), s=md(k+'000000');
    return k===D.now.slice(0,8)?'今日 '+s:k===ymd(t)?'明日 '+s:s; }
  function station(sid){ const f=(window.fmrecLogos||{})[sid], nm=D.stations[sid]||sid;
    if(!f) return el('span','',nm);
    const b=el('span','st-lg'), i=el('img'); i.alt=nm; i.title=nm; i.src=f; i.onerror=()=>b.replaceWith(el('span','',nm)); b.appendChild(i); return b; }
  function tags(x,on){ const r=[], seen=new Set();
    x.recs.forEach(q=>{ if(on&&!q.on) return; const n=on||q.tuner[0]==='R'?rname(q):'FM'; if(seen.has(n)) return; seen.add(n);
      r.push(el('span','st-tag '+(q.tuner[0]==='R'?'rk':''),n)); });
    if(x.no_fm&&!on) r.push(el('span','st-tag no','FM の予約なし'));
    return r; }
  function why(p){ if(!p||!p.known) return '';
    if(!p.why) return dt(p.start)<=dt(D.now)?'いまはどのキーワードにも当たっていません'
      :'いまはどのキーワードにも当たっていません(次の予約の更新で取り消されます)';
    if(!p.why.kw) return p.why.where||'';
    return 'キーワード「'+p.why.kw+'」が'+(p.why.where||'')+'に一致'+(p.why.snip?': '+p.why.snip:''); }
  // 当たったキーワード(番組名を開かなくても見えるように出す短い形)
  function kwLine(ps){ const m=new Map();
    ps.forEach(p=>{ if(p.why) m.set((p.why.kw||'')+'|'+(p.why.where||''),p.why); });
    if(!m.size) return null;
    const d=el('div','st-kw');
    [...m.values()].forEach((w,i)=>{ if(i) d.appendChild(document.createTextNode(' / '));
      if(w.kw){ d.appendChild(el('b','','「'+w.kw+'」')); d.appendChild(document.createTextNode(' '+(w.where||''))); }
      else d.appendChild(document.createTextNode(w.where||'')); });
    return d; }
  async function post(path,body,doing,done){
    if(busy){ say('処理中です。少し待ってください',true); return; }
    busy=true; box.querySelectorAll('.st-b').forEach(b=>b.disabled=true); say(doing); msg.scrollIntoView({block:'center'});
    let t=done, bad=false;
    try{ const r=await fetch(path,{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const d=await r.json();
      if(!r.ok||d.error){ t=d.error||('HTTP '+r.status); bad=true; }
      else if(!d.ok){ t='処理でエラー: '+String(d.output||'').slice(-300); bad=true; } }
    catch(e){ t='失敗: '+e; bad=true; }
    busy=false; await load(true); say(t,bad); if(window.fmrecReloadGuide) window.fmrecReloadGuide(); }
  function btn(t,c,fn){ const b=el('button','st-b '+c,t); b.type='button'; b.disabled=busy; b.onclick=fn; return b; }
  const skipBtn=(p,t)=>btn(t||'取消','',()=>{ if(confirm('「'+p.title+'」('+md(p.start)+' '+hm(p.start)+')の録音を取り消しますか?\nキーワードはそのまま残ります。'))
    post('api/manual',{op:'skip',pid:p.pid},'取り消しています(数十秒かかります)…','取り消しました'); });
  function warn(t,ls){ const w=el('div','st-warn'); w.appendChild(el('b','',t)); ls.forEach(x=>w.appendChild(el('div','',x))); return w; }
  // 録音中の1件
  function nowCard(x){
    const c=el('div','st-box st-now'), h=el('div','hd1'), n=dt(D.now), s=dt(x.start), e=dt(x.end), wait=n<s;
    h.appendChild(el('span','st-tag rec',wait?'まもなく録音':'● 録音中')); h.appendChild(station(x.sid)); tags(x,true).forEach(t=>h.appendChild(t));
    c.appendChild(h); c.appendChild(el('div','ti',x.title)); const kw=kwLine(x.parts); if(kw) c.appendChild(kw);
    const m=el('div','st-mt'); m.appendChild(el('span','',hm(x.start)+'〜'+hm(x.end)));
    if(!wait) m.appendChild(el('span','left','あと'+Math.max(0,Math.ceil((e-n)/60000))+'分')); c.appendChild(m);
    const b=el('div','st-bar'), i=el('i'); i.style.width=Math.min(100,Math.max(0,(n-s)/(e-s)*100))+'%'; b.appendChild(i); c.appendChild(b);
    const p=x.parts.find(q=>dt(q.start)<=n&&n<dt(q.end));
    if(p){ const bs=el('div','bs'), fm=x.recs.some(r=>r.on&&r.tuner[0]!=='R');
      if(window.fmrecLivePlay) bs.appendChild(btn('▶︎ 聴く','go',()=>window.fmrecLivePlay(x.sid,false,fm?undefined:'radiko')));
      bs.appendChild(btn('録音停止','',()=>{ if(confirm('「'+p.title+'」の録音をここで止めますか?\nここまでの録音は残ります。この回の続きは録りません。'))
        post('api/record/stop',{pid:p.pid},'録音を止めています(1分ほどかかることがあります)…','録音を止めました'); }));
      c.appendChild(bs); }
    return c; }
  // これからの1件。番組名を押すと、理由・出演者・録音の時間が開く
  function row(x,sk){
    const r=el('div','st-it'+(sk?' sk':'')), k=(sk?'s':'')+x.pid; if(open.has(k)) r.classList.add('op');
    const t=el('div','tm',hm(x.start)); t.appendChild(el('small','',hm(x.end))); r.appendChild(t);
    const b=el('div','bd1'), ti=el('button','ti',x.title); ti.type='button'; ti.setAttribute('aria-expanded',open.has(k));
    ti.onclick=()=>{ const o=r.classList.toggle('op'); ti.setAttribute('aria-expanded',o); o?open.add(k):open.delete(k); };
    b.appendChild(ti);
    const m=el('div','st-mt'); m.appendChild(station(x.sid)); (sk?[el('span','','取消済み')]:tags(x)).forEach(q=>m.appendChild(q)); b.appendChild(m);
    const ps=sk?[x]:x.parts, d=el('div','st-dt'), kw=kwLine(ps); if(kw) b.appendChild(kw);
    if(!sk&&ps.length&&ps.every(p=>p.known&&!p.why)) b.appendChild(el('div','st-mt',why(ps[0])));
    const pf=[...new Set(ps.map(p=>p.pfm).filter(Boolean))]; if(pf.length) d.appendChild(el('div','','出演: '+pf.join(' / ')));
    [...new Set(ps.map(why).filter(Boolean))].forEach(w=>d.appendChild(el('div','',w)));
    if(!sk) x.recs.forEach(q=>d.appendChild(el('div','','録音 '+hm(q.start)+'〜'+hm(q.end)+' '+rname(q))));
    if(!sk&&x.no_fm) d.appendChild(el('div','','FM でも受信できる局ですが、FM の予約はありません(radiko だけで録ります)'));
    if(ps.length>1) ps.forEach(p=>{ const q=el('div','pt'); q.appendChild(el('span','',hm(p.start)+'〜'+hm(p.end)+' '+p.title)); q.appendChild(skipBtn(p)); d.appendChild(q); });
    if(!d.childNodes.length) d.appendChild(el('div','','くわしい情報はありません'));
    b.appendChild(d); r.appendChild(b);
    if(sk) r.appendChild(btn('戻す','un',()=>post('api/manual',{op:'clear',pid:x.pid},'予約を戻しています(数十秒かかります)…','取消を戻しました')));
    // 続きの番組をまとめて録る予約は、内訳を開いて番組ごとに取り消す
    else if(ps.length>1) r.appendChild(btn('内訳','un',()=>ti.click()));
    else if(ps.length) r.appendChild(skipBtn(ps[0]));
    return r; }
  function draw(){
    box.innerHTML='';
    const on=D.items.filter(recOn), next=D.items.filter(x=>!recOn(x)), today=next.filter(x=>x.start.slice(0,8)===D.now.slice(0,8)).length;
    box.appendChild(el('p','','')).id='st-sum';
    box.firstChild.textContent=(on.length?'録音中 '+on.length+'件 ・ ':'')+'今日あと '+today+'件 ・ 予約は全部で '+next.length+'件';
    const lost=D.tuners.filter(t=>t.state==='lost'&&t.since>90);
    if(lost.length) box.appendChild(warn('録音中のはずですが、録音が動いていません',lost.map(t=>'FM '+tname(t.no))));
    if(D.fails.length) box.appendChild(warn('この24時間に録音の失敗が '+D.fails.length+'件あります',
      D.fails.slice(0,5).map(f=>md(f.at)+' '+hm(f.at)+' ['+(f.kind==='radiko'?'radiko':'FM')+'] '+f.title).concat(D.fails.length>5?['ほか '+(D.fails.length-5)+'件']:[])));
    if(D.at!==null&&D.at<D.future) box.appendChild(warn('予約の一部が登録されていないようです',['「キーワード」タブの「予約を更新」を押すと、登録し直します']));
    on.forEach(x=>box.appendChild(nowCard(x)));
    box.appendChild(el('h3','','受信機'));
    const tb=el('div','st-box');
    D.tuners.forEach(t=>{ const r=el('div','st-tn'), v=el('div','v'); r.appendChild(el('span','nm',tname(t.no)));
      const a={rec:['● 録音中','r'],lost:[t.since>90?'録音が動いていません':'まもなく録音','r'],listen:['聴取中 '+t.station,''],other:['録音中(予約に無い録音)','r'],idle:['空き','']}[t.state];
      v.appendChild(el('b',a[1],a[0]));
      const nx=next.find(x=>x.recs.some(q=>q.tuner===String(t.no)));
      v.appendChild(el('small','',nx?'次は '+(nx.start.slice(0,8)===D.now.slice(0,8)?'':md(nx.start)+' ')+hm(nx.start)+' '+nx.title:'予約はありません'));
      r.appendChild(v); tb.appendChild(r); });
    box.appendChild(tb);
    box.appendChild(el('h3','','これからの予約'));
    if(D.radiko_off) box.appendChild(el('p','hint','radiko は録らない設定です。'));
    const g={}; next.forEach(x=>(g[x.start.slice(0,8)]=g[x.start.slice(0,8)]||[]).push([x,false]));
    D.skipped.forEach(x=>(g[x.start.slice(0,8)]=g[x.start.slice(0,8)]||[]).push([x,true]));
    const ks=Object.keys(g).sort(); if(!ks.length) box.appendChild(el('p','hint','予約はありません。'));
    ks.forEach((k,i)=>{ const d=el('details','st-box st-day'), s=el('summary','',dayName(k)), n=g[k].filter(q=>!q[1]).length, c=g[k].length-n;
      s.appendChild(el('span','',n+'件'+(c?'(ほかに取消 '+c+'件)':''))); d.appendChild(s);
      d.open=k in days?days[k]:i<2;      // 近い2日ぶんだけ開いておく
      s.addEventListener('click',()=>{ days[k]=!d.open; });
      g[k].sort((a,b)=>a[0].start<b[0].start?-1:a[0].start>b[0].start?1:0).forEach(q=>d.appendChild(row(q[0],q[1]))); box.appendChild(d); });
  }
  async function load(quiet){
    if(loading) return; loading=true; if(!quiet) say('読み込み中…');
    try{ const r=await fetch('api/status',{credentials:'include',cache:'no-store'}), d=await r.json();
      pre.textContent=d.error||d.text||'(出力なし)';
      const bad=/!!!/.test(pre.textContent); pre.classList.toggle('warn',bad);
      D=d.items?d:null; last=Date.now();
      document.getElementById('st-dot').classList.toggle('on',bad||!!(D&&D.tuners.some(t=>t.state==='lost'&&t.since>90)));
      window.fmrecStatus=D; document.dispatchEvent(new Event('fmrec-status'));
      if(D) draw(); else { box.innerHTML=''; raw.open=true; }
      if(!quiet) say(''); }
    catch(e){ say('取得失敗: '+e,true); }
    loading=false; }
  document.getElementById('st-reload').onclick=()=>{ if(!busy) load(false); };
  window.fmrecReloadStatus=()=>{ if(!busy) load(true); };
  window.fmrecStatusTab=()=>{ if(!busy&&Date.now()-last>5000) load(true); };
  // 開いているあいだは、1分ごとに残り時間などを新しくする
  setInterval(()=>{ if(!busy&&!document.hidden&&tab.classList.contains('on')) load(true); },60000);
  load(false);
})();
</script>"""

# 録音済みのファイルを選んで放送中タブ。一覧は Podcast のフィード(feed*.xml)を読んで作る。
# @@FEEDS@@ は write_index がフィードの選択肢に置き換える
REC_SECTION = r"""
<h2 class="hd">録音を聴く<button id="rc-reload" class="reload">↻ 更新</button></h2>
<div class="rc-ctl"><select id="rc-feed" aria-label="フィード">@@FEEDS@@</select>
<input type="search" id="rc-q" placeholder="番組名・局・日付で探す" autocomplete="off"></div>
<details class="howto"><summary>使い方</summary>録音が終わった番組を、新しい順に並べています。上の欄で Podcast のフィード(キーワード別・番組別・放送局別など)を選ぶと、その中の録音だけになります。<br>番組名をタップすると説明が開きます。<br>途中で止めても、次は続きから鳴ります。聴いた位置はこの端末だけで覚えていて、Podcast アプリとは連動しません。</details>
<div id="rc-msg" class="msg"></div>
<ul id="rc"></ul>
<button id="rc-more" class="reload">もっと見る</button>
<script>
(function(){
  const sel=document.getElementById('rc-feed'), q=document.getElementById('rc-q'), list=document.getElementById('rc'),
        msg=document.getElementById('rc-msg'), more=document.getElementById('rc-more');
  const PAGE=50, HEAD=150000;   // 最初はフィードの頭(約150KB)だけ読む。全部だと1MBを超えるものがある
  let items=[], whole=false, shown=PAGE, gen=0, loading=null, opened=false;
  function say(t,err){ msg.textContent=t; msg.className='msg '+(err?'err':''); }
  function el(tag,cls,text){ const e=document.createElement(tag); if(cls) e.className=cls;
    if(text!==undefined) e.textContent=text; return e; }
  // フィードの URL には配信用の別の住所が入っているので、ファイル名だけ取り出して使う
  function local(u){ return u?u.split('?')[0].split('/').pop():''; }
  const WD='日月火水木金土';
  function two(n){ return ('0'+n).slice(-2); }
  function parse(xml){
    const ns='http://www.itunes.com/dtds/podcast-1.0.dtd', FNS='https://github.com/tomolab/fmrec';
    const a=xml.indexOf('<item>'), b=xml.lastIndexOf('</item>'); if(a<0||b<0) return [];
    const doc=new DOMParser().parseFromString('<r xmlns:itunes="'+ns+'" xmlns:fmrec="'+FNS+'">'+xml.slice(a,b+7)+'</r>','application/xml');
    if(doc.querySelector('parsererror')) throw new Error('フィードを読めません(作り直している途中かもしれません)');
    return [...doc.getElementsByTagName('item')].map(x=>{
      const t=n=>{ const e=x.getElementsByTagName(n)[0]; return e?e.textContent:''; };
      const i=n=>{ const e=x.getElementsByTagNameNS(ns,n)[0]; return e||null; };
      const v=n=>i(n)?i(n).textContent:'';
      const d=new Date(t('pubDate')), id=t('guid'), enc=x.getElementsByTagName('enclosure')[0];
      const when=isNaN(d)?'':d.getFullYear()+'/'+(d.getMonth()+1)+'/'+d.getDate()+'('+WD[d.getDay()]+') '+two(d.getHours())+':'+two(d.getMinutes());
      // 説明はフィードの中で HTML 用に変換されているので、文字に戻す(タグとしては扱わない)
      const ta=document.createElement('textarea');
      ta.innerHTML=t('description').replace(/(<br>)+/g,'\n').replace(/</g,'&lt;');
      const it={id:id, url:local(enc&&enc.getAttribute('url')), when:when, dur:v('duration'),
        title:t('title').replace(/\s*\d{4}年\d{2}月\d{2}日(\([^)]*\))?(\d{2}時\d{2}分)?\s*$/,'')||t('title'),
        st:v('subtitle'), pfm:v('author'), img:local(i('image')&&i('image').getAttribute('href')),
        how:/_radiko_/.test(id)?'radiko':/_FM[\d.]+MHz_/.test(id)?'FM':'', desc:ta.value};
      // FM が録れなかった回の印(題名の頭の【FM…】)は、札にして出す
      const mk=it.title.match(/^【(FM[^】]*)】/); it.miss=mk?mk[1]:''; if(mk) it.title=it.title.slice(mk[0].length);
      // 同じ回のもう片方の録音(フィードの fmrec:alt)
      it.alts=[...x.getElementsByTagNameNS(FNS,'alt')].map(a=>{ const g=a.getAttribute('guid')||'';
        return {id:g, url:local(a.getAttribute('url')), when:it.when, dur:a.getAttribute('duration')||'', title:it.title,
          st:it.st, pfm:it.pfm, img:local(a.getAttribute('art'))||it.img, desc:it.desc,
          how:/_radiko_/.test(g)?'radiko':/_FM[\d.]+MHz_/.test(g)?'FM':''}; }).filter(a=>a.url&&a.how&&a.how!==it.how);
      it.key=norm([it.miss,it.title,it.st,it.pfm,it.when,it.how].join(' '));
      return it; }).filter(it=>it.url);
  }
  // 全角と半角、大文字と小文字を区別せずに探す
  function norm(s){ return (s.normalize?s.normalize('NFKC'):s).toLowerCase(); }
  async function fetchFeed(all){
    const g=gen, f=sel.value; if(!f) return;
    const r=await fetch(encodeURIComponent(f),{credentials:'include',cache:'no-cache',
      headers:all?{}:{Range:'bytes=0-'+(HEAD-1)}});
    if(!r.ok) throw new Error(r.status===404?'フィードがありません。ページを再読み込みしてください':'HTTP '+r.status);
    const t=await r.text(); if(g!==gen) return;
    const total=+((r.headers.get('Content-Range')||'').split('/')[1]||0);
    let w=r.status!==206||total<=HEAD, xs=parse(t);
    if(!xs.length&&!w) return fetchFeed(true);
    items=xs; whole=w;
  }
  async function load(keep){
    gen++; loading=null; const g=gen; if(!keep){ items=[]; whole=false; shown=PAGE; list.innerHTML=''; more.classList.remove('on'); }
    say(keep?'':'読み込み中…');
    try{ await fetchFeed(!!q.value.trim()||(keep&&whole)||shown>PAGE); if(g!==gen) return; say(''); draw(); }
    catch(e){ if(g===gen) say('読み込めません: '+e.message,true); }
  }
  // 続きを見る・探すときに、残りも読む
  function needAll(){ if(whole) return Promise.resolve();
    if(!loading){ const g=gen; say('残りを読み込み中…');
      loading=fetchFeed(true).then(()=>{ if(g===gen) say(''); })
        .catch(e=>{ if(g===gen){ loading=null; say('読み込めません: '+e.message,true); } throw e; }); }
    return loading; }
  function hms(s){ const h=Math.floor(s/3600), m=Math.floor(s/60)%60; return h?h+'時間'+(m?m+'分':''):Math.max(1,m)+'分'; }
  function durSec(d){ return d.split(':').reduce((a,x)=>a*60+(+x||0),0); }
  // 同じ回を FM と radiko の両方で録っていたら、1行にまとめて、どちらを聴くか選べるようにする
  // (番組名と、ファイル名の放送日時が同じもの)
  function group(xs){
    // フィードの項目(lead)と、その fmrec:alt をつなぎ、つながったものを1行にする。
    // radiko の分割が別々の項目として載っていても、FM を介して同じ行になる
    const stamp=id=>(id.match(/\d{4}年\d{2}月\d{2}日\([^)]*\)\d{2}時\d{2}分/)||[''])[0];
    const par={}, byId={}, order=[], m={};
    const f=i=>{ while(par[i]!==i){ par[i]=par[par[i]]; i=par[i]; } return i; };
    const u=(a,b)=>{ a=f(a); b=f(b); if(a!==b) par[b]=a; };
    const reg=(it,lead)=>{ if(!(it.id in par)) par[it.id]=it.id; if(lead||!byId[it.id]) byId[it.id]=it; };
    xs.forEach(it=>{
      reg(it,true); order.push(it.id);
      const t=stamp(it.id), k=t&&it.how?norm(it.title)+'|'+t+'|'+it.how:'';
      (it.alts||[]).forEach(a=>{ reg(a,false); u(it.id,a.id); });
      // 同じ録音が別の項目として重なって載っている場合(重複除去なし)もまとめる
      const k2=t?norm(it.title)+'|'+t:''; if(k2){ if(m[k2]) u(m[k2],it.id); else m[k2]=it.id; } });
    const rows={}, out=[];
    order.forEach(id=>{ const r=f(id); if(!rows[r]){ rows[r]=[]; out.push(rows[r]); } });
    Object.keys(par).forEach(id=>{ const r=f(id); if(rows[r]) rows[r].push(byId[id]); });
    // FM を先に。radiko の分割は放送順
    const tm=id=>stamp(id).replace(/\([^)]*\)/,'');
    out.forEach(g=>g.sort((a,b)=>(a.how==='FM'?0:1)-(b.how==='FM'?0:1)||(tm(a.id)<tm(b.id)?-1:tm(a.id)>tm(b.id)?1:0)));
    return out; }
  function prog(li){
    const g=li._g, e=li.querySelector('.pg'); let on=false, done=false, txt='';
    li.querySelectorAll('button.pl').forEach(b=>{ const it=b._it;
      const p=window.fmrecPos&&window.fmrecPos(it.id), o=window.fmrecFileNow&&window.fmrecFileNow()===it.id;
      const d=!!(p&&p[0]<0), c=!!(p&&p[0]>10);
      const same=g.filter(x=>x.how===it.how), w=g.length>1?' '+it.how+(same.length>1?' '+(same.indexOf(it)+1):''):'';
      if(o||(!txt&&(d||c))) txt=(g.length>1?' /'+w+': ':' / ')+(d?'聴きました':c?'残り'+hms(p[1]-p[0]):'再生中');
      if(o) on=true; if(d) done=true;
      b.disabled=o; b.textContent=g.length>1?(o?'再生中'+w:(c?'▶︎ 続き':'▶︎')+w):(o?'再生中':c?'▶︎ 続き':'▶︎ 聴く');
      if(g.length>1) b.appendChild(el('small','dl',hms(durSec(it.dur)))); });
    li.classList.toggle('playing',on); li.classList.toggle('done',done&&!on);
    e.textContent=/再生中$/.test(txt)?'':txt; }
  function draw(){
    const ws=norm(q.value).split(/\s+/).filter(w=>w);
    const hit=group(ws.length?items.filter(it=>ws.every(w=>it.key.indexOf(w)>=0)):items);
    list.innerHTML='';
    hit.slice(0,shown).forEach(g=>{
      const it=g[0], li=el('li'); li._g=g;
      if(it.img){ const im=el('img'); im.alt=''; im.loading='lazy'; im.src=it.img;
        im.onerror=()=>im.replaceWith(el('span','noimg')); li.appendChild(im); }
      else li.appendChild(el('span','noimg'));
      const lt=el('div','lt'); lt.appendChild(el('span','tt',it.title));
      // FM 録音か radiko 録音かを、局名の前の札で示す
      const i1=el('span','in2');
      g.map(x=>x.how).filter((v,i,a)=>v&&a.indexOf(v)===i).forEach(h=>{
        const nn=g.filter(x=>x.how===h).length;
        i1.appendChild(el('span','src '+(h==='radiko'?'rk':'fm'),h+'録音'+(nn>1?'('+nn+'分割)':''))); });
      i1.appendChild(document.createTextNode(it.st+(it.pfm?' / '+it.pfm:''))); lt.appendChild(i1);
      const ms=g.map(x=>x.miss).find(v=>v); if(ms){ i1.insertBefore(el('span','src miss','⚠ '+ms),i1.firstChild); li.classList.add('miss'); }
      // FM と radiko の両方あるときは、長さはそれぞれのボタンの中に出す
      const s=el('span','in2',it.when+(g.length>1?'':' / '+hms(durSec(it.dur))));
      s.appendChild(el('span','pg')); lt.appendChild(s);
      lt.onclick=()=>{ const o=li.querySelector('.ds'); if(o){ o.remove(); return; }
        li.appendChild(el('div','ds',it.desc||'説明はありません')); };
      li.appendChild(lt);
      const bs=el('div','bts');
      g.forEach((x,i)=>{ const b=el('button','pl'+(i?' alt':'')); b._it=x;
        b.onclick=()=>window.fmrecFilePlay({id:x.id,url:x.url,title:x.title,
          sub:[x.st+(x.how?'('+x.how+'録音)':''),x.when].filter(v=>v).join(' / '),img:x.img||it.img});
        bs.appendChild(b); });
      li.appendChild(bs); list.appendChild(li); prog(li); });
    more.classList.toggle('on',hit.length>shown||!whole);
    if(!hit.length&&whole) say(ws.length?'見つかりません':'録音がありません');
    else if(ws.length&&whole) say(hit.length+'件見つかりました');
    else if(!msg.classList.contains('err')) say('');
  }
  window.fmrecRecMark=()=>[...list.children].forEach(li=>prog(li));
  more.onclick=()=>{ needAll().then(()=>{ shown+=PAGE; draw(); }).catch(()=>{}); };
  let tm=null;
  q.oninput=()=>{ clearTimeout(tm); tm=setTimeout(()=>{ shown=PAGE;
    const g=gen; (q.value.trim()?needAll():Promise.resolve()).then(()=>{ if(g===gen) draw(); }).catch(()=>{}); },250); };
  function remember(){ try{ localStorage.setItem('fmrecFeed',sel.value); }catch(e){} }
  sel.onchange=()=>{ remember(); load(); };
  document.getElementById('rc-reload').onclick=()=>load(true);
  try{ const f=localStorage.getItem('fmrecFeed');
    if(f&&[...sel.options].some(o=>o.value===f)) sel.value=f; }catch(e){}
  // タブを開いたとき。2回目からは並びを保ったまま新しくする
  window.fmrecRecTab=()=>{ load(opened); opened=true; };
  // Podcast タブの「聴く」から
  document.addEventListener('click',e=>{ const b=e.target.closest&&e.target.closest('button.hear'); if(!b) return;
    sel.value=b.dataset.feed; remember(); q.value=''; opened=false; location.hash='#rec'; window.scrollTo(0,0); });
})();
</script>
"""

def write_index(out_dir, base_url, feed_title, main_feeds, station_feeds,
                program_feeds, keyword_feeds=(), app_name="fmrec", logos=None):
    """フィード一覧の index.html を生成する。"""
    def podcast_link(fname):
        # podcast:// スキームは iOS/macOS の純正Podcastアプリを直接開く
        http = f"{base_url}/{fname}"
        pod = re.sub(r"^https?://", "podcast://", http)
        # podcast:// はアプリ側で http:// に置き換えられる(macOS で確認)。
        # https で配信している場合に備えて、URL をコピーするボタンも付ける
        return (f'<button class="hear" data-feed="{escape(fname)}">▶︎ 聴く</button> '
                f'<a class="sub" href="{escape(pod)}">Podcastで購読</a> '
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

    # 「再生」タブでフィードを選ぶ欄
    def options(label, feeds):
        rows = "".join(f'<option value="{escape(fname)}">{escape(name)}({n})</option>'
                       for name, fname, n in feeds if n > 0)
        return f'<optgroup label="{escape(label)}">{rows}</optgroup>' if rows else ""

    rec_section = REC_SECTION.replace(
        "@@FEEDS@@",
        options("まとめて聴く", main_feeds) + options("キーワード別", keyword_feeds)
        + options("番組別", sorted(program_feeds))
        + options("放送局別", sorted(station_feeds)))

    # ページ題名(タブ名を後ろに付ける)を JS に渡す。f-string の {} の中に
    # バックスラッシュを書けない(Python 3.8)ので先に作っておく
    # 時間割の番組名の候補(選べば、今ある番組別フィードに入る)
    tt_section = TIMETABLE_SECTION.replace("@@PROGS@@", "".join(
        f'<option value="{escape(n, {chr(34): "&quot;"})}">'
        for n, _f, _n in program_feeds))
    # 絵を替えたとき、画面の見出しに古い絵が残らないように付ける番号
    try:
        icon_ver = int((out_dir / "podcast.png").stat().st_mtime)
    except OSError:
        icon_ver = 0
    title_js = json.dumps(feed_title, ensure_ascii=False).replace("</", "<\\/")
    logos_js = json.dumps(logos or {}, ensure_ascii=False).replace("</", "<\\/")
    html = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="{escape(app_name)}">
<meta name="theme-color" content="#f3f5f8" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0f141a" media="(prefers-color-scheme: dark)">
<link rel="manifest" href="manifest.json" crossorigin="use-credentials">
<title>{escape(feed_title)}</title>
<link rel="icon" id="favicon" type="image/png" href="app-icon.png">
<link rel="apple-touch-icon" href="app-icon.png">
<style>{PAGE_CSS}</style></head><body>
{PLAYER_HTML}
<header class="top">
<h1 title="{escape(feed_title)}"><img src="app-icon.png?v={icon_ver}" alt="" onerror="this.remove()">{escape(app_name)}</h1>
<nav class="tabs">
<a href="#guide" data-tab="guide">番組表<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 10h17M8 2.8v4M16 2.8v4M7.5 14h9M7.5 17h5"/></svg></a>
<a href="#keywords" data-tab="keywords">キーワード<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L21 21"/></svg></a>
<a href="#live" data-tab="live">放送中<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 15v-2.5a8 8 0 0 1 16 0V15"/><rect x="3" y="14" width="4.5" height="6.5" rx="1.6"/><rect x="16.5" y="14" width="4.5" height="6.5" rx="1.6"/></svg></a>
<a href="#rec" data-tab="rec">再生<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 11h8M4 16h6"/><path d="M14.5 11.5l6 4-6 4z"/></svg></a>
<a href="#status" data-tab="status">予約状況<span class="dot" id="st-dot">!</span><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.7"/><path d="M12 7v5.3l3.4 2"/></svg></a>
<a href="#podcast" data-tab="podcast">Podcast<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="2.8" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21M8.5 21h7"/></svg></a>
</nav>
</header>
{RADIKO_PAUSE}

<section class="tab" id="tab-guide">
<script>window.fmrecLogos={logos_js};</script>
{GUIDE_SECTION}
</section>

<section class="tab" id="tab-live">
{LIVE_SECTION}
</section>

<section class="tab" id="tab-rec">
{rec_section}
</section>

<section class="tab" id="tab-status">
{STATUS_SECTION}
</section>

<section class="tab" id="tab-podcast">
<p class="hint">「Podcastで購読」をタップすると純正Podcastアプリに登録されます。登録した番組が更新されない・開けないときは、「URLをコピー」で<code>https://</code> のURLをコピーし、Podcastアプリに直接貼り付けて登録してください(Mac: メニューの「ファイル」→「URLで番組をフォロー」/ iPhone: ライブラリ右上の「…」→「URLで番組をフォロー」)。「Podcastで購読」はアプリ側で<code>http://</code> に置き換えられることがあり、その場合は届きません。</p>
{RADIO_SECTION}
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
{KEYWORD_SECTION}
{tt_section}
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
    if(name==='rec'&&window.fmrecRecTab) window.fmrecRecTab();
    if(name==='status'&&window.fmrecStatusTab) window.fmrecStatusTab();
    // タブの題名(再生中は「聴く」側が再生中の番組名で上書きする)
    const a=tabs.find(x=>x.dataset.tab===name);
    window.fmrecBaseTitle={title_js}
      +(a?' - '+a.firstChild.textContent:'');
    if(!window.fmrecPlaying) document.title=window.fmrecBaseTitle;
  }}
  window.fmrecShowTab=show;
  window.addEventListener('hashchange', ()=>show(location.hash.slice(1)));
  show(location.hash.slice(1)||'guide');
  // アプリに戻ってきたら最新にする。1分以上離れたら表示中のデータだけ、
  // 3時間以上ならページごと(再生中や、キーワードの書きかけがあるときは除く)
  let left=0;
  document.addEventListener('visibilitychange',()=>{{
    if(document.hidden){{ left=Date.now(); return; }}
    const away=left?Date.now()-left:0; left=0;
    if(away<60000) return;
    const ta=document.getElementById('kw');
    if(away>3*3600e3&&!window.fmrecPlaying&&ta.value===ta.defaultValue){{ location.reload(); return; }}
    if(window.fmrecReloadGuide) window.fmrecReloadGuide();
    if(window.fmrecReloadStatus) window.fmrecReloadStatus();
    if(document.getElementById('tab-live').classList.contains('on')&&window.fmrecLiveTab) window.fmrecLiveTab();
    if(document.getElementById('tab-rec').classList.contains('on')&&window.fmrecRecTab) window.fmrecRecTab();
  }});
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
}})();
</script>
</body></html>"""
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    # ホーム画面のアイコン。podcast.png(ラジオの絵)を小さくしたもの。認証なしで
    # 取りに来るので、podcast_server.py はこのファイルだけ認証なしで渡す
    src, icon = out_dir / "podcast.png", out_dir / "app-icon.png"
    if src.exists() and (not icon.exists()
                         or icon.stat().st_mtime < src.stat().st_mtime):
        try:
            from PIL import Image
            Image.open(src).convert("RGB").resize(
                (512, 512), Image.LANCZOS).save(icon)
        except Exception:
            icon.write_bytes(src.read_bytes())
    # ホーム画面に追加したとき、アプリとして開くための情報
    (out_dir / "manifest.json").write_text(json.dumps({
        "name": feed_title, "short_name": app_name, "lang": "ja",
        "start_url": "index.html", "scope": "./", "display": "standalone",
        "background_color": "#f3f5f8", "theme_color": "#f3f5f8",
        "icons": [{"src": "app-icon.png", "sizes": "512x512",
                   "type": "image/png"}],
    }, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
