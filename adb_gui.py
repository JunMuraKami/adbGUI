#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ADB / Fastboot GUI (Windows向け, PyQt6)

機能
- adb / fastboot の端末を自動認識 (3秒ごとに更新)
- ドラッグ&ドロップで、指定した端末フォルダへファイルを送信 (adb push)
- 端末フォルダ内のファイルをパターン検索し、PCの指定フォルダへコピー (adb pull)
  例: /sdcard/Download の magisk*.img
- reboot / recovery / bootloader / fastbootd への再起動
- 任意コマンド実行
- su (root) でパーティションをダンプ (boot系のみ / すべて) し、検証する
  ダンプ先は 端末内フォルダ または PCのフォルダ
"""
import fnmatch
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading

from PyQt6.QtCore import QObject, QSettings, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def app_dir():
    """adb_gui.py のあるフォルダ (exe化した場合は exe のあるフォルダ)"""
    path = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    return os.path.dirname(path)


_bundled_tools_dir = None


def bundled_tools_dir():
    """exeに同梱した platform-tools を、書き込み可能な固定の場所へ展開して返す。
    (onefile exeの一時展開先のまま使うと、adbサーバーが常駐してファイルを掴み、
     終了時に一時フォルダを消せないため。)  同梱が無い場合は None。"""
    global _bundled_tools_dir
    if _bundled_tools_dir is not None:
        return _bundled_tools_dir or None
    _bundled_tools_dir = ""
    src = os.path.join(getattr(sys, "_MEIPASS", ""), "platform-tools")
    if not (getattr(sys, "frozen", False) and os.path.isdir(src)):
        return None
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    dest = os.path.join(base, "adb_gui", "platform-tools")
    try:
        # 同梱版が変わったとき (ファイルのサイズ合計が違うとき) だけ入れ替える
        def total(p):
            return sum(
                os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs
            )

        if not os.path.isdir(dest) or total(dest) != total(src):
            shutil.copytree(src, dest, dirs_exist_ok=True)
    except OSError:
        # 展開先が使用中などで失敗しても、既にあるものがあればそれを使う
        if not os.path.isdir(dest):
            return None
    _bundled_tools_dir = dest
    return dest


class Bus(QObject):
    """スレッドからUIへ通知するためのシグナル"""

    log = pyqtSignal(str)
    devices = pyqtSignal(list)
    matches = pyqtSignal(list)
    partitions = pyqtSignal(str, list)
    packages = pyqtSignal(list)


class DropLabel(QLabel):
    """ファイル/フォルダをドロップできる領域"""

    dropped = pyqtSignal(list)

    def __init__(self, text):
        super().__init__(text)
        self.setAcceptDrops(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(120)
        self.setStyleSheet(
            "QLabel { border: 2px dashed #888; border-radius: 8px; font-size: 14px; }"
        )

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.dropped.emit(paths)
            e.acceptProposedAction()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ADB / Fastboot GUI")
        # 初期サイズ: 画面の高さに収まる範囲で大きめに (前回のサイズが保存されていればそれを使う)
        screen = QApplication.primaryScreen()
        avail_h = screen.availableGeometry().height() if screen else 900
        self.resize(900, max(480, min(980, int(avail_h * 0.9))))
        self.settings = QSettings("adb_gui", "adb_gui")
        self.bus = Bus()
        self.bus.log.connect(self.append_log)
        self.bus.devices.connect(self.on_devices)
        self.bus.matches.connect(self.on_matches)
        self.bus.packages.connect(self.on_packages)
        self.bus.partitions.connect(self.on_partitions)
        self._all_pkgs = []
        self._polling = False
        self._device_list = []
        self._codename_cache = {}
        self._slot_cache = {}
        self._dump_busy = False
        self._dump_stop = threading.Event()
        self._dump_proc = None
        self._dump_parts = []  # [(名前, サイズ or None, リンク先なし)]
        self._dump_serial = None
        self._dump_checked = None  # 前回チェックした名前 (None=未保存)

        self._build_ui()
        self._load_settings()
        self.refresh_tool_status()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(3000)
        self.poll()

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)

        # ツール
        g = QGroupBox("platform-tools (adb / fastboot)")
        h = QHBoxLayout(g)
        self.tools_edit = QLineEdit()
        self.tools_edit.setPlaceholderText(
            "platform-tools フォルダ (空欄なら exe横のplatform-tools → PATH の順に探します)"
        )
        self.tools_edit.editingFinished.connect(self.refresh_tool_status)
        b = QPushButton("参照...")
        b.clicked.connect(self.browse_tools)
        self.tool_status = QLabel("")
        # パスが長くてもウィンドウの幅を押し広げないようにする (全体はツールチップで見られる)
        self.tool_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        h.addWidget(self.tools_edit, 1)
        h.addWidget(b)
        v.addWidget(g)
        v.addWidget(self.tool_status)

        # 端末
        g = QGroupBox("端末")
        h = QHBoxLayout(g)
        self.dev_combo = QComboBox()
        self.dev_combo.setMinimumWidth(420)
        self.dev_combo.setPlaceholderText("端末を選択してください")
        b = QPushButton("再検出")
        b.clicked.connect(self.manual_refresh)
        h.addWidget(self.dev_combo, 1)
        h.addWidget(b)
        v.addWidget(g)

        # 再起動
        g = QGroupBox("再起動 (adbモード/fastbootモードを自動で判別)")
        h = QHBoxLayout(g)
        for label, args in [
            ("reboot", ["reboot"]),
            ("reboot recovery", ["reboot", "recovery"]),
            ("reboot bootloader", ["reboot", "bootloader"]),
            ("reboot fastboot (fastbootd)", ["reboot", "fastboot"]),
        ]:
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, a=args: self.do_reboot(a))
            h.addWidget(b)
        v.addWidget(g)

        # 端末情報の取得
        g = QGroupBox("端末情報を取得して保存 (このプログラムのフォルダへ出力)")
        h = QHBoxLayout(g)
        b = QPushButton("adb: getprop を保存")
        b.clicked.connect(self.do_getprop)
        h.addWidget(b)
        b = QPushButton("fastboot: getvar all を保存")
        b.clicked.connect(self.do_getvar_all)
        h.addWidget(b)
        h.addWidget(QLabel("ファイル名  adb: 機種名_シリアル.txt / fastboot: コードネーム_シリアル.txt"))
        h.addStretch(1)
        v.addWidget(g)

        # タブ
        tabs = QTabWidget()
        # 各タブはスクロール式にする (画面が小さいPCでもウィンドウを縮められ、ログが画面外に出ないように)
        for page, label in [
            (self._build_push_tab(), "PC → 端末 (ドラッグ&ドロップ)"),
            (self._build_pull_tab(), "端末 → PC (コピー)"),
            (self._build_apps_tab(), "アプリ"),
            (self._build_dump_tab(), "パーティションダンプ (su)"),
            (self._build_cmd_tab(), "コマンド"),
        ]:
            tabs.addTab(self._scrollable(page), label)

        # ログ (タブとの境目をドラッグして、上下の広さを自由に変えられる)
        log_box = QWidget()
        lv = QVBoxLayout(log_box)
        lv.setContentsMargins(0, 0, 0, 0)
        h = QHBoxLayout()
        h.addWidget(QLabel("ログ"))
        h.addStretch(1)
        b = QPushButton("クリア")
        b.clicked.connect(lambda: self.log_view.clear())
        h.addWidget(b)
        lv.addLayout(h)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setStyleSheet("font-family: Consolas, monospace;")
        self.log_view.setMinimumHeight(60)
        lv.addWidget(self.log_view, 1)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(tabs)
        self.splitter.addWidget(log_box)
        self.splitter.setStretchFactor(0, 4)  # 広げたときはタブ側を優先して広げる
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([720, 110])
        v.addWidget(self.splitter, 1)

    @staticmethod
    def _scrollable(widget):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        area.setWidget(widget)
        area.setMinimumHeight(80)
        return area

    def _fit_to_screen(self):
        """ウィンドウが画面 (タスクバーを除く) からはみ出していたら、収まるように縮めて移動する"""
        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            return
        avail = screen.availableGeometry()
        frame = self.frameGeometry()
        extra_w = frame.width() - self.width()
        extra_h = frame.height() - self.height()  # タイトルバーと枠の分
        w = min(self.width(), avail.width() - extra_w)
        h = min(self.height(), avail.height() - extra_h)
        if (w, h) != (self.width(), self.height()):
            self.resize(w, h)
        frame = self.frameGeometry()
        x = min(max(frame.x(), avail.left()), avail.right() - frame.width() + 1)
        y = min(max(frame.y(), avail.top()), avail.bottom() - frame.height() + 1)
        if (x, y) != (frame.x(), frame.y()):
            self.move(x, y)

    def showEvent(self, e):
        super().showEvent(e)
        if not getattr(self, "_fitted", False):
            self._fitted = True
            QTimer.singleShot(0, self._fit_to_screen)

    def _build_push_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        h = QHBoxLayout()
        h.addWidget(QLabel("端末側の送り先フォルダ:"))
        self.push_dest = QLineEdit("/sdcard/Download")
        h.addWidget(self.push_dest, 1)
        v.addLayout(h)
        self.drop = DropLabel("ここにファイル/フォルダをドロップすると\n上の端末フォルダへ送信します")
        self.drop.dropped.connect(self.push_files)
        v.addWidget(self.drop)
        b = QPushButton("ファイルを選んで送信...")
        b.clicked.connect(self.pick_and_push)
        v.addWidget(b)
        v.addStretch(1)
        return w

    def _build_pull_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        h = QHBoxLayout()
        h.addWidget(QLabel("端末側フォルダ:"))
        self.pull_src = QLineEdit("/sdcard/Download")
        h.addWidget(self.pull_src, 1)
        h.addWidget(QLabel("ファイル名パターン:"))
        self.pull_pattern = QLineEdit("magisk*.img")
        h.addWidget(self.pull_pattern, 1)
        b = QPushButton("検索")
        b.clicked.connect(self.search_remote)
        h.addWidget(b)
        v.addLayout(h)

        self.match_list = QListWidget()
        self.match_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        v.addWidget(self.match_list, 1)

        h = QHBoxLayout()
        h.addWidget(QLabel("PC側の保存先フォルダ:"))
        self.pull_dest = QLineEdit()
        h.addWidget(self.pull_dest, 1)
        b = QPushButton("参照...")
        b.clicked.connect(self.browse_pull_dest)
        h.addWidget(b)
        v.addLayout(h)

        b = QPushButton("PCへコピー (選択したファイル。未選択なら一覧すべて)")
        b.clicked.connect(self.pull_files)
        v.addWidget(b)
        return w

    def _build_apps_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        h = QHBoxLayout()
        self.pkg_kind = QComboBox()
        # (表示名, pm list packages のオプション)
        for label, flag in [
            ("ユーザーアプリ", "-3"),
            ("システムアプリ", "-s"),
            ("すべて", ""),
            ("無効化されたアプリ", "-d"),
        ]:
            self.pkg_kind.addItem(label, flag)
        self.pkg_kind.currentIndexChanged.connect(self.on_pkg_kind_changed)
        b = QPushButton("一覧を取得")
        b.clicked.connect(self.refresh_packages)
        self.pkg_filter = QLineEdit()
        self.pkg_filter.setPlaceholderText("パッケージ名で絞り込み (例: google)")
        self.pkg_filter.textChanged.connect(self.apply_pkg_filter)
        h.addWidget(self.pkg_kind)
        h.addWidget(b)
        h.addWidget(self.pkg_filter, 1)
        v.addLayout(h)

        self.pkg_list = QListWidget()
        self.pkg_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.pkg_list.setMinimumHeight(180)
        v.addWidget(self.pkg_list, 1)
        self.pkg_count = QLabel("")
        v.addWidget(self.pkg_count)

        h = QHBoxLayout()
        self.pkg_mode = QComboBox()
        self.pkg_mode.addItem("通常のアンインストール (adb uninstall)", 0)
        self.pkg_mode.addItem("現在のユーザーから削除 (pm uninstall --user 0)  ※システムアプリ向け", 1)
        self.pkg_keep = QCheckBox("データとキャッシュを残す (-k)")
        self.pkg_confirm = QCheckBox("実行前に確認する")
        self.pkg_confirm.setChecked(True)
        h.addWidget(self.pkg_mode, 1)
        h.addWidget(self.pkg_keep)
        h.addWidget(self.pkg_confirm)
        v.addLayout(h)

        b = QPushButton("選択したアプリをアンインストール")
        b.clicked.connect(self.uninstall_selected)
        v.addWidget(b)
        note = QLabel(
            "Ctrl / Shift で複数選択。システムアプリを消すと端末が起動しなくなる恐れがあります。\n"
            "「現在のユーザーから削除」は adb shell cmd package install-existing <パッケージ名> で戻せます。"
        )
        note.setStyleSheet("color: #777;")
        v.addWidget(note)
        return w

    def _build_dump_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        h = QHBoxLayout()
        b = QPushButton("パーティション一覧を取得")
        b.clicked.connect(self.dump_list)
        h.addWidget(b)
        self.dump_filter = QLineEdit()
        self.dump_filter.setPlaceholderText("名前で絞り込み (例: vbmeta)")
        self.dump_filter.textChanged.connect(self.apply_dump_filter)
        h.addWidget(self.dump_filter, 1)
        v.addLayout(h)

        h = QHBoxLayout()
        h.addWidget(QLabel("まとめて選択:"))
        for label, kind in [
            ("boot のみ (boot* / init_boot*)", "boot"),
            ("すべて (cache* / userdata* / sd* を除く)", "all"),
            ("表示中をすべて", "shown"),
            ("選択解除", "none"),
        ]:
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, k=kind: self.dump_check(k))
            h.addWidget(b)
        h.addStretch(1)
        v.addLayout(h)

        self.dump_list_w = QListWidget()
        self.dump_list_w.setMinimumHeight(160)
        self.dump_list_w.setStyleSheet("font-family: Consolas, monospace;")
        self.dump_list_w.itemChanged.connect(self.update_dump_count)
        v.addWidget(self.dump_list_w, 1)
        self.dump_count = QLabel("「パーティション一覧を取得」を押すと、ここに一覧が出ます")
        v.addWidget(self.dump_count)

        g = QGroupBox("ダンプ先")
        gv = QVBoxLayout(g)
        h = QHBoxLayout()
        self.dump_to_dev = QRadioButton("端末内フォルダ:")
        self.dump_dev_dir = QLineEdit(self.DUMP_DEV_DEFAULT)
        h.addWidget(self.dump_to_dev)
        h.addWidget(self.dump_dev_dir, 1)
        gv.addLayout(h)
        h = QHBoxLayout()
        self.dump_to_pc = QRadioButton("PCのフォルダ:")
        self.dump_pc_dir = QLineEdit()
        b = QPushButton("参照...")
        b.clicked.connect(self.browse_dump_pc_dir)
        h.addWidget(self.dump_to_pc)
        h.addWidget(self.dump_pc_dir, 1)
        h.addWidget(b)
        gv.addLayout(h)
        self.dump_to_dev.setChecked(True)
        v.addWidget(g)

        h = QHBoxLayout()
        b = QPushButton("チェックしたものをダンプ")
        b.clicked.connect(self.dump_start)
        h.addWidget(b)
        b = QPushButton("チェックしたものを検証")
        b.clicked.connect(self.dump_verify)
        h.addWidget(b)
        b = QPushButton("中止")
        b.clicked.connect(self.dump_cancel)
        h.addWidget(b)
        v.addLayout(h)

        note = QLabel(
            "adbモードの端末で su (Magisk等) が必要です。初回は端末側でroot権限の許可ダイアログを承認してください。\n"
            "/dev/block/by-name/ のチェックしたパーティションを dd で <名前>.img として保存します。"
            "灰色の項目 (cache / userdata / sd*) は通常バックアップしないものです。\n"
            "検証: 端末内フォルダ → cmp で比較 / PCのフォルダ → 端末側とPC側のMD5を比較し、ダンプ先の md5.txt に書き出します。\n"
            "super などの大きなパーティションは時間と空き容量が必要です。"
        )
        note.setStyleSheet("color: #777;")
        note.setWordWrap(True)
        v.addWidget(note)
        return w

    def _build_cmd_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        h = QHBoxLayout()
        self.cmd_tool = QComboBox()
        self.cmd_tool.addItems(["adb", "fastboot"])
        self.cmd_args = QLineEdit()
        self.cmd_args.setPlaceholderText("例: shell getprop ro.product.model   /   getvar all")
        self.cmd_args.returnPressed.connect(self.run_custom)
        b = QPushButton("実行")
        b.clicked.connect(self.run_custom)
        h.addWidget(self.cmd_tool)
        h.addWidget(self.cmd_args, 1)
        h.addWidget(b)
        v.addLayout(h)
        v.addWidget(QLabel("選択中の端末があれば自動で -s <シリアル> を付けて実行します。\n"
                           "flash や erase などはそのまま実行されるので注意してください。"))
        v.addStretch(1)
        return w

    # ------------------------------------------------------ settings
    def _load_settings(self):
        s = self.settings
        self.tools_edit.setText(s.value("tools", "", str))
        self.push_dest.setText(s.value("push_dest", "/sdcard/Download", str))
        self.pull_src.setText(s.value("pull_src", "/sdcard/Download", str))
        self.pull_pattern.setText(s.value("pull_pattern", "magisk*.img", str))
        # PC側の保存先: 未設定ならこのプログラムのあるフォルダ
        self.pull_dest.setText(s.value("pull_dest", "", str) or app_dir())
        self.dump_dev_dir.setText(s.value("dump_dev_dir", "", str) or self.DUMP_DEV_DEFAULT)
        checked = s.value("dump_checked", None)
        if checked is not None:
            self._dump_checked = [checked] if isinstance(checked, str) else list(checked)
        self.dump_pc_dir.setText(s.value("dump_pc_dir", "", str) or os.path.join(app_dir(), "backup"))
        (self.dump_to_pc if s.value("dump_dest", "device", str) == "pc" else self.dump_to_dev).setChecked(True)
        # ウィンドウの大きさと、タブ/ログの分割位置を復元
        try:
            geo = s.value("geometry")
            if geo:
                self.restoreGeometry(geo)
            sizes = s.value("splitter")
            if sizes:
                self.splitter.setSizes([int(x) for x in sizes])
        except (TypeError, ValueError):
            pass

    def _save_settings(self):
        s = self.settings
        s.setValue("tools", self.tools_edit.text())
        s.setValue("push_dest", self.push_dest.text())
        s.setValue("pull_src", self.pull_src.text())
        s.setValue("pull_pattern", self.pull_pattern.text())
        s.setValue("pull_dest", self.pull_dest.text())
        if self._dump_parts:
            s.setValue("dump_checked", [n for n, _ in self.checked_dump_parts()] or "")
        s.setValue("dump_dev_dir", self.dump_dev_dir.text())
        s.setValue("dump_pc_dir", self.dump_pc_dir.text())
        s.setValue("dump_dest", "pc" if self.dump_to_pc.isChecked() else "device")

    def closeEvent(self, e):
        self._save_settings()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.sizes())
        super().closeEvent(e)

    # ------------------------------------------------------- helpers
    def append_log(self, text):
        self.log_view.appendPlainText(text)

    def log(self, text):
        self.bus.log.emit(text)

    def find_tool(self, name):
        exe = name + (".exe" if os.name == "nt" else "")
        cands = []
        folder = self.tools_edit.text().strip()
        if folder:
            cands.append(os.path.join(folder, exe))
        base = app_dir()
        cands.append(os.path.join(base, "platform-tools", exe))
        cands.append(os.path.join(base, exe))
        bundled = bundled_tools_dir()
        if bundled:
            cands.append(os.path.join(bundled, exe))
        for c in cands:
            if os.path.isfile(c):
                return c
        return shutil.which(name)

    def refresh_tool_status(self):
        a = self.find_tool("adb")
        f = self.find_tool("fastboot")
        text = f"adb: {a or '見つかりません'}    fastboot: {f or '見つかりません'}"
        self.tool_status.setText(text)
        self.tool_status.setToolTip(text.replace("    ", "\n"))

    def browse_tools(self):
        d = QFileDialog.getExistingDirectory(self, "platform-tools フォルダを選択")
        if d:
            self.tools_edit.setText(os.path.normpath(d))
            self.refresh_tool_status()
            self.poll()

    def browse_pull_dest(self):
        d = QFileDialog.getExistingDirectory(self, "保存先フォルダを選択")
        if d:
            self.pull_dest.setText(os.path.normpath(d))

    def run_cmd(self, args, timeout=None, cwd=None):
        try:
            p = subprocess.run(
                args,
                capture_output=True,
                timeout=timeout,
                cwd=cwd,
                creationflags=CREATE_NO_WINDOW,
            )
        except FileNotFoundError:
            return 127, "実行ファイルが見つかりません: " + str(args[0])
        except subprocess.TimeoutExpired:
            return 124, "タイムアウトしました"
        out = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, out.decode("utf-8", errors="replace")

    def run_in_thread(self, fn):
        def wrapper():
            try:
                fn()
            except Exception as ex:  # noqa: BLE001
                self.log(f"エラー: {ex}")

        threading.Thread(target=wrapper, daemon=True).start()

    # --------------------------------------------------- device list
    def poll(self):
        if self._polling:
            return
        self._polling = True
        threading.Thread(target=self._poll_worker, daemon=True).start()

    def manual_refresh(self):
        """再検出ボタン: スロット情報も取り直す"""
        self._slot_cache.clear()
        self.poll()

    def _poll_worker(self):
        try:
            devs = []
            for mode, listing in (("adb", ["devices"]), ("fastboot", ["devices"])):
                tool = self.find_tool(mode)
                if not tool:
                    continue
                rc, out = self.run_cmd([tool] + listing, timeout=15)
                for line in out.splitlines():
                    parts = line.strip().split("\t")
                    if len(parts) == 2 and parts[0] and not line.startswith("*"):
                        state = parts[1].strip()
                        code = self.get_codename(mode, parts[0], state)
                        slot = self.get_slot(parts[0]) if mode == "fastboot" else ""
                        devs.append((mode, parts[0], state, code, slot))
            # fastboot から消えた端末のスロット情報は捨てる (再接続時に取り直す)
            alive = {d[1] for d in devs if d[0] == "fastboot"}
            for s in list(self._slot_cache):
                if s not in alive:
                    self._slot_cache.pop(s, None)
            self.bus.devices.emit(devs)
        finally:
            self._polling = False

    def get_slot(self, serial):
        """fastboot の active slot を取得 (getvar current-slot)。
        端末ごとにキャッシュする。毎回の検出で問い合わせると、flash 等の実行中の
        fastboot と USB で競合しかねないため。更新するのは、再検出ボタン・
        fastbootコマンド実行後・端末が一度消えて再接続したとき。
        A/B非対応の端末は 'なし'、取得に失敗したときは '?' (キャッシュせず再試行)。"""
        if serial in self._slot_cache:
            return self._slot_cache[serial]
        tool = self.find_tool("fastboot")
        if not tool:
            return "?"
        rc, out = self.run_cmd([tool, "-s", serial, "getvar", "current-slot"], timeout=10)
        slot = ""
        for ln in out.splitlines():
            t = ln.strip()
            if t.lower().startswith("current-slot:"):
                slot = t.split(":", 1)[1].strip().lstrip("_")
                break
        if slot:
            self._slot_cache[serial] = slot
            return slot
        if "not found" in out.lower() or "unknown var" in out.lower():
            self._slot_cache[serial] = "なし"
            return "なし"
        return "?"

    def get_codename(self, mode, serial, state):
        """コードネーム取得 (adb: ro.product.device / fastboot: getvar product)。
        取得できた値はキャッシュし、失敗時は '?' を返す (次回の検出で再試行)。"""
        key = (mode, serial)
        if key in self._codename_cache:
            return self._codename_cache[key]
        tool = self.find_tool(mode)
        if not tool:
            return "?"
        name = ""
        if mode == "adb":
            if state != "device":  # unauthorized / offline などは取得不可
                return "?"
            rc, out = self.run_cmd(
                [tool, "-s", serial, "shell", "getprop ro.product.device"], timeout=10
            )
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            if rc == 0 and lines:
                name = lines[-1]
        else:
            rc, out = self.run_cmd([tool, "-s", serial, "getvar", "product"], timeout=10)
            for ln in out.splitlines():
                if ln.strip().lower().startswith("product:"):
                    name = ln.split(":", 1)[1].strip()
                    break
        if name:
            self._codename_cache[key] = name
            return name
        return "?"

    def on_devices(self, devs):
        if devs == self._device_list:
            return
        prev = self.current_device()
        self._device_list = devs
        self.dev_combo.clear()
        for mode, serial, state, code, slot in devs:
            text = f"{code}   {serial}   [{mode}: {state}]"
            if mode == "fastboot":
                text += f"   active slot: {slot}"
            self.dev_combo.addItem(text, (mode, serial, state, code, slot))
        # 選択の引き継ぎ: シリアルで照合 (adb→fastbootに再起動しても追従)。
        # 選択中の端末が消えたら別の端末へ移さず未選択にする。
        # 以前の選択がなければ、1台のときだけ自動選択する。
        idx = -1
        if prev:
            for i in range(self.dev_combo.count()):
                if self.dev_combo.itemData(i)[1] == prev[1]:
                    idx = i
                    break
            if idx < 0:
                self.append_log(
                    f"選択中の端末 {prev[3]} {prev[1]} が見つかりません。選択を解除しました"
                )
        elif len(devs) == 1:
            idx = 0
        self.dev_combo.setCurrentIndex(idx)
        if devs:
            self.append_log(
                "端末を検出: "
                + ", ".join(
                    f"{c} {s}({m}:{st}" + (f", slot {sl}" if m == "fastboot" else "") + ")"
                    for m, s, st, c, sl in devs
                )
            )
        else:
            self.append_log("端末が見つかりません")

    def current_device(self):
        i = self.dev_combo.currentIndex()
        return self.dev_combo.itemData(i) if i >= 0 else None

    def require_device(self, mode=None):
        d = self.current_device()
        if not d:
            QMessageBox.warning(self, "端末なし", "端末が選択されていません。")
            return None
        if mode and d[0] != mode:
            QMessageBox.warning(
                self, "モード違い", f"この操作は {mode} モードの端末が必要です (現在: {d[0]})。"
            )
            return None
        if d[0] == "adb" and d[2] == "unauthorized":
            QMessageBox.warning(
                self, "未許可", "端末側でUSBデバッグの許可ダイアログを承認してください。"
            )
            return None
        return d

    # ----------------------------------------------------- reboot
    def do_reboot(self, args):
        d = self.require_device()
        if not d:
            return
        mode, serial = d[0], d[1]
        tool = self.find_tool(mode)
        if not tool:
            QMessageBox.warning(self, "ツールなし", f"{mode} が見つかりません。")
            return
        cmd = [tool, "-s", serial] + args

        def job():
            self.log("$ " + " ".join([mode] + cmd[1:]))
            rc, out = self.run_cmd(cmd, timeout=60)
            if out.strip():
                self.log(out.strip())
            self.log("完了" if rc == 0 else f"失敗 (code {rc})")

        self.run_in_thread(job)

    # ------------------------------------------------- getvar all
    @staticmethod
    def safe_filename_part(text):
        """Windowsのファイル名に使えない文字や空白を _ に置き換える"""
        s = re.sub(r'[<>:"/\\|?*\s\x00-\x1f]+', "_", text).strip("._")
        return s or "unknown"

    def do_getvar_all(self):
        d = self.require_device("fastboot")
        if not d:
            return
        tool = self.find_tool("fastboot")
        if not tool:
            QMessageBox.warning(self, "ツールなし", "fastboot が見つかりません。")
            return
        serial, code = d[1], d[3]
        path = os.path.join(
            app_dir(),
            f"{self.safe_filename_part(code)}_{self.safe_filename_part(serial)}.txt",
        )

        def job():
            self.log(f"$ fastboot -s {serial} getvar all")
            rc, out = self.run_cmd([tool, "-s", serial, "getvar", "all"], timeout=120)
            if rc != 0 or not out.strip():
                self.log(out.strip() or "出力がありません")
                self.log(f"getvar all に失敗しました (code {rc})。ファイルは保存していません")
                return
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(out)
            n = len([ln for ln in out.splitlines() if ln.strip()])
            self.log(f"getvar all の結果 ({n} 行) を保存しました: {path}")

        self.run_in_thread(job)

    # ---------------------------------------------------- getprop
    def do_getprop(self):
        d = self.require_device("adb")
        if not d:
            return
        tool = self.find_tool("adb")
        if not tool:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        serial, code = d[1], d[3]

        def job():
            self.log(f"$ adb -s {serial} shell getprop")
            rc, out = self.run_cmd([tool, "-s", serial, "shell", "getprop"], timeout=60)
            out = out.replace("\r\r\n", "\n").replace("\r\n", "\n")
            if rc != 0 or not out.strip():
                self.log(out.strip() or "出力がありません")
                self.log(f"getprop に失敗しました (code {rc})。ファイルは保存していません")
                return
            # 機種名は ro.product.model。取れなければコードネームで代用する
            m = re.search(r"^\[ro\.product\.model\]: \[(.*)\]\s*$", out, re.M)
            model = m.group(1).strip() if m and m.group(1).strip() else code
            path = os.path.join(
                app_dir(),
                f"{self.safe_filename_part(model)}_{self.safe_filename_part(serial)}.txt",
            )
            with open(path, "w", encoding="utf-8") as f:
                f.write(out)
            n = len([ln for ln in out.splitlines() if ln.strip()])
            self.log(f"getprop の結果 ({n} 行) を保存しました: {path}")

        self.run_in_thread(job)

    # ------------------------------------------------------- push
    def pick_and_push(self):
        files, _ = QFileDialog.getOpenFileNames(self, "送信するファイルを選択")
        if files:
            self.push_files([os.path.normpath(f) for f in files])

    def push_files(self, paths):
        d = self.require_device("adb")
        if not d:
            return
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        remote = self.push_dest.text().strip() or "/sdcard/Download"
        remote = remote.rstrip("/") + "/"
        self._save_settings()
        serial = d[1]

        def job():
            for p in paths:
                p = os.path.abspath(p)
                parent, name = os.path.split(p)
                is_file = os.path.isfile(p)
                # adb に任せると、送り先のファイル名を「ローカルパス」から adb 自身が
                # 切り出す。日本語を含むパスだと、この切り出しで名前が欠けることがある。
                # そのため (1) ファイルは送り先のファイル名まで明示して渡し、
                # (2) 日本語を含むフォルダのパスは引数に載せず、カレントを移して
                # ファイル名だけを渡す。
                if is_file:
                    dest = remote + name
                else:
                    dest = remote  # フォルダは従来どおり「送り先/フォルダ名」で作られる
                self.log(f"$ adb push {name} {dest}   (元: {parent})")
                rc, out = self.run_cmd(
                    [adb, "-s", serial, "push", name, dest], cwd=parent or None
                )
                if out.strip():
                    self.log(out.strip())
                if rc != 0:
                    self.log(f"送信失敗 (code {rc})")
                    continue
                if is_file:
                    self.verify_pushed(adb, serial, p, dest)
                else:
                    self.log("送信完了")

        self.run_in_thread(job)

    def verify_pushed(self, adb, serial, local_path, remote_file):
        """端末側に期待した名前・サイズで存在するか確認する"""
        want = os.path.getsize(local_path)
        rc, out = self.run_cmd(
            [adb, "-s", serial, "shell", f'stat -c %s "{remote_file}"'], timeout=15
        )
        got = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if rc == 0 and got == str(want):
            self.log(f"送信完了 (端末側で確認: {remote_file}, {want} バイト)")
        elif rc == 0:
            self.log(f"警告: 端末側のサイズが一致しません (PC {want} / 端末 {got}): {remote_file}")
        else:
            self.log(f"警告: 端末側に {remote_file} が見つかりません。ファイル名が変わった可能性があります")

    # ------------------------------------------------------- pull
    def search_remote(self):
        d = self.require_device("adb")
        if not d:
            return
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        src = self.pull_src.text().strip() or "/sdcard/Download"
        pat = self.pull_pattern.text().strip() or "*"
        self._save_settings()
        serial = d[1]

        def job():
            self.log(f"$ adb shell ls -1 {src}")
            rc, out = self.run_cmd([adb, "-s", serial, "shell", f'ls -1 "{src}"'], timeout=30)
            if rc != 0:
                self.log(out.strip() or f"失敗 (code {rc})")
                self.bus.matches.emit([])
                return
            names = [ln.strip() for ln in out.splitlines() if ln.strip()]
            matched = [n for n in names if fnmatch.fnmatch(n.lower(), pat.lower())]
            self.log(f"{len(matched)} 件一致 (パターン: {pat})")
            self.bus.matches.emit(matched)

        self.run_in_thread(job)

    def on_matches(self, names):
        self.match_list.clear()
        self.match_list.addItems(names)

    def pull_files(self):
        d = self.require_device("adb")
        if not d:
            return
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        dest = self.pull_dest.text().strip()
        if not dest:
            QMessageBox.warning(self, "保存先未設定", "PC側の保存先フォルダを指定してください。")
            return
        items = self.match_list.selectedItems()
        names = [i.text() for i in items] if items else [
            self.match_list.item(i).text() for i in range(self.match_list.count())
        ]
        if not names:
            QMessageBox.information(self, "対象なし", "先に「検索」でファイルを探してください。")
            return
        src = (self.pull_src.text().strip() or "/sdcard/Download").rstrip("/")
        self._save_settings()
        serial = d[1]

        def job():
            os.makedirs(dest, exist_ok=True)
            for n in names:
                remote = f"{src}/{n}"
                self.log(f"$ adb pull {remote} {dest}")
                rc, out = self.run_cmd([adb, "-s", serial, "pull", remote, dest])
                if out.strip():
                    self.log(out.strip())
                self.log("コピー完了" if rc == 0 else f"コピー失敗 (code {rc})")

        self.run_in_thread(job)

    # ------------------------------------------------------- apps
    PKG_RE = re.compile(r"^[A-Za-z0-9_.]+$")

    def list_packages(self, adb, serial, flag):
        """端末のパッケージ名一覧を返す。失敗時は (None, エラーメッセージ)"""
        cmd = "pm list packages" + (f" {flag}" if flag else "")
        rc, out = self.run_cmd([adb, "-s", serial, "shell", cmd], timeout=60)
        names = []
        for ln in out.splitlines():
            ln = ln.strip()
            if ln.startswith("package:"):
                name = ln[len("package:"):].strip()
                # 念のため、パッケージ名として正しい形のものだけ扱う
                if self.PKG_RE.match(name):
                    names.append(name)
        if rc != 0 and not names:
            return None, out.strip() or f"code {rc}"
        return sorted(set(names)), ""

    def on_pkg_kind_changed(self):
        # システムアプリ表示のときは、削除方法を「現在のユーザーから削除」にしておく
        self.pkg_mode.setCurrentIndex(1 if self.pkg_kind.currentData() == "-s" else 0)

    def refresh_packages(self):
        d = self.require_device("adb")
        if not d:
            return
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        serial = d[1]
        flag = self.pkg_kind.currentData()

        def job():
            self.log(f"$ adb -s {serial} shell pm list packages {flag}".rstrip())
            names, err = self.list_packages(adb, serial, flag)
            if names is None:
                self.log("一覧の取得に失敗しました: " + err)
                return
            self.log(f"{len(names)} 件のアプリを取得しました")
            self.bus.packages.emit(names)

        self.run_in_thread(job)

    def on_packages(self, names):
        self._all_pkgs = names
        self.apply_pkg_filter()

    def apply_pkg_filter(self):
        key = self.pkg_filter.text().strip().lower()
        shown = [n for n in self._all_pkgs if key in n.lower()]
        self.pkg_list.clear()
        self.pkg_list.addItems(shown)
        self.pkg_count.setText(f"表示 {len(shown)} 件 / 取得 {len(self._all_pkgs)} 件")

    def uninstall_selected(self):
        d = self.require_device("adb")
        if not d:
            return
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return
        pkgs = [i.text() for i in self.pkg_list.selectedItems()]
        if not pkgs:
            QMessageBox.information(self, "未選択", "アンインストールするアプリを選択してください。")
            return
        user0 = self.pkg_mode.currentData() == 1
        keep = self.pkg_keep.isChecked()
        flag = self.pkg_kind.currentData()
        serial = d[1]
        if self.pkg_confirm.isChecked():
            shown = "\n".join(pkgs[:15]) + (f"\n... 他 {len(pkgs) - 15} 件" if len(pkgs) > 15 else "")
            how = "現在のユーザーから削除" if user0 else "アンインストール"
            keep_note = "" if keep else "\nアプリのデータも消えます。"
            r = QMessageBox.question(
                self,
                "確認",
                f"{d[3]} ({serial}) の次の {len(pkgs)} 件を{how}します。{keep_note}\n\n{shown}",
            )
            if r != QMessageBox.StandardButton.Yes:
                return

        def job():
            ok = 0
            for pkg in pkgs:
                if user0:
                    cmd = [adb, "-s", serial, "shell", "pm", "uninstall", "--user", "0"]
                else:
                    cmd = [adb, "-s", serial, "uninstall"]
                if keep:
                    cmd.append("-k")
                cmd.append(pkg)
                self.log("$ " + " ".join(["adb"] + cmd[1:]))
                rc, out = self.run_cmd(cmd, timeout=120)
                text = out.strip()
                if "success" in text.lower():
                    ok += 1
                    self.log(f"削除しました: {pkg}")
                else:
                    self.log(f"失敗: {pkg}  {text}")
                    if not user0:
                        self.log("  (システムアプリは「現在のユーザーから削除」を選ぶと消せることがあります)")
            self.log(f"アンインストール完了: 成功 {ok} 件 / 失敗 {len(pkgs) - ok} 件")
            names, _ = self.list_packages(adb, serial, flag)
            if names is not None:
                self.bus.packages.emit(names)

        self.run_in_thread(job)

    # ---------------------------------------------- partition dump (su)
    BY_NAME = "/dev/block/by-name"
    PART_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
    DEV_DIR_RE = re.compile(r"^/[A-Za-z0-9_./\-]+$")
    DUMP_DEV_DEFAULT = "/sdcard/backup"

    def browse_dump_pc_dir(self):
        d = QFileDialog.getExistingDirectory(self, "ダンプ先フォルダを選択")
        if d:
            self.dump_pc_dir.setText(os.path.normpath(d))
            self.dump_to_pc.setChecked(True)

    @staticmethod
    def dump_is_boot(name):
        return name.startswith("boot") or name.startswith("init_boot")

    @staticmethod
    def dump_is_excluded(name):
        """通常はバックアップしないもの (いただいたスクリプトの除外条件)"""
        return name.startswith("cache") or name.startswith("userdata") or name.startswith("sd")

    @staticmethod
    def fmt_size(n):
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
            n /= 1024
        return str(n)

    def su_shell(self, adb, serial, script, timeout=None):
        """端末で su -c '<script>' を実行する (script に ' を含めないこと)"""
        return self.run_cmd([adb, "-s", serial, "shell", f"su -c '{script}'"], timeout=timeout)

    def _dump_prepare(self, need_parts=True):
        """UIスレッドで入力を検証し、ジョブ用のパラメータを返す。不可なら None"""
        if self._dump_busy:
            QMessageBox.information(self, "実行中", "ダンプ/検証を実行中です。終わるまで待つか「中止」してください。")
            return None
        d = self.require_device("adb")
        if not d:
            return None
        adb = self.find_tool("adb")
        if not adb:
            QMessageBox.warning(self, "ツールなし", "adb が見つかりません。")
            return None
        to_pc = self.dump_to_pc.isChecked()
        if to_pc:
            dest = self.dump_pc_dir.text().strip()
            if not dest:
                QMessageBox.warning(self, "保存先未設定", "PC側のダンプ先フォルダを指定してください。")
                return None
            dest = os.path.abspath(dest)
        else:
            dest = self.dump_dev_dir.text().strip().rstrip("/")
            if not self.DEV_DIR_RE.match(dest or "x"):
                QMessageBox.warning(
                    self, "入力エラー",
                    "端末内フォルダは / から始まる半角英数字と _ . - / だけで指定してください。\n例: /sdcard/backup",
                )
                return None
        parts = None
        if need_parts:
            if not self._dump_parts:
                QMessageBox.information(self, "一覧なし", "先に「パーティション一覧を取得」を押してください。")
                return None
            if self._dump_serial != d[1]:
                QMessageBox.information(
                    self, "端末が違います",
                    "一覧は別の端末のものです。もう一度「パーティション一覧を取得」を押してください。",
                )
                return None
            parts = self.checked_dump_parts()
            if not parts:
                QMessageBox.information(self, "未選択", "ダンプ/検証するパーティションにチェックを入れてください。")
                return None
        self._save_settings()
        return {
            "adb": adb, "serial": d[1], "code": d[3], "to_pc": to_pc, "dest": dest, "parts": parts,
        }

    def _dump_run(self, fn):
        self._dump_busy = True
        self._dump_stop.clear()

        def job():
            try:
                fn()
            finally:
                self._dump_busy = False
                self._dump_proc = None

        self.run_in_thread(job)

    def dump_cancel(self):
        if not self._dump_busy:
            return
        self._dump_stop.set()
        p = self._dump_proc
        if p and p.poll() is None:
            p.kill()
        self.log("中止を要求しました (端末内へのダンプは実行中のパーティションが終わってから止まります)")

    def _fetch_partitions(self, adb, serial):
        """su が使えるか確認し、[(名前, サイズ or None, リンク先なし)] を返す。失敗時 None"""
        rc, out = self.su_shell(adb, serial, "id", timeout=60)
        if "uid=0" not in out:
            self.log(out.strip() or f"code {rc}")
            self.log("su が使えません。端末がroot化されているか、root権限の許可を確認してください")
            return None
        script = (
            f'cd {self.BY_NAME} && for f in *; do '
            f'if [ -e "$f" ]; then echo "$f $(blockdev --getsize64 "$f" 2>/dev/null)"; '
            f'else echo "$f MISSING"; fi; done'
        )
        rc, out = self.su_shell(adb, serial, script, timeout=60)
        parts = []
        for ln in out.splitlines():
            m = re.match(r"^(\S+)\s*(\d*|MISSING)\s*$", ln.strip())
            if not m or not self.PART_RE.match(m.group(1)) or m.group(1) == "*":
                continue
            missing = m.group(2) == "MISSING"  # リンク先のデバイスが無い (読めない)
            size = int(m.group(2)) if m.group(2) and not missing else None
            parts.append((m.group(1), size, missing))
        if not parts:
            self.log(out.strip() or f"code {rc}")
            self.log(f"{self.BY_NAME} の一覧を取得できませんでした")
            return None
        return sorted(parts)

    def _log_parts(self, parts):
        total = sum(s or 0 for _, s in parts)
        self.log(f"対象 {len(parts)} 件 / 合計 {self.fmt_size(total)}: " + ", ".join(n for n, _ in parts))
        return total

    def dump_list(self):
        p = self._dump_prepare(need_parts=False)
        if not p:
            return

        def job():
            self.log(f"$ su: ls {self.BY_NAME}")
            parts = self._fetch_partitions(p["adb"], p["serial"])
            if parts:
                self.log(f"{len(parts)} 件のパーティションを取得しました")
                self.bus.partitions.emit(p["serial"], parts)

        self._dump_run(job)

    def on_partitions(self, serial, parts):
        # 一覧を取り直すときは、今のチェック状態を引き継ぐ
        if self._dump_parts:
            self._dump_checked = [n for n, _ in self.checked_dump_parts()]
        keep = set(self._dump_checked) if self._dump_checked is not None else None
        self._dump_parts = parts
        self._dump_serial = serial
        lst = self.dump_list_w
        lst.blockSignals(True)
        lst.clear()
        width = max(len(n) for n, _, _ in parts)
        for name, size, missing in parts:
            size_txt = self.fmt_size(size) if size is not None else "?"
            text = f"{name.ljust(width)}   {size_txt:>9}"
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, (name, size))
            if missing:
                item.setText(text + "   (リンク先なし・ダンプ不可)")
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            else:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                on = (name in keep) if keep is not None else self.dump_is_boot(name)
                item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
                if self.dump_is_excluded(name):
                    item.setText(text + "   (通常は対象外)")
                    item.setForeground(QColor("#999"))
                else:
                    item.setText(text)
            lst.addItem(item)
        lst.blockSignals(False)
        self.apply_dump_filter()

    def _dump_items(self):
        return [self.dump_list_w.item(i) for i in range(self.dump_list_w.count())]

    def apply_dump_filter(self):
        key = self.dump_filter.text().strip().lower()
        for it in self._dump_items():
            name = it.data(Qt.ItemDataRole.UserRole)[0]
            it.setHidden(bool(key) and key not in name.lower())
        self.update_dump_count()

    def dump_check(self, kind):
        lst = self.dump_list_w
        lst.blockSignals(True)
        for it in self._dump_items():
            if not it.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            name = it.data(Qt.ItemDataRole.UserRole)[0]
            if kind == "boot":
                on = self.dump_is_boot(name)
            elif kind == "all":
                on = not self.dump_is_excluded(name)
            elif kind == "shown":
                if it.isHidden():
                    continue
                on = True
            else:
                on = False
            it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        lst.blockSignals(False)
        self.update_dump_count()

    def checked_dump_parts(self):
        return [
            it.data(Qt.ItemDataRole.UserRole)
            for it in self._dump_items()
            if it.flags() & Qt.ItemFlag.ItemIsUserCheckable
            and it.checkState() == Qt.CheckState.Checked
        ]

    def update_dump_count(self, *_):
        if not self._dump_parts:
            return
        parts = self.checked_dump_parts()
        total = sum(s or 0 for _, s in parts)
        shown = sum(1 for it in self._dump_items() if not it.isHidden())
        self.dump_count.setText(
            f"チェック {len(parts)} 件 / 合計 {self.fmt_size(total)}    "
            f"(一覧 {len(self._dump_parts)} 件、表示 {shown} 件、端末 {self._dump_serial})"
        )

    def dump_start(self):
        p = self._dump_prepare()
        if not p:
            return
        where = f"PC: {p['dest']}" if p["to_pc"] else f"端末: {p['dest']}"
        names = [n for n, _ in p["parts"]]
        what = f"{len(names)} 件 ({self.fmt_size(sum(s or 0 for _, s in p['parts']))})\n  " + ", ".join(names[:20])
        if len(names) > 20:
            what += f" ... 他 {len(names) - 20} 件"
        heavy = [n for n in names if self.dump_is_excluded(n)]
        if heavy:
            what += f"\n\n※通常は対象外のものが含まれています: {', '.join(heavy)}"
        r = QMessageBox.question(
            self, "確認",
            f"{p['code']} ({p['serial']}) のパーティションをダンプします。\n\n"
            f"対象: {what}\nダンプ先: {where}\n\n同名の .img は上書きされます。",
        )
        if r != QMessageBox.StandardButton.Yes:
            return
        self._dump_run(lambda: self._dump_job(p))

    def _dump_job(self, p):
        adb, serial, dest = p["adb"], p["serial"], p["dest"]
        parts = p["parts"]
        total = self._log_parts(parts)
        if p["to_pc"]:
            os.makedirs(dest, exist_ok=True)
            free = shutil.disk_usage(dest).free
        else:
            rc, out = self.su_shell(adb, serial, f'mkdir -p "{dest}" && df -k "{dest}" | tail -n 1', timeout=30)
            cols = out.split()
            free = int(cols[3]) * 1024 if rc == 0 and len(cols) >= 4 and cols[3].isdigit() else None
            if rc != 0:
                self.log(out.strip())
                self.log(f"端末内フォルダ {dest} を作成できませんでした")
                return
        if free is not None:
            self.log(f"ダンプ先の空き容量: {self.fmt_size(free)}")
            if total > free:
                self.log("空き容量が足りないため中止しました")
                return
        ok, ng = [], []
        for i, (name, size) in enumerate(parts, 1):
            if self._dump_stop.is_set():
                self.log("中止しました")
                break
            label = f"[{i}/{len(parts)}] {name} ({self.fmt_size(size) if size is not None else '?'})"
            if p["to_pc"]:
                good = self._dump_one_to_pc(adb, serial, name, size, dest, label)
            else:
                good = self._dump_one_on_device(adb, serial, name, dest, label)
            (ok if good else ng).append(name)
        self.log(f"ダンプ完了: 成功 {len(ok)} 件 / 失敗 {len(ng)} 件" + (f"  失敗: {', '.join(ng)}" if ng else ""))
        if ok:
            self.log("「検証」で、ダンプしたファイルが元のパーティションと一致するか確認できます")

    def _dump_one_on_device(self, adb, serial, name, dest, label):
        self.log(f"{label}: dd if={self.BY_NAME}/{name} of={dest}/{name}.img")
        rc, out = self.su_shell(
            adb, serial,
            f'dd if={self.BY_NAME}/{name} of="{dest}/{name}.img" bs=1048576',
        )
        text = out.strip()
        if rc == 0:
            last = text.splitlines()[-1] if text else ""
            self.log(f"  OK  {last}")
            return True
        self.log(f"  失敗 (code {rc})  {text}")
        return False

    def _dump_one_to_pc(self, adb, serial, name, size, dest, label):
        """端末からPCへ直接ストリームする (端末の空き容量を使わない)"""
        path = os.path.join(dest, name + ".img")
        tmp = path + ".part"
        self.log(f"{label}: → {path}")
        cmd = [adb, "-s", serial, "exec-out", f"su -c 'dd if={self.BY_NAME}/{name} bs=1048576 2>/dev/null'"]
        got = 0
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW
            )
        except OSError as ex:
            self.log(f"  失敗: {ex}")
            return False
        self._dump_proc = proc
        next_report = 256 * 1024 * 1024
        try:
            with open(tmp, "wb") as f:
                while True:
                    chunk = proc.stdout.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if size and size >= 512 * 1024 * 1024 and got >= next_report:
                        self.log(f"  ... {self.fmt_size(got)} / {self.fmt_size(size)}")
                        next_report += 256 * 1024 * 1024
            rc = proc.wait()
        finally:
            self._dump_proc = None
        if self._dump_stop.is_set():
            self.log("  中止しました (途中のファイルは削除しました)")
            self._remove_quiet(tmp)
            return False
        if rc != 0 or got == 0 or (size is not None and got != size):
            want = f" / 期待 {size} バイト" if size is not None else ""
            self.log(f"  失敗 (code {rc}, 受信 {got} バイト{want})。途中のファイルは削除しました")
            self._remove_quiet(tmp)
            return False
        os.replace(tmp, path)
        self.log(f"  OK  {got} バイト")
        return True

    @staticmethod
    def _remove_quiet(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def dump_verify(self):
        p = self._dump_prepare()
        if not p:
            return
        self._dump_run(lambda: self._verify_job(p))

    def _verify_job(self, p):
        adb, serial, dest = p["adb"], p["serial"], p["dest"]
        parts = p["parts"]
        self.log(f"検証開始: {len(parts)} 件  ({'PC: ' if p['to_pc'] else '端末: '}{dest})")
        lines, ng = [], []
        for i, (name, _size) in enumerate(parts, 1):
            if self._dump_stop.is_set():
                self.log("中止しました (md5.txt は書き出していません)")
                return
            if p["to_pc"]:
                good, detail = self._verify_one_pc(adb, serial, name, dest)
            else:
                rc, out = self.su_shell(
                    adb, serial,
                    f'if [ ! -f "{dest}/{name}.img" ]; then echo RESULT_MISSING; '
                    f'elif cmp -s {self.BY_NAME}/{name} "{dest}/{name}.img"; then echo RESULT_OK; '
                    f'else echo RESULT_NG; fi',
                )
                good = "RESULT_OK" in out
                detail = "  (ファイルがありません)" if "RESULT_MISSING" in out else ""
            line = f"{name} - OK" if good else f"{name} - NG, you have to backup again!"
            lines.append(line + detail)
            if not good:
                ng.append(name)
            self.log(f"[{i}/{len(parts)}] {line}{detail}")
        # 結果を md5.txt へ (元のスクリプトと同じく先頭は空行)
        if p["to_pc"]:
            report = os.path.join(dest, "md5.txt")
            with open(report, "w", encoding="utf-8") as f:
                f.write("\n" + "\n".join(lines) + "\n")
        else:
            report = f"{dest}/md5.txt"
            body = " ".join(f'"{ln}"' for ln in lines)
            rc, out = self.su_shell(adb, serial, f'printf "%s\\n" "" {body} > "{report}"', timeout=30)
            if rc != 0:
                self.log(f"md5.txt の書き出しに失敗しました: {out.strip()}")
        self.log(
            f"検証完了: OK {len(parts) - len(ng)} 件 / NG {len(ng)} 件  結果: {report}"
            + (f"\n  NG: {', '.join(ng)}  → もう一度ダンプしてください" if ng else "")
        )

    def _verify_one_pc(self, adb, serial, name, dest):
        path = os.path.join(dest, name + ".img")
        if not os.path.isfile(path):
            return False, "  (PC側にファイルがありません)"
        rc, out = self.su_shell(adb, serial, f"md5sum {self.BY_NAME}/{name}")
        m = re.search(r"\b([0-9a-fA-F]{32})\b", out)
        if not m:
            return False, f"  (端末側の md5sum に失敗: {out.strip()})"
        dev_md5 = m.group(1).lower()
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                if self._dump_stop.is_set():
                    return False, "  (中止)"
                h.update(chunk)
        pc_md5 = h.hexdigest()
        if pc_md5 == dev_md5:
            return True, f"  ({pc_md5})"
        return False, f"  (端末 {dev_md5} / PC {pc_md5})"

    # ---------------------------------------------------- custom cmd
    def run_custom(self):
        name = self.cmd_tool.currentText()
        tool = self.find_tool(name)
        if not tool:
            QMessageBox.warning(self, "ツールなし", f"{name} が見つかりません。")
            return
        try:
            args = shlex.split(self.cmd_args.text(), posix=False)
        except ValueError as ex:
            QMessageBox.warning(self, "入力エラー", str(ex))
            return
        if not args:
            return
        cmd = [tool]
        d = self.current_device()
        if d and d[0] == name:
            cmd += ["-s", d[1]]
        cmd += [a.strip('"') for a in args]

        def job():
            self.log("$ " + " ".join([name] + cmd[1:]))
            rc, out = self.run_cmd(cmd)
            if out.strip():
                self.log(out.strip())
            self.log(f"終了 (code {rc})")
            if name == "fastboot":
                # set_active などでスロットが変わった可能性があるので取り直す
                self._slot_cache.clear()

        self.run_in_thread(job)


def main():
    app = QApplication(sys.argv)
    # ウィンドウ/タスクバーのアイコン (exe化時は同梱、通常は adb_gui.py の横)
    icon_dir = getattr(sys, "_MEIPASS", "") or app_dir()
    icon_path = os.path.join(icon_dir, "adb_gui.ico")
    if os.path.isfile(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
