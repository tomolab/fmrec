#!/usr/bin/env python3
"""FM の録音が本当に録れたかを、予約の台帳とファイルを突き合わせて確かめる。

radiko でも録っている番組は、FM が録れていなくても Podcast に並ぶので気づきにくい。
make_podcast.py(15分ごとと録音の後)から呼ばれ、予約が終わって5分たったものを
1回ずつ調べる。録音が始まりもしなかった場合も、ファイルが無いので分かる。
結果は fm_watch.json。画面の知らせと、Podcast の題名の「【FM録れず】」に使う。

  fm_watch.py          記録を表示
"""
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE = BASE_DIR / "fm_watch.json"
FMT = "%Y%m%d%H%M%S"
WAIT = timedelta(minutes=5)      # 終わってから調べるまで(後処理を待つ)
SHORT = 0.85                     # 予定のこの割合より短ければ「途中まで」
KEEP_DAYS = 400


def load():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _name_station(stem):
    m = re.match(r".*_([^_]+)_(?:radiko|FM[\d.]+MHz)_", stem)
    return m.group(1) if m else ""


def check(entries, stations, recs, now=None):
    """entries: 台帳 / stations: 局の設定 / recs: [(ファイル名, 放送日時, 秒)]
    戻り値: 録れなかったものの一覧(新しい順)"""
    now = now or datetime.now()
    d = load()
    before = json.dumps(d, sort_keys=True)
    done = d.setdefault("done", {})
    miss = d.setdefault("miss", [])
    fm = []
    for name, air, dur in recs:
        m = re.search(r"_FM([\d.]+)MHz_", name)
        if m and air:
            fm.append((float(m.group(1)), air, dur or 0))
    for e in entries:
        pid = e["prog_id"].split("#")[0]
        if not str(e["tuner"]).isdigit() or pid in done \
                or not (now - timedelta(hours=26) < e["end"] <= now - WAIT):
            continue
        sid, ts = pid.rsplit("_", 1)
        st = stations.get(sid)
        if not st or st[0] is None:
            continue
        try:
            start = datetime.strptime(ts, FMT)
        except ValueError:
            continue
        done[pid] = now.strftime(FMT)
        # 予約の枠には、頭の1分と終わりの延長(最大1分)が入っている
        want = max((e["end"] - e["start"]).total_seconds() - 120, 60)
        got = max([x[2] for x in fm if abs(x[0] - float(st[0])) < 0.05
                   and abs((x[1] - start).total_seconds()) < 60], default=None)
        if got is not None and got >= want * SHORT:
            continue
        miss.append({"pid": pid, "sid": sid, "freq": float(st[0]), "station": st[1],
                     "title": e.get("title", ""), "start": ts,
                     "end": e["end"].strftime(FMT),
                     "kind": "none" if got is None else "short",
                     "min": int((got or 0) // 60), "want": int(want // 60)})
    # radiko で録れているか(あとから録れることもあるので毎回見直す)
    for x in miss:
        s, e = datetime.strptime(x["start"], FMT), datetime.strptime(x["end"], FMT)
        if now - e < timedelta(days=2):
            x["radiko"] = any(
                "_radiko_" in name and air and s - timedelta(minutes=2) <= air < e
                and same_station(name, x["station"]) for name, air, _ in recs)
    limit = (now - timedelta(days=KEEP_DAYS)).strftime(FMT)
    d["miss"] = sorted((x for x in miss if x["end"] >= limit),
                       key=lambda x: x["start"], reverse=True)
    old = (now - timedelta(days=3)).strftime(FMT)
    d["done"] = {k: v for k, v in done.items() if v >= old}
    if json.dumps(d, sort_keys=True) != before:
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(STATE)
    return d["miss"]


def same_station(name, station):
    norm = lambda t: re.sub(r"[\s_　/]+", "", t)
    return norm(_name_station(Path(name).stem)) == norm(station)


def find(miss, name, air):
    """録音 name が、FM で録れなかった回のもの(radiko の録音、または途中までの
    FM の録音)なら、その記録を返す"""
    if not air:
        return None
    m = re.search(r"_FM([\d.]+)MHz_", name)
    if m:
        return next((x for x in miss if x["kind"] == "short"
                     and abs(x.get("freq", 0) - float(m.group(1))) < 0.05
                     and x["start"][:12] == air.strftime("%Y%m%d%H%M")), None)
    if "_radiko_" not in name:
        return None
    for x in miss:
        if datetime.strptime(x["start"], FMT) - timedelta(minutes=2) <= air \
                < datetime.strptime(x["end"], FMT) - timedelta(minutes=2) \
                and same_station(name, x["station"]):
            return x
    return None


if __name__ == "__main__":
    for x in load().get("miss", []):
        print(f"{x['start'][:4]}/{x['start'][4:6]}/{x['start'][6:8]} "
              f"{x['start'][8:10]}:{x['start'][10:12]} [{x['station']}] {x['title']} "
              + ("FM なし" if x["kind"] == "none"
                 else f"FM は途中まで({x['min']}/{x['want']}分)")
              + (" radiko あり" if x.get("radiko") else " radiko もなし"))
    sys.exit(0)
