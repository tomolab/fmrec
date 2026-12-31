#!/usr/bin/env python3
"""
tuner_status.py : チューナーの使用状況を1画面で表示する。

- 各チューナー(shark/airspy)の「いま」(録音中/待機中)と「これから」(予約)
- radiko録音(ライブ/タイムフリー)の状況
- 台帳(registered.log)・実プロセス・チューナー種別(TUNER_TYPES)を突き合わせる

使い方: ./tuner_status.py
        ./tuner_status.py --json   # 画面(予約状況タブ)用のデータ
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONF_PATH = Path(os.environ.get("FMREC_CONF", BASE_DIR / "fmrec.conf"))
SCHEDULE_LOG = Path(os.environ.get("FMREC_SCHEDULE_LOG",
                                   BASE_DIR / "registered.log"))
STATIONS_PATH = Path(os.environ.get("FMREC_STATIONS",
                                    BASE_DIR / "stations.conf"))
TIME_FMT = "%Y%m%d%H%M%S"


def load_conf(path):
    conf = {}
    if not path.exists():
        return conf
    pat = re.compile(r'^([A-Z_][A-Z0-9_]*)=(?:"([^"]*)"|(\S*))\s*(?:#.*)?$')
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = pat.match(line)
        if m:
            conf[m.group(1)] = m.group(2) if m.group(2) is not None \
                else m.group(3)
    return conf


def load_entries():
    entries = []
    if not SCHEDULE_LOG.exists():
        return entries
    for line in SCHEDULE_LOG.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        try:
            start = datetime.strptime(parts[2], TIME_FMT)
            end = datetime.strptime(parts[3], TIME_FMT)
        except ValueError:
            continue
        entries.append({
            "prog_id": parts[0],
            "tuner": parts[1],
            "start": start,
            "end": end,
            "at_job": parts[4] if len(parts) > 4 else "",
            "title": parts[5] if len(parts) > 5 else "",
        })
    return entries


def load_pinned(path, priority_set=False):
    """stations.conf から tuner=N / prefer=N を読み
    {tuner番号: [表示ラベル,...]} を返す。
    priority_set(TUNER_PRIORITY あり)のときは tuner=N でも他局が空き時間帯に
    使えるため「専用」ではなく「優先」と表示する(温存なしのため)。"""
    pinned = {}
    if not path.exists():
        return pinned
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        name = parts[2]
        for opt in parts[3:]:
            o = opt.lower()
            # tuner=N: この局はこのチューナーしか使わない。TUNER_PRIORITY が
            #   設定されていれば他局も空き時間帯に使えるので「確保」、
            #   未設定なら他局は一切使えないので「専用」
            # prefer=N: 空いていればここ、埋まっていれば他へ = 「優先」
            pin_label = "確保" if priority_set else "専用"
            for key, label in (("tuner=", pin_label), ("prefer=", "優先")):
                if o.startswith(key):
                    try:
                        t = int(o.split("=", 1)[1])
                        pinned.setdefault(t, []).append(f"{name}{label}")
                    except ValueError:
                        pass
    return pinned


def pgrep(pattern):
    """pgrep -af pattern の結果行(自分自身を除く)を返す"""
    try:
        out = subprocess.run(["pgrep", "-af", pattern],
                             capture_output=True, text=True).stdout
    except FileNotFoundError:
        return []
    lines = []
    for line in out.splitlines():
        if "tuner_status" in line or "pgrep" in line:
            continue
        lines.append(line)
    return lines


def fmt_dt(dt, now):
    """日時を見やすく(今日なら時刻のみ、別日なら月/日+時刻)"""
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m/%d %H:%M")


def recent_failures(out_dir, now, hours=24):
    """録音ログから直近 hours 時間の失敗を集計する。
    戻り値: [(時刻, 種別, 番組名), ...] 新しい順"""
    import re
    fails = []
    since = now - timedelta(hours=hours)
    for logname, kind in (("sdr_radio.log", "SDR"),
                          ("record_error.log", "FM"),
                          ("radiko_live.log", "radiko")):
        path = Path(out_dir) / logname
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines[-2000:]:      # 末尾だけ見れば十分
            m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) 録音失敗 .*?: (.*)$", line)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if ts >= since:
                fails.append((ts, kind, m.group(2).strip()))
    fails.sort(reverse=True)
    return fails


def screen_items(entries, programs, skip_ids, fm_ok, radiko_off, now):
    """予約状況タブ用に、台帳の行を番組ごとにまとめる。
    FM は続きの番組を1本で録り、radiko は番組ごとに分かれるので、同じ局で
    時間が重なるものを1件にする。中の番組は parts に入れる"""
    def sid_of(e):
        return e["prog_id"].split("#")[0].rsplit("_", 1)[0]

    def lap(a1, a2, b1, b2):
        return (min(a2, b2) - max(a1, b1)).total_seconds()

    live = [e for e in entries if e["end"] > now
            and (e["tuner"].isdigit() or e["tuner"] == "R"
                 or (e["tuner"] == "RT" and e["at_job"]))
            and not (radiko_off and e["tuner"].startswith("R"))]
    live.sort(key=lambda e: (not e["tuner"].isdigit(), e["start"], e["end"]))
    groups = []
    for e in live:
        sid, pid = sid_of(e), e["prog_id"].split("#")[0]
        dur = max((e["end"] - e["start"]).total_seconds(), 1)
        for g in groups:
            if g["sid"] == sid and (g["pid"] == pid or (
                    g["fm"] and not e["tuner"].isdigit()
                    and lap(e["start"], e["end"], g["s"], g["e"]) >= dur * .5)):
                break
        else:
            g = {"sid": sid, "pid": pid, "title": e["title"], "recs": [],
                 "fm": e["tuner"].isdigit(), "s": e["start"], "e": e["end"]}
            groups.append(g)
        g["recs"].append(e)

    by_sid = {}
    for p in programs:
        try:
            by_sid.setdefault(p["sid"], []).append(
                (datetime.strptime(p["start"], TIME_FMT),
                 datetime.strptime(p["end"], TIME_FMT), p))
        except (KeyError, ValueError):
            continue

    def part(ps, pe, p):
        return {"pid": p["pid"], "title": p.get("title", ""),
                "start": ps.strftime(TIME_FMT), "end": pe.strftime(TIME_FMT),
                "pfm": p.get("pfm", ""), "known": "why" in p,
                "why": p.get("why") or None}

    items = []
    m = timedelta(seconds=60)      # 録音の前後の余白を除く
    for g in groups:
        parts = [part(ps, pe, p) for ps, pe, p in by_sid.get(g["sid"], [])
                 if p["pid"] == g["pid"] or (g["fm"] and lap(
                     ps, pe, g["s"] + m, g["e"] - m)
                     >= max((pe - ps).total_seconds(), 1) * .5)]
        parts.sort(key=lambda x: x["start"])
        s = min([x["start"] for x in parts]
                or [g["s"].strftime(TIME_FMT)])
        e = max([x["end"] for x in parts] or [g["e"].strftime(TIME_FMT)])
        items.append({
            "pid": g["pid"], "sid": g["sid"], "title": g["title"],
            "start": s, "end": e, "parts": parts,
            # FM でも受信できる局なのに、FM の予約が無い
            "no_fm": g["sid"] in fm_ok and not g["fm"],
            "recs": [{"tuner": r["tuner"],
                      "start": r["start"].strftime(TIME_FMT),
                      "end": r["end"].strftime(TIME_FMT),
                      "on": r["start"] <= now < r["end"]}
                     for r in sorted(g["recs"], key=lambda r: r["start"])]})
    items.sort(key=lambda x: (x["start"], x["end"], x["sid"]))
    skipped = [dict(part(ps, pe, p), sid=sid)
               for sid, v in by_sid.items() for ps, pe, p in v
               if p["pid"] in skip_ids and pe > now]
    skipped.sort(key=lambda x: x["start"])
    return items, skipped


def screen_extra():
    """(手で取り消した番組ID, FM で受信できる局ID)。読めなければ空"""
    skip, fm = set(), set()
    try:
        for line in (BASE_DIR / "manual.txt").read_text(
                encoding="utf-8").splitlines():
            t = line.split("#", 1)[0].split()
            if len(t) >= 2 and t[0].upper() == "SKIP":
                skip.add(t[1])
    except OSError:
        pass
    try:
        import schedule_programs as sp
        fm = {sid for sid, v in sp.load_stations(STATIONS_PATH).items()
              if v[0] is not None and v[2] != "radiko"}
    except (Exception, SystemExit):
        pass
    return skip, fm


def main():
    as_json = "--json" in sys.argv[1:]
    lines = []

    def out(text=""):
        """画面用のときは、文字の表示もデータに入れるのでためておく"""
        if as_json:
            lines.append(text)
        else:
            print(text)

    conf = load_conf(CONF_PATH)
    now = datetime.now()

    n_tuners = len(conf.get("RADIO_DEVS", "/dev/radio0").split())
    tuner_types = conf.get("TUNER_TYPES", "").split()
    if not tuner_types:
        tuner_types = ["shark"] * n_tuners
    n_tuners = max(n_tuners, len(tuner_types))
    while len(tuner_types) < n_tuners:
        tuner_types.append("shark")
    alsa_devs = conf.get("ALSA_DEVS", "").split()
    pinned = load_pinned(STATIONS_PATH,
                         priority_set=bool(conf.get("TUNER_PRIORITY", "").strip()))

    entries = load_entries()

    # 予約の理由(どのキーワードの、どの欄に当たったか)。schedule_programs.py が
    # guide_cache.json に書いたものを使う。無ければ表示しない
    why = {}
    cache = {}
    try:
        cache = json.loads((BASE_DIR / "guide_cache.json").read_text(
            encoding="utf-8"))
        for g in cache.get("programs", []):
            if "why" in g:
                why[g["pid"]] = g["why"]
    except Exception:
        pass

    def why_line(e):
        pid = e["prog_id"].split("#")[0]
        if pid not in why:
            return ""
        w = why[pid]
        if not w:
            if e["start"] <= datetime.now():
                return "\n          └ いまはどのキーワードにも当たっていません"
            return ("\n          └ いまはどのキーワードにも当たっていません"
                    "(以前の予約。次の予約の更新で取り消されます)")
        if not w.get("kw"):
            return f"\n          └ {w.get('where', '')}"
        s = f"\n          └ キーワード「{w['kw']}」が{w.get('where', '')}に一致"
        if w.get("snip"):
            s += f": {w['snip']}"
        return s

    # 「聴く」(空いているチューナーでのライブ受信)。info.json の mode が listen のもの
    listen = {}
    live_dir = Path(conf.get("LIVE_DIR", "/dev/shm/fmrec-live"))
    for f in live_dir.glob("tuner*/info.json"):
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
            if info.get("mode") == "listen":
                listen[int(info["tuner"])] = info
        except Exception:
            pass

    # 実プロセスの確認
    arecord_procs = pgrep("^arecord ")
    fmradion_procs = pgrep("^airspy-fmradion")
    radiko_procs = pgrep("radiko_live.sh")

    def alsa_of(t):
        """tuner番号 → ALSAデバイス。ALSA_DEVS を radioSHARK の台数ぶんだけ
        書く場合はそのチューナーより前の shark の数で引く(旧来の全チューナー
        数ぶんの書き方なら tuner番号そのもの)"""
        if len(tuner_types) > len(alsa_devs):
            i = sum(1 for x in tuner_types[:t] if x == "shark")
        else:
            i = t
        return alsa_devs[i] if i < len(alsa_devs) else ""

    def tuner_recording(t, t_type):
        """tuner t が実際に録音中か(プロセスベース)"""
        if t_type == "shark":
            dev = alsa_of(t)
            if dev:
                return any(dev in p for p in arecord_procs)
            return False
        else:  # airspy等のSDR
            # sdr_radio.sh は argv[0] を「airspy-fmradion@tuner番号」で起動する。
            # 印が無い(旧版で起動した)プロセスは、SDR 1台構成なら自分のものとみなす
            tag = f"airspy-fmradion@tuner{t}"
            if any(p.split(None, 1)[-1].split(" ", 1)[0] == tag
                   for p in fmradion_procs):
                return True
            n_sdr = sum(1 for x in tuner_types if x != "shark") or 1
            return n_sdr <= 1 and any("@tuner" not in p for p in fmradion_procs)

    out(f"=== チューナー使用状況  {now.strftime('%m/%d %H:%M')} ===")
    prio = conf.get("TUNER_PRIORITY", "").split()
    if prio:
        out(f"(自動割当の優先順: tuner{' → tuner'.join(prio)})")

    # 直近24時間の録音失敗。受信機のハング等で失敗が続いていても、radiko側が
    # 動いていると Podcast には番組が並ぶため気づきにくい。ここで目立たせる
    fails = recent_failures(conf.get("OUTPUT_DIR", "."), now)
    if fails:
        out()
        out(f"!!! 直近24時間に録音失敗 {len(fails)}件 !!!")
        for ts, kind, title in fails[:5]:
            out(f"  {ts.strftime('%m/%d %H:%M')} [{kind}] {title[:40]}")
        if len(fails) > 5:
            out(f"  ... ほか{len(fails) - 5}件")
        if any(k == "SDR" for _, k, _ in fails):
            out("  SDRの失敗が続く場合: ./sdr_usbreset.py でUSBリセット、"
                  "駄目なら Airspy を抜き差し")
    tuners = []
    for t in range(n_tuners):
        t_type = tuner_types[t]
        pin_note = ""
        if t in pinned:
            pin_note = f" ※{'/'.join(pinned[t])}"
        out(f"\n[tuner{t}] ({t_type}){pin_note}")

        # いま: 台帳の録音中エントリ + プロセス確認
        active = [e for e in entries
                  if e["tuner"] == str(t) and e["start"] <= now < e["end"]]
        proc_rec = tuner_recording(t, t_type)
        li = listen.get(t) or {}
        tuners.append({
            "no": t, "type": t_type, "note": "/".join(pinned.get(t, [])),
            # rec=録音中 / lost=録音中のはずがプログラムが無い / other=台帳に無い録音
            "state": ("rec" if proc_rec else "lost") if active
            else "listen" if li else "other" if proc_rec else "idle",
            "since": max((int((now - e["start"]).total_seconds())
                          for e in active), default=0),
            "station": li.get("station", "")})
        if active:
            for e in active:
                mark = "" if proc_rec else " (プロセス未確認)"
                out(f"  録音中: {e['title']} "
                      f"(〜{fmt_dt(e['end'], now)}){mark}{why_line(e)}")
        elif listen.get(t):
            li = listen[t]
            until = ""
            try:
                until = f"(〜{fmt_dt(datetime.fromtimestamp(int(li['until'])), now)})"
            except (KeyError, ValueError, TypeError):
                pass
            out(f"  ライブで受信中: {li.get('station', '')} "
                  f"{li.get('freq', '')}MHz{until} — 録音が始まるときは自動で止まります")
        elif proc_rec:
            out("  録音中: (台帳外の録音プロセスあり — 手動録音?)")
        else:
            out("  待機中")

        # これから: 未来の予約(開始時刻順、直近5件)
        future = sorted([e for e in entries
                         if e["tuner"] == str(t) and e["start"] > now],
                        key=lambda e: e["start"])
        if future:
            for e in future:
                out(f"  予約  : {fmt_dt(e['start'], now)}"
                      f"-{fmt_dt(e['end'], now)} {e['title']}{why_line(e)}")
        else:
            out("  予約  : なし")

    # radiko
    out("\n[radiko]")
    if conf.get("RADIKO_RECORD", "yes").strip().lower() == "no":
        out("  録らない設定です(RADIKO_RECORD=no)。下の予約が残っていても録りません")
    # tuner "R"=ライブ録音, "RT"=タイムフリー取得(旧台帳の"R"は両方混在)
    active_live = [e for e in entries
                   if e["tuner"] == "R" and e["start"] <= now < e["end"]]
    # at_jobが空のRTは「既存録音ありでタイムフリー取得をスキップした」
    # 記録なので表示しない(実際の取得ジョブではない)
    active_tf = [e for e in entries
                 if e["tuner"] == "RT" and e["start"] <= now < e["end"]
                 and e.get("at_job")]
    tf_procs = pgrep("radiko_timefree.sh|rec_radiko_ts")
    if active_live:
        for e in active_live:
            out(f"  録音中: {e['title']} (〜{fmt_dt(e['end'], now)})")
        if len(active_live) != len(radiko_procs):
            out(f"  (ライブ実プロセス: {len(radiko_procs)}本。"
                  f"差分は旧形式のタイムフリー窓か終了済み)")
    if active_tf:
        for e in active_tf:
            out(f"  取得中: {e['title']} (〜{fmt_dt(e['end'], now)})")
    if not active_live and not active_tf:
        if radiko_procs or tf_procs:
            out("  録音中: (台帳外のradikoプロセスあり)")
        else:
            out("  待機中")
    future_r = sorted([e for e in entries
                       if e["tuner"] in ("R", "RT") and e["start"] > now
                       and (e["tuner"] == "R" or e.get("at_job"))],
                      key=lambda e: e["start"])
    if future_r:
        for e in future_r:
            out(f"  予約  : {fmt_dt(e['start'], now)}"
                  f"-{fmt_dt(e['end'], now)} {e['title']}{why_line(e)}")
    else:
        out("  予約  : なし")

    n_at = n_future = None
    # atジョブ数との突き合わせ(参考)
    # 録音中・取得中のエントリはatジョブが起動済みで atq に無いのが正常。
    # 比較対象は「開始前の予約」のみ。
    try:
        atq = subprocess.run(["atq"], capture_output=True,
                             text=True).stdout.strip()
        n_at = len(atq.splitlines()) if atq else 0
        n_future = len([e for e in entries if e["start"] > now])
        out(f"\n(atジョブ: {n_at}件 / 開始前の予約: {n_future}件)")
        if n_at < n_future:
            out("  注意: atジョブが開始前の予約より少ないようです。"
                  "schedule_programs.py の再実行を検討してください")
    except FileNotFoundError:
        pass

    if as_json:
        rk_off = conf.get("RADIKO_RECORD", "yes").strip().lower() == "no"
        skip_ids, fm_ok = screen_extra()
        items, skipped = screen_items(entries, cache.get("programs", []),
                                      skip_ids, fm_ok, rk_off, now)
        print(json.dumps({
            "text": "\n".join(lines).strip(),
            "now": now.strftime(TIME_FMT),
            "fails": [{"at": ts.strftime(TIME_FMT), "kind": k, "title": x}
                      for ts, k, x in fails],
            "tuners": tuners, "radiko_off": rk_off,
            "stations": {x["sid"]: x["name"]
                         for x in cache.get("stations", [])},
            "items": items, "skipped": skipped,
            "at": n_at, "future": n_future}, ensure_ascii=False))


if __name__ == "__main__":
    main()
