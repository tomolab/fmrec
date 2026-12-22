#!/usr/bin/env python3
"""自前の時間割。radiko の番組表が無くても予約を作れるようにする。

2つの時間割を扱う。
  timetable.txt        手で決めた枠(曜日か日付・時間帯・局)。番組表の有無に
                       関係なく、いつも録る。画面の「キーワード」タブで足し引きできる
  timetable_auto.json  毎朝の番組表を曜日ごとに覚えたもの(自動)。番組表が取れない
                       日の代わりに使い、keywords.txt のキーワードで選ぶ

timetable.txt の書き方(1行に1つ。# から後ろは注記):
  曜日か日付  開始-終了  局ID  番組名 [/ 出演者]
    月 25:00-27:00 TBS JUNK 伊集院光 深夜の馬鹿力 / 伊集院光
    月-金 17:30-18:00 LFR 伊集院光のタネ
    土日 09:00-10:00 FMJ 週末の番組
    毎日 07:00-07:10 JOAK-FM ニュース
    2026/12/31 21:00-23:45 JOAK-FM 年末の特番
  時刻は29:59まで書ける。月曜の25:00は、火曜の午前1:00のこと。
"""
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

BASE_DIR = Path(__file__).resolve().parent
AUTO = BASE_DIR / "timetable_auto.json"
MANUAL = BASE_DIR / "timetable.txt"
FMT = "%Y%m%d%H%M%S"
WD = "月火水木金土日"
WEEKS = 5                          # 曜日ごとに覚えておく回数
WEIGHT = (1.5, 1.2, 0.9, 0.7, 0.5)  # 新しい回ほど重く見る


# ---- 手で決めた枠(timetable.txt) ----
def parse_days(s):
    """「月」「月-金」「土日」「毎日」→ 曜日番号の集合(月=0)。違えば None"""
    if s == "毎日":
        return set(range(7))
    out = set()
    for part in re.split(r"[,、・]", s):
        m = re.fullmatch(r"([%s])[-~～〜]([%s])" % (WD, WD), part)
        if m:
            a, b = WD.index(m.group(1)), WD.index(m.group(2))
            out |= {(a + i) % 7 for i in range((b - a) % 7 + 1)}
        elif part and all(c in WD for c in part):
            out |= {WD.index(c) for c in part}
        else:
            return None
    return out or None


def _hm(s):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m or int(m.group(1)) > 29 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def parse_line(line, stations=None):
    """1行を読む。戻り値: (枠の dict, None) / (None, 理由) / (None, None)=空行"""
    t = line.split("#", 1)[0].strip()
    if not t:
        return None, None
    f = t.split(None, 3)
    if len(f) < 4:
        return None, "「曜日 開始-終了 局ID 番組名」の4つが要ります"
    when, span, sid, name = f
    days, day = parse_days(when), None
    if days is None:
        m = re.fullmatch(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", when)
        try:
            day = date(*map(int, m.groups())) if m else None
        except ValueError:
            day = None
        if day is None:
            return None, f"曜日か日付が読めません: {when}"
    m = re.fullmatch(r"([\d:]+)[-~～〜]([\d:]+)", span)
    s, e = (_hm(m.group(1)), _hm(m.group(2))) if m else (None, None)
    if s is None or e is None:
        return None, f"時間帯が読めません: {span}"
    if e <= s:
        e += 1440                  # 23:30-00:30 のように日をまたぐ
    if e - s > 12 * 60:
        return None, f"長すぎます(12時間まで): {span}"
    if stations is not None and sid not in stations:
        return None, f"stations.conf に無い局です: {sid}"
    title, _, pfm = name.partition(" / ")
    return {"days": days, "date": day, "s": s, "e": e, "sid": sid,
            "title": title.strip(), "pfm": pfm.strip(), "raw": line.strip()}, None


def load_lines(stations=None, path=None):
    """戻り値: (枠の一覧, [(行番号, 行, 理由)])"""
    p = Path(path or MANUAL)
    slots, bad = [], []
    if p.exists():
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            x, err = parse_line(line, stations)
            if x:
                slots.append(x)
            elif err:
                bad.append((i, line.strip(), err))
    return slots, bad


def occurrences(slot, first, days):
    """first(日付)から days 日分の (開始, 終了)"""
    out = []
    for i in range(-1, days):      # 前日の25:00なども拾う
        d = first + timedelta(days=i)
        if (d == slot["date"]) if slot["date"] else d.weekday() in slot["days"]:
            b = datetime(d.year, d.month, d.day)
            out.append((b + timedelta(minutes=slot["s"]),
                        b + timedelta(minutes=slot["e"])))
    return out


# ---- 自動で覚える時間割(timetable_auto.json) ----
def load_auto(path=None):
    try:
        d = json.loads(Path(path or AUTO).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def save_auto(d, path=None):
    p = Path(path or AUTO)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def learn(auto, programs, dates):
    """番組表(guide_cache の programs)のうち dates の日を覚える。
    番組表の1日は5:00〜翌5:00。時刻はその日の0:00からの分で持つ"""
    days = auto.setdefault("days", {})
    new = {}
    for g in programs:
        d = g.get("day", "")
        if d not in dates or d[4:] >= "1229" or d[4:] <= "0103":
            continue               # 年末年始の特別編成は覚えない
        b = datetime.strptime(d, "%Y%m%d")
        s = int((datetime.strptime(g["start"], FMT) - b).total_seconds() // 60)
        e = int((datetime.strptime(g["end"], FMT) - b).total_seconds() // 60)
        new.setdefault(d, {}).setdefault(g["sid"], []).append(
            [s, e, g.get("title", ""), g.get("pfm", "")])
    for d, by in new.items():
        for sid in by:
            by[sid].sort()
        days.setdefault(d, {}).update(by)
    by_wd = {}
    for d in sorted(days, reverse=True):
        by_wd.setdefault(datetime.strptime(d, "%Y%m%d").weekday(), []).append(d)
    for ds in by_wd.values():
        for d in ds[WEEKS:]:
            del days[d]
    return auto


def _stem(title):
    """回数や日付など、毎週変わる部分を除いた番組名"""
    t = re.sub(r"[（(]?[#＃第]?[\d０-９]+[－\-]?[\d０-９]*回?[）)]?\s*$", "",
               title.split("▽")[0].strip())
    return re.sub(r"[\s　]+", " ", t).strip() or title


def weekly(auto, day, sid):
    """day(YYYYMMDD)の曜日の、いつもの番組。[開始分, 終了分, 番組名, 出演者, 注記]
    直近の回を見比べ、いつも同じものを採る(1回だけの特番に引きずられない。
    2週続いたら新しい番組とみなす)"""
    wd = datetime.strptime(day, "%Y%m%d").weekday()
    past = [d for d in sorted(auto.get("days", {}), reverse=True)
            if datetime.strptime(d, "%Y%m%d").weekday() == wd
            and auto["days"][d].get(sid)][:WEEKS]
    cand = {}
    for i, d in enumerate(past):
        for s, e, title, pfm in auto["days"][d][sid]:
            c = cand.setdefault((s, e, _stem(title)),
                                {"w": 0, "n": 0, "i": i, "title": title,
                                 "pfm": pfm})
            c["w"] += WEIGHT[i]
            c["n"] += 1
    out = []
    for (s, e, stem), c in sorted(cand.items(),
                                  key=lambda x: (-x[1]["w"], x[1]["i"], x[0])):
        hit = [o for o in out if s < o[1] and o[0] < e]
        if not hit:
            # 毎週変わる回数の表記は、前の週のものになるので外す
            out.append([s, e, stem if stem != c["title"] else c["title"],
                        c["pfm"], ""])
        elif c["n"] >= 2:
            # 隔週などで入れ替わる番組。キーワードで拾えるように名前を添える
            for o in hit:
                o[4] += f"この時間は {c['title']} {c['pfm']} の週もあります。"
    return sorted(out)


def from_recordings(recs, stations, now, weeks=4):
    """番組表を1度も覚えていないときの代わり。FM の録音から、2週以上続く枠を作る。
    recs: [(番組名, 局名, 放送日時, 秒)]。戻り値: {(曜日, 局ID): [[開始分, 終了分, 番組名]]}
    曜日と分は番組表の1日(5:00〜)に合わせる"""
    norm = lambda t: re.sub(r"[\s_　/]+", "", t)
    sids = {norm(v[1]): k for k, v in stations.items()}
    seen = {}
    for title, st, air, dur in recs:
        sid = sids.get(norm(st))
        if not sid or not air or not (now - timedelta(weeks=weeks) <= air <= now):
            continue
        b = air - timedelta(hours=5)
        s = (air - datetime(b.year, b.month, b.day)).total_seconds() // 60
        k = (b.weekday(), sid, int(s))
        x = seen.setdefault(k, {"d": set(), "dur": [], "t": title, "a": air})
        x["d"].add(b.date())
        x["dur"].append(dur)
        if air >= x["a"]:
            x["t"], x["a"] = title, air
    out = {}
    for (wd, sid, s), x in seen.items():
        if len(x["d"]) < 2:
            continue
        # 長さは5分単位にそろえる(前後の録り足しで少し長いため)
        n = max(5, int(round((sorted(x["dur"])[len(x["dur"]) // 2] / 60 - 0.5) / 5.0) * 5))
        out.setdefault((wd, sid), []).append(
            [s, s + n, re.sub(r"[_\s]+", " ", x["t"]).strip()])
    return out


def build_root(day, stations, auto, recs=None):
    """radiko の番組表と同じ形にする。戻り値: (root, 録音から作った番組の印の集合)"""
    root = ET.Element("radiko")
    sts = ET.SubElement(root, "stations")
    b = datetime.strptime(day, "%Y%m%d")
    forced = set()
    for sid in stations:
        rows = weekly(auto, day, sid)
        rec = False
        if not rows and recs:
            rows = [r + ["", ""] for r in recs.get((b.weekday(), sid), [])]
            rec = True
        if not rows:
            continue
        ps = ET.SubElement(ET.SubElement(sts, "station", id=sid), "progs")
        for s, e, title, pfm, note in rows:
            ft = (b + timedelta(minutes=s)).strftime(FMT)
            p = ET.SubElement(ps, "prog", ft=ft,
                              to=(b + timedelta(minutes=e)).strftime(FMT))
            for k, v in (("title", title), ("pfm", pfm), ("desc", note)):
                ET.SubElement(p, k).text = v
            if rec:
                forced.add(f"{sid}_{ft}")
    return root, forced


def cache_root(day, programs):
    """前に取った番組表(guide_cache)の1日分を、radiko の番組表と同じ形にする"""
    root = ET.Element("radiko")
    sts = ET.SubElement(root, "stations")
    by = {}
    for g in programs:
        if g.get("day") == day:
            by.setdefault(g["sid"], []).append(g)
    for sid, gs in by.items():
        ps = ET.SubElement(ET.SubElement(sts, "station", id=sid), "progs")
        for g in sorted(gs, key=lambda x: x["start"]):
            p = ET.SubElement(ps, "prog", ft=g["start"], to=g["end"])
            for k in ("title", "pfm", "desc", "url", "img"):
                ET.SubElement(p, k).text = g.get(k, "")
            ET.SubElement(p, "ts_in_ng").text = "1" if g.get("ts_ng") else "0"
    return root if by else None


if __name__ == "__main__":
    a = load_auto()
    print("覚えている日:", " ".join(sorted(a.get("days", {}))) or "なし")
    sl, bd = load_lines()
    print(f"手で決めた枠: {len(sl)}件")
    for x in sl:
        nx = [o for o in occurrences(x, date.today(), 400 if x["date"] else 8)
              if o[1] > datetime.now()]
        print("  " + x["raw"] + ("  次回 " + nx[0][0].strftime("%m/%d %H:%M")
                                 if nx else "  (終わりました)"))
    for i, l, err in bd:
        print(f"  {i}行目は使えません: {err}")
    sys.exit(1 if bd else 0)
