#!/usr/bin/env python3
"""sdr_usbreset.py : Airspy を USB レベルでリセットする(抜き差し相当)

Airspy がハングして「デバイスは開けるがストリームが来ない」「録音が0秒で
終わる」状態になったとき、物理的な抜き差しで復旧することがある。
これをソフトウェアから行う(USBDEVFS_RESET ioctl)。

デバイスノード(/dev/bus/usb/BBB/DDD)に書き込み権限があれば root 不要
(udev ルールで plugdev に開放してあれば一般ユーザーで動く)。

使い方:
  ./sdr_usbreset.py                    # Airspy(1d50:60a1)を探してリセット(1台のとき)
  ./sdr_usbreset.py --serial 26a4...   # 指定シリアルの1台だけリセット(複数台のとき)
  ./sdr_usbreset.py --check            # リセットせず、見つかる Airspy とシリアルを表示

複数台つながっていてシリアルを指定しなかった場合は、どれをリセットすべきか
分からないので何もしない(録音中のもう1台を巻き込まないため)。

終了コード: 0=成功 / 1=デバイスが見つからない / 2=リセット失敗(権限など)
"""
import fcntl
import os
import sys
import time
from pathlib import Path

VENDOR, PRODUCT = "1d50", "60a1"          # Airspy Mini / R2
USBDEVFS_RESET = 0x5514                   # _IO('U', 20)


def norm_serial(s):
    """'AIRSPY SN:1111111111111111' / '0x26A4...' / '26a4...' を同じ形に"""
    s = (s or "").strip().lower()
    for pre in ("airspy sn:", "0x"):
        if s.startswith(pre):
            s = s[len(pre):]
    return s.lstrip("0") or "0"


def find_airspys():
    """sysfs から Airspy を探し、[(busnum, devnum, sysfsパス, シリアル), ...] を返す"""
    found = []
    for dev in sorted(Path("/sys/bus/usb/devices").glob("*")):
        try:
            vid = (dev / "idVendor").read_text().strip()
            pid = (dev / "idProduct").read_text().strip()
        except (OSError, FileNotFoundError):
            continue
        if vid == VENDOR and pid == PRODUCT:
            try:
                serial = (dev / "serial").read_text().strip()
            except (OSError, FileNotFoundError):
                serial = ""
            bus = int((dev / "busnum").read_text())
            num = int((dev / "devnum").read_text())
            found.append((bus, num, dev, serial))
    return found


def pick(found, want):
    """want(正規化済みシリアル)に合う1台。want が空なら1台だけのときのみ"""
    if want:
        for f in found:
            if norm_serial(f[3]) == want:
                return f
        return None
    return found[0] if len(found) == 1 else None


def main():
    args = sys.argv[1:]
    check_only = "--check" in args
    want = ""
    if "--serial" in args:
        i = args.index("--serial")
        if i + 1 >= len(args):
            print("--serial にシリアル番号を指定してください", file=sys.stderr)
            return 2
        want = norm_serial(args[i + 1])

    found = find_airspys()
    if not found:
        print("Airspy が USB 上に見つかりません(接続・電源を確認)", file=sys.stderr)
        return 1
    if check_only:
        for bus, num, sysdev, serial in found:
            print(f"Airspy: /dev/bus/usb/{bus:03d}/{num:03d} ({sysdev.name}) "
                  f"シリアル {norm_serial(serial) if serial else '(不明)'}")
        if want and not pick(found, want):
            print(f"シリアル {want} の Airspy は見つかりません", file=sys.stderr)
            return 1
        return 0

    target = pick(found, want)
    if target is None:
        if want:
            print(f"シリアル {want} の Airspy が見つかりません"
                  f"(接続中: {', '.join(norm_serial(f[3]) for f in found)})",
                  file=sys.stderr)
            return 1
        print(f"Airspy が{len(found)}台あります。--serial でリセットする1台を"
              "指定してください", file=sys.stderr)
        return 2
    bus, num, sysdev, serial = target
    node = f"/dev/bus/usb/{bus:03d}/{num:03d}"
    label = f"シリアル {norm_serial(serial)}" if serial else sysdev.name
    print(f"Airspy: {node} ({label})")
    try:
        fd = os.open(node, os.O_WRONLY)
    except PermissionError:
        print(f"{node} に書き込めません。udev ルール(plugdev)と所属グループを確認",
              file=sys.stderr)
        return 2
    try:
        fcntl.ioctl(fd, USBDEVFS_RESET, 0)
    except OSError as e:
        print(f"リセット失敗: {e}", file=sys.stderr)
        return 2
    finally:
        os.close(fd)
    # 再列挙を待つ(デバイス番号が変わることがある)
    key = norm_serial(serial) if serial else ""
    for _ in range(20):
        time.sleep(0.5)
        again = [f for f in find_airspys()
                 if not key or norm_serial(f[3]) == key]
        if again:
            b, n, _, _ = again[0]
            print(f"リセット完了: /dev/bus/usb/{b:03d}/{n:03d}")
            return 0
    print("リセット後に再認識されません。物理的な抜き差しを試してください",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
