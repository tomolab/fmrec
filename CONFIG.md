# CONFIG — 設定リファレンス

| ファイル | 内容 | 書き換えたあと |
|---|---|---|
| [`fmrec.conf`](#fmrecconf) | 共通設定(全スクリプトが読む) | [反映のしかた](#変更を反映する) |
| [`stations.conf`](#stationsconf) | 受信する局 | 予約を更新する |
| [`keywords.txt`](#keywordstxt) | 録りたい番組のキーワード | 予約を更新する |
| [`manual.txt`](#manualtxt) | 1回だけの録音・取消(番組表と予約状況のボタンが書く) | 予約を更新する |

「予約を更新する」は `./schedule_programs.py` の実行です。キーワードタブの
「保存して予約を更新」「予約を更新」でも同じです。何もしなくても毎朝5時に反映されます。

---

## fmrec.conf

`fmrec.conf.example` をコピーして使います。書式は `KEY="value"`(シェル互換)で、1行に1つ。
`=` の前後に空白は入れません。行の後ろに ` # コメント` を書けます。

### 変更を反映する

| 変えた設定 | すること |
|---|---|
| 録音のしかた(`SDR_*` など) | 何もしない(次の録音から効く) |
| チューナー、`LEAD_SECONDS`、`EXTRA_MINUTES` など予約の中身 | `./schedule_programs.py --reset` |
| `PODCAST_BASE_URL`、フィードの設定 | `./make_podcast.py` |
| `PODCAST_PORT`、認証、秘匿パス、`LIVE_*` | `sudo systemctl restart fmrec-podcast.service`(ライブで聴いている人の再生は止まる) |

### 基本

| キー | 既定 | 説明 |
|---|---|---|
| `OUTPUT_DIR` | — | **必須**。録音と配信ファイルの保存先 |
| `AREA` | — | **必須**。radiko のエリアコード(東京=`JP13`)。`"auto"` で接続元から自動判定 |
| `KEYWORD_FILE` | (同じフォルダの keywords.txt) | キーワードファイルのパス |
| `GUIDE_DAYS` | `7` | 番組表を何日先まで取得して予約するか(1〜7)。番組の変更は毎日の更新で反映される |
| `RECORD_ONAIR` | `yes` | 放送中の番組が当たったとき、途中から録るか |
| `EXTRA_PATH` | — | ffmpeg などが `/usr/bin` 以外にあるとき、そのフォルダ。systemd や at からの実行では `~/bin` などが探されないため必要になる |

### チューナー

| キー | 既定 | 説明 |
|---|---|---|
| `TUNER_TYPES` | (すべて `shark`) | チューナーの種類を番号順に空白区切りで。`airspy`=Airspy、`shark`=radioSHARK2。例: `"airspy shark"` なら tuner0 が Airspy |
| `TUNER_PRIORITY` | (番号順) | 指定のない局に割り当てる順番。例: `"1 0"`。**設定すると `tuner=N` の専用機も、空いていれば他の局に使う**。専用局と重なる時間は避け、それでも足りなければ keywords.txt の上の行が優先 |
| `RADIO_DEVS` | `/dev/radio0` | radioSHARK2 のデバイス(空白区切り)。`TUNER_TYPES` の shark に前から順に対応 |
| `ALSA_DEVS` | — | radioSHARK2 の録音デバイス(`RADIO_DEVS` と同じ順)。例: `"hw:CARD=radioSHARK,DEV=0"`。名前は `arecord -l` で確認 |
| `RECORD_SCRIPT` | — | `shark_radio.sh` のフルパス。radioSHARK2 を使うときだけ必要 |

### Airspy(SDR)

`TUNER_TYPES` に `airspy` があるときに使います。調整のしかたは SDR.md。

| キー | 既定 | 説明 |
|---|---|---|
| `SDR_RECORD_SCRIPT` | — | **必須**。`sdr_radio.sh` のフルパス |
| `SDR_FMRADION` | `airspy-fmradion` | airspy-fmradion のパス(PATH にあれば省略可) |
| `SDR_DEVICE_TYPE` | `airspy` | 受信機の種類(`airspy` / `rtlsdr` / `airspyhf`)。動作を確認したのは airspy |
| `SDR_DEVICE_CONF` | — | 共通のゲイン。例: `"lgain=5,mgain=3,vgain=5"`。局ごとの値は stations.conf の `sdr=` |
| `SDR_SAMPLE_RATE` | `3000000` | 受信のサンプルレート。Airspy Mini は `3000000` を推奨(`6000000` は処理落ちで雑音になりやすい)。R2 は `10000000` |
| `SDR_MULTIPATH` | `288` | 反射波によるひずみを減らすフィルタの段数。`0` で無効。遠い局では逆効果 |
| `SDR_AUDIO_CODEC` | `aac` | `aac` か `flac`(劣化なし、ファイルは大きい。拡張子はどちらも `.m4a`) |
| `SDR_AAC_BITRATE` | `256k` | AAC の音質 |
| `SDR_FADEIN_SECONDS` | `0.3` | 録音冒頭のフェードイン(起動直後の「プチッ」対策)。`0` で無効 |
| `SDR_SERIALS` | — | Airspy を2台以上使うときのシリアル番号(空白区切り、airspy に前から順に対応)。1台なら不要 |
| `SDR_START_CHECK_SECONDS` | `20` | この秒数たっても音が出なければ中断し、USB リセットして1回だけ録り直す |
| `SDR_AUTO_USBRESET` | `yes` | 録音に失敗したとき USB リセットで復旧を試みる |
| `SDR_KILL_GRACE_SECONDS` | `3` | 終了しない airspy-fmradion を強制終了するまでの秒数。引き継ぎの `LEAD` より小さくする |
| `SDR_VERBOSE` | `no` | `yes` で airspy-fmradion の警告をログに残す(雑音の切り分け用) |
| `SDR_FMRADION_OPTS` | — | airspy-fmradion に渡す追加の引数(上級者向け) |

### 録音の時刻

| キー | 既定 | 説明 |
|---|---|---|
| `LEAD_SECONDS` | `60` | 番組の何秒前に録音の準備を始めるか |
| `PRE_ROLL_SECONDS` | `5` | 番組の何秒前から録るか |
| `EXTRA_MINUTES` | `1` | 番組の終わりから余分に録る分数 |
| `EXTRA_SECONDS` | (なし) | FM だけ秒で指定する(例 `30`)。書けば FM は `EXTRA_MINUTES` の代わりにこれを使う。radiko は `EXTRA_MINUTES` のまま |
| `RADIKO_DELAY_SECONDS` | `20` | radiko の配信の遅れを補う秒数。頭に前の番組が長く入るなら増やし、本編の頭が欠けるなら減らす(SETUP.md 6章) |
| `RADIKO_DENY_LIMIT` | `3` | 別々の番組で続けてこの回数、radiko が録れなかったら、radiko 録音を自動で休む(FM は続ける)。1日1回試し、録れれば戻る。`0` で使わない |
| `MERGE_BRIDGE_MAX_MINUTES` | `20` | FM で、同じ番組の間に挟まる別番組がこの分数以内なら1本に録る。前半が30分以上の番組だけが対象。`0` でしない |
| `SHORT_FAIL_RATIO` | `0.5` | 実際の長さが予定のこの割合より短ければ失敗とし、`failed/` に移す。手動で止めたものは対象外 |

**引き継ぎ**(続く番組を1台で録るとき)の秒数です。空いているチューナーがあれば起きません。

| キー | 既定 | 説明 |
|---|---|---|
| `HANDOFF_LEAD_SECONDS` | `5` | 前の番組を、定刻の何秒前に終えるか |
| `HANDOFF_START_SECONDS` | `0` | 次の番組を、定刻の何秒前から録るか |
| `SDR_HANDOFF_LEAD_SECONDS` / `SDR_HANDOFF_START_SECONDS` | (上と同じ) | Airspy 用 |
| `CROSS_HANDOFF_LEAD_SECONDS` / `CROSS_HANDOFF_START_SECONDS` | Airspy は `SDR_HANDOFF_*`、radioSHARK2 は `HANDOFF_*` と同じ | 別の局へ引き継ぐとき用 |

次の番組の頭が欠けるなら `START` を増やし、`LEAD` も同じだけ増やします。差がチューナーの
切り替えに使える時間です。

### radiko連携(任意。空なら電波録音のみで動作)

| キー | 説明 |
|---|---|
| `RADIKO_LIVE_SCRIPT` | 同梱 `radiko_live.sh` のパス(ライブ録音。外部ツール不要) |
| `RADIKO_TIMEFREE_SCRIPT` | 同梱 `radiko_timefree.sh` のパス(タイムフリー取得ラッパー) |
| `RADIKO_TF_SCRIPT` | 外部ツール `rec_radiko_ts.sh` のパス(タイムフリー本体) |
| `RADIKO_METHOD` | `live`=放送をリアルタイム録音(既定)/`timefree`=常に放送後に取得 |
| `RADIKO_RECORD` | `yes`(既定)/`no`=radiko では録らず、「radiko」で聴くボタンも出さない。番組表は radiko から取る。残っている radiko の予約は、始まる直前にやめる(取り直しは不要)。変えたら `./schedule_programs.py` を一度実行する |
| `RADIKO_GUIDE` | `yes`(既定)/`no`=radiko の番組表を取りに行かず、自前の時間割だけで予約する。`RADIKO_RECORD="no"` と合わせると radiko なしで動く |
| `DISK_WARN_GB` | 録音先の空きがこの値(GB)より少なくなったら、画面の上に知らせる。既定は `100`、`0`=知らせない。録音は自動では消さない |
| `RADIKO_MAIL` / `RADIKO_PASSWORD` | ラジコプレミアム(エリアフリー)を使う場合のみ |

役割の整理:

- **radiko_live.sh** — 同梱。放送前〜放送中の番組をリアルタイム録音。外部ツール不要。
- **radiko_timefree.sh** — 同梱。放送済み番組の取得と、ライブ失敗時の救済。
  外部ツール `rec_radiko_ts` と組み合わせて動く。
- **rec_radiko_ts.sh** — 外部ツール([uru2/rec_radiko_ts](https://github.com/uru2/rec_radiko_ts))。
  タイムフリー取得の本体。

`RADIKO_METHOD="live"`(既定)では、放送前〜放送中はライブ録音し、放送済み番組の取得や
ライブ失敗時のフォールバックにタイムフリーを使います。タイムフリーを有効にするには
`RADIKO_TIMEFREE_SCRIPT` と `RADIKO_TF_SCRIPT` の両方が必要です。

> **メモ**: 旧キー `RADIKO_RECORD_SCRIPT` は `RADIKO_TIMEFREE_SCRIPT` として後方互換で
> 読まれます。

### Podcast配信(任意。make_podcast.py / podcast_server.py で使用)

| キー | 既定 | 説明 |
|---|---|---|
| `PODCAST_BASE_URL` | — | 配信URLのベース。スマホからアクセスできるアドレスにする(**重要**、下記) |
| `PODCAST_PORT` | `8080` | 配信ポート(podcast_server.py が使用) |
| `PODCAST_AUTH_USER` / `PODCAST_AUTH_PASS` | (空) | Basic認証。ユーザー名を設定すると必須になる。インターネット公開時に |
| `PODCAST_URL_PREFIX` | (空) | 秘匿パス。設定すると `/<prefix>/` 配下だけ応答し他は404 |
| `PODCAST_LOGIN_DAYS` | `90` | 画面(index.html)へのログインを覚える日数。使っている間は延びる。`0` で覚えない |
| `PODCAST_TITLE` | `FM/radiko 録音` | フィードと、ブラウザのタブに出るタイトル |
| `PODCAST_APP_NAME` | `fmrec` | ホーム画面に追加したときのアイコンの名前と、画面の見出し |
| `PODCAST_SPLIT_BY_STATION` | `no` | 局ごとの個別フィード(feed_<局名>.xml)も生成するか |
| `PODCAST_DEDUP` | `yes` | FMとradikoの二重録音を統合フィードで1本にまとめるか |
| `PODCAST_KEYWORD_FEEDS` | `yes` | キーワード別フィード(feed_k_*.xml)を keywords.txt の全行について作るか。行に `nofeed` を書くとその行だけ作らない |
| `PODCAST_ICON_FONT` | (自動検出) | キーワード別フィードのアイコンを描く日本語フォント(.ttf/.otf/.ttc)。省略時は Noto Sans CJK などを探す |
| `PODCAST_IMAGE` | (自動) | カバー画像を1枚だけ指定するとき。ファイル名(OUTPUT_DIR の中)か URL |
| `PODCAST_AUTO_FEED` | `yes` | 録音完了時にフィードを自動更新するか |

**`PODCAST_BASE_URL` は最重要です。** 誤っているとスマホで再生できません。

- 家の中だけなら `http://<このマシンのIP>:8080`(`ip -4 addr` で確認)か
  `http://<マシン名>.local:8080`。IP はルーターの再起動で変わることがあります
- 外出先でも聴くなら Tailscale の名前にします(PODCAST.md)
- 変えたら `./make_podcast.py` を実行し、スマホで購読し直します

`PODCAST_DEDUP="yes"` のとき、統合フィード(feed.xml)では FM と radiko の重複を1本に
まとめます。ふだんは FM を使い、FM が途中で切れて radiko より短いときは radiko を使います。
FM の1本にまとめた録音が、分かれた radiko の録音の代わりになります。`feed_radiko.xml` には
radiko の録音がすべて残ります。

### ライブで聴く(任意。index.html の「放送中」タブ)

radiko で聴くとき(`radiko_play.sh`)も、`LIVE_DIR`・`LIVE_KEEP`・`LIVE_MAX_MINUTES`・`LIVE_IDLE_MINUTES` が効きます。
チューナーは使いません。

| キー | 既定 | 説明 |
|---|---|---|
| `LIVE_STREAM` | `yes` | 録音中の局を HLS でも流すか(追いかけて聴く)。録音には影響しない |
| `LIVE_DIR` | `/dev/shm/fmrec-live` | HLS の置き場所(メモリ上) |
| `LIVE_BITRATE` | `128k` | 配信の AAC ビットレート |
| `LIVE_KEEP` | `yes` | 「最初から聴く」や、つまみで戻って聴くための音を `LIVE_DIR` に残すか。録音中の局は録音の頭から、録音していない局は聴き始めから(直近3時間まで)。1局1時間で約70MB。空きが1GB未満なら残さない。録音が終わり、最後に聴いてから30分ほどで消える(録音していない局の分は、止めると消える) |
| `LIVE_TUNERS` | (全部) | 空いているチューナーで聴くときに使ってよいチューナー番号(空白区切り) |
| `LIVE_MAX_MINUTES` | `120` | 1回に聴ける最長時間(分)。`0` で上限なし(録音の前と、誰も聴いていないときには止まる) |
| `LIVE_MARGIN_SECONDS` | `60` | 次の予約の何秒前に止めるか |
| `LIVE_IDLE_MINUTES` | `3` | 誰も聴いていない状態がこの分数続いたら止める(0 で止めない) |
| `LIVE_LIST_SECONDS` | `4` | 局の一覧(M3U)から聴くとき、渡し始める前に溜める秒数。途切れるなら増やす(鳴り始めは遅くなる) |
| `LISTEN_ONLY_TUNERS` | (なし) | 録音に使わず「聴く」専用にするチューナー番号。stations.conf の `tuner=N` で明示した局だけは録る |

---

## stations.conf

1行1局。書式:

```
<radiko局ID> <周波数MHz|-> <局名> [モード] [tuner=N|prefer=N] [sdr=...]
```

例(tuner0 が radioSHARK2、tuner1 が Airspy の場合):

```
FMT       80.0  TOKYO-FM      both
JOAK-FM   82.5  NHK-FM        both    prefer=1  sdr=lgain=0,mgain=2,vgain=6
YFM       84.7  FMヨコハマ    both    tuner=1   sdr=lgain=2,mgain=8,vgain=12
RN1       -     ラジオNIKKEI1 radiko            # 短波局は周波数なし
```

| 項目 | 説明 |
|---|---|
| 局ID | radiko の局ID。`./make_stations.py JP13` で一覧が出る |
| 周波数 | その地域の FM の周波数(MHz)。FM で受信しない局は `-` |
| 局名 | ファイル名や Podcast に使う。日本語可、空白は不可。**変えると局別フィードの URL も変わる** |
| モード | 下の表。`-` の局は必ず `radiko` と書く |
| `tuner=` `prefer=` `sdr=` | チューナーの指定と受信の調整。モードと順不同 |

| モード | 録り方 |
|---|---|
| `both` | FM と radiko の両方(片方が失敗しても残る。おすすめ) |
| `fm` | FM だけ。**モードを省くとこれになる** |
| `radiko` | radiko だけ |

`fm` でも、チューナーが足りないときは radiko で代わりに録ることがあります。
行末に ` # コメント` を書けます。

### チューナーの指定

| 指定 | 意味 |
|---|---|
| なし | 空いているチューナーに自動で割り当てる |
| `prefer=N` | できれば N で録る。埋まっていれば他のチューナー |
| `tuner=N` | 必ず N で録る。N は他の局に使わず、空けておく(`TUNER_PRIORITY` を設定した場合を除く) |

`tuner=` / `prefer=` を書いた局は、続く番組でも空いた別のチューナーに分散させず、同じ
チューナーで引き継ぎます。音質がそろう代わりに、前の番組の終わりが数秒欠けます。

`sdr=` は、その局を Airspy で録るときのゲインなどです。`SDR_DEVICE_CONF` より優先されます。
`multipath=0`、`mono`、`filter=narrow` も書けます(SDR.md)。

### 雛形の入手(2通り)

**方法1: 全国カタログから選ぶ** — `stations.conf.example` に全国のradiko参加FM局・
ワイドFM局(98局、親局周波数)がエリア別に列挙されています。コピーして、自分の
エリアの局の行頭 `#` を外すだけで使えます。

**方法2: 自動生成** — radiko APIの実局リストから生成します(局IDが確実)。

```bash
./make_stations.py JP13 > stations.conf
```

radikoの局リストと内蔵の周波数テーブル(関東/関西/中京/福岡/北海道の親局)から
雛形を作ります。周波数が分からない局は `??.?` で出力されるので、手動で調べて埋めるか、
その局を `radiko` モードにしてください。

---

## keywords.txt

1行1キーワード。番組名・出演者(pfm)・番組説明(desc)のいずれかに部分一致
すると予約されます。画面の「キーワード」タブからも編集できます(USAGE.md 1章)。

```
JUNK
山下達郎
オールナイトニッポン
きょうのニュース @JOAK-FM
深夜便 @JOAK,JOAK-FM
# この行はコメント
```

- ゆるいキーワード(「ニュース」等)は多数マッチするので注意。
- 一時的に無効化したいキーワードは行頭に `#`(例: `#JUNK`)。画面では「休止中」と出て、
  「再開する」で戻せます。`# メモ` のように空白を入れた行は、ただのメモです。
- **行の後ろに `# 説明` は書けません**。説明も探す言葉になり、当たらなくなります。メモは別の行に。
- **上の行ほど優先**。チューナーが足りず番組が衝突したとき、上の行のキーワードに
  マッチした番組が先にチューナーを確保し、下の行の番組は radiko 振替か見送りに
  なります。絶対に録りたい番組ほど上に書いてください(番組が複数のキーワードに
  マッチする場合は最も上の行の優先度)。

### @局指定(サイマル放送対策)

行末に `@局ID` を付けると、そのキーワードは**指定した局の番組だけ**にマッチします。
複数局はカンマ区切り(`@JOAK,JOAK-FM`)。局IDの代わりに局名(stations.confの局名)
でも指定できます。

主な用途はNHKのサイマル放送対策です。「きょうのニュース」のようなキーワードは
ラジオ第1(JOAK)とNHK-FM(JOAK-FM)の両方にヒットして同じ内容を二重に録って
しまうため、`@JOAK-FM` を付けて片方に絞ります。@指定の無いキーワードは
従来通り全局が対象です。

### NOT指定(除外)

2種類の除外が書けます。

**行内NOT(`-語`)** — そのキーワードのマッチから、`-語` を含む番組を除外します。
`@局指定` と併用可能で、順不同です。

```
# オールナイトニッポンは録るが、MUSIC10 と GOLD は除く
オールナイトニッポン -MUSIC10 -GOLD
きょうのニュース @JOAK-FM -気象情報
```

**グローバルNOT(`!語`)** — 行頭 `!` で始まる行は、**すべてのキーワード**の
マッチ結果から `語` を含む番組を除外します。「何にヒットしても絶対に録らない」
条件の一元管理に使います。

```
!放送休止
!番組情報
```

マッチ・除外とも、番組名・出演者(pfm)・番組説明(desc)への部分一致で
判定されます。番組紹介文(desc)にたまたま除外語が含まれる番組も除外される
点に注意してください(除外語はタイトルに特徴的な語を選ぶのが安全です)。番組名だけで
判定したいときは、下の `in=title` を付けます。

### once(1日1回)

再放送のある番組(NHKの語学番組など、朝と深夜に同じ回が2度放送される)は、
行に `once` を付けると**同じ放送日に同じタイトルが複数回あっても最初の1回だけ**
予約します。放送日はradikoの番組表と同じ5時起点なので、深夜0時台の再放送も
「同じ日の2回目」として正しく除外されます。

```
基礎英語 once @JOAK-FM
```

`@局指定` `-除外` と併用できます(順不同)。

### time=(時間帯指定)

番組の**開始時刻**が指定した時間帯に入るものだけマッチします。再放送のうち
特定の時間帯だけ録りたいときや、同名で内容の違う朝版・夜版を分けたいときに。

```
# 朝6時台の放送だけ
基礎英語 time=06:00-07:00
# 24時を超える書き方もできる(0:00-1:00 と同じ)
ラジオ深夜便 time=24:00-25:00
# 日付をまたいでもよい
ニュース time=23:00-01:00
# 複数の時間帯はカンマで区切る
番組名 time=06:00-07:00,18:00-19:00
```

`once` `@局指定` `-除外` と併用できます(順不同)。

### in=(探すところを選ぶ)

キーワードを探す欄を、行ごとに選べます。書かなければ、これまでどおり3つとも見ます。

| 名前 | 欄 |
|---|---|
| `title` | 番組名 |
| `cast` | 出演者 |
| `desc` | 番組説明 |

```
# 番組説明に名前が出るだけの番組は録らない
武田砂鉄 in=title,cast
# 深夜1時の本編だけ
オールナイトニッポン @LFR time=01:00-01:30 in=title
```

- 同じ行の `-語` も、選んだ欄だけを見ます。番組説明にたまたま除外語があっても外れません。
- `!語`(全キーワード共通の除外)は、いつも3つの欄を見ます。
- キーワード別の Podcast に入る録音も、同じ決まりで選びます。
- 知らない名前を書くと、警告を出してその指定を無視します(3つとも見ます)。

### nofeed(Podcast を作らない)

行に `nofeed` を書くと、その行のキーワード別フィード(`feed_k_<キーワード>.xml`)を
作りません。予約には影響しません。

```
JUNK nofeed
```

> キーワードの先頭に `-` や `@` が付く番組名は、指定と解釈されるため書けません。

---

## manual.txt

番組表の「録音」「取消」と、予約状況の「取消」ボタンが書き込む、1回ごとの指定です。手で書いても効きます。

```
ADD  FMT_20261215170000     # キーワードに関係なく、この回を録る
SKIP LFR_20261222043000     # キーワードに当たっても、この回は録らない
```

書式は `ADD|SKIP <局ID>_<開始時刻 YYYYMMDDHHMMSS>`。`ADD` の番組は、キーワードで予約した
番組より優先してチューナーを使います。放送日が過ぎた行は自動で消えます。
