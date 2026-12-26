#!/usr/bin/env python3
"""
podcast_server.py : Podcast配信用の軽量HTTPサーバー
標準の python -m http.server の問題を解決する:
  - HTTP Range リクエスト対応(206 Partial Content)
    → ポッドキャストアプリの頭出し・シークが速くなる
  - マルチスレッド対応
    → 複数エピソードの並行ダウンロードで詰まらない

使い方:
  ./podcast_server.py                # OUTPUT_DIR を 8080 で配信(fmrec.confから)
  ./podcast_server.py --port 8888    # ポート指定
  ./podcast_server.py --dir /path    # ディレクトリ指定

設定は fmrec.conf の OUTPUT_DIR / PODCAST_PORT を参照する。
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONF_PATH = Path(os.environ.get("FMREC_CONF", BASE_DIR / "fmrec.conf"))


def load_conf(path):
    conf = {}
    if not path.exists():
        return conf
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


class RangeHandler(SimpleHTTPRequestHandler):
    """Range リクエストに対応した SimpleHTTPRequestHandler。
    Tailscale Funnel 等でインターネットに公開する場合のために、
    Basic認証(PODCAST_AUTH_USER/PASS)と秘匿パス(PODCAST_URL_PREFIX)に対応。"""

    # main() で設定される(クラス属性)
    auth_user = ""
    auth_pass = ""
    url_prefix = ""      # 例: "/x9k2m4pq"(先頭スラッシュ付き、末尾なし)

    def _check_access(self):
        """認証・秘匿パスの検査。通過なら True、拒否なら応答済みで False。
        通過時は self.path から秘匿パスを剥がして通常の解決に渡す。"""
        # ログ用に、秘匿パスを剥がす前の元のパスを控える
        self._orig_path = self.path
        self._new_cookie = None
        # 秘匿パス: 指定があれば、そのプレフィックスで始まらないURLは404
        if self.url_prefix:
            if self.path == self.url_prefix:
                self.path = "/"
            elif self.path.startswith(self.url_prefix + "/"):
                self.path = self.path[len(self.url_prefix):]
            else:
                self.send_error(404)
                return False
        # ホーム画面に追加するとき、iPhone はアイコンとアプリ情報を認証なしで取りに
        # 来る。この2つだけは認証なしで渡す(番組の情報は含まない。秘匿パスは必要)
        if (self.command in ("GET", "HEAD")
                and self.path in ("/app-icon.png", "/manifest.json")):
            return True
        # Basic認証: ユーザー名が設定されていれば必須
        if self.auth_user:
            hdr = self.headers.get("Authorization", "")
            exp = self._login_expiry()      # 以前のログインの印(Cookie)
            ok = exp > 0
            if ok:
                # 使っている間は延長する
                if exp - time.time() < self.login_days * 86400 - 7 * 86400:
                    self._new_cookie = self._make_login()
            elif hdr.startswith("Basic "):
                try:
                    dec = base64.b64decode(hdr[6:]).decode("utf-8")
                    u, _, p = dec.partition(":")
                    ok = (hmac.compare_digest(u, self.auth_user)
                          and hmac.compare_digest(p, self.auth_pass))
                except Exception:
                    ok = False
                # 画面を開いたときだけ印を渡す(Podcast アプリには渡さない)
                if ok and self.path.split("?")[0] in ("/", "/index.html"):
                    self._new_cookie = self._make_login()
            if not ok:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="fmrec"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
        return True

    # --- ログインの記憶 ---
    # ホーム画面のアイコンや Safari は Basic認証を覚えないことがあるので、一度
    # 通ったら期限付きの署名を Cookie で渡す。パスワードは入れない。署名の鍵は
    # ユーザー名とパスワードから作るので、パスワードを変えれば全部無効になる
    login_days = 90          # fmrec.conf の PODCAST_LOGIN_DAYS。0 で覚えない
    LOGIN_COOKIE = "fmrec_login"

    def _login_sign(self, exp):
        key = f"{self.auth_user}\0{self.auth_pass}".encode("utf-8")
        return hmac.new(key, f"fmrec-login:{exp}".encode("ascii"),
                        hashlib.sha256).hexdigest()

    def _login_expiry(self):
        """正しく、期限内の印があればその期限(epoch秒)、なければ 0"""
        if self.login_days <= 0:
            return 0
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, val = part.strip().partition("=")
            m = re.match(r"^([0-9]{1,12})\.([0-9a-f]{64})$", val)
            if name != self.LOGIN_COOKIE or not m:
                continue
            exp = int(m.group(1))
            if (hmac.compare_digest(m.group(2), self._login_sign(exp))
                    and time.time() < exp <= time.time()
                    + self.login_days * 86400 + 60):
                return exp
        return 0

    def _make_login(self):
        if self.login_days <= 0:
            return None
        age = self.login_days * 86400
        exp = int(time.time()) + age
        # SameSite=Lax: よそのページからの書き込み(POST)には付かない
        c = (f"{self.LOGIN_COOKIE}={exp}.{self._login_sign(exp)}; Max-Age={age}; "
             f"Path={self.url_prefix or '/'}; HttpOnly; SameSite=Lax")
        if self.headers.get("X-Forwarded-Proto", "") == "https":
            c += "; Secure"
        return c

    # --- 設定API(index.html のキーワード編集フォームから使う) ---
    # 書き込みを伴うため、Basic認証が設定されているときだけ有効にする
    keyword_file = ""
    schedule_script = ""
    podcast_script = ""
    _schedule_lock = threading.Lock()
    _podcast_lock = threading.Lock()

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _api_enabled(self):
        if not self.auth_user:
            self._json(403, {"error": "設定APIは Basic認証(PODCAST_AUTH_USER)を"
                                      "有効にした場合のみ使えます"})
            return False
        return True

    status_script = ""
    base_dir = ""

    def _handle_api_get(self):
        if self.path == "/api/status":
            if not self._api_enabled():
                return True
            if not self.status_script or not Path(self.status_script).exists():
                self._json(500, {"error": "tuner_status.py が見つかりません"})
                return True
            try:
                r = subprocess.run([sys.executable, self.status_script],
                                   capture_output=True, text=True, timeout=60)
                self._json(200, {"text": (r.stdout + r.stderr).strip()})
            except subprocess.TimeoutExpired:
                self._json(504, {"error": "タイムアウト"})
            return True
        if self.path == "/api/guide":
            if not self._api_enabled():
                return True
            self._json(*self._guide())
            return True
        if self.path == "/api/timetable":
            if not self._api_enabled():
                return True
            self._json(*self._timetable())
            return True
        if self.path == "/api/radiko":
            if not self._api_enabled():
                return True
            self._json(200, self._radiko_state())
            return True
        if self.path == "/api/live":
            if not self._api_enabled():
                return True
            self._json(200, self._live_state())
            return True
        if self.path.startswith("/api/program?"):
            if not self._api_enabled():
                return True
            from urllib.parse import urlparse, parse_qs
            pid = parse_qs(urlparse(self.path).query).get("pid", [""])[0]
            try:
                cache = json.loads((Path(self.base_dir) / "guide_cache.json")
                                   .read_text(encoding="utf-8"))
            except Exception as e:
                self._json(404, {"error": f"番組表がありません: {e}"})
                return True
            for g in cache.get("programs", []):
                if g.get("pid") == pid:
                    url = g.get("url", "")
                    img = g.get("img", "")
                    # リンクと画像は http(s) のものだけ返す
                    ok = lambda u: u if re.match(r"^https?://", u) else ""
                    self._json(200, {"pid": pid, "title": g.get("title", ""),
                                     "pfm": g.get("pfm", ""),
                                     "desc": g.get("desc", ""),
                                     "url": ok(url), "img": ok(img)})
                    return True
            self._json(404, {"error": "番組が見つかりません"})
            return True
        if self.path == "/api/keywords":
            if not self._api_enabled():
                return True
            try:
                text = Path(self.keyword_file).read_text(encoding="utf-8")
            except FileNotFoundError:
                text = ""
            self._json(200, {"text": text, "path": self.keyword_file})
            return True
        return False

    def _handle_api_post(self):
        if self.path == "/api/keywords":
            if not self._api_enabled():
                return True
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n > 200_000:
                self._json(413, {"error": "大きすぎます"})
                return True
            try:
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                text = str(data.get("text", ""))
            except Exception:
                self._json(400, {"error": "JSONの解釈に失敗"})
                return True
            kw = Path(self.keyword_file)
            try:
                if kw.exists():
                    kw.with_suffix(".txt.bak").write_text(
                        kw.read_text(encoding="utf-8"), encoding="utf-8")
                if text and not text.endswith("\n"):
                    text += "\n"
                kw.write_text(text, encoding="utf-8")
            except OSError as e:
                self._json(500, {"error": f"書き込み失敗: {e}"})
                return True
            self._json(200, {"ok": True})
            return True

        if self.path == "/api/podcast":
            if not self._api_enabled():
                return True
            if not self.podcast_script or not Path(self.podcast_script).exists():
                self._json(500, {"error": "make_podcast.py が見つかりません"})
                return True
            if not self._podcast_lock.acquire(blocking=False):
                self._json(409, {"error": "フィード生成を実行中です"})
                return True
            try:
                r = subprocess.run([sys.executable, self.podcast_script],
                                   capture_output=True, text=True, timeout=300)
                out = (r.stdout + ("\n" + r.stderr if r.stderr else "")).strip()
                self._json(200, {"ok": r.returncode == 0, "output": out[-20000:]})
            except subprocess.TimeoutExpired:
                self._json(504, {"error": "タイムアウト(300秒)"})
            finally:
                self._podcast_lock.release()
            return True

        if self.path == "/api/schedule":
            if not self._api_enabled():
                return True
            self._json(*self._run_schedule())
            return True

        if self.path in ("/api/live/start", "/api/live/stop"):
            if not self._api_enabled():
                return True
            data = self._read_json()
            if data is None:
                return True
            if self.path == "/api/live/start":
                self._json(*self._live_start(str(data.get("sid", "")),
                                             str(data.get("src", ""))))
            elif str(data.get("key", "")).startswith("rk-"):
                self._json(*self._live_stop(str(data.get("key"))))
            else:
                try:
                    t = int(data.get("tuner", -1))
                except (TypeError, ValueError):
                    t = -1
                self._json(*self._live_stop(t))
            return True

        if self.path == "/api/record/stop":
            if not self._api_enabled():
                return True
            data = self._read_json()
            if data is not None:
                self._json(*self._record_stop(str(data.get("pid", ""))))
            return True
        if self.path in ("/api/manual", "/api/weekly", "/api/timetable"):
            if not self._api_enabled():
                return True
            data = self._read_json()
            if data is None:
                return True
            if self.path == "/api/timetable" and data.get("op") == "check":
                # 足す前に、録音がどのフィードに入るかを調べる(何も変えない)
                self._json(*self._timetable_feeds(str(data.get("line", ""))))
                return True
            if self.path == "/api/manual":
                err = self._update_manual(str(data.get("op", "")),
                                          str(data.get("pid", "")))
            elif self.path == "/api/timetable":
                err = self._update_timetable(str(data.get("op", "")),
                                             str(data.get("line", "")))
            else:
                err = self._add_weekly(str(data.get("sid", "")),
                                       str(data.get("kw", "")))
            if err:
                self._json(400, {"error": err})
                return True
            # 指定を書いたら、すぐに予約へ反映する
            self._json(*self._run_schedule())
            return True
        return False

    # ---- 番組表から予約(index.html) ----
    def _read_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > 100_000:
            self._json(413, {"error": "大きすぎます"})
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            self._json(400, {"error": "JSONの解釈に失敗"})
            return None

    def _run_schedule(self):
        """schedule_programs.py を実行し (HTTPコード, 応答) を返す"""
        if not self.schedule_script or not Path(self.schedule_script).exists():
            return 500, {"error": "schedule_programs.py が見つかりません"}
        if not self._schedule_lock.acquire(blocking=False):
            return 409, {"error": "予約処理を実行中です。少し待ってください"}
        try:
            r = subprocess.run([sys.executable, self.schedule_script],
                               capture_output=True, text=True, timeout=180)
            out = (r.stdout + ("\n" + r.stderr if r.stderr else "")).strip()
            return 200, {"ok": r.returncode == 0, "output": out[-20000:]}
        except subprocess.TimeoutExpired:
            return 504, {"error": "タイムアウト(180秒)"}
        finally:
            self._schedule_lock.release()

    _manual_lock = threading.Lock()
    PID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]*_\d{14}$")

    def _update_manual(self, op, pid):
        """manual.txt の pid の行を op(add / skip / clear)に置き換える"""
        if op not in ("add", "skip", "clear"):
            return "op は add / skip / clear のどれかです"
        if not self.PID_RE.match(pid):
            return f"番組IDが不正です: {pid!r}"
        path = Path(self.base_dir) / "manual.txt"
        with self._manual_lock:
            lines = []
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    t = line.split("#", 1)[0].split()
                    if len(t) >= 2 and t[1] == pid:
                        continue
                    lines.append(line)
            if op != "clear":
                lines.append(f"{op.upper()} {pid}")
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + ("\n" if lines else ""),
                           encoding="utf-8")
            tmp.replace(path)
        return None

    def _recording_of(self, pid):
        """番組 pid をいま録音しているもの("0" などのチューナー番号、"R"=radiko)。
        連結録音では台帳の番組IDが違うので、局と時間の重なりで探す(_guide と同じ)"""
        fmt = "%Y%m%d%H%M%S"
        base = Path(self.base_dir)
        cache = json.loads((base / "guide_cache.json").read_text(
            encoding="utf-8"))
        g = next((x for x in cache.get("programs", [])
                  if x.get("pid") == pid), None)
        rp = base / "registered.log"
        if not g or not rp.exists():
            return []
        st = datetime.strptime(g["start"], fmt)
        en = datetime.strptime(g["end"], fmt)
        now = datetime.now()
        if not st <= now < en:
            return []
        dur = max((en - st).total_seconds(), 1)
        out = set()
        for line in rp.read_text(encoding="utf-8").splitlines():
            f = line.split("\t")
            if len(f) < 4 or f[0].split("#")[0].rsplit("_", 1)[0] != g["sid"]:
                continue
            try:
                bs = datetime.strptime(f[2], fmt)
                be = datetime.strptime(f[3], fmt)
            except ValueError:
                continue
            if (bs <= now < be and (f[1].isdigit() or f[1] == "R")
                    and (min(en, be) - max(st, bs)).total_seconds()
                    >= dur * 0.5):
                out.add(f[1])
        return sorted(out)

    def _record_stop(self, pid):
        """録音中の番組を止める。ここまでの録音は残り、この回は録り直さない"""
        if not self.PID_RE.match(pid):
            return 400, {"error": f"番組IDが不正です: {pid!r}"}
        script = Path(self.base_dir) / "stop_recording.sh"
        if not script.exists():
            return 500, {"error": "stop_recording.sh が見つかりません"}
        # 予約の更新中に止めると、更新側が録り直しを入れてしまうことがある
        if self._schedule_lock.locked():
            return 409, {"error": "予約処理を実行中です。少し待ってください"}
        try:
            kinds = self._recording_of(pid)
        except Exception as e:
            return 500, {"error": f"録音の状態を調べられません: {e}"}
        if not kinds:
            return 409, {"error": "この番組は録音中ではありません"}
        # 先に「この回は録らない」と書く(止めたあとの録り直しを防ぐ)
        err = self._update_manual("skip", pid)
        if err:
            return 400, {"error": err}
        out, ok = [], True
        for k in kinds:
            args = ["radiko", pid.rsplit("_", 1)[0]] if k == "R" else [k]
            try:
                r = subprocess.run([str(script)] + args, capture_output=True,
                                   text=True, timeout=60)
                out.append((r.stdout + r.stderr).strip())
                ok = ok and r.returncode == 0
            except (OSError, subprocess.TimeoutExpired) as e:
                out.append(f"停止に失敗: {e}")
                ok = False
        code, res = self._run_schedule()
        out.append(res.get("output") or res.get("error", ""))
        return 200, {"ok": ok and code == 200 and bool(res.get("ok")),
                     "output": "\n".join(x for x in out if x)}

    def _tt(self):
        """(timetable.py, 局の設定)"""
        sys.path.insert(0, self.base_dir)
        import timetable
        import schedule_programs as sp
        return timetable, sp.load_stations(Path(os.environ.get(
            "FMREC_STATIONS", Path(self.base_dir) / "stations.conf")))

    def _timetable(self):
        """手で決めた枠(timetable.txt)の一覧"""
        try:
            tt, st = self._tt()
            slots, bad = tt.load_lines(st, Path(self.base_dir) / "timetable.txt")
        except (Exception, SystemExit) as e:
            return 500, {"error": f"時間割を読めません: {e}"}
        now = datetime.now()
        out = []
        for x in slots:
            nx = [o for o in tt.occurrences(x, now.date(), 400 if x["date"] else 8)
                  if o[1] > now]
            hm = lambda m: f"{m // 60}:{m % 60:02d}"
            out.append({"line": x["raw"], "when": x["raw"].split()[0],
                        "once": bool(x["date"]), "span": hm(x["s"]) + "-" + hm(x["e"]),
                        "station": st[x["sid"]][1], "title": x["title"],
                        "pfm": x["pfm"],
                        "next": nx[0][0].strftime("%Y%m%d%H%M%S") if nx else ""})
        return 200, {"slots": out,
                     "bad": [{"line": l, "error": e} for _, l, e in bad],
                     "stations": [{"sid": s, "name": v[1], "fm": v[0] is not None}
                                  for s, v in st.items()]}

    def _timetable_feeds(self, line):
        """この枠の録音が入るフィード(make_podcast.py と同じ決め方)"""
        try:
            tt, st = self._tt()
            slot, err = tt.parse_line(line, st)
            if not slot:
                return 400, {"error": err or "空の行です"}
            import make_podcast as mp
            stem = mp.program_stem(slot["title"]) or slot["title"]
            stname = st[slot["sid"]][1]
            if "NHK" in stname.upper() and stem.startswith("ニュース"):
                stem = "NHKニュース"
            safe = re.sub(r"[^\w\-]", "_", stem).strip("_")[:80] or "program"
            out = {"program": stem, "keywords": [], "new": not (
                Path(self.directory) / f"feed_p_{safe}.xml").is_file()}
            conf = self._conf()
            if conf.get("PODCAST_KEYWORD_FEEDS", "yes").lower() != "no":
                defs, gnots = mp.load_keyword_feeds(
                    Path(self.keyword_file), Path(os.environ.get(
                        "FMREC_STATIONS",
                        Path(self.base_dir) / "stations.conf")))
                occ = tt.occurrences(slot, datetime.now().date(),
                                     400 if slot["date"] else 8)
                air = occ[0][0] if occ else None
                text = f"{slot['title']} {slot['pfm']}"
                for d in defs:
                    if not d["suppress"] and d["kw"] not in out["keywords"] \
                            and mp.keyword_hit(d, gnots, text, stname, air):
                        out["keywords"].append(d["kw"])
            return 200, out
        except (Exception, SystemExit) as e:
            return 500, {"error": f"フィードを調べられません: {e}"}

    def _update_timetable(self, op, line):
        """timetable.txt に1行足す(add)/ 消す(del)"""
        line = " ".join(line.split())
        if op not in ("add", "del") or not line:
            return "op は add / del のどちらかです"
        path = Path(self.base_dir) / "timetable.txt"
        try:
            tt, st = self._tt()
        except (Exception, SystemExit) as e:
            return f"時間割を扱えません: {e}"
        if op == "add":
            slot, err = tt.parse_line(line, st)
            if not slot:
                return err or "空の行です"
        with self._manual_lock:
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            old = text.splitlines()
            same = [l for l in old if " ".join(l.split()) == line]
            if op == "add":
                if same:
                    return "同じ枠がもうあります"
                new = old + [line]
            else:
                if not same:
                    return "その枠は見つかりません。画面を読み直してください"
                new = [l for l in old if " ".join(l.split()) != line]
            if text:
                path.with_suffix(".txt.bak").write_text(text, encoding="utf-8")
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(new) + ("\n" if new else ""), encoding="utf-8")
            tmp.replace(path)
        return None

    def _add_weekly(self, sid, kw):
        """keywords.txt に「キーワード @局ID」を1行足す(同じ行があれば何もしない)"""
        kw = " ".join(kw.split())
        if not kw:
            return "キーワードが空です"
        if kw.startswith(("#", "!", "-", "@")):
            return "キーワードの先頭に # ! - @ は使えません"
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9\-]*$", sid):
            return f"局IDが不正です: {sid!r}"
        line = f"{kw} @{sid}"
        path = Path(self.keyword_file)
        with self._manual_lock:
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            if any(l.strip() == line for l in text.splitlines()):
                return None
            path.with_suffix(".txt.bak").write_text(text, encoding="utf-8")
            if text and not text.endswith("\n"):
                text += "\n"
            path.write_text(text + line + "\n", encoding="utf-8")
        return None

    # ---- ライブで聴く(index.html の「聴く」タブ) ----
    live_dir = "/dev/shm/fmrec-live"
    _live_lock = threading.Lock()
    _full_seen = {}   # rec-<開始>-t<tuner> / rec-<開始>-rk-<局ID> -> 最後に取りに来た時刻
    _live_seen = {}   # フォルダ名(tuner0 / rk-<局ID>) -> 最後にプレイリストを取りに来た時刻
    # 起動したばかりで info.json がまだ無いもの。準備中に止められても止められるよう、
    # 起動したプロセスグループも覚える
    _live_pending = {}  # tuner番号 -> (sid, 起動した時刻, pgid)
    _rk_pending = {}    # radiko の局ID -> (起動した時刻, pgid)

    def _serve_live(self):
        """LIVE_DIR の HLS(index.m3u8 / *.ts)を返す。キャッシュさせない"""
        from urllib.parse import urlparse, unquote
        rel = unquote(urlparse(self.path).path)[len("/live/"):]
        rel = os.path.normpath(rel)
        if rel.startswith("..") or os.path.isabs(rel) or not re.match(
                r"^((tuner\d+|rk-[A-Za-z0-9-]+)/(index\.m3u8|seg\d+\.ts)"
                r"|rec-\d+-(t\d+|rk-[A-Za-z0-9-]+)/full(\.m3u8|\d+\.ts))$", rel):
            self.send_error(404)
            return
        full = os.path.join(self.live_dir, rel)
        is_full = rel.startswith("rec-")
        if is_full:
            RangeHandler._full_seen[rel.split("/")[0]] = time.time()
        elif rel.endswith(".m3u8"):
            RangeHandler._live_seen[rel.split("/")[0]] = time.time()
        try:
            with open(full, "rb") as f:
                body = f.read()
            if is_full and rel.endswith(".m3u8"):
                # 頭から再生を始めさせる(無いと iPhone は最新の位置から始まる)
                body = body.replace(
                    b"#EXTM3U\n",
                    b"#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1)
                # 録音が途中で落ちて終わりの印が無いままなら、ここで付ける
                if (b"#EXT-X-ENDLIST" not in body
                        and time.time() - os.path.getmtime(full) > 60):
                    body += b"#EXT-X-ENDLIST\n"
        except OSError:
            self.send_error(404)
            return
        ctype = ("application/vnd.apple.mpegurl" if rel.endswith(".m3u8")
                 else "video/mp2t")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _conf(self):
        return load_conf(CONF_PATH)

    @staticmethod
    def _alive(pgid):
        try:
            os.killpg(int(pgid), 0)
            return True
        except (OSError, ValueError, TypeError):
            return False

    def _live_streams(self):
        """いま流れているライブ配信(info.json)の一覧。死んでいれば片付ける"""
        import shutil
        out = []
        base = Path(self.live_dir)
        if not base.is_dir():
            return out
        now = time.time()
        for d in sorted(list(base.glob("tuner*")) + list(base.glob("rk-*"))):
            try:
                info = json.loads((d / "info.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            alive = self._alive(info.get("pgid", 0))
            if not alive and now > float(info.get("started", 0)) + 30:
                shutil.rmtree(d, ignore_errors=True)
                continue
            info["key"] = d.name
            info["url"] = f"live/{d.name}/index.m3u8"
            info["ready"] = (d / "index.m3u8").exists()
            # 録音の頭から聴けるもの(live_lib.sh の LIVE_KEEP)
            fd = str(info.pop("full", "") or "")
            if re.match(r"^rec-\d+-(t\d+|rk-[A-Za-z0-9-]+)$", fd) \
                    and (base / fd / "full.m3u8").exists():
                info["full_url"] = f"live/{fd}/full.m3u8"
            out.append(info)
        return out

    def _live_state(self):
        """局ごとに「追いかけて聴ける / 空きチューナーで聴ける / 聴けない」を返す"""
        conf = self._conf()
        n = len(conf.get("RADIO_DEVS", "/dev/radio0").split())
        types = conf.get("TUNER_TYPES", "").split() or ["shark"] * n
        while len(types) < n:
            types.append("shark")
        allowed = [int(x) for x in conf.get("LIVE_TUNERS", "").split()
                   if x.isdigit() and int(x) < len(types)] \
            or list(range(len(types)))
        try:
            margin = int(conf.get("LIVE_MARGIN_SECONDS", "60"))
            max_min = int(conf.get("LIVE_MAX_MINUTES", "120"))
        except ValueError:
            margin, max_min = 60, 120
        streams = self._live_streams()
        used = {int(x.get("tuner", -1)) for x in streams if "tuner" in x}
        # 起動したばかりで info.json がまだ無いもの(45秒まで)
        nowt = time.time()
        pending = {}
        for t, pv in list(RangeHandler._live_pending.items()):
            psid, ts = pv[0], pv[1]
            if t in used or nowt - ts > 45:
                RangeHandler._live_pending.pop(t, None)
            else:
                pending[psid] = t
                used.add(t)
        # 台帳から、チューナーごとの「いま録音中」と「次の予約の開始」
        fmt = "%Y%m%d%H%M%S"
        now = datetime.now()
        busy, nxt = set(), {}
        rp = Path(self.base_dir) / "registered.log"
        if rp.exists():
            for line in rp.read_text(encoding="utf-8").splitlines():
                f = line.split("\t")
                if len(f) < 4 or not f[1].isdigit():
                    continue
                try:
                    st = datetime.strptime(f[2], fmt)
                    en = datetime.strptime(f[3], fmt)
                except ValueError:
                    continue
                t = int(f[1])
                if st <= now < en:
                    busy.add(t)
                elif st > now and (t not in nxt or st < nxt[t]):
                    nxt[t] = st
        def calc_free(used):
            free = []
            for t in allowed:
                if t in busy or t in used:
                    continue
                # real: 次の予約(の margin 秒前)まで空いている分数。予約が無ければ大きな値
                if t in nxt:
                    real = int(((nxt[t] - now).total_seconds() - margin) // 60)
                else:
                    real = 10 ** 6
                # LIVE_MAX_MINUTES="0" は上限なし(実際は7日で頭打ち。
                # 録音の前と、誰も聴いていないときには止まる)
                cap = max_min if max_min > 0 else 7 * 24 * 60
                mins = min(real, cap)
                if mins >= 5:
                    if real <= cap:
                        stop = "rec"       # 次の録音のため
                    elif max_min > 0:
                        stop = "max"       # 1回の上限
                    else:
                        stop = "none"      # 止めるまで
                    free.append({"tuner": t, "type": types[t], "minutes": mins,
                                 "stop": stop, "real": real})
            # 次の予約まで長く空いているチューナーを先に使う(すぐ録音に使う
            # チューナーを、聴くことで塞がないように)
            free.sort(key=lambda x: (-x["real"], x["tuner"]))
            return free
        free = calc_free(used)
        # 聴いているチューナーを止めて別の局に替えたら、どのチューナーを使うか
        # (画面は、自分が聴いているときはこちらを表示する)
        swap = {}
        # 受信を始めたばかり(info.json がまだ無い)のチューナーも含める
        listen_t = {int(x["tuner"]) for x in streams
                    if x.get("mode") == "listen" and "tuner" in x}
        listen_t |= set(pending.values())
        for t0 in listen_t:
            f2 = calc_free(used - {t0})
            if f2:
                swap[str(t0)] = f2[0]
        stations = []
        try:
            sys.path.insert(0, self.base_dir)
            import schedule_programs as sp
            st_path = Path(os.environ.get("FMREC_STATIONS",
                                          Path(self.base_dir) / "stations.conf"))
            st = sp.load_stations(st_path)
        except Exception:
            st = {}
        # いま放送中の番組(再生中の表示用)。番組表キャッシュから
        onair = {}
        try:
            nowstr = now.strftime(fmt)
            cache = json.loads((Path(self.base_dir) / "guide_cache.json")
                               .read_text(encoding="utf-8"))
            for g in cache.get("programs", []):
                if g["start"] <= nowstr < g["end"]:
                    onair[g["sid"]] = {"title": g.get("title", ""),
                                       "pfm": g.get("pfm", ""),
                                       "end": g["end"], "img": g.get("img", "")}
        except Exception:
            pass
        rk_streams = {x.get("sid"): x for x in streams if x.get("src") == "radiko"}
        rk_off = self._radiko_off()     # RADIKO_RECORD="no" なら聴くボタンも出さない
        for k, pv in list(RangeHandler._rk_pending.items()):
            if k in rk_streams or nowt - pv[0] > 45:
                RangeHandler._rk_pending.pop(k, None)
        for sid, v in st.items():
            freq, name, mode = v[0], v[1], v[2]
            fm = freq is not None and mode != "radiko"
            rk = mode in ("radiko", "both") and not rk_off
            if not fm and not rk:
                continue
            item = {"sid": sid, "name": name, "freq": freq if fm else None,
                    "fm": fm, "now": onair.get(sid)}
            # radiko で聴けるか(受信機は使わないので、いつでも聴ける)
            if rk:
                item["radiko"] = {}
                if sid in rk_streams:
                    item["radiko"]["stream"] = rk_streams[sid]
                elif sid in RangeHandler._rk_pending:
                    item["radiko"]["stream"] = {
                        "key": f"rk-{sid}", "src": "radiko", "mode": "listen",
                        "station": name, "ready": False,
                        "url": f"live/rk-{sid}/index.m3u8"}
            # 局ロゴ(fetch_logos.py で配信フォルダに置いたもの)があれば
            logo = "logo_" + re.sub(r"[^\w\-]", "_", name) + ".png"
            if (Path(self.directory) / logo).is_file():
                item["logo"] = logo
            for x in streams:
                if not fm or x.get("src") == "radiko":
                    continue
                try:
                    same = abs(float(x.get("freq", 0)) - freq) < 0.05
                except ValueError:
                    same = False
                if same:
                    item["stream"] = x
                    break
            if fm and "stream" not in item and sid in pending:
                item["stream"] = {"tuner": pending[sid], "mode": "listen",
                                  "station": name, "ready": False,
                                  "url": f"live/tuner{pending[sid]}/index.m3u8"}
            if fm and "stream" not in item and free:
                item["free"] = free[0]
            stations.append(item)
        return {"stations": stations, "streams": streams, "free": free, "swap": swap,
                "now": now.strftime(fmt), "epoch": time.time()}

    def _radiko_start(self, item):
        """radiko で聴く。radiko_play.sh が LIVE_DIR/rk-<局ID>/ に配信を作る"""
        sid = item["sid"]
        x = item["radiko"].get("stream")
        if x:
            return 200, {"ok": True, "url": x["url"], "mode": "listen",
                         "src": "radiko", "key": x["key"]}
        conf = self._conf()
        try:
            max_min = int(conf.get("LIVE_MAX_MINUTES", "120"))
        except ValueError:
            max_min = 120
        mins = max_min if max_min > 0 else 7 * 24 * 60
        script = Path(self.base_dir) / "radiko_play.sh"
        if not script.exists():
            return 500, {"error": "radiko_play.sh が見つかりません"}
        try:
            proc = subprocess.Popen([str(script), sid, str(mins), item["name"]],
                                    cwd=self.base_dir, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            threading.Thread(target=proc.wait, daemon=True).start()
        except OSError as e:
            return 500, {"error": f"起動できません: {e}"}
        RangeHandler._rk_pending[sid] = (time.time(), proc.pid)
        return 200, {"ok": True, "url": f"live/rk-{sid}/index.m3u8",
                     "mode": "listen", "src": "radiko", "key": f"rk-{sid}",
                     "minutes": mins}

    def _live_start(self, sid, src=""):
        with self._live_lock:
            state = self._live_state()
            item = next((x for x in state["stations"] if x["sid"] == sid), None)
            if not item:
                return 404, {"error": f"FM でも radiko でも聴けない局です: {sid}"}
            if src == "radiko":
                if "radiko" not in item:
                    return 404, {"error": f"radiko で聴けない局です: {sid}"}
                return self._radiko_start(item)
            if not item.get("fm"):
                return 404, {"error": f"FM で受信できる局ではありません: {sid}"}
            if "stream" in item:
                return 200, {"ok": True, "url": item["stream"]["url"],
                             "mode": item["stream"]["mode"],
                             "tuner": item["stream"]["tuner"]}
            fr = item.get("free")
            if not fr:
                return 409, {"error": "空いているチューナーがありません"
                                      "(録音中か、まもなく予約があります)"}
            conf = self._conf()
            t, mins = fr["tuner"], fr["minutes"]
            if fr["type"] == "shark":
                script = conf.get("RECORD_SCRIPT", "")
            else:
                script = conf.get("SDR_RECORD_SCRIPT", "")
            if not script or not Path(script).exists():
                return 500, {"error": f"tuner{t} の録音スクリプトが見つかりません"}
            env = dict(os.environ)
            env.update({"FMREC_LIVE_ONLY": "1", "FMREC_SID": sid,
                        "FMREC_TITLE": "ライブ", "FMREC_STATION": item["name"]})
            try:
                import schedule_programs as sp
                v = sp.load_stations(Path(os.environ.get(
                    "FMREC_STATIONS", Path(self.base_dir) / "stations.conf")))[sid]
                if fr["type"] != "shark" and v[4]:
                    env["FMREC_SDR_CONF"] = v[4]
            except Exception:
                pass
            try:
                # 新しいプロセスグループで起動(録音が始まるときに丸ごと止めるため)
                proc = subprocess.Popen([script, str(t), str(mins), "ライブ", "",
                                  str(item["freq"]), item["name"]],
                                 env=env, cwd=self.base_dir,
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 start_new_session=True)
                # 終わったら回収する(ゾンビが残るとプロセスグループが
                # 生きているように見え、録音側の待ちが長くなる)
                threading.Thread(target=proc.wait, daemon=True).start()
            except OSError as e:
                return 500, {"error": f"起動できません: {e}"}
            RangeHandler._live_pending[t] = (sid, time.time(), proc.pid)
            return 200, {"ok": True, "url": f"live/tuner{t}/index.m3u8",
                         "mode": "listen", "tuner": t, "minutes": mins}

    def _live_stop(self, tuner):
        """tuner: チューナー番号、または radiko のフォルダ名(rk-<局ID>)"""
        import shutil
        if isinstance(tuner, str):
            if not re.match(r"^rk-[A-Za-z0-9-]+$", tuner):
                return 400, {"error": "止める対象が不正です"}
            pv = RangeHandler._rk_pending.pop(tuner[3:], None)
            ppg = pv[1] if pv else 0
            d = Path(self.live_dir) / tuner
        else:
            pv = RangeHandler._live_pending.pop(tuner, None)
            ppg = pv[2] if pv and len(pv) > 2 else 0
            d = Path(self.live_dir) / f"tuner{tuner}"
        try:
            info = json.loads((d / "info.json").read_text(encoding="utf-8"))
        except Exception:
            # 起動したばかりで info.json がまだ無い(準備中に別の局を選んだときなど)。
            # 起動したプロセスグループを止める。これをしないと受信が残り、止められなくなる
            if ppg > 1 and self._alive(ppg):
                info = {"mode": "listen", "pgid": ppg}
            else:
                return 404, {"error": "そのチューナーではライブ配信していません"}
        if info.get("mode") != "listen":
            return 409, {"error": "録音中の配信は止められません(録音が止まるため)。"
                                  "再生だけ止めてください"}
        pgid = int(info.get("pgid", 0))
        if pgid > 1:
            try:
                os.killpg(pgid, 15)
                for _ in range(100):
                    if not self._alive(pgid):
                        break
                    time.sleep(0.1)
                if self._alive(pgid):
                    os.killpg(pgid, 9)
            except OSError:
                pass
        # SDR は timeout が別のプロセスグループを作るので、受信機を名前でも止める
        # (その間に録音が始まっていたら触らない)
        try:
            now_mode = json.loads((d / "info.json").read_text(
                encoding="utf-8")).get("mode")
        except Exception:
            now_mode = None
        if now_mode == "rec":
            return 200, {"ok": True}
        pat = f"^airspy-fmradion@tuner{tuner}( |$)"
        # radiko は受信機を使わないので、名前で止めるものは無い
        if not isinstance(tuner, str) and subprocess.run(["pkill", "-TERM", "-f", pat],
                          capture_output=True).returncode == 0:
            # 終わるまで最大2秒待つ。残っていれば強制終了
            for _ in range(20):
                if subprocess.run(["pgrep", "-f", pat],
                                  capture_output=True).returncode != 0:
                    break
                time.sleep(0.1)
            else:
                subprocess.run(["pkill", "-KILL", "-f", pat],
                               capture_output=True)
        shutil.rmtree(d, ignore_errors=True)
        # 戻って聴くために残した音も、止めたら要らない
        fd = str(info.get("full", "") or "")
        if re.match(r"^rec-\d+-(t\d+|rk-[A-Za-z0-9-]+)$", fd):
            shutil.rmtree(Path(self.live_dir) / fd, ignore_errors=True)
        return 200, {"ok": True}

    def _radiko_off(self):
        """radiko で録らない設定(RADIKO_RECORD="no")か"""
        try:
            return load_conf(CONF_PATH).get(
                "RADIKO_RECORD", "yes").strip().lower() == "no"
        except (Exception, SystemExit):
            return False

    def _disk_low(self):
        """録音先の空きが DISK_WARN_GB(既定100、0で知らせない)より少なければ
        {"free": GB, "days": 今のペースであと何日か} を返す。足りていれば None"""
        import shutil
        try:
            limit = float(load_conf(CONF_PATH).get("DISK_WARN_GB", "") or 100)
        except (Exception, SystemExit):
            limit = 100.0
        try:
            free = shutil.disk_usage(self.directory).free
        except OSError:
            return None
        if free >= limit * 1024 ** 3:
            return None
        # この14日に録った量から、あと何日分かを見積もる(少ないときだけ数える)
        since, size = time.time() - 14 * 86400, 0
        try:
            with os.scandir(self.directory) as it:
                for e in it:
                    if e.name.endswith((".m4a", ".mp3")):
                        try:
                            st = e.stat()
                        except OSError:
                            continue
                        if st.st_mtime > since:
                            size += st.st_size
        except OSError:
            pass
        return {"free": round(free / 1024 ** 3, 1),
                "days": int(free / (size / 14)) if size else None}

    def _radiko_state(self):
        """画面の上の知らせ: FM で録れていない番組(fm_watch.py)、これから
        FM で録れない番組、radiko 録音が止められていないか(radiko_guard.py)"""
        def read(name, default):
            try:
                return json.loads((Path(self.base_dir) / name).read_text(
                    encoding="utf-8"))
            except (OSError, ValueError):
                return default
        st = read("radiko_state.json", {})
        fmt = "%Y%m%d%H%M%S"
        now = datetime.now()
        week = (now - timedelta(days=7)).strftime(fmt)
        out = {"paused": st.get("paused", ""),
               "miss": [x for x in read("fm_watch.json", {}).get("miss", [])
                        if x.get("end", "") > week]}
        only = [x for x in read("radiko_only.json", [])
                if x.get("end", "") > now.strftime(fmt)]
        disk = self._disk_low()
        if disk:
            out["disk"] = disk
        gc = read("guide_cache.json", {})
        if gc.get("guide_ok") is False:
            src = list(gc.get("source", {}).values())
            out["guide"] = {"last": gc.get("generated", ""),
                            "old": src.count("old"), "weekly": src.count("weekly")}
        if self._radiko_off():
            # RADIKO_RECORD="no": FM で録れないものは、どこにも残らない
            out.update(paused="", off=True, nofm=only)
        elif out["paused"]:
            out["last_probe"] = st.get("last_probe", "")
            out["lost"] = only
        else:
            out["nofm"] = [x for x in only
                           if x.get("why") == "受信機の空きなし"]
        return out

    def _guide(self):
        """番組表(guide_cache.json)に、予約・指定の状態を付けて返す"""
        base = Path(self.base_dir)
        try:
            cache = json.loads((base / "guide_cache.json").read_text(
                encoding="utf-8"))
        except FileNotFoundError:
            return 404, {"error": "番組表がまだありません。予約の更新"
                                  "(schedule_programs.py)を一度実行してください"}
        except Exception as e:
            return 500, {"error": f"番組表の読み込みに失敗: {e}"}
        add, skip = set(), set()
        mp = base / "manual.txt"
        if mp.exists():
            for line in mp.read_text(encoding="utf-8").splitlines():
                t = line.split("#", 1)[0].split()
                if len(t) >= 2:
                    (add if t[0].upper() == "ADD" else
                     skip if t[0].upper() == "SKIP" else set()).add(t[1])
        # 台帳(registered.log)の予約を局ごとに集める
        fmt = "%Y%m%d%H%M%S"
        booked = {}
        rk_off = self._radiko_off()
        own_ids = set()   # 台帳に番組IDそのもので載っている番組
        rp = base / "registered.log"
        if rp.exists():
            for line in rp.read_text(encoding="utf-8").splitlines():
                f = line.split("\t")
                if len(f) < 4:
                    continue
                try:
                    st = datetime.strptime(f[2], fmt)
                    en = datetime.strptime(f[3], fmt)
                except ValueError:
                    continue
                sid = f[0].split("#")[0].rsplit("_", 1)[0]
                own_ids.add(f[0].split("#")[0])
                kind = "radiko" if f[1].startswith("R") else f"tuner{f[1]}"
                if rk_off and kind == "radiko" and en > datetime.now():
                    continue      # 予約は残っているが、録らない
                booked.setdefault(sid, []).append((st, en, kind))
        now = datetime.now()
        for g in cache.get("programs", []):
            try:
                st = datetime.strptime(g["start"], fmt)
                en = datetime.strptime(g["end"], fmt)
            except (KeyError, ValueError):
                continue
            dur = max((en - st).total_seconds(), 1)
            kinds = sorted({k for (bs, be, k) in booked.get(g["sid"], [])
                            if (min(en, be) - max(st, bs)).total_seconds()
                            >= dur * 0.5})
            # 番組内容は長いので一覧には含めない(タップ時に /api/program で取る)
            g["has_detail"] = bool(g.pop("desc", "") or g.pop("img", "")
                                   or g.pop("url", ""))
            g.pop("desc", None); g.pop("img", None); g.pop("url", None)
            g["booked"] = kinds
            g["own"] = g["pid"] in own_ids
            # いま録音中(台帳の録音窓が現在を含み、この番組と重なっている)
            g["recording"] = sorted({
                k for (bs, be, k) in booked.get(g["sid"], [])
                if bs <= now < be and st <= now < en
                and (min(en, be) - max(st, bs)).total_seconds() >= dur * 0.5})
            g["manual"] = g["pid"] in add
            g["skipped"] = g["pid"] in skip
            g["past"] = en <= now
            g["onair"] = st <= now < en
        # FM で受信できる局(番組表の「聴く」ボタン用)
        try:
            sys.path.insert(0, self.base_dir)
            import schedule_programs as sp
            stl = sp.load_stations(Path(os.environ.get(
                "FMREC_STATIONS", base / "stations.conf")))
            cache["fm"] = sorted(sid for sid, v in stl.items()
                                 if v[0] is not None and v[2] != "radiko")
            # radiko で聴ける局
            cache["radiko"] = sorted(sid for sid, v in stl.items()
                                     if v[2] in ("radiko", "both")
                                     and not rk_off)
            # そのうち、録音中で「最初から聴く」ができる局
            freqs = [float(x.get("freq") or 0) for x in self._live_streams()
                     if x.get("full_url") and x.get("mode") == "rec"]
            cache["full"] = [sid for sid in cache["fm"]
                             if any(abs(stl[sid][0] - q) < 0.05 for q in freqs)]
        except Exception:
            cache.setdefault("fm", [])
            cache.setdefault("radiko", [])
            cache["full"] = []
        return 200, cache

    def do_POST(self):
        if not self._check_access():
            return
        if self._handle_api_post():
            return
        self.send_error(404)

    def do_HEAD(self):
        if not self._check_access():
            return
        return super().do_HEAD()

    def do_GET(self):
        if not self._check_access():
            return
        if self.path.startswith("/live/"):
            self._serve_live()
            return
        if self._handle_api_get():
            return
        rng = self.headers.get("Range")
        if rng is None:
            return super().do_GET()

        m = re.match(r"bytes=(\d+)-(\d*)", rng.strip())
        if not m:
            return super().do_GET()

        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            self.send_error(404, "File not found")
            return

        size = os.path.getsize(path)
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            self.send_response(416)  # Range Not Satisfiable
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return

        length = end - start + 1
        ctype = self.guess_type(path)
        try:
            f = open(path, "rb")
        except OSError:
            self.send_error(404, "File not found")
            return
        self.send_response(206)  # Partial Content
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range",
                         f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with f:
            f.seek(start)
            remaining = length
            chunk = 64 * 1024
            while remaining > 0:
                data = f.read(min(chunk, remaining))
                if not data:
                    break
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    break  # クライアントが切断(シーク時など)
                remaining -= len(data)

    def end_headers(self):
        if getattr(self, "_new_cookie", None):
            self.send_header("Set-Cookie", self._new_cookie)
            self._new_cookie = None
        # 通常のGET応答にもAccept-Rangesを付ける
        if not getattr(self, "_ar_sent", False):
            self.send_header("Accept-Ranges", "bytes")
            self._ar_sent = True
        super().end_headers()

    def send_response(self, *a, **k):
        self._ar_sent = False
        super().send_response(*a, **k)

    def log_message(self, fmt, *args):
        # 通常のアクセスログは出さない(エラーは log_request で出す)
        pass

    def log_request(self, code="-", size="-"):
        # 400番台以上の応答だけ、パスとクライアントを標準エラーへ出す
        # (systemd 運用なら journalctl -u fmrec-podcast で見える)。
        # 端末ごとに 404/401 になる原因の切り分け用。認証ヘッダは出さない
        try:
            c = int(getattr(code, "value", code))
        except (TypeError, ValueError):
            return
        if c < 400:
            return
        path = getattr(self, "_orig_path", None) or self.path
        if self.url_prefix and path.startswith(self.url_prefix):
            path = "/<秘匿パス>" + path[len(self.url_prefix):]
        ua = self.headers.get("User-Agent", "-") if self.headers else "-"
        fwd = self.headers.get("X-Forwarded-For", "") if self.headers else ""
        client = fwd or self.client_address[0]
        auth = "認証あり" if self.headers and self.headers.get("Authorization") else "認証なし"
        sys.stderr.write(f"{self.log_date_time_string()} {c} "
                         f"{self.command} {path} [{client}] [{auth}] UA={ua}\n")
        sys.stderr.flush()


def live_idle_watch(idle_min):
    """「空いているチューナーで聴く」を、誰も聴いていなければ止める。
    プレイリスト(index.m3u8)が idle_min 分取りに来られていなければ、
    タブを閉じた・再生を止めたとみなす(iPhone のバックグラウンド再生中も
    プレイリストは取りに来るので止まらない)"""
    while True:
        time.sleep(30)
        try:
            now = time.time()
            for info in RangeHandler._live_streams(RangeHandler):
                if info.get("mode") != "listen":
                    continue
                key = info.get("key", "")
                t = key if key.startswith("rk-") else int(info.get("tuner", -1))
                # つまみで戻って聴いている間は rec-* のほうを取りに来る
                fd = info.get("full_url", "//").split("/")[1]
                last = max(RangeHandler._live_seen.get(key, 0),
                           RangeHandler._full_seen.get(fd, 0),
                           float(info.get("started", 0)))
                if now - last > idle_min * 60:
                    sys.stderr.write(f"ライブ: 聴いている人がいないので止めます "
                                     f"{key} {info.get('station', '')}\n")
                    RangeHandler._live_stop(RangeHandler, t)
                    RangeHandler._live_seen.pop(key, None)
        except Exception as e:
            sys.stderr.write(f"ライブ監視のエラー: {e}\n")


def live_full_clean(keep_sec=1800):
    """「最初から聴く」用に残した音(LIVE_DIR/rec-*)を片付ける。
    録音が終わっていて、最後に聴かれてからも keep_sec 秒たったものを消す"""
    import shutil
    while True:
        time.sleep(60)
        try:
            now = time.time()
            for d in Path(RangeHandler.live_dir).glob("rec-*"):
                # 録音中は10秒ごとに区切りのファイルが増え、フォルダの時刻が進む
                last = max(d.stat().st_mtime,
                           RangeHandler._full_seen.get(d.name, 0))
                if now - last > keep_sec:
                    shutil.rmtree(d, ignore_errors=True)
                    RangeHandler._full_seen.pop(d.name, None)
        except Exception as e:
            sys.stderr.write(f"ライブの片付けのエラー: {e}\n")


def main():
    conf = load_conf(CONF_PATH)
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int,
                    default=int(conf.get("PODCAST_PORT", "8080")))
    ap.add_argument("--dir", default=conf.get("OUTPUT_DIR", "."))
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()

    if not os.path.isdir(args.dir):
        print(f"ディレクトリがありません: {args.dir}", file=sys.stderr)
        sys.exit(1)

    # アクセス制御(インターネット公開時用)
    RangeHandler.auth_user = conf.get("PODCAST_AUTH_USER", "")
    RangeHandler.auth_pass = conf.get("PODCAST_AUTH_PASS", "")
    try:
        RangeHandler.login_days = int(conf.get("PODCAST_LOGIN_DAYS", "90"))
    except ValueError:
        pass
    prefix = conf.get("PODCAST_URL_PREFIX", "").strip("/")
    RangeHandler.url_prefix = f"/{prefix}" if prefix else ""
    base_dir = Path(__file__).resolve().parent
    RangeHandler.keyword_file = conf.get("KEYWORD_FILE") or str(base_dir / "keywords.txt")
    RangeHandler.schedule_script = str(base_dir / "schedule_programs.py")
    RangeHandler.base_dir = str(base_dir)
    RangeHandler.live_dir = conf.get("LIVE_DIR", "/dev/shm/fmrec-live")
    RangeHandler.status_script = str(base_dir / "tuner_status.py")
    RangeHandler.podcast_script = str(base_dir / "make_podcast.py")

    try:
        idle = int(conf.get("LIVE_IDLE_MINUTES", "3"))
    except ValueError:
        idle = 3
    if idle > 0:
        threading.Thread(target=live_idle_watch, args=(idle,),
                         daemon=True).start()

    threading.Thread(target=live_full_clean, daemon=True).start()

    handler = partial(RangeHandler, directory=args.dir)
    httpd = ThreadingHTTPServer((args.bind, args.port), handler)
    print(f"Podcast配信サーバー起動: http://{args.bind}:{args.port}/")
    print(f"配信ディレクトリ: {args.dir}")
    print(f"Range対応・マルチスレッド。停止は Ctrl-C")
    if RangeHandler.auth_user:
        print(f"Basic認証: 有効(ユーザー {RangeHandler.auth_user})")
    if RangeHandler.url_prefix:
        print(f"秘匿パス: {RangeHandler.url_prefix}/ 配下のみ応答")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました")


if __name__ == "__main__":
    main()
