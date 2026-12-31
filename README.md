<img align="right" src="podcast.png" width="110" alt="fmrec のロゴ">

# fmrec — FM/radiko 番組表検索・自動録音 & Podcast配信システム

radikoの番組表を毎日取得してキーワード検索し、マッチした番組を自動録音します。
録音は **FM電波** と **radiko(ライブ/タイムフリー)** の両方に対応。FM電波の受信機は
**Airspy Mini(SDR、高音質)** と **radioSHARK2(USBチューナー)** が使え、併用もできます。
録音したファイルは **Podcast** として配信でき、スマホのポッドキャストアプリで聴けます。

Linux(Ubuntu / Raspberry Pi)向け。個人利用を目的とした自作ツールです。

---

<img align="top" src="images/guide.png" width="250" alt="番組表から予約"> <img align="top" src="images/live.png" width="250" alt="ライブで聴く"> <img align="top" src="images/play.png" width="250" alt="録音を選んで再生">

<img align="top" src="images/keywords.png" width="250" alt="録りたい番組のキーワード"> <img align="top" src="images/keyword-edit.png" width="250" alt="キーワードに条件を付ける"> <img align="top" src="images/status.png" width="250" alt="録音と予約の状況">

上: 番組表からの予約、放送中の番組、録音の再生。下: キーワード、その条件、録音と予約の状況
(画面は架空の局と番組を入れた見本)

## 主な機能

- **番組表検索と自動予約** — キーワードにマッチする番組を`at`で自動予約
- **キーワードごとの条件** — 局、始まる時刻、除く言葉、1日1回だけ、探すところ(番組名・出演者・
  番組説明)を組み合わせられる。画面ではボタンで選び、消さずに休止もできる
- **2系統の録音** — FM電波録音(Airspy Mini / radioSHARK2)と、radikoによる録音
  (電波が届かない局や二重化のバックアップに)
- **SDRによる高音質FM録音** — Airspy Mini + airspy-fmradion でステレオ・高音質に録音。
  局ごとにゲイン・マルチパスフィルタ・モノラル化を設定でき、強電界/弱電界の局を
  1台で録り分けられる。ハング時はUSBリセットで自動復旧を試みる
- **radikoハイブリッド録音** — 放送前〜放送中はライブ録音、放送済みはタイムフリー取得に
  自動で切り替え
- **複数チューナー自動割り当て** — Airspy と radioSHARK2 を組み合わせ、時間が重なる
  番組を自動で振り分け。局ごとの専用/優先チューナー指定、keywords.txt の行順による
  優先度、連続番組の空きチューナーへの分散に対応
- **連続番組の切れ目なし録音** — 前後に番組が続く場合は前番組を数秒早く終えて次番組を
  定刻に開始し、受信機の受け渡しで頭や尻が欠けないようにする
- **FM連続番組の自動連結** — 「(1)(2)(3)」のように時間帯で分割された番組を、電波録音では
  1本の連続録音にまとめる(radikoは番組表どおり分割で取得)
- **録音の停止と再録音** — 手動で停止でき、停止した番組は次回実行で録り直せる
- **番組情報の埋め込み** — 番組内容・出演者をファイルのメタデータに記録し、Podcastの
  説明欄に表示
- **Podcast配信** — RSSフィードを自動生成し、Range対応の軽量サーバーで配信。
  番組ごと・キーワード(出演者名など)ごとのフィードを自動作成し、
  FM/radikoの重複を排除して放送日時の新しい順に並べる。Tailscale Funnel + Basic認証で、音声を外部サーバーに置かずに外出先から聴ける
- **ライブで聴く** — 空いているチューナーで放送中の FM をブラウザで聴ける。録音中の番組は
  最初からも聴ける。予約の時刻が来ると録音が優先される。チューナーが空いていないときや
  FM の無い局は radiko で聴ける
- **ほかのアプリで聴く** — VLC や Apple TV の IPTV アプリに URL を1つ登録すると、FM と radiko の
  局の一覧・番組表・局のアイコンが出て、選ぶだけで放送中の音を聴ける(家の中と自分の Tailscale の端末だけ)
- **時間割で録る** — 曜日・時間帯・局を決めて録れる。番組表が取れない日も録る
- **録音を画面で聴く** — 録音済みの番組をフィード(番組・キーワード・局ごと)や検索で選び、
  ブラウザで再生できる。次は続きから鳴る
- **ブラウザから操作** — 配信ページ(index.html)の番組表から1回だけ・毎週の録音予約や
  取り消し、録音の停止、キーワードの編集、フィードの再生成ができる。予約状況の画面には、録音中の
  番組、受信機の空き、日ごとの予約、予約された理由(どのキーワードに当たったか)、録音の失敗が
  出て、その場で取消もできる。スマホのホーム画面に追加すると、アプリのように使える

---

## 全体の流れ

```mermaid
flowchart LR
    subgraph X["① 予約する"]
        direction TB
        A1["番組表を取得<br>radiko から7日分"] --> A2["録る番組を選ぶ<br>キーワード・時間割"]
        A2 --> A3["受信機を割り当てる<br>stations.conf"]
        A3 --> A4["予約を入れる<br>schedule_programs.py"]
        A4 --> A5["時刻に録音を起動<br>at"]
    end
    subgraph Y["② 録音して配信する"]
        direction TB
        B1["FM と radiko を録音<br>録音スクリプト"] --> B2["録音ファイル<br>m4a と番組画像"]
        B2 --> B3["フィードを作る<br>make_podcast.py"]
        B3 --> B4["配信する<br>podcast_server.py"]
        B4 --> B5["聴く<br>Podcast アプリ / ブラウザ"]
    end
    subgraph Z["③ ライブで聴く"]
        direction TB
        C1["局を選ぶ<br>画面 / 局の一覧(M3U)"] --> C2["放送の音を受け取る<br>録音中 / 空き受信機 / radiko"]
        C2 --> C3["ライブ音声を作る<br>メモリ上"]
        C3 --> C4["配信する<br>podcast_server.py"]
        C4 --> C5["聴く<br>ブラウザ / VLC・Apple TV"]
    end
    X --> Y
    Y ~~~ Z
```

①で予約した時刻になると②が始まります。③は聴きたいときにいつでも使えます。

- **① 予約** — 毎朝5時に番組表を取得し、キーワードに当たる番組と、時間割(曜日・時間帯・局)で
  決めた枠を予約します。画面で「録音」「毎週」「取消」や、キーワードの「保存して予約を更新」を
  押したときは、すぐに予約を更新します。
- **② 録音と配信** — FM は `sdr_radio.sh`(Airspy)か `shark_radio.sh`(radioSHARK2)、radiko は
  `radiko_live.sh`(放送中)か `radiko_timefree.sh`(放送後のタイムフリー)で録ります。
  `both` の局は FM と radiko の両方で録ります。録音が終わるとフィードが更新され、FM と
  radiko の重複は1本にまとまります。
- **③ ライブ** — 録音中の局は録音の音を分けて、録音していない局は空いているチューナーで
  受信して流します。予約の時刻が来ると録音を優先します。radiko で聴くときは受信機を使いません。
  VLC や Apple TV のアプリでは、局の一覧(M3U)と番組表(XMLTV)の URL を登録して聴きます。

---

## ドキュメント

初めての方は以下の順に読むのがおすすめです。

| ドキュメント | 内容 |
|---|---|
| **SETUP.md** | インストールマニュアル(ゼロから配信開始まで、Airspy含む) |
| **USAGE.md** | 日々の使い方(予約・番組表・ライブ・停止・録り直し・再生・Podcast) |
| **CONFIG.md** | 設定ファイルの全項目と、変更の反映のしかた |
| **PODCAST.md** | Podcast配信とスマホでの視聴、外出先からの視聴(Tailscale)、URL の使い分け |
| **TROUBLESHOOTING.md** | よくある問題と対処 |
| systemd/INSTALL.md | systemdでの常駐化・自動実行の設定 |
| **SDR.md** | Airspy Mini による高音質FM録音のセットアップ |

---

## 必要な環境

- Linux(Ubuntu 20.04.6 LTS / Python 3.8 で動作確認。22.04 以降や Raspberry Pi OS も想定)
- Python 3.8 以上
- FM受信機(電波録音を使う場合): Airspy Mini(SDR、高音質)または radioSHARK2 USBチューナー。併用も可
- 以下のコマンド: `at`, `ffmpeg`, `curl`(Airspy では `mbuffer` も推奨)
- Airspy を使う場合: [airspy-fmradion](https://github.com/jj1bdx/airspy-fmradion)(`install_sdr.sh` でビルド)
- radioSHARK2 を使う場合: `arecord`(alsa-utils), `radio`(radioSHARK制御)
- radikoタイムフリー取得を使う場合: [rec_radiko_ts](https://github.com/uru2/rec_radiko_ts)

詳しくは SETUP.md を参照してください。

---

## インストール

```bash
git clone https://github.com/tomolab/fmrec.git
cd fmrec
./install.sh              # パッケージ導入・設定ファイルの雛形作成・(任意)systemd常駐化
./install_sdr.sh          # Airspy(SDR)を使う場合のみ: ツールチェーン構築
```

`install.sh` は対話的に進みます(`--yes` で全部承認、`--systemd` で常駐化まで)。
終わったら設定を編集します:

```bash
nano fmrec.conf        # OUTPUT_DIR(録音先)、チューナー、PODCAST_BASE_URL
nano stations.conf     # 受信する局(自分のエリアの行の # を外す)
nano keywords.txt      # 録りたい番組名

./schedule_programs.py # 予約が並べば OK
./tuner_status.py      # 状況表示
```

手動で進めたい場合や詳細は SETUP.md を参照してください。

---

## ファイル構成

### 実行スクリプト

| ファイル | 役割 |
|---|---|
| `install.sh` | セットアップ(パッケージ・設定雛形・systemd) |
| `install_sdr.sh` | Airspy(SDR)のツールチェーン構築 |
| `schedule_programs.py` | 番組表検索と録音予約(中核) |
| `shark_radio.sh` | FM電波録音(radioSHARK2) |
| `live_lib.sh` | 「ライブで聴く」の共通処理(sdr_radio.sh / shark_radio.sh から読み込む) |
| `radiko_live.sh` | radikoライブ録音 |
| `radiko_play.sh` | radiko の放送を「放送中」タブで聴く(録音はしない。配信サーバーが起動する) |
| `radiko_timefree.sh` | radikoタイムフリー取得(rec_radiko_ts を呼ぶ) |
| `radiko_guard.py` | radiko が続けて録れないとき、radiko 録音を休む・戻す |
| `fm_watch.py` | FM の録音が本当に録れたかを確かめる(画面の知らせと、Podcast の題名の印に使う) |
| `timetable.py` | 自前の時間割。番組表が取れない日の予約と、曜日・時間帯・局で決めた枠 |
| `stop_recording.sh` | 録音の停止(FM/radiko) |
| `tuner_status.py` | 録音・予約・チューナーの状況の表示(`--json` で予約状況タブ用のデータ) |
| `schedule_lib.py` | 台帳操作ヘルパー(stop_recording から使用) |
| `make_podcast.py` | Podcast のフィードと、画面(index.html)の生成 |
| `podcast_server.py` | 配信サーバー(録音・画面・ライブ・局の一覧と番組表) |
| `make_stations.py` | stations.conf の雛形生成 |
| `sdr_radio.sh` | SDR(Airspy Mini)によるFM録音(airspy-fmradion使用) |
| `sdr_gaintest.sh` | SDRのゲイン設定を順に試して聴き比べる |
| `sdr_usbreset.py` | Airspy を USB リセット(ハング時の自動復旧に使用) |
| `make_icons.py` | ロゴ(アプリと Podcast のアイコン、局別アイコンの土台)の生成 |
| `keyword_icon.py` | キーワード別フィードのアイコン生成(make_podcast.py から使用) |
| `fetch_logos.py` | radikoから局ロゴを取得(局別フィードのアイコン用) |

### 設定ファイル

| ファイル | 役割 |
|---|---|
| `fmrec.conf` | 共通設定(要編集。`.example` からコピー) |
| `stations.conf` | 受信局の定義(局ID・周波数・録音方式) |
| `keywords.txt` | 録りたい番組・出演者のキーワードと条件。画面から編集できる |
| `timetable.txt` | 時間割で録る枠(曜日・時間帯・局)。画面から足したり消したりできる |
| `manual.txt` | 1回だけの録音・取消(番組表と予約状況のボタンが書く。自動生成) |

### その他

| ファイル | 役割 |
|---|---|
| `systemd/` | systemdユニット(自動実行・常駐) |
| `registered.log` | 予約台帳(自動生成。編集不要) |
| `guide_cache.json` | 番組表の控え(自動生成。番組表タブが表示する) |
| 診断スクリプト各種 | `check_tuners.sh`, `radiko_debug.sh` ほか |

---

## ライセンス

[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0)
(Copyright (c) 2026 tomolab)。正式な条件は LICENSE を参照してください。

- 個人の趣味や学習など、**商用でない目的**なら、使うことも改造・再配布もできます(LICENSE の写しか URL と、著作権表示を付けてください)。
- **商用で使うこと・売ることはできません。**
- 無保証です。

2026年12月22日の commit 196f1bd までの版は MIT License でした。その版には、引き続き MIT License が適用されます。

radiko の録音は個人利用の範囲で行ってください。録音物の再配布や商用提供は
radiko の利用規約に抵触する可能性があります。

`fetch_logos.py` で取得する局ロゴは各放送局の著作物・商標です。取得したロゴ画像は
個人利用(自分のPodcastアプリでの表示)の範囲で使い、再配布はしないでください
(このリポジトリにも含めていません。`.gitignore` で除外されます)。
