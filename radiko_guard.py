#!/usr/bin/env python3
"""radiko 録音が止められたかどうかの見張り(FM の録音には関係しない)。

別々の番組で続けて RADIKO_DENY_LIMIT 回(既定3回)、radiko から応答があるのに
録れなかったら「停止中」にする。停止中は radiko_live.sh / radiko_timefree.sh が
radiko につながずに終わる(予約は消さない)。schedule_programs.py が1日1回だけ
試し、録れるようになっていれば自動で元に戻す。

  radiko_guard.py deny <番組の印> <局ID> <理由>   録れなかった
  radiko_guard.py ok                              録れた(停止中なら再開)
  radiko_guard.py paused                          停止中なら終了コード0
  radiko_guard.py status                          状態を表示
手で再開するときは ok を実行する。使わないなら RADIKO_DENY_LIMIT="0"。
状態は radiko_state.json(FMREC_RADIKO_STATE で変更可)。
"""
import fcntl
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE = Path(os.environ.get("FMREC_RADIKO_STATE", BASE_DIR / "radiko_state.json"))
FMT = "%Y-%m-%d %H:%M:%S"
PROBE_HOURS = 20      # 毎朝の予約更新で1日1回になる間隔


def load():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _update(fn):
    """ほかの録音と同時に書いても壊れないよう、鍵をかけて書き換える"""
    with open(str(STATE) + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = load()
        r = fn(d)
        tmp = Path(str(STATE) + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(STATE)
        return r


def deny(key, sid, reason, limit=3):
    """戻り値: 今回で停止中になったら True"""
    def f(d):
        lst = d.setdefault("denied", [])
        if any(x.get("key") == key for x in lst):
            return False          # 同じ番組は1回と数える
        now = datetime.now().strftime(FMT)
        lst.append({"key": key, "sid": sid, "at": now, "reason": reason})
        del lst[:-10]
        if limit > 0 and len(lst) >= limit and not d.get("paused"):
            d["paused"] = now
            d["last_probe"] = now
            return True
        return False
    return _update(f)


def ok():
    """戻り値: 停止中から戻ったら True"""
    d = load()
    if not d.get("paused") and not d.get("denied"):
        return False              # 変わらないので書かない

    def f(d):
        was = bool(d.get("paused"))
        d.clear()
        if was:
            d["resumed"] = datetime.now().strftime(FMT)
        return was
    return _update(f)


def is_paused():
    return bool(load().get("paused"))


def probe_due(now=None):
    d = load()
    if not d.get("paused"):
        return False
    try:
        last = datetime.strptime(d.get("last_probe") or d["paused"], FMT)
    except ValueError:
        return True
    return (now or datetime.now()) - last >= timedelta(hours=PROBE_HOURS)


def mark_probe():
    def f(d):
        d["last_probe"] = datetime.now().strftime(FMT)
    _update(f)


def main(a):
    try:
        limit = int(os.environ.get("RADIKO_DENY_LIMIT", "3") or "3")
    except ValueError:
        limit = 3
    if len(a) == 4 and a[0] == "deny":
        if deny(a[1], a[2], a[3], limit):
            print("paused")
        return 0
    if a == ["ok"]:
        if ok():
            print("resumed")
        return 0
    if a == ["paused"]:
        return 0 if limit > 0 and is_paused() else 1
    if a == ["status"]:
        print(json.dumps(load(), ensure_ascii=False, indent=1))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
