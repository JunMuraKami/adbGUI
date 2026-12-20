# AFG - ADB / Fastboot GUI

Windows 向けの adb / fastboot 操作用 GUI ツールです (Python + PyQt6)。

## 主な機能

- adb / fastboot の端末を自動で検出 (3 秒ごと)。コードネームと fastboot の active slot も表示
- 再起動: reboot / recovery / bootloader / fastbootd (adb・fastboot のモードを自動判別)
- 端末情報の保存: `adb shell getprop` / `fastboot getvar all` をテキストファイルに保存
- PC → 端末: ドラッグ&ドロップで `adb push` (送信後にサイズを確認)
- 端末 → PC: フォルダ内のファイルをパターン検索 (例: `magisk*.img`) して `adb pull`
- アプリ: 一覧の表示・絞り込み・アンインストール (`pm uninstall --user 0` にも対応)
- パーティションダンプ (su): `/dev/block/by-name/` のパーティション一覧から、チェックしたものを `dd` で `.img` に保存
  - まとめて選択: boot のみ (`boot*` / `init_boot*`) / すべて (`cache*` / `userdata*` / `sd*` を除く)
  - ダンプ先: 端末内のフォルダ (既定 `/sdcard/backup`)、または PC のフォルダ (端末の空き容量を使わずに直接転送)
  - 検証: 端末内のファイルは `cmp`、PC のファイルは MD5 で元のパーティションと比べ、結果を `md5.txt` に保存
  - root 化 (Magisk など) された端末が必要です
- 任意の adb / fastboot コマンドの実行

## 使い方

[Releases](../../releases) から `AFG.exe` をダウンロードして実行します。adb / fastboot を同梱しているので、Python や platform-tools のインストールは不要です。

ソースから動かす場合:

```
pip install -r requirements.txt
python adb_gui.py
```

adb / fastboot は「指定したフォルダ → `adb_gui.py` の横の `platform-tools` → PATH」の順に探します。

## ビルド

`build_exe.bat` を実行すると、platform-tools を Google から取得し、PyInstaller で `dist\adb_gui.exe` (1 ファイル) を作ります。

## 注意

flash / erase、システムアプリの削除、パーティションの操作は端末を起動できなくするおそれがあります。自己責任で使ってください。

## ライセンス

[MIT License](LICENSE)

配布している exe には、次のものが同梱されています。これらにはそれぞれのライセンスが適用されます。
- Android SDK Platform-Tools (adb / fastboot): Google
- Qt 6 / PyQt6: LGPL / GPL (PyQt6 は GPL v3)
