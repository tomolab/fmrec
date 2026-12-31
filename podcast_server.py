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
import gzip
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
        self._radio_rel = None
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
        # ほかのアプリで聴く用の URL(専用の鍵つき。家の中と Tailscale からだけ)
        if self.command in ("GET", "HEAD") and self.path.startswith("/radio/"):
            self._radio_rel = self._radio_access()
            if self._radio_rel is None:
                self.send_error(404)
                return False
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
                r = subprocess.run([sys.executable, self.status_script,
                                    "--json"],
                                   capture_output=True, text=True, timeout=60)
                try:
                    res = json.loads(r.stdout)
                except ValueError:      # 古い tuner_status.py など。文字だけ返す
                    res = {"text": (r.stdout + r.stderr).strip()}
                self._json(200, res)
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
        if self.path == "/api/radio":
            if not self._api_enabled():
                return True
            u = self._radio_url()
            self._json(200, {"url": u, "guide": u[:-4] + ".xml" if u else "",
                             "tail": self._radio_url(tail=True)})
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
            RangeHandler._web_seen[rel.split("/")[0]] = time.time()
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

    # --- ほかのアプリ(VLC、Apple TV など)で聴くための局の一覧と配信 ---
    # /radio/<鍵>.m3u           局の一覧(M3U)
    # /radio/<鍵>.xml           番組表(XMLTV)。一覧の url-tvg に書いてある
    # /radio/<鍵>/<局ID>.ts     音を流し続ける(一覧に載せるのはこれ)。最初に数秒分を
    #                           まとめて渡すので、Wi-Fi の一時的な遅れでは途切れない
    # /radio/<鍵>/<局ID>.m3u8   HLS の入口。中の URL を取りに来たら受信を始める
    # /radio/<鍵>/s/<番号>/live.m3u8、…/<番号>_<元の番号>.ts   音
    # /radio/<鍵>/logo/<局ID>.png
    # radiko の局は、局ID の頭に rk- を付ける(rk-TBS.ts)。受信機を使わないので、
    # 録音中でも聴ける。RADIKO_RECORD="no" なら載せない
    # パスワードを覚えさせないよう、専用の鍵を URL に入れる。鍵でできるのは放送を
    # 聴くことだけ。家の中(同じネットワーク)と Tailscale の自分の端末からだけ使える。
    # 鍵はユーザー名とパスワードから作るので、パスワードを変えれば無効になる
    _radio_ss = {}      # 番号 -> {sid, ip, last, ...}
    _radio_ss_lock = threading.Lock()
    _radio_open_lock = threading.Lock()
    _web_seen = {}      # フォルダ名 -> fmrec の画面が最後に取りに来た時刻

    def _radio_key(self):
        k = f"{self.auth_user}\0{self.auth_pass}\0{self.url_prefix}"
        return hmac.new(k.encode("utf-8"), b"fmrec-radio-1",
                        hashlib.sha256).hexdigest()[:24]

    def _radio_access(self):
        """/radio/ の鍵と、つないできた場所を確かめる。よければ鍵を除いた残りを返す"""
        import ipaddress
        m = re.match(r"^/radio/([0-9a-f]{24})(\.m3u|\.xml|/[A-Za-z0-9_./-]+)$",
                     self.path.split("?")[0])
        if (not m or not self.auth_user
                or not hmac.compare_digest(m.group(1), self._radio_key())
                # インターネットからの中継(Tailscale Funnel など)は断る
                or self.headers.get("X-Forwarded-For")
                or self.headers.get("X-Forwarded-Host")
                or self.headers.get("Forwarded")):
            return None
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
        except ValueError:
            return None
        ip = getattr(ip, "ipv4_mapped", None) or ip
        tail = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")
        if ip.is_loopback or not (ip.is_private or tail):
            return None
        return m.group(2)

    def _radio_base(self, host=None):
        return f"http://{host or self.headers.get('Host', '')}{self.url_prefix}/radio/{self._radio_key()}"

    def _radio_send(self, code, body=b"", ctype="text/plain; charset=utf-8",
                    extra=None):
        self.send_response(code)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _radio_logo(self, x):
        """局のアイコン。(ファイル, 鍵より後ろの URL) を返す。無ければ None。
        radiko の元の局ロゴ(stationlogo_*)を使い、無ければ Podcast 用の合成画像"""
        if not x.get("name"):
            return None
        for f in ("stationlogo_" + re.sub(r"[^\w\-]", "_", x["name"]) + ".png",
                  x.get("logo")):
            f = Path(self.directory) / f if f else None
            if f and f.is_file():
                # 画像が替わったら(作り方を変えたら 2 を増やす)URL も変え、アプリが覚えている古い絵を使わせない
                v = f"{f.name.split('_')[0][0]}2-{int(f.stat().st_mtime)}"
                return f, f"/logo/{x['sid']}.png?v={v}"
        return None

    _logo_png = {}      # (ファイル, 時刻) -> 画像

    def _radio_logo_png(self, f):
        """元のロゴは背景が透明で、暗い画面では黒い文字が見えない。白い下地に載せる"""
        raw = f.read_bytes()
        if not f.name.startswith("stationlogo_"):
            return raw
        k = (str(f), f.stat().st_mtime)
        if k not in self._logo_png:
            try:
                import io
                from PIL import Image
                im = Image.open(io.BytesIO(raw)).convert("RGBA")
                # アプリは絵全体を枠に合わせて縮めるので、余白が多いとロゴが小さくなる。
                # 透明な縁を切り、余白は最小限にして大きめに作る。四隅まで色のある
                # ロゴ(J-WAVE など)には余白を付けない
                im = im.crop(im.getchannel("A").point(
                    lambda a: 255 if a > 16 else 0).getbbox())
                w, h = im.size
                full = all(im.getpixel(q)[3] > 200 for q in (
                    (1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2)))
                m = min(800 / w, 600 / h)
                im = im.resize((round(w * m), round(h * m)), Image.LANCZOS)
                pad = 0 if full else 24
                bg = Image.new("RGB", (im.width + pad * 2, im.height + pad * 2), "white")
                bg.paste(im, (pad, pad), im)
                b = io.BytesIO()
                bg.save(b, "PNG")
                raw = b.getvalue()
            except Exception:   # Pillow が無い、画像が壊れているなど。元のまま渡す
                pass
            self._logo_png[k] = raw
        return self._logo_png[k]

    def _radio_guide(self):
        """番組表(guide_cache.json)を、IPTV アプリが読む XMLTV の形にする。
        載せるのは一覧(M3U)と同じ局だけ。FM と radiko は同じ番組なので、
        局ごとに1つにする。局は tvg-id = channel id で結びつく"""
        import xml.etree.ElementTree as ET
        base = self._radio_base()
        cache = json.loads((Path(self.base_dir) / "guide_cache.json")
                           .read_text(encoding="utf-8"))

        def clean(v):       # XML に書けない制御文字を除く
            return re.sub(r"[^\t\n\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]",
                          "", str(v or "")).strip()

        def add(parent, tag, text, **attr):
            if text:
                ET.SubElement(parent, tag, attr).text = text

        tv = ET.Element("tv", {"generator-info-name": "fmrec"})
        sids = set()
        for x in self._live_state()["stations"]:
            sids.add(x["sid"])
            ch = ET.SubElement(tv, "channel", {"id": x["sid"]})
            add(ch, "display-name", clean(x["name"]), lang="ja")
            lg = self._radio_logo(x)
            if lg:
                ET.SubElement(ch, "icon", {"src": base + lg[1]})
        seen = set()
        for p in sorted(cache["programs"], key=lambda p: (p["sid"], p["start"])):
            k = (p["sid"], p["start"])
            if (p["sid"] not in sids or k in seen or p["end"] <= p["start"]
                    or not re.match(r"^\d{14}$", p["start"])
                    or not re.match(r"^\d{14}$", p["end"])):
                continue
            seen.add(k)
            # 番組表の時刻はいつも日本時間
            e = ET.SubElement(tv, "programme", {
                "start": p["start"] + " +0900", "stop": p["end"] + " +0900",
                "channel": p["sid"]})
            pfm = clean(p.get("pfm"))
            add(e, "title", clean(p.get("title")) or "(番組名なし)", lang="ja")
            add(e, "desc", "\n".join(x for x in (
                f"出演: {pfm}" if pfm else "", clean(p.get("desc"))) if x), lang="ja")
            if re.match(r"^https?://", p.get("img") or ""):
                ET.SubElement(e, "icon", {"src": clean(p["img"])})
        return (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
                + ET.tostring(tv, encoding="utf-8").split(b"?>\n", 1)[-1])

    def _radio_url(self, tail=False):
        """画面に出す、一覧の URL。家の中の住所(LAN の IP)で作る。
        tail=True なら Tailscale の名前(<マシン名>.<tailnet>.ts.net)で作る。名前が
        分からなければ番号(100.x)、Tailscale を使っていなければ空"""
        import ipaddress
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # その相手へ出ていくときの自分の住所を調べる(実際には何も送らない)
            s.connect(("100.100.100.100" if tail else "192.0.2.1", 9))
            ip = s.getsockname()[0]
        except OSError:
            return ""
        finally:
            s.close()
        if tail and (ipaddress.ip_address(ip)
                     not in ipaddress.ip_network("100.64.0.0/10")):
            return ""
        if tail:
            ip = self._tail_name() or ip
        return self._radio_base(f"{ip}:{self.server.server_address[1]}") + ".m3u"

    @staticmethod
    def _tail_name():
        """Tailscale でのこのマシンの名前。名前が使えない設定(MagicDNS が切)なら空"""
        try:
            j = json.loads(subprocess.run(
                ["tailscale", "status", "--json", "--peers=false"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=3).stdout)
            name = j["Self"]["DNSName"].rstrip(".")
            if (j["CurrentTailnet"]["MagicDNSEnabled"]
                    and re.match(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", name)):
                return name
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                subprocess.SubprocessError):
            pass
        return ""

    def _serve_radio(self, rel):
        HLS = "application/vnd.apple.mpegurl"
        if rel == ".m3u":
            base = self._radio_base()
            out = [f'#EXTM3U url-tvg="{base}.xml" x-tvg-url="{base}.xml"']
            self._radio_log({"sid": "-", "ip": self.client_address[0]}, "一覧を開いた")
            sts = self._live_state()["stations"]
            for x, rk in ([(x, "") for x in sts if x.get("fm")]
                          + [(x, "rk-") for x in sts if "radiko" in x]):
                name = x["name"].replace('"', "").replace(",", " ")
                lg = self._radio_logo(x)
                logo = f' tvg-logo="{base}{lg[1]}"' if lg else ""
                out += [f'#EXTINF:-1 tvg-id="{x["sid"]}" tvg-name="{name}"{logo} '
                        + (f'group-title="radiko",{name} (radiko)' if rk
                           else f'group-title="FM",{name}'),
                        f'{base}/{rk}{x["sid"]}.ts']
            return self._radio_send(200, ("\n".join(out) + "\n").encode("utf-8"),
                                    "audio/x-mpegurl; charset=utf-8")
        if rel == ".xml":
            self._radio_log({"sid": "-", "ip": self.client_address[0]}, "番組表を開いた")
            try:
                body = self._radio_guide()
            except (OSError, ValueError, KeyError) as e:
                sys.stderr.write(f"番組表(XMLTV)を作れません: {e}\n")
                return self._radio_send(503)
            gz = "gzip" in self.headers.get("Accept-Encoding", "")
            return self._radio_send(200, gzip.compress(body, 5) if gz else body,
                                    "application/xml; charset=utf-8",
                                    {"Content-Encoding": "gzip"} if gz else {})
        m = re.match(r"^/logo/([A-Za-z0-9-]+)\.png$", rel)
        if m:
            self._radio_log({"sid": m.group(1), "ip": self.client_address[0]},
                            "アイコンを開いた")
            x = next((x for x in self._live_state()["stations"]
                      if x["sid"] == m.group(1)), {})
            try:
                return self._radio_send(
                    200, self._radio_logo_png(self._radio_logo(x)[0]), "image/png")
            except (TypeError, OSError):
                return self._radio_send(404)
        m = re.match(r"^/([A-Za-z0-9-]+)\.(m3u8|ts)$", rel)
        if m:
            sid = m.group(1)
            if not any(("radiko" in x and "rk-" + x["sid"] == sid)
                       or (x.get("fm") and x["sid"] == sid)
                       for x in self._live_state()["stations"]):
                return self._radio_send(404)
            if m.group(2) == "ts":
                if self.command == "HEAD":
                    return self._radio_send(200, b"", "video/mp2t")
                return self._radio_ts(sid)
            if "VLC" in self.headers.get("User-Agent", ""):
                # VLC は HLS だと溜めが少なく途切れる。履歴などから前の URL を
                # 開いても、流し続ける形(.ts)へ回す
                self.send_response(302)
                self.send_header("Location", f"{self._radio_base()}/{sid}.ts")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return None
            # 入口を見ただけでは受信を始めない(局を順に確かめるアプリがあるため)
            n = os.urandom(6).hex()
            now = time.time()
            with self._radio_ss_lock:
                for k, s in list(self._radio_ss.items()):
                    if now - s["last"] > 3600:
                        del self._radio_ss[k]
                if self.command != "HEAD":
                    self._radio_ss[n] = self._radio_new(sid)
            return self._radio_send(200, (
                "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-INDEPENDENT-SEGMENTS\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=160000,CODECS=\""
                + ("mp4a.40.5" if sid.startswith("rk-") else "mp4a.40.2") + "\"\n"
                f"s/{n}/live.m3u8\n").encode(), HLS)
        m = re.match(r"^/s/([0-9a-f]{12})/(?:live\.m3u8|"
                     r"(tuner\d+|rk-[A-Za-z0-9-]+)_(\d+)_(seg\d+)\.ts)$", rel)
        s = self._radio_ss.get(m.group(1)) if m else None
        if not s or s["closed"]:
            return self._radio_send(404)
        s["last"] = time.time()
        if m.group(2):
            try:
                body = (Path(self.live_dir) / m.group(2)
                        / (m.group(4) + ".ts")).read_bytes()
            except OSError:
                return self._radio_send(404)
            return self._radio_send(200, body, "video/mp2t")
        if self.command == "HEAD":
            return self._radio_send(200, b"", HLS)
        body = self._radio_playlist(s)
        if body is None:
            return self._radio_send(503)
        return self._radio_send(200, body, HLS)

    def _radio_new(self, sid):
        return {"sid": sid, "ip": self.client_address[0], "last": time.time(),
                "on": False, "closed": False, "inst": None,
                # 番号が 0 から始まると VLC が鳴らせない(3.0 で確認)
                "off": 1000, "max": -1, "gaps": [], "retry": 0.0}

    # すでに受信中の radiko を開いたとき、最初にまとめて渡す量(2秒の区切りの数)。radiko は
    # 音が約5秒ずつまとまって届くので多めに要る。FM は少しずつ届くので、溜める量
    # (LIVE_LIST_SECONDS)だけにして、放送からの遅れを小さくする
    RADIO_BURST = 6
    RADIO_FIRST = 5     # HLS のとき、これだけ溜まったら渡し始める

    def _radio_log(self, s, what):
        """つながり方の記録(途切れるときの調べ用。鍵は出さない)"""
        sys.stderr.write(f"一覧から: {s['sid']} {what} [{s['ip']}] "
                         f"UA={self.headers.get('User-Agent', '-')[:80]}\n")
        sys.stderr.flush()

    def _radio_ts(self, sid):
        """区切りのファイルを順につないで、切れ目なく流し続ける"""
        s = self._radio_new(sid)
        n = os.urandom(6).hex()
        with self._radio_ss_lock:
            self._radio_ss[n] = s
        sent, lost = False, time.time()
        t0, first, slow, size = lost, 0.0, 0.0, 0
        # 渡し始めるまでに溜める量。短いほど早く鳴るが、途切れやすくなる
        try:
            need = float(self._conf().get("LIVE_LIST_SECONDS", "") or 4)
        except (Exception, SystemExit):
            need = 4
        need = min(max(int(need / 2 + 0.5), 1), 15)
        cur = d = inst = None
        try:
            self.connection.settimeout(60)   # 一時停止したままの相手を待ち続けない
            while not s["closed"]:
                now = s["last"] = time.time()
                # 受信が続いているかは info.json だけで見る(全局を調べるのは重い)
                try:
                    i = json.loads((d / "info.json").read_text(encoding="utf-8"))
                    live = (d.name, i.get("started")) == inst
                except (TypeError, AttributeError, OSError, ValueError):
                    live = False
                if not live:
                    x = self._radio_stream(sid)
                    if inst and not x:
                        # 録音のために止められたのかもしれない。すぐには取り直さない
                        s["retry"], inst, d = now, None, None
                        lost = now
                    if (not s["on"] or not x) and now - s["retry"] > 5:
                        s["retry"] = now
                        self._radio_open(s)
                        x = self._radio_stream(sid)
                    if x and x.get("ready"):
                        d = Path(self.live_dir) / self._radio_dir(x)
                        inst, cur = (d.name, x.get("started")), None
                    else:
                        if now - lost > 25:
                            break
                        time.sleep(0.4)
                        continue
                try:
                    segs = [int(q) for q in re.findall(
                        r"^seg(\d+)\.ts", (d / "index.m3u8").read_text(), re.M)]
                except OSError:
                    segs = []
                RangeHandler._live_seen[d.name] = now
                if cur is None:
                    if len(segs) < (1 if sent else need):
                        if now - lost > 25:
                            break
                        time.sleep(0.3)
                        continue
                    # 途中で受信が替わったときは、新しい受信の頭から続ける
                    cur = (segs[0] if sent
                           else segs[-(max(self.RADIO_BURST, need)
                                       if sid.startswith("rk-") else need):][0])
                todo = [q for q in segs if q >= cur]
                if not todo:
                    if now - lost > 25:      # 音が増えない
                        break
                    time.sleep(0.3)
                    continue
                for q in todo:
                    try:
                        body = (d / f"seg{q:05d}.ts").read_bytes()
                    except OSError:
                        break
                    if not sent:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp2t")
                        self.send_header("Cache-Control", "no-cache, no-store")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        sent, first = True, time.time()
                        self._radio_log(s, f"TS で開始 {len(todo) * 2}秒分、"
                                           f"待ち{first - t0:.1f}秒")
                    w = time.time()
                    self.wfile.write(body)
                    size += len(body)
                    slow = max(slow, time.time() - w)
                    cur, lost = q + 1, time.time()
        except OSError:
            pass            # 相手が再生をやめた
        finally:
            self.close_connection = True
            with self._radio_ss_lock:
                self._radio_ss.pop(n, None)
            if sent:
                self._radio_log(s, f"TS 終わり {time.time() - first:.0f}秒 "
                                   f"{size // 1024}KB 送る待ち最大{slow:.1f}秒")
        if not sent:
            self._radio_send(503)

    def _radio_stream(self, sid):
        """その局をいま受けている配信(録音中のものも使う)。無ければ None"""
        rk = sid.startswith("rk-")
        x = next((x for x in self._live_state()["stations"]
                  if x["sid"] == (sid[3:] if rk else sid)), {})
        x = (x.get("radiko") or {}).get("stream") if rk else x.get("stream")
        return x if x and (rk or "tuner" in x) else None

    @staticmethod
    def _radio_dir(x):
        """配信のフォルダ名(tuner0 / rk-<局ID>)"""
        return f"tuner{x['tuner']}" if "tuner" in x else x["key"]

    def _radio_free(self, x, sid):
        """局 sid(radiko は rk- 付き)の配信 x を止める。この機能で始めた受信だけ。
        録音と、画面で始めたもの・画面で聴いているものは止めない"""
        d = self._radio_dir(x)
        if (x.get("mode") == "listen" and RangeHandler._radio_own.get(d) == sid
                and time.time() - self._web_seen.get(d, 0) > 30):
            self._live_stop(x["tuner"] if "tuner" in x else d)

    def _radio_open(self, s):
        """受信を始める。同じ端末が前に聴いていた局は、ほかに聴く人がいなければ止める"""
        with self._radio_open_lock:
            if s["closed"]:
                return
            now = time.time()
            old = set()
            with self._radio_ss_lock:
                for o in self._radio_ss.values():
                    if (o is not s and o["ip"] == s["ip"] and o["on"]
                            and o["sid"] != s["sid"]
                            and not o["closed"] and not s["on"]):
                        o["closed"] = True
                        old.add(o["sid"])
                s["on"] = True
                keep = {o["sid"] for o in self._radio_ss.values()
                        if o["on"] and not o["closed"] and now - o["last"] < 30}
            for sid in old - keep:
                x = self._radio_stream(sid)
                if x:
                    self._radio_free(x, sid)
            if not self._radio_stream(s["sid"]):
                # 局を替えるとき、先に前の接続を切るアプリが多い(VLC など)。すると上の old に
                # 出てこないので、もう誰も聴いていない受信が残っていれば、ここで空ける
                # (残すと、片付くまでの数分、次の局が開けない)
                for x in self._live_streams():
                    sid = x.get("sid") if "tuner" in x else x["key"]
                    if sid not in keep:
                        self._radio_free(x, sid)
                sid = s["sid"]
                rk = sid.startswith("rk-")
                code, r = self._live_start(sid[3:] if rk else sid,
                                           "radiko" if rk else "")
                if code == 200:
                    RangeHandler._radio_own[self._radio_dir(r)] = sid

    _radio_own = {}     # 配信のフォルダ名 -> この機能で受信を始めた局

    def _radio_playlist(self, s):
        """音の一覧を返す。まだなら受信を始めて待つ。受信が途中で録音に替わっても、
        番号を通しにして続きとして渡す"""
        end = time.time() + 20
        while time.time() < end and not s["closed"]:
            x = self._radio_stream(s["sid"])
            if x:
                s["had"] = True
            elif s.pop("had", False):
                # 録音のために止められたのかもしれない。すぐには取り直さない
                s["retry"] = time.time()
            if (not s["on"] or not x) and time.time() - s["retry"] > 5:
                s["retry"] = time.time()
                self._radio_open(s)
                continue
            if x and x.get("ready"):
                d = self._radio_dir(x)
                try:
                    text = (Path(self.live_dir) / d / "index.m3u8").read_text()
                except OSError:
                    text = ""
                segs = re.findall(r"#EXTINF:([\d.]+),[^\n]*\n(seg\d+)\.ts", text)
                q = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
                # 始まってすぐ止まらないよう、最初は数個溜まるまで待つ
                if q and len(segs) >= (self.RADIO_FIRST if s["inst"] is None else 1):
                    if s["inst"] is None:
                        self._radio_log(s, f"HLS で開始 {len(segs) * 2}秒分")
                    s["last"] = time.time()
                    RangeHandler._live_seen[d] = s["last"]
                    return self._radio_rewrite(s, d, x, int(q.group(1)), segs)
            time.sleep(0.3)
        return None

    def _radio_rewrite(self, s, d, x, first, segs):
        inst = (d, x.get("started"))
        with self._radio_ss_lock:
            if s["inst"] != inst:
                if s["inst"] is not None:
                    # 前の受信の続きの番号にし、切れ目の印を入れる
                    s["off"] = s["max"] + 1 - first
                    s["gaps"].append(s["max"] + 1)
                s["inst"] = inst
            off, base = s["off"], first + s["off"]
            s["max"] = max(s["max"], base + len(segs) - 1)
            gaps = list(s["gaps"])
        n = self.path.split("?")[0].split("/")[-2]
        dur = max(int(float(t) + 0.999) for t, _ in segs)
        out = ["#EXTM3U", "#EXT-X-VERSION:6",
               f"#EXT-X-TARGETDURATION:{max(2, dur)}",
               f"#EXT-X-MEDIA-SEQUENCE:{base}"]
        if gaps:
            out.append("#EXT-X-DISCONTINUITY-SEQUENCE:"
                       f"{sum(g < base for g in gaps)}")
        for i, (t, f) in enumerate(segs):
            if base + i in gaps:
                out.append("#EXT-X-DISCONTINUITY")
            out += [f"#EXTINF:{t},", f"{d}_{int(x.get('started') or 0)}_{f}.ts"]
        return ("\n".join(out) + "\n").encode()

    def _conf(self):
        return load_conf(CONF_PATH)

    @staticmethod
    def _alive(pgid):
        try:
            os.killpg(int(pgid), 0)
            return True
        except (OSError, ValueError, TypeError):
            return False

    @staticmethod
    def _session_pids(sid):
        """セッション sid に属する、まだ動いているプロセスの番号"""
        out = []
        for p in Path("/proc").glob("[0-9]*/stat"):
            try:
                # 名前に空白や ) が入り得るので、最後の ) より後ろを読む
                f = p.read_text(errors="replace").rpartition(")")[2].split()
                if int(f[3]) == sid and f[0] not in ("Z", "X"):
                    out.append(int(p.parent.name))
            except (OSError, ValueError, IndexError):
                pass
        return out

    @staticmethod
    def _kill_session(sid):
        """「聴く」で始めた受信の残りを止める(最大2秒待ち、残れば強制終了)"""
        if sid <= 1 or sid == os.getsid(0):
            return
        for sig in (15, 9):
            pids = RangeHandler._session_pids(sid)
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            for _ in range(20):
                if not RangeHandler._session_pids(sid):
                    return
                time.sleep(0.1)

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
        # SDR は timeout が別のプロセスグループを作るので、killpg だけでは受信機が残る。
        # 「聴く」は start_new_session で始めるので、同じセッションに残ったものを止める。
        # 名前(airspy-fmradion@tunerN)で探すと、同じチューナーの録音まで止めてしまう
        self._kill_session(pgid)
        # その間に録音が始まっていたら、フォルダは録音のものなので消さない
        try:
            now_mode = json.loads((d / "info.json").read_text(
                encoding="utf-8")).get("mode")
        except Exception:
            now_mode = None
        if now_mode == "rec":
            return 200, {"ok": True}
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
        if self._radio_rel:
            self._serve_radio(self._radio_rel)
            return
        return super().do_HEAD()

    def do_GET(self):
        if not self._check_access():
            return
        if self._radio_rel:
            self._serve_radio(self._radio_rel)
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
        path = re.sub(r"/radio/[0-9a-f]{24}", "/radio/<鍵>", path)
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
