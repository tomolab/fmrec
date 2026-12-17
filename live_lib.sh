# live_lib.sh : ライブで聴く(HLS 配信)ための共通処理。
# sdr_radio.sh / shark_radio.sh から source して使う。単体では実行しない。
#
# 2つの使い方がある:
#   1. 録音中の局を追いかけて聴く
#      録音の音を tee で分け、もう1つの ffmpeg で HLS にする。配信側が
#      失敗しても録音は続く(tee -p: 書けなくなった出力は無視して続ける)
#   2. 空いているチューナーで聴く(FMREC_LIVE_ONLY=1 で起動)
#      録音はせず HLS だけを作る。podcast_server.py の「聴く」から起動され、
#      次の予約の少し前に自動で止まる。録音が始まるときは、録音スクリプトが
#      live_preempt でこちらを止めてからチューナーを使う(録音が必ず優先)
#
# 設定(fmrec.conf):
#   LIVE_STREAM   : yes / no(既定 yes)。録音中の局を HLS でも流すか
#   LIVE_DIR      : HLS の置き場所(既定 /dev/shm/fmrec-live = メモリ上。
#                   外付けHDDへの細かい書き込みを避ける)
#   LIVE_BITRATE  : 配信の AAC ビットレート(既定 128k)
#   LIVE_KEEP     : yes / no(既定 yes)。録音中の番組を「最初から聴く」ために、
#                   録音の頭からの音を LIVE_DIR/rec-<開始>-t<tuner>/ に残すか。
#                   LIVE_DIR の空きが1GB未満なら残さない。録音が終わって
#                   しばらくすると podcast_server.py が消す

LIVE_DIR="${LIVE_DIR:-/dev/shm/fmrec-live}"

live_dir_of() {   # $1: tuner番号
    echo "${LIVE_DIR}/tuner$1"
}

# 現在このチューナーで「聴く」(mode=listen)が動いていれば止める。
# 録音スクリプトがデバイスを使う前に呼ぶ
live_preempt() {
    local t="$1" d info pgid
    d="$(live_dir_of "${t}")"
    info="${d}/info.json"
    [ -f "${info}" ] || return 0
    grep -q '"mode": *"listen"' "${info}" || return 0
    pgid=$(sed -n 's/.*"pgid": *\([0-9][0-9]*\).*/\1/p' "${info}")
    [ -n "${pgid}" ] || return 0
    if kill -0 -- "-${pgid}" 2>/dev/null; then
        echo "$(date '+%F %T') 録音のため、ライブで聴いているのを止めます [tuner${t}]" \
            >> "${logfile:-/dev/null}"
        kill -TERM -- "-${pgid}" 2>/dev/null
        local i
        for i in 1 2 3 4 5 6 7 8 9 10; do
            kill -0 -- "-${pgid}" 2>/dev/null || break
            sleep 1
        done
        kill -KILL -- "-${pgid}" 2>/dev/null
    fi
    # SDR は timeout が別のプロセスグループを作るので、受信機を名前でも止める
    if pgrep -f "^airspy-fmradion@tuner${t}( |\$)" > /dev/null 2>&1; then
        pkill -TERM -f "^airspy-fmradion@tuner${t}( |\$)"
        sleep 2
        pkill -KILL -f "^airspy-fmradion@tuner${t}( |\$)"
    fi
    rm -rf "${d}"
}

# 配信の情報を書く(index.html の「聴く」タブが読む)
#   $1 tuner  $2 mode(rec / listen)  $3 局名  $4 周波数  $5 番組名  $6 終了予定(epoch秒)
live_begin() {
    local t="$1" d pgid sid
    d="$(live_dir_of "${t}")"
    rm -rf "${d}"
    mkdir -p "${d}" || return 1
    pgid=$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ')
    sid="${FMREC_SID:-}"
    # JSON に入れる文字列の " と \ を逃がす
    local st ti
    st=$(printf '%s' "$3" | sed 's/[\\"]/\\&/g')
    ti=$(printf '%s' "$5" | sed 's/[\\"]/\\&/g')
    # 最初から聴く用の置き場所。次の録音が始まっても聴き続けられるように、
    # チューナーのフォルダとは別に、録音ごとに作る
    # (「聴く」だけの受信でも、つまみで戻れるように直近3時間分を残す)
    live_full=""
    live_mode="$2"
    if [ "${LIVE_KEEP:-yes}" != "no" ]; then
        # 配信サーバーが動いていないときの消し忘れ対策(半日以上前のもの)
        find "${LIVE_DIR}" -maxdepth 1 -type d -name 'rec-*' -mmin +720 \
            -exec rm -rf {} + 2>/dev/null
        local avail
        avail=$(df -Pk "${LIVE_DIR}" 2>/dev/null | awk 'NR==2{print $4}')
        if [ "${avail:-0}" -ge 1048576 ]; then
            live_full="rec-$(date +%s)-t${t}"
            mkdir -p "${LIVE_DIR}/${live_full}" || live_full=""
        fi
    fi
    cat > "${d}/info.json.tmp" <<EOF
{"tuner": ${t}, "mode": "$2", "sid": "${sid}", "station": "${st}", "freq": "$4", "title": "${ti}", "until": $6, "pgid": ${pgid:-0}, "started": $(date +%s), "full": "${live_full}"}
EOF
    mv -f "${d}/info.json.tmp" "${d}/info.json"
}

live_end() {
    if [ -n "${live_full:-}" ] && [ -d "${LIVE_DIR}/${live_full}" ]; then
        # 配信用の ffmpeg が最後の区切りを書き終えるのを少しだけ待つ(最大3秒)
        local i
        for i in 1 2 3 4 5 6; do
            grep -q '^#EXT-X-ENDLIST' "${LIVE_DIR}/${live_full}/full.m3u8" 2>/dev/null && break
            sleep 0.5
        done
    fi
    rm -rf "$(live_dir_of "$1")"
}

# 標準入力の生音声(s16le 48kHz ステレオ)を HLS にする
#   $1 tuner
live_hls() {
    local d full_out=()
    d="$(live_dir_of "$1")"
    # 録音の頭からの音(消さずに残す。10秒ごとの区切り)
    if [ -n "${live_full:-}" ] && [ -d "${LIVE_DIR}/${live_full}" ]; then
        # 録音: 頭から全部  聴くだけ: 直近3時間(10秒 x 1080)。長く聴いても
        # メモリを使い切らないように、古いものから消す
        local keep_opts=(-hls_playlist_type event)
        [ "${live_mode:-rec}" = "listen" ] \
            && keep_opts=(-hls_list_size 1080 -hls_flags delete_segments)
        full_out=(-c:a aac -b:a "${LIVE_BITRATE:-128k}"
            -f hls -hls_time 10 "${keep_opts[@]}"
            -hls_segment_filename "${LIVE_DIR}/${live_full}/full%05d.ts"
            "${LIVE_DIR}/${live_full}/full.m3u8")
    fi
    ffmpeg -loglevel error -nostdin \
        -f s16le -ar 48000 -ac 2 -i - \
        ${full_out[@]+"${full_out[@]}"} \
        -c:a aac -b:a "${LIVE_BITRATE:-128k}" \
        -f hls -hls_time 2 -hls_list_size 20 \
        -hls_flags delete_segments+independent_segments+omit_endlist \
        -hls_segment_filename "${d}/seg%05d.ts" \
        "${d}/index.m3u8" 2>> "${logfile:-/dev/null}"
}

# パイプラインの途中に挟む: 録音の音をそのまま次へ流しつつ、HLS にも分ける。
# LIVE_STREAM=no や、配信の準備に失敗したときは素通し
#   $1 tuner
live_tee() {
    if [ "${LIVE_STREAM:-yes}" != "no" ] && [ -d "$(live_dir_of "$1")" ]; then
        tee -p >(live_hls "$1")
    else
        cat
    fi
}
