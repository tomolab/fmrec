#!/bin/bash
# radiko_play.sh : radiko の放送を index.html の「放送中」タブで聴くための配信を作る(録音はしない)
# 使い方: radiko_play.sh <radiko局ID> <分> [局名]
#   podcast_server.py が「radiko で聴く」で起動する。手で動かすことはふつう無い。
#
# LIVE_DIR/rk-<局ID>/ に HLS(2秒区切り)を作り、info.json に状態を書く。
# 戻って聴けるように、聴き始めからの音(直近3時間まで)を LIVE_DIR/rec-<開始>-rk-<局ID>/ に残す
# (LIVE_KEEP="no" か、LIVE_DIR の空きが1GB未満なら残さない)。
# 受信機は使わないので、録音中でも聴ける。止めるのは podcast_server.py(プロセスグループごと)。
# 認証とストリームの選び方は radiko_live.sh と同じ。radiko の仕様が変わったら両方を直す。
# 私的利用のため。認証(PODCAST_AUTH_USER)を設定した配信サーバーからだけ起動される。

set -u
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONF="${FMREC_CONF:-${SCRIPT_DIR}/fmrec.conf}"
[ -f "${CONF}" ] || { echo "設定ファイルがありません: ${CONF}" >&2; exit 1; }
# shellcheck source=/dev/null
source "${CONF}"
if [ -n "${EXTRA_PATH:-}" ]; then export PATH="${EXTRA_PATH}:${PATH}"; fi

sid="${1:?局ID}"
minutes="${2:-120}"
station_name="${3:-${sid}}"
[[ "${sid}" =~ ^[A-Za-z0-9-]+$ ]] || { echo "局IDが不正です: ${sid}" >&2; exit 1; }
[[ "${minutes}" =~ ^[0-9]+$ ]] || minutes=120

LIVE_DIR="${LIVE_DIR:-/dev/shm/fmrec-live}"
key="rk-${sid}"
d="${LIVE_DIR}/${key}"
logfile="${OUTPUT_DIR:-.}/record_error.log"

err() {
    echo "$(date '+%F %T') radikoで聴く失敗 [${sid}]: $1" >> "${logfile}"
    echo "$1" >&2
    rm -rf "${d}"
    exit 1
}
command -v curl > /dev/null || err "curl が見つかりません"
command -v ffmpeg > /dev/null || err "ffmpeg が見つかりません (PATH=${PATH})"

mkdir -p "${d}" || err "${d} を作れません"
rm -f "${d}"/index.m3u8 "${d}"/seg*.ts

# 戻って聴くための置き場所(聴き始めから直近3時間)
live_full=""
if [ "${LIVE_KEEP:-yes}" != "no" ]; then
    avail=$(df -Pk "${LIVE_DIR}" 2>/dev/null | awk 'NR==2{print $4}')
    if [ "${avail:-0}" -ge 1048576 ]; then
        live_full="rec-$(date +%s)-${key}"
        mkdir -p "${LIVE_DIR}/${live_full}" || live_full=""
    fi
fi

# 状態(podcast_server.py が読む)。pgid はこのスクリプトのプロセスグループ
pgid=$(ps -o pgid= $$ | tr -d ' ')
until_epoch=$(( $(date +%s) + minutes * 60 ))
st_json=$(printf '%s' "${station_name}" | sed 's/[\\"]/\\&/g')
cat > "${d}/info.json.tmp" <<EOF
{"key": "${key}", "src": "radiko", "mode": "listen", "sid": "${sid}", "station": "${st_json}", "title": "", "until": ${until_epoch}, "pgid": ${pgid:-0}, "started": $(date +%s), "full": "${live_full}"}
EOF
mv -f "${d}/info.json.tmp" "${d}/info.json"

# 1行目が #EXTM3U か。echo | head | grep -q は pipefail と組むと、正しい応答でも
# まれに失敗になる(先に読み終えた側が閉じるため)ので、パイプを使わずに調べる
is_m3u() { [[ "${1%%$'\n'*}" == *"#EXTM3U"* ]]; }

# --- 認証 (auth1 -> partialkey -> auth2)。radiko_live.sh と同じ ---
AUTHKEY="bcd151073c03b352e1ef2fd66c32209da9ca0afa"
# 認証は関数にして、録音の途中で接続が切れたときにもやり直せるようにする
# (しないと古い認証のまま取り直し続け、そこから先が録れない)
auth_err=""
auth_code="000"   # 最後の応答の番号(000 は応答なし)
do_auth() {
    local auth1 offset length partialkey
    auth_code="000"
    auth1=$(curl -s -i --max-time 15 \
    -H "X-Radiko-App: pc_html5" \
    -H "X-Radiko-App-Version: 0.0.1" \
    -H "X-Radiko-User: dummy_user" \
    -H "X-Radiko-Device: pc" \
    "https://radiko.jp/v2/api/auth1") || { auth_err="auth1 接続失敗"; return 1; }
    auth_code=$(echo "${auth1}" | tr -d '\r' | awk 'NR==1{print $2}')
    [ -n "${auth_code}" ] || auth_code="000"
    case "${auth_code}" in 2??) ;; *) auth_err="auth1 HTTP ${auth_code}"; return 1 ;; esac
    token=$(echo "${auth1}" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-radiko-authtoken"{print $2}')
    offset=$(echo "${auth1}" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-radiko-keyoffset"{print $2}')
    length=$(echo "${auth1}" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-radiko-keylength"{print $2}')
    [ -n "${token}" ] && [ -n "${offset}" ] && [ -n "${length}" ] \
    || { auth_err="auth1 応答の解析失敗(仕様変更の可能性)"; return 1; }
    partialkey=$(printf '%s' "${AUTHKEY}" | dd bs=1 "skip=${offset}" "count=${length}" 2>/dev/null | base64)
    auth_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
    -H "X-Radiko-AuthToken: ${token}" \
    -H "X-Radiko-Partialkey: ${partialkey}" \
    -H "X-Radiko-User: dummy_user" \
    -H "X-Radiko-Device: pc" \
    "https://radiko.jp/v2/api/auth2") || { auth_err="auth2 接続失敗"; return 1; }
    case "${auth_code}" in 2??) ;; *) auth_err="auth2 HTTP ${auth_code}"; return 1 ;; esac
}
# やり直しの間隔(秒)。だんだん延ばして、相手に負担をかけない
retry_waits=(2 5 10 30 60 300)
# 続けてこの回数だけ断られたら(401/403)、この番組の radiko はあきらめる
DENY_LIMIT=6
wait_retry() {
    # $1: 何回目の失敗か / $2: 相手から応答があれば1(無いときは60秒まで)
    local i=$(( $1 - 1 )) max=5 n
    [ "$2" -eq 1 ] || max=4
    [ "${i}" -gt "${max}" ] && i=${max}
    for (( n = 0; n < retry_waits[i]; n++ )); do
        [ "${stop_requested:-0}" -eq 1 ] && return
        [ "$(date +%s)" -ge "${end_epoch}" ] && return
        sleep 1
    done
}
is_denied() { [ "$1" = "401" ] || [ "$1" = "403" ]; }
do_auth || err "${auth_err}"

# --- ライブの配信URL。radiko_live.sh と同じく ffmpeg で読めるものを優先する ---
stream_xml=$(curl -s --max-time 15 "https://radiko.jp/v3/station/stream/pc_html5/${sid}.xml") \
    || err "ストリームXML取得失敗"
mapfile -t candidates < <(echo "${stream_xml}" \
    | tr '\n' ' ' \
    | grep -o '<url [^>]*>[[:space:]]*<playlist_create_url>[^<]*</playlist_create_url>' \
    | grep 'timefree="0"' \
    | grep 'areafree="0"' \
    | sed -e 's/.*<playlist_create_url>//' -e 's|</playlist_create_url>.*||')
[ "${#candidates[@]}" -gt 0 ] || err "ストリームURLの解析失敗"

lsid=$(head -c 16 /dev/urandom | md5sum | cut -c 1-32)
fetch_master() {
    curl -s --max-time 10 -H "X-Radiko-AuthToken: ${token}" "$1"
}
full_url=""
fallback_url=""
for base in "${candidates[@]}"; do
    for u in "${base}?station_id=${sid}&l=15&lsid=${lsid}&type=b" "${base}"; do
        body=$(fetch_master "${u}")
        is_m3u "${body}" || continue
        if [[ "${body}" == *medialist* ]]; then
            [ -z "${fallback_url}" ] && fallback_url="${u}"
            continue
        fi
        full_url="${u}"
        break 2
    done
done
[ -n "${full_url}" ] || full_url="${fallback_url}"
[ -n "${full_url}" ] || err "プレイリスト取得失敗"

# --- HLS にする(音はそのまま。変換しないので CPU はほとんど使わない) ---
full_out=()
if [ -n "${live_full}" ]; then
    full_out=(-c:a copy -f hls -hls_time 10 -hls_list_size 1080 -hls_flags delete_segments
        -hls_segment_filename "${LIVE_DIR}/${live_full}/full%05d.ts"
        "${LIVE_DIR}/${live_full}/full.m3u8")
fi
to_hls() {
    ffmpeg -loglevel error -nostdin "$@" \
        ${full_out[@]+"${full_out[@]}"} \
        -c:a copy -f hls -hls_time 2 -hls_list_size 20 \
        -hls_flags delete_segments+independent_segments+omit_endlist \
        -hls_segment_filename "${d}/seg%05d.ts" \
        "${d}/index.m3u8" 2>> "${logfile}"
}

# ID3 タグを剥がして ADTS にする(radiko の .aac の区切りは頭に ID3 が付いている)
strip_id3() {
    python3 - "$1" <<'PYEOF'
import sys
data = open(sys.argv[1], "rb").read()
off = 0
while data[off:off+3] == b"ID3" and len(data) >= off + 10:
    size = ((data[off+6] & 0x7f) << 21 | (data[off+7] & 0x7f) << 14 |
            (data[off+8] & 0x7f) << 7 | (data[off+9] & 0x7f))
    off += 10 + size
sys.stdout.buffer.write(data[off:])
PYEOF
}

# 新しい形式(medialist): 区切りを1つずつ取り、ADTS を標準出力へ流し続ける
chunks() {
    local master medialist playlist seg first=1 all total skip i2 end_epoch
    local tmp="${d}/.seg.aac"
    end_epoch=$(( $(date +%s) + minutes * 60 ))
    master=$(fetch_master "$1")
    medialist=$(echo "${master}" | grep -o 'https\?://[^ ]*medialist[^ ]*' | head -1 | tr -d '\r')
    [ -n "${medialist}" ] || return 1
    local -A seen=()
    local lost_at=0 tries=0 denied=0 reauth_ok=0 refused answered nm pl_code
    while [ "$(date +%s)" -lt "${end_epoch}" ]; do
        playlist=$(curl -s --max-time 10 -w '\n%{http_code}' \
            -H "X-Radiko-AuthToken: ${token}" "${medialist}")
        pl_code="${playlist##*$'\n'}"
        playlist="${playlist%$'\n'*}"
        if ! is_m3u "${playlist}"; then
            # 接続切れ(認証の期限など)。認証からやり直して、続きを取る。
            # 間隔は延ばしていき、はっきり断られ続けたらあきらめる
            if [ "${lost_at}" -eq 0 ]; then
                lost_at=$(date +%s)
                echo "$(date '+%F %T') radiko 接続切れ(HTTP ${pl_code})、認証からやり直します [${sid}]" >> "${logfile}"
            fi
            tries=$(( tries + 1 ))
            refused=0; answered=0
            [ "${pl_code}" != "000" ] && answered=1
            # 認証は通ったのに音の一覧を断られた
            [ "${reauth_ok}" -eq 1 ] && is_denied "${pl_code}" && refused=1
            reauth_ok=0
            if do_auth; then
                reauth_ok=1
                answered=1
                master=$(fetch_master "$1")
                nm=$(echo "${master}" | grep -o 'https\?://[^ ]*medialist[^ ]*' | head -1 | tr -d '\r')
                [ -n "${nm}" ] && medialist="${nm}"
            else
                [ "${auth_code}" != "000" ] && answered=1
                is_denied "${auth_code}" && refused=1
                echo "$(date '+%F %T') radiko 認証のやり直し失敗(${tries}回目): ${auth_err} [${sid}]" >> "${logfile}"
            fi
            if [ "${refused}" -eq 1 ]; then
                denied=$(( denied + 1 ))
            else
                [ "${reauth_ok}" -eq 1 ] || denied=0
            fi
            if [ "${denied}" -ge "${DENY_LIMIT}" ]; then
                echo "$(date '+%F %T') radiko 拒否: ${denied}回断られたため、この番組の radiko をやめます [${sid}]" >> "${logfile}"
                break
            fi
            wait_retry "${tries}" "${answered}"
            continue
        fi
        if [ "${lost_at}" -ne 0 ]; then
            echo "$(date '+%F %T') radiko 接続が戻りました($(( $(date +%s) - lost_at ))秒) [${sid}]" >> "${logfile}"
            lost_at=0; tries=0; denied=0; reauth_ok=0
        fi
        if [ "${first}" -eq 1 ]; then
            # 初回は最新の3区切り(約15秒)だけ。古い音から始めない
            all=$(echo "${playlist}" | grep -E '^https?://.*\.aac')
            total=$(echo "${all}" | grep -c . || true)
            skip=$(( total - 3 )); [ "${skip}" -lt 0 ] && skip=0
            i2=0
            while IFS= read -r seg; do
                [ -n "${seg}" ] || continue
                i2=$(( i2 + 1 ))
                [ "${i2}" -le "${skip}" ] && seen[${seg}]=1
            done <<< "${all}"
            first=0
        fi
        while IFS= read -r seg; do
            [ -n "${seg}" ] || continue
            [ -z "${seen[${seg}]:-}" ] || continue
            seen[${seg}]=1
            if curl -s --max-time 15 "${seg}" -o "${tmp}" && [ -s "${tmp}" ]; then
                strip_id3 "${tmp}" || return 0   # 聴き手の ffmpeg が終わった
            fi
        done < <(echo "${playlist}" | grep -E '^https?://.*\.aac')
        sleep 2
    done
}

if echo "${full_url}" | grep -q "so/playlist.m3u8"; then
    chunks "${full_url}" | to_hls -f aac -i -
else
    to_hls -headers "X-Radiko-Authtoken: ${token}"$'\r\n' -i "${full_url}" -t $(( minutes * 60 ))
fi
rm -rf "${d}"
