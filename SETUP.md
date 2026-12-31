# SETUP — インストールマニュアル

fmrec をゼロから導入し、自動録音と Podcast 配信が動くまでの手順です。
上から順に実行してください。Ubuntu 20.04.6 LTS(Python 3.8)で検証済みです。
22.04 以降や Raspberry Pi OS でもほぼ同じ手順で動く想定です(相違点は各所と末尾に記載)。

所要時間の目安: 基本構成で1〜2時間、SDR(Airspy)のビルドを含めるとさらに1時間程度。

FM の受信機は **Airspy Mini** か **radioSHARK2** のどちらか1台があれば始められます。
受信機がなくても、radiko だけで使えます(局のモードを `radiko` にします)。

**スクリプトで自動化する場合**は `./install.sh`(2〜5章、11章)と `./install_sdr.sh`
(4章)を使えます。本書は手動で進める場合と、各ステップの意味を知りたい場合の
リファレンスです。

---

## 0. 全体像

```mermaid
flowchart TD
    K["番組表・keywords.txt<br>timetable.txt・manual.txt<br>stations.conf"] --> S["予約する<br>schedule_programs.py"]
    S --> AT["時刻に録音を起動<br>at / atd"]
    AT --> R["録音する<br>sdr_radio.sh(Airspy)<br>shark_radio.sh(radioSHARK2)<br>radiko_live.sh(radiko)<br>radiko_timefree.sh(放送後)"]
    R --> A["録音ファイル<br>OUTPUT_DIR に保存"]
    A --> P["フィードと画面を作る<br>make_podcast.py"]
    P --> V["配信・予約の画面・ライブ<br>podcast_server.py"]
    V --> C["聴く<br>Podcast アプリ / ブラウザ<br>VLC・Apple TV"]
```

この順に用意していきます。受信機(1・3・4章)、予約と録音(5〜9章)、配信(10章)、
自動で動かす設定(11章)です。

- **FM電波録音**: radioSHARK2(USBチューナー)または Airspy Mini(SDR、高音質)
- **radiko録音**: ライブ(放送と同時)+タイムフリー(放送後取得)のハイブリッド
- 両方を同じ番組で二重化でき(bothモード)、Podcast側で自動的に重複排除します
- **ライブ再生**: 録音中の局や、空いているチューナーで受信した局、radiko の局を、ブラウザや
  VLC・Apple TV のアプリで聴けます(USAGE.md 4章)

---

## 1. ハードウェアの準備

### radioSHARK2

USBに接続します。2台使う場合はセルフパワーのUSBハブ推奨。
制御用の `radio` コマンド(V4L2でチューニング)が必要です。お使いの環境に合わせて
用意してください。

### Airspy Mini(高音質FM録音)

SMAコネクタにFMアンテナを接続します。都内で弱い局(FMヨコハマ等)を狙うなら
屋外FM八木を目的局の送信所方向へ。連続稼働で発熱するのでヒートシンク貼付推奨。
セットアップは **4章**、詳細は **SDR.md**。

---

## 2. 基本パッケージ

```bash
sudo apt update
sudo apt install at alsa-utils ffmpeg curl python3 python3-pip git mbuffer fonts-noto-cjk
sudo systemctl enable --now atd      # 予約ジョブの実行デーモン(必須)
pip3 install --user cairosvg pillow      # Podcastアイコン・局ロゴ用
```

`pip3` が `externally-managed-environment` と出して止まる環境(Raspberry Pi OS Bookworm、
Ubuntu 23.04 以降)では、`--break-system-packages` を付けます。Ubuntu 20.04 の標準の pip には
このオプションが無いので、付けるとエラーになります。

| パッケージ | 用途 |
|---|---|
| at / atd | 番組ごとの録音ジョブを時刻指定で実行。**atd が動いていないと録音されません** |
| alsa-utils | `arecord`(radioSHARKの録音) |
| ffmpeg | m4a変換・メタデータ・カバーアート埋め込み。**HE-AAC対応版推奨**(下記) |
| mbuffer | Airspy の録音を途切れにくくする |
| fonts-noto-cjk | キーワード別フィードのアイコンの文字 |
| cairosvg / pillow | Podcastのアイコン生成と局ロゴ合成(pipで導入) |

### ffmpeg について

radiko のライブ配信は HE-AAC のため、Ubuntu 標準の ffmpeg では変換時に警告が出る
ことがあります。自前ビルドの ffmpeg を `~/bin` 等に置いた場合、fmrec.conf の
`EXTRA_PATH` にそのディレクトリを指定すると、systemd/cron/at から実行されるすべての
スクリプトがそれを優先して使います(**録音スクリプトだけでなく make_podcast.py も**
これに従います)。

### rec_radiko_ts(radikoタイムフリー用)

```bash
cd ~ && git clone https://github.com/uru2/rec_radiko_ts
```

`~/rec_radiko_ts/rec_radiko_ts.sh` のパスを後で fmrec.conf に書きます。

---

## 3. radioSHARK の確認

```bash
ls /dev/radio*     # /dev/radio0 (2台なら radio1 も)
arecord -l         # カード名を確認: radioSHARK, radioSHARK_1 など
./check_tuners.sh 80.0 81.3  # 2台のとき(fmrec配置後)。別々の局を録って、対応を聴き比べる
```

`arecord -l` に出るカード名は fmrec.conf の `ALSA_DEVS` に使います。
**2台目のカード名(`radioSHARK_1`)はUSBの認識順で変わることがある**ので、
挿し直したときは再確認してください。

---

## 4. Airspy Mini のセットアップ(任意)

Airspy を使わない場合はこの章を飛ばしてください。

### 4-1. 認識と権限(udev)

```bash
sudo apt install airspy libairspy-dev mbuffer   # mbuffer: 録音パイプのバッファ(推奨)
airspy_info
```

`Found AirSpy board 1` と出ればOK。**`AIRSPY_ERROR_NOT_FOUND` で `sudo airspy_info`
なら成功する場合は権限の問題**です。録音は一般ユーザーのatジョブから実行されるため、
udevルールを追加します:

```bash
sudo tee /etc/udev/rules.d/52-airspy.rules > /dev/null << 'RULE'
ATTR{idVendor}=="1d50", ATTR{idProduct}=="60a1", SYMLINK+="airspy-%k", MODE="0660", GROUP="plugdev", TAG+="uaccess"
RULE
sudo udevadm control --reload-rules && sudo udevadm trigger
# Airspy を抜き差ししてから sudo 無しで
airspy_info
```

### カーネルの airspy ドライバを無効化(必須)

Linux には V4L2 の airspy ドライバが含まれており、Airspy を挿すとカーネルが
先に掴みます(`dmesg` に `airspy 1-8:1.0: Registered as swradio0`)。airspy-fmradion
が使う libairspy はユーザー空間から USB を直接扱うため、**二重管理の競合**になり、
デバイスが開けない・転送が不安定になる原因になります(`usbfs: interface 0 claimed
by usbfs while 'airspy-fmradion' sets config` という警告が出ます)。無効化します:

```bash
echo "blacklist airspy" | sudo tee /etc/modprobe.d/blacklist-airspy.conf
sudo modprobe -r airspy      # 使用中で外せなければ再起動
# Airspy を抜き差しして、dmesg に「Registered as swradio0」が出ないことを確認
airspy_info
```

### 4-2. airspy-fmradion のビルド

高品質FM復調ソフト airspy-fmradion をソースからビルドします。
**Ubuntu 20.04 では以下3つの壁があります**(検証済みの回避策付き):

```bash
# 依存パッケージ
sudo apt install build-essential cmake pkg-config libusb-1.0-0-dev \
    libasound2-dev libairspy-dev libairspyhf-dev librtlsdr-dev \
    libsndfile1-dev libvolk2-dev portaudio19-dev
#   (libvolk2-dev が無ければ libvolk1-dev)

# 壁1: cmake 3.18 以上が必要(20.04 は 3.16) → pip で新版を入れる
pip3 install --user cmake
#   以後 airspy-fmradion のビルドには ~/.local/bin/cmake を使う

# 壁2: libairspyhf が古い(airspyhf_is_low_if 未定義) → ソースから再ビルド
sudo apt remove libairspyhf-dev libairspyhf1
cd ~ && git clone https://github.com/airspy/airspyhf
cd airspyhf && mkdir build && cd build
/usr/bin/cmake .. && make -j"$(nproc)" && sudo make install && sudo ldconfig
#   (こちらは古い cmake でよいので /usr/bin/cmake をフルパス指定)

# 壁3: portaudio → 上の依存に portaudio19-dev を含めてあります

# 壁4: libairspy も古い(1.0.9=2016年。ストリーム停止時にハングする既知の不具合
#       があり、録音停止・再予約が失敗する) → 最新をソースから
sudo apt remove libairspy-dev libairspy0 airspy
cd ~ && git clone https://github.com/airspy/airspyone_host
cd airspyone_host && mkdir build && cd build
/usr/bin/cmake .. -DINSTALL_UDEV_RULES=ON && make -j"$(nproc)" && sudo make install && sudo ldconfig
airspy_info    # airspy_lib_version が新しくなっていることを確認
#   (公式のudevルールも入るので 4-1 の手作りルールは不要になる)

# 本体
cd ~ && git clone --recursive https://github.com/jj1bdx/airspy-fmradion
cd airspy-fmradion && mkdir build && cd build
~/.local/bin/cmake .. && make -j"$(nproc)" && sudo make install
airspy-fmradion 2>&1 | head -2    # バージョンが出ればOK
```

Ubuntu 22.04 以降や Raspberry Pi OS(Bookworm)では apt の cmake / libairspyhf で
そのまま通ることが多いですが、**libairspy はどの環境でもソースビルド推奨**です
(apt版で停止ハングを実機確認)。

ビルド後の**停止テスト**(重要): `timeout 10 airspy-fmradion -t airspy -q -c
freq=80000000,srate=3000000 -W /tmp/t.wav` を実行し、10秒後にプロンプトが戻れば
OK。戻らない(「Stopping by getting signal」の後ハングする)なら libairspy が古い
ままです。

### 4-3. 受信テスト

```bash
# 強い局で10秒録音(TOKYO FM 80.0 / J-WAVE 81.3 など)
timeout 10 airspy-fmradion -t airspy -q -c freq=81300000,srate=3000000 -E 288 \
    -W /tmp/test.wav
ffprobe /tmp/test.wav     # 48kHz / 2ch / 約10秒 なら復調OK
```

- `srate=3000000` は Airspy Mini 用(6M/3Mのみ対応。R2 なら 10000000)
- `-E 288` はマルチパスフィルタ(段数)。**`-M` はモノラル化なので使わない**
- ゲイン(lgain/mgain/vgain)の詰め方は SDR.md。局ごとに設定できます(7章)

---

## 5. ファイルの配置

```bash
cd ~ && git clone https://github.com/tomolab/fmrec.git
cd ~/fmrec
chmod +x *.sh *.py      # git clone なら通常は不要(実行ビット付きで取得される)
```

`install.sh` を使う場合は、ここで `./install.sh` を実行すれば 2章のパッケージ導入と
6章以降の設定ファイル雛形作成までまとめて行えます。

主なファイル:

| ファイル | 役割 |
|---|---|
| schedule_programs.py | 番組表からキーワード検索して予約(毎日実行) |
| shark_radio.sh / sdr_radio.sh | FM電波録音(radioSHARK / Airspy) |
| radiko_live.sh / radiko_timefree.sh | radiko録音(ライブ / タイムフリー) |
| make_podcast.py / podcast_server.py | フィード生成 / 配信サーバー |
| make_icons.py / fetch_logos.py | Podcastアイコン生成 / 局ロゴ取得・合成 |
| live_lib.sh | ライブで聴くための共通処理(録音スクリプトが読み込む) |
| radiko_play.sh | radiko の放送を「放送中」タブで聴く(配信サーバーが起動する) |
| keyword_icon.py | キーワード別フィードのアイコン作成 |
| tuner_status.py / stop_recording.sh | 状況確認 / 録音停止 |
| make_stations.py | stations.conf の雛形生成 |
| fmrec.conf / stations.conf / keywords.txt | 設定(3ファイル、次章) |

録音の保存先(`OUTPUT_DIR`)は容量の大きいディスクを別に用意することを推奨します
(1番組1時間で約100〜200MB)。

---

## 6. fmrec.conf(共通設定)

```bash
cp fmrec.conf.example fmrec.conf
nano fmrec.conf
```

最低限設定する項目(`/home/USER` は自分の環境に。`install.sh` なら自動で置き換わります):

```bash
OUTPUT_DIR="/media/data/radio/fmrec"          # 録音・配信フォルダ
AREA="JP13"                                   # radiko のエリア(東京=JP13、大阪=JP27)
#EXTRA_PATH="/home/USER/bin"                   # 自前ffmpegがあれば

# チューナー構成(既定は Airspy 1台。radioSHARK2 を足すなら "airspy shark")
TUNER_TYPES="airspy"
SDR_RECORD_SCRIPT="/home/USER/fmrec/sdr_radio.sh"
SDR_SAMPLE_RATE="3000000"
SDR_DEVICE_CONF="lgain=5,mgain=3,vgain=5"

# radioSHARK2 を使う場合(TUNER_TYPES に shark を含めたとき)
#RADIO_DEVS="/dev/radio0"
#ALSA_DEVS="hw:CARD=radioSHARK,DEV=0"
#RECORD_SCRIPT="/home/USER/fmrec/shark_radio.sh"

# radiko
RADIKO_LIVE_SCRIPT="/home/USER/fmrec/radiko_live.sh"
# タイムフリー(放送後の取得)は、次の2つを両方書いて初めて有効になる
RADIKO_TIMEFREE_SCRIPT="/home/USER/fmrec/radiko_timefree.sh"
RADIKO_TF_SCRIPT="/home/USER/rec_radiko_ts/rec_radiko_ts.sh"
RADIKO_DELAY_SECONDS="20"     # 配信遅延の補償(環境依存。下記)

# 録音タイミング
PRE_ROLL_SECONDS="5"          # 定刻の何秒前から録るか
EXTRA_MINUTES="1"             # 定刻後の録り足し
GUIDE_DAYS="7"                # 番組表を何日先まで予約するか

# Podcast
PODCAST_BASE_URL="http://<マシン名>.<tailnet>.ts.net:8080"   # 10章参照
```

### RADIKO_DELAY_SECONDS(要調整)

radiko の配信は実放送より遅れて届きます(環境で15〜80秒)。この値だけ録音窓を
後ろへずらすことで、頭の前番組混入を減らし、番組の尻が欠けないようにします。
**最初は既定(20)で1本録音し、「番組開始まで何秒あったか」を測って、その秒数を
足してください**(例: 60秒残っていれば 20+60=80 → 安全側で 72)。

全項目の説明は **CONFIG.md**。

---

## 7. stations.conf(受信局)

雛形の入手は2通り:

```bash
# A. 全国カタログから選ぶ(オフラインで可)
cp stations.conf.example stations.conf   # 自分のエリアの局の行頭 # を外す
# B. radiko API から自動生成(局IDが確実)
./make_stations.py JP13 > stations.conf   # JP13=東京。JP27=大阪 など
```

書式: `<radiko局ID> <周波数MHz|-> <局名> [モード] [tuner=N|prefer=N] [sdr=...]`

```
FMT      80.0  TOKYO-FM     both
JOAK-FM  82.5  NHK-FM       both  sdr=lgain=0,mgain=2,vgain=6
YFM      84.7  FMヨコハマ   both  sdr=lgain=2,mgain=8,vgain=12
TBS      90.5  TBSラジオ    both
RN1      -     ラジオNIKKEI1 radiko
```

- **モード**: `fm`(電波のみ) / `radiko`(radikoのみ) / `both`(両方・おすすめ)。
  **省くと `fm` になります**
- **tuner=N**: その局はチューナーN専用(他局はNを使えない=温存)。Airspyを弱い局の
  専用機にする用途
- **prefer=N**: 優先。Nが空いていれば使い、埋まっていれば他へフォールバック。
  Airspyで複数局を高音質録音したいとき
- **sdr=...**: SDRで録るときのゲイン等(fmrec.conf の SDR_DEVICE_CONF より優先)。
  強い局は低め、弱い局は高め、と局ごとに変える
- 局名は日本語可(空白は不可)。ファイル名・Podcast表示・局別フィード名に使われます

---

## 8. keywords.txt(録りたい番組)

```
安住紳一郎
JUNK
オールナイトニッポン @LFR time=01:00-01:30 in=title
ラジオ深夜便 -再放送
きょうのニュース @JOAK-FM
!放送休止
```

- 1行1キーワード。番組名・出演者・番組説明に部分一致。配信を始めたあとは、画面の「キーワード」タブでも編集できる
- `@局ID` でその局だけ(NHKのR1/FMサイマル二重録音の回避に)
- `in=title` で番組名だけを見る(`cast`=出演者、`desc`=番組説明)、`time=01:00-01:30` で始まる時刻を絞る
- `-語` でその行の除外、`!語` の行は全キーワード共通の除外
- 上の行ほど優先(チューナーが足りないとき)
- 行の後ろに `# 説明` は書けない(説明も探す言葉になる)
- 詳細は CONFIG.md

---

## 9. 動作確認

### 9-1. 手動録音(各1分)

```bash
# 最初の数字はチューナー番号(TUNER_TYPES の並び順、0 から)
./sdr_radio.sh   0 1 "テストSDR" "テスト" 81.3 "J-WAVE"           # Airspy
./shark_radio.sh 1 1 "テストFM" "テスト" 80.0 "TOKYO-FM"          # radioSHARK2
./radiko_live.sh TBS 1 "テストradiko" "テスト" "TBSラジオ"         # radikoライブ
ls -la <OUTPUT_DIR>/テスト*.m4a
```

使うものだけ試し、m4a ができて再生できれば録音系はOK。Airspy の録音が本当にSDR経由かは、
録音中に `pgrep -a airspy-fmradion` で確認できます。

### 9-2. 予約

```bash
./schedule_programs.py     # 番組表取得→キーワード検索→at予約
./tuner_status.py          # チューナーごとの予約状況を1画面で
atq                        # atジョブ一覧
```

「予約: … [tuner0] …」の行が並べば予約系はOK。マッチしないときは keywords.txt と
stations.conf の局IDを見直してください。

---

## 10. Podcast 配信

### 10-1. PODCAST_BASE_URL(重要)

スマホがこのマシンへアクセスできるURLを設定します。選択肢:

- **Tailscale**(推奨・外出先からも可): `http://<マシン名>.<tailnet>.ts.net:8080`。
  番組表の予約やライブ再生には Basic 認証の設定も要ります(PODCAST.md)
- **mDNS**(LAN内): `http://<マシン名>.local:8080`(iOSから使用可、検証済み)
- **LAN内IP**: `http://192.168.x.x:8080`(ルーター再起動で変わることがある)

**入力ミスがあると再生できません**(過去のトラブルの原因はこれでした)。

### 10-2. アイコン・局ロゴ・フィード

```bash
./make_icons.py "<OUTPUT_DIR>"  # ロゴ一式(podcast*.png)
./fetch_logos.py                # 局ロゴを取得してアイコンに合成(logo_<局名>.png)
./make_podcast.py               # フィード生成(feed*.xml, index.html)
```

生成されるフィード:

| ファイル | 内容 |
|---|---|
| feed.xml | すべての録音(FM/radiko重複は自動排除) |
| feed_fm.xml / feed_radiko.xml | FM録音のみ / radiko録音のみ |
| feed_<局名>.xml | 放送局別(局ロゴ入りアイコン) |
| feed_p_<番組名>.xml | **番組別(自動生成・設定不要)**。番組画像がカバーになる |
| feed_k_<キーワード>.xml | **キーワード別(自動生成)**。keywords.txt の1行ごと |
| index.html | 上記の一覧と、番組表・予約・ライブ・録音の再生の画面 |

### 10-3. 配信サーバー

```bash
./podcast_server.py            # 動作確認用(Ctrl-C で停止。常駐は11章のsystemdで)
# 別のターミナルで。206 ならOK(認証や秘匿パスを設定済みなら、その URL で)
curl -s -o /dev/null -w "%{http_code}\n" -r 0-1 http://localhost:8080/feed.xml
```

スマホのブラウザで `<PODCAST_BASE_URL>/index.html` を開き、Podcast タブで聴きたいフィードの
「Podcastで購読」をタップ → 純正Podcastアプリに登録されます。

補足: 番組画像(radikoの番組表から取得)は m4a にも埋め込まれ、番組別フィードのカバーにも
使われます。iOS純正Podcastでは、エピソードごとの画像は iOS 27 から表示されます。

---

## 11. 常駐化(systemd)

```bash
cd systemd/
# 各 .service の User= と ExecStart= のパスを自分の環境に合わせて編集してから
sudo cp fmrec-*.service fmrec-*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fmrec-schedule.timer      # 毎日の予約
sudo systemctl enable --now fmrec-podcast.service     # 配信サーバー
sudo systemctl enable --now fmrec-podcast-feed.timer  # フィード再生成(保険)
systemctl list-timers | grep fmrec
```

詳細と確認方法は **systemd/INSTALL.md**。

---

## 12. 日常の運用

| やりたいこと | コマンド |
|---|---|
| いまの状況を見る | `index.html` の「予約状況」か `./tuner_status.py` |
| 録音を止める | 番組表か予約状況の「録音停止」か、`./stop_recording.sh`(一覧) / `stop_recording.sh 0` / `all` |
| 1回だけ録る・取り消す | `index.html` の番組表(取消は「予約状況」でも) |
| ライブで聴く | `index.html` の「放送中」 |
| 録音を聴く | `index.html` の「再生」か Podcast アプリ |
| キーワードを変える | `index.html` の「キーワード」で直し「保存して予約を更新」。ファイルを直したら `./schedule_programs.py`(次回タイマーでも反映) |
| 予約を全部作り直す | `./schedule_programs.py --reset` |
| 局ロゴを取り直す | `./fetch_logos.py && ./make_podcast.py` |

### スクリプトを更新したとき

**録音中に録音スクリプトを上書きしないでください**(`sdr_radio.sh` / `shark_radio.sh` /
`live_lib.sh` / `radiko_*.sh`)。動いている録音が途中から新しい中身を読み、壊れることが
あります。`./tuner_status.py` で録音中でないことを確かめてから差し替えます。

配信サーバー(podcast_server.py)を更新したら、
`sudo systemctl restart fmrec-podcast.service` で再起動します。録音には影響しません。

**予約コマンドの中身が変わる更新**(schedule_programs.py の変更)は既存の
atジョブに反映されないため、`./schedule_programs.py --reset` で作り直してください
(取得済みの番組は再取得されません)。

### 古い録音の削除

m4a と同名の .jpg(番組画像)はペアで消してください。フィードは次回生成で追従します。

詳しくは **USAGE.md**。困ったときは **TROUBLESHOOTING.md**。

---

## 13. Raspberry Pi での注意

- **NTP必須** — RTCが無いので起動時の時刻同期が要ります。`timedatectl` で確認
- **パス** — fmrec.conf と systemd ユニットの `/home/USER/...` を自分の環境に
- **USB電力** — radioSHARK 2台 + Airspy はセルフパワーのハブを
- **CPU** — airspy-fmradion のマルチパスフィルタ(-E 288)は負荷が高め。Pi 4 以上推奨、
  厳しければ `SDR_MULTIPATH` を減らすか 0 に
- Raspberry Pi OS(Bookworm)なら4-2章の cmake / libairspyhf の壁は apt で通ります

---

## ドキュメント索引

| ファイル | 内容 |
|---|---|
| README.md | 概要とファイル構成 |
| **SETUP.md**(本書) | インストール手順 |
| USAGE.md | 日々の使い方(予約・番組表・ライブ・停止・Podcast購読) |
| CONFIG.md | 全設定項目のリファレンス |
| PODCAST.md | Podcast配信の詳細(Tailscale、フィード構成) |
| SDR.md | Airspy の詳細(ゲイン調整・アンテナ・音質) |
| TROUBLESHOOTING.md | トラブル対処 |
| systemd/INSTALL.md | 常駐化の詳細 |
