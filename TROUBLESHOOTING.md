# TROUBLESHOOTING — よくある問題と対処

実際に遭遇した問題を中心にまとめています。

---

## Podcast関連

### スマホで再生できない / エラーが出る

最も多い原因は **PODCAST_BASE_URL の設定ミス**です。フィードに書かれた音源URLが
スマホからアクセスできないと、アプリは「再生できませんでした」になります。

確認:

```bash
grep PODCAST_BASE_URL ~/fmrec/fmrec.conf
ip -4 addr show | grep inet | grep -v 127.0.0.1   # 実際のIP
```

この2つが食い違っていたら原因です。対処:

1. `fmrec.conf` の `PODCAST_BASE_URL` を実際のIP(`http://192.168.x.x:8080`)にする
2. フィードを再生成: `./make_podcast.py`
3. スマホで一度**購読を解除して、正しいURLで購読し直す**

チェックリスト:

- `<マシン名>.local` のような mDNS名は iOS から使えます
  (検証済み)。Tailscaleの名前でも可。切り分け中はまずIPアドレスで確実に。
- IPアドレスの**打ち間違い**に注意(実際にあった)。
- IPはルーター再起動で**変わる**ことがある。変わったら直して再生成。

切り分けのコツ: 問題のm4aをPCにコピーしてローカルのVLC等で開く。ローカルで再生
できるなら配信側(URL/サーバー)の問題、ローカルでも駄目ならファイル側の問題。

### 再生の頭出しが遅い

Python 3.8 の `python -m http.server` は **HTTP Range に対応していない**ため、
毎回ファイル全体を先頭から送り、頭出しが遅くなります。同梱の **podcast_server.py**
(Range対応・マルチスレッド)を使ってください。

```bash
./podcast_server.py
# Range対応の確認(206 と出ればOK)
curl -s -o /dev/null -w "%{http_code}\n" -r 0-999 "http://localhost:8080/feed.xml"
```

### エピソードの並び順が変わらない

まず feed.xml 自体の並びを確認します。

```bash
grep -oP '<title>[^<]+</title>' <OUTPUT_DIR>/feed.xml | head
```

feed.xml が放送日時の新しい順に並んでいれば、原因は**スマホアプリ側の並び順設定**です。
アプリで「新しい順」に設定してください。

- **iOS純正Podcast** はキャッシュが頑固で、フィードを変えても古い表示が残ることが
  あります。番組ページを下に引っ張って更新、それでも駄目なら**削除して再購読**。
- 番組ページの並べ替え設定を「新しいものから順に」にする。

### macのゴミファイルがPodcastに出る

macでファイルを扱うと `._ファイル名` や `.DS_Store` が作られることがあります。
make_podcast.py はこれらを除外しますが、フォルダ自体を掃除するには:

```bash
find <OUTPUT_DIR> -name "._*" -delete
find <OUTPUT_DIR> -name ".DS_Store" -delete
```

### 同じ番組がPodcastに重複して出る

`PODCAST_DEDUP="yes"`(既定)なら、統合フィード(feed.xml)ではFMとradikoの重複は
排除されます。もし重複するなら:

- `PODCAST_DEDUP` が `no` になっていないか確認。
- FM/radiko別フィード(feed_fm / feed_radiko)には意図的に両方残ります。統合フィード
  (feed.xml)を購読しているか確認。

### 配信サーバーが起動しない(Address already in use)

ポートが既に使われています。古いサーバーを止めてから起動します。

```bash
sudo ss -tlnp | grep :8080          # 何が使っているか確認
sudo systemctl stop fmrec-podcast.service   # systemdで動いている場合
pkill -f podcast_server.py          # 手動起動が残っている場合
pkill -f "http.server"              # 旧サーバーが残っている場合
```

手動の `&` 起動とsystemdが二重になっていないか注意。恒久運用はsystemdに任せます。

---

## 録音関連

### 録音されない / 予約が実行されない

- `atd` が動いているか: `systemctl status atd`。動いていなければ
  `sudo systemctl enable --now atd`。
- 予約されているか: `atq`。空なら `schedule_programs.py` がマッチを見つけていない
  (キーワードを確認)。
- 時刻が合っているか: `timedatectl`。特にラズパイはNTP同期を確認。
- cron/systemd経由で `ffmpeg: command not found`(rc=127)になる場合、PATHの問題。
  `fmrec.conf` の `EXTRA_PATH` にffmpegのあるディレクトリを設定。

### radikoライブ録音が無音になる

radikoの新仕様では各AACセグメントの先頭にID3タグが付いており、単純に連結すると
デコーダが `Number of bands (59) exceeds limit` 等で無音化します。同梱の
`radiko_live.sh` はID3タグを除去する処理(`strip_id3`)を持っているので、これを
使っていれば問題ありません。デバッグには `radiko_debug.sh` / `radiko_seg_debug.sh`。

### 画面や Podcast に「FM が録れていない」と出る

予約の終わりから5分たつと、FM の録音ファイルがあるか、長さが足りているかを調べます。
radiko でも録っている番組は、FM が録れていなくても Podcast に並ぶので、気づけるようにするためです。

- 画面の上の枠: この7日で FM が録れなかった番組と、radiko で録れているか。
  受信機の空きがなく、radiko だけで録る予定の番組も出ます。「確認した」で閉じます。
- 「再生」タブ: その回に赤い札「⚠ FM録れず」「⚠ FM途中まで」が付きます。
- Podcast: その回の題名の頭に「【FM録れず】」「【FM途中まで】」が付き、説明の1行目にも出ます。

記録を見る: `./fm_watch.py`。原因は「予約状況」タブと、保存先の `record_error.log` で調べます。

### 画面に「radiko 録音は停止中、FM のみ」と出る

別々の番組で3回続けて、radiko から応答があるのに録れなかったときに出ます
(回数は `RADIKO_DENY_LIMIT`)。停止中は radiko につながず、FM だけで録ります。
番組表は今までどおり取ります。予約は消えません。

- 毎朝の予約の更新のときに1回だけ試し、録れるようになっていれば自動で戻ります。
- 理由を見る: `./radiko_guard.py status` と、保存先の `record_error.log`。
- すぐに試す: `./radiko_live.sh --probe <局ID>; echo $?`(`0` ならつながった。録音はしない)
- 手で戻す: `./radiko_guard.py ok`
- FM で受信しない局や、受信機の空きが無い番組は、停止中は録れません。画面に一覧が出ます。

録音の途中で接続が切れたときは、2秒から5分まで間隔を延ばしながらやり直します。
6回続けて断られたら、その番組の radiko 録音をやめ、そこまでに録れた分を残します。

### 停止した番組が再録音されてしまう / されない

- `stop_recording.sh` で止めた番組は台帳から削除され、次回 `schedule_programs.py`
  実行時に**まだ放送時間内なら再録音されます**(これは仕様)。
- 録り直したくない場合は、先に番組表で「取消」にするか、`keywords.txt` から
  該当キーワードを消してから止める。

### 未来の予約が消えてしまった(過去の不具合)

`stop_recording.sh all` で、録音中でない未来の予約まで削除される不具合が過去に
ありましたが、修正済みです(録音中=`開始≤現在<終了`のもののみ削除)。最新版の
`schedule_lib.py` を使ってください。もし未来の予約が消えても、`schedule_programs.py`
を再実行すれば番組表から予約し直されます。

### FMとradikoで同じ番組の分かれ方が違う

これは**仕様**です。FMは連続番組を1本に連結、radikoは番組表どおり分割で取得します。
Podcastの統合フィードではFM1本にまとまります(feed_radikoには分割版が残ります)。

### 連続番組がうまく連結されない / 別番組が連結される

連結は「同じ局・番組名の幹が一致・時間が隣接」で判定します。番組表の番組名から
分割マーカー(回数・PART・Hour・丸数字・時刻など)を除いた「幹」で同一判定するので、
珍しい分割表記だと連結されないことがあります。その番組名を控えて、
`schedule_programs.py` の `program_stem()` にパターンを追加します
(開発者向け)。

### 思っていない番組が予約される

`tuner_status.py` か「予約状況」タブで、予約の下に出る理由(どのキーワードが、番組名・
出演者・番組説明のどれに当たったか)を見ます。番組説明に語が含まれていただけなら、
`@局ID` や `-語` で絞るか、番組表の「取消」でその回だけ外します。

### 予約を消したのに「予約済み」のまま / 予約し直されない

`atrm` で at のジョブだけを消すと、予約台帳に残るためこうなります。
`./schedule_programs.py --retry "番組名"` で予約し直せます。予約をやめたいときは、
番組表の「取消」かキーワードの削除で行ってください。

### 放送中の番組を「録音」したのに始まらない

at が予約の合図を見落とすことがあります。`schedule_programs.py` は自動で確かめて促しますが、
「警告: 始まっていない予約があります」と出たら、空の予約を1つ入れると動き出します:

```bash
echo true | at now
./tuner_status.py
```

### `.recording.m4a` のままのファイルが残っている

録音中でなければ、仕上げの前に止まったものです(録音中にスクリプトを上書きした、電源が
切れたなど)。音は途中まで入っているので、次のようにすれば聴けるファイルになります。
元のファイルは、再生を確かめてから消してください。

```bash
./tuner_status.py        # 録音中でないことを確かめる
ffmpeg -i "番組.recording.m4a" -c copy -movflags +faststart "番組.m4a"
```

### タイムフリー取得ができない番組がある

radikoには権利上の理由でタイムフリー配信されない番組があります(番組表の
`ts_out_ng=1`)。**NHKの語学番組(基礎英語など)がその例**で、タイムフリーで
取得するとその時間帯はフィラー音楽に差し替えられたファイルになります。schedule_programs.py はこれを検出して「スキップ: タイムフリー
対象外」と表示し、取得を予約しません。そうした番組はライブ録音(放送と同時)
なら可能なので、予約時点で放送前であればライブで録れます。放送後に気づいた
場合は録る手段がありません(FM電波の局なら次回からFM録音で)。

### 録音ファイルが短いのに「録音完了」になっている

旧版では「5秒未満」だけを失敗としていたため、途中でストリームが止まった数分の
ファイルが成功扱いになっていました(Airspy ハングの初回がこの形になりがち)。
現在は正常終了したのに実測が予定時間の `SHORT_FAIL_RATIO`(既定 0.5)未満なら
**録音失敗**として扱い、ファイルは削除せず `OUTPUT_DIR/failed/` に退避、
SDR なら USB リセットも試みます。`stop_recording.sh` による手動停止は
対象外(そのまま「途中終了」として残ります)。

既に `録音完了` になってしまった短いファイルは、手で `failed/` に移すか削除して
ください。統合フィード(feed.xml)では radiko 側が 15% 以上長ければそちらを
採用するので、radiko バックアップがあれば Podcast 上は影響しません。

### SDR の録音が連続して失敗する(長さ0秒)

`tuner_status.py` の先頭に `!!! 直近24時間に録音失敗 N件 !!!` と出て、
sdr_radio.log に `録音失敗 [tuner0/SDR] rc=0 長さ=0秒` が並ぶ場合、Airspy が
ハングしています(開けるがストリームが来ない)。sdr_radio.sh は失敗時に
自動で USB リセットを試みますが、それでも直らなければ物理的に抜き差し
してください。復旧の確認:

```bash
airspy_info
timeout 10 airspy-fmradion -t airspy -q -c freq=82500000,srate=3000000 -W /tmp/t.wav \
  && ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1 /tmp/t.wav
```

`duration=10` 前後なら復旧です。

---

## チューナー関連

### どのチューナーがどのデバイスか分からない

```bash
./check_tuners.sh 80.0 81.3     # 別々の局を録って聴き比べる(録音中は実行できない)
ls /dev/radio*
arecord -l
```

`ALSA_DEVS` はカード名(`hw:CARD=...`)で指定するため、USBの認識順が変わっても
正しいチューナーが選ばれます。

### チューナーが足りず録音できない番組がある

同じ時間に重なる番組がチューナーの台数より多いと、FM では録りきれません。keywords.txt の
上の行の番組が優先され、残りは radiko で録ります(radiko が設定されている場合)。大事な
番組ほど上の行に書いてください。局のモードを `both` にしておくと、radiko でも必ず録ります。

---

## 画面・ライブ関連

### 番組表やキーワードのタブが使えない

Basic 認証(`PODCAST_AUTH_USER` / `PODCAST_AUTH_PASS`)を設定しているときだけ使えます。
設定したら `sudo systemctl restart fmrec-podcast.service` で再起動します。

### 番組表が古い・空になっている

番組表は予約の更新のときに新しくなります。`./schedule_programs.py` を実行してください。

### 「聴く」が始まらない・途中で止まる

- 空いているチューナーが無いと、録音していない局は聴けません。予約状況で確かめます
- 予約の時刻が近づくと、録音のために止まります(正常です)
- `LIVE_MAX_MINUTES`(既定120分)を過ぎると止まります。`0` で上限なし
- パソコンの Chrome などは、再生用の部品を cdn.jsdelivr.net から読み込みます。つながらない
  環境では再生できません

### 前に聴いていた局が止まらない

「放送中」タブを開き、その局の「止める」を押します。押し忘れても、聴いている人がいなければ
数分で自動で止まります(`LIVE_IDLE_MINUTES`)。

### radiko で聴けない

- 配信サーバーを新しくしたあとは、再起動が要ります(`sudo systemctl restart fmrec-podcast.service`)
- 録音と同じく、自分のエリアの局だけです。radiko の録音ができているか確かめます
- 失敗の理由は `OUTPUT_DIR/record_error.log` に「radikoで聴く失敗」として残ります

### 「最初から聴く」が出ない

FM で録音中の番組だけが対象です。`LIVE_KEEP` か `LIVE_STREAM` が `no` のとき、または
`LIVE_DIR` の空きが1GB未満のときも出ません。つまみで戻れないときも同じ原因です。

### 「再生」タブに録音が出ない・再生できない

- 録音が終わって、フィードに載ってから出ます。すぐ出したいときは `./make_podcast.py` を
  実行し、「更新」を押します
- 上の欄で別のフィードを選んだままになっていないか、検索の文字が残っていないか確かめます
- 番組別やキーワード別の新しいフィードは、ページを再読み込みすると選べるようになります
- 「再生できません」と出るときは、録音のファイルが消されています。`./make_podcast.py` で
  一覧から消えます

### 番組表の局のボタンにロゴが出ない

`OUTPUT_DIR` に `stationlogo_<局名>.png` があるか確かめます。局名は stations.conf の3列目です。局名を変えたときや、
局を足したときは `./fetch_logos.py --station-only` と `./make_podcast.py` を実行し、ページを再読み込みします。

### ホーム画面のアイコンに絵が出ない

`OUTPUT_DIR` に `podcast.png` があるか確かめ、無ければ `./make_icons.py "<OUTPUT_DIR>"` と
`./make_podcast.py` を実行します。そのあと、ホーム画面のアイコンを消して追加し直します。

---

## 時刻・システム関連

### ラズパイで予約時刻がずれる

RTCが無いため、起動直後は時刻が不正確なことがあります。NTP同期を確認:

```bash
timedatectl
# 「System clock synchronized: yes」「NTP service: active」を確認
```

### systemdで動かない

- ユニット内の `User=` とパスが自分の環境と合っているか。
- `ExecStart` のスクリプトに実行権限があるか(`chmod +x`)。
- `journalctl -u <ユニット名>` でログを確認。
- 詳細は systemd/INSTALL.md。

---

## それでも解決しない場合

- 各Pythonスクリプトは `python3 -c "import ast; ast.parse(open('X.py').read())"` で
  構文を確認できます。
- 各シェルスクリプトは `bash -n X.sh` で構文確認できます。
- 録音の手動テスト、フィードの手動生成で問題を切り分けてください(USAGE.md / SETUP.md)。
