# -*- coding: utf-8 -*-
"""主窗口。"""
import os
import time

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QTextCursor, QTextCharFormat, QColor, QFont
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QProgressBar, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget,
)

from ..core import firmware as fwmod
from ..core import paths as app_paths
from ..core.chips import ChipLibrary
from ..core.pack_importer import PackImportError
from ..core.worker import CANCEL_TEXT, Programmer
from . import theme

APP_TITLE = "DAPLink 下载工具"
APP_VERSION = "1.1.0"

LOG_COLORS = {
    "info": theme.TEXT,
    "ok": theme.OK,
    "warn": theme.WARN,
    "error": theme.ERR,
}

CONNECT_MODE_ITEMS = (
    ("自动（推荐）", "auto"),
    ("常规 (halt)", "halt"),
    ("复位前 (pre-reset)", "pre-reset"),
    ("复位下 (under-reset)", "under-reset"),
)


def _pyocd_version() -> str:
    try:
        import pyocd
        return getattr(pyocd, "__version__", "") or "已就绪"
    except Exception:
        return "未知"


def _prefer(combo: QComboBox, names) -> None:
    """下拉框优先落在常用型号上，省得每次都手动翻。"""
    for n in names:
        idx = combo.findText(n)
        if idx >= 0:
            combo.setCurrentIndex(idx)
            return


class MainWindow(QMainWindow):
    sig_refresh_probes = Signal()
    sig_connect = Signal(str, object, int, str, bool)
    sig_disconnect = Signal()
    sig_flash = Signal(dict)
    sig_cancel = Signal()

    def __init__(self, lib: ChipLibrary):
        super().__init__()
        self._lib = lib
        self._connected = False
        self._busy = False
        self._flashing = False
        self._refreshing_probes = False
        self._chip = None
        self._connected_part = ""
        self._connected_probe = ""

        self.setWindowTitle("%s %s" % (APP_TITLE, APP_VERSION))
        self.resize(980, 740)
        self.setMinimumSize(880, 660)
        self.setWindowIcon(theme.app_icon())

        self._build_ui()
        self._start_worker()
        from PySide6.QtCore import QCoreApplication
        app_inst = QCoreApplication.instance()
        if app_inst is not None:
            app_inst.aboutToQuit.connect(self._shutdown_worker)
        self._reload_series()
        self._update_ready()
        self._refresh_probes()

    # ------------------------------------------------------------------ 构建
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(18, 16, 18, 14)
        outer.setSpacing(12)

        # 标题
        title_row = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        lbl_title = QLabel(APP_TITLE)
        lbl_title.setObjectName("title")
        lbl_sub = QLabel("CMSIS-DAP 探针 · STM32 / HC32 / AT32 / CH32 程序下载")
        lbl_sub.setObjectName("subtitle")
        title_box.addWidget(lbl_title)
        title_box.addWidget(lbl_sub)
        title_row.addLayout(title_box)
        title_row.addStretch(1)
        outer.addLayout(title_row)

        outer.addWidget(self._build_probe_card())
        outer.addWidget(self._build_chip_card())
        outer.addWidget(self._build_file_card())
        outer.addLayout(self._build_action_row())
        outer.addWidget(self._build_log_card(), 1)

        self._refresh_status_bar()

    def _card(self, title: str) -> tuple:
        card = QFrame()
        card.setObjectName("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(8)
        if title:
            lbl = QLabel(title)
            lbl.setObjectName("section")
            box.addWidget(lbl)
        return card, box

    def _build_probe_card(self) -> QFrame:
        card, box = self._card("调试探针")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.probe_combo = QComboBox()
        self.probe_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.probe_combo.setMinimumWidth(300)
        self.probe_combo.currentIndexChanged.connect(self._on_probe_changed)

        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.setFixedWidth(64)
        self.btn_connect = QPushButton("连接")
        self.btn_connect.setFixedWidth(88)
        self.lbl_probe_state = QLabel("未连接")
        self.lbl_probe_state.setObjectName("hint")

        self.btn_refresh.clicked.connect(self._refresh_probes)
        self.btn_connect.clicked.connect(self._toggle_connect)

        # 下载速度：SWD 时钟，单位 kHz；可下拉也可手填
        self.speed_combo = QComboBox()
        self.speed_combo.setEditable(True)
        self.speed_combo.setFixedWidth(92)
        for khz in ("100", "200", "500", "1000", "2000", "4000", "8000", "10000"):
            self.speed_combo.addItem(khz)
        self.speed_combo.setCurrentText("1000")
        self.speed_combo.setToolTip("SWD 时钟频率，上限 10000 kHz。信号差/杜邦线长时降到 100~500；"
                                    "写入出错会自动逐级降速重试")
        self.speed_combo.lineEdit().setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.speed_combo.currentTextChanged.connect(lambda _: self._update_ready())

        row.addWidget(QLabel("探针"))
        row.addWidget(self.probe_combo, 1)
        row.addSpacing(6)
        row.addWidget(QLabel("速度"))
        row.addWidget(self.speed_combo)
        row.addWidget(QLabel("kHz"))
        row.addSpacing(6)
        row.addWidget(self.btn_refresh)
        row.addWidget(self.btn_connect)
        row.addWidget(self.lbl_probe_state)
        box.addLayout(row)

        # 第二行：连接模式与兼容选项
        row2 = QHBoxLayout()
        row2.setSpacing(10)
        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumWidth(175)
        for label, val in CONNECT_MODE_ITEMS:
            self.mode_combo.addItem(label, val)
        self.mode_combo.setToolTip(
            "自动：先常规连接，失败后自动降速并尝试复位连接；\n"
            "芯片开了低功耗或复用 SWD 引脚时，接上 NRST 线并选「复位下 (under-reset)」"
        )

        self.chk_safe = QCheckBox("兼容模式（单包传输）")
        self.chk_safe.setToolTip(
            "关闭 CMSIS-DAP 多包流水线，适配部分廉价探针或长杜邦线（偶发超时/校验失败时建议勾选；"
            "自动重试阶段也会自动启用）"
        )

        lbl_mode = QLabel("连接模式")
        lbl_mode.setObjectName("hint")
        row2.addWidget(lbl_mode)
        row2.addWidget(self.mode_combo)
        row2.addSpacing(12)
        row2.addWidget(self.chk_safe)
        row2.addStretch(1)
        box.addLayout(row2)
        return card

    def _build_chip_card(self) -> QFrame:
        card, box = self._card(None)
        head = QHBoxLayout()
        lbl = QLabel("目标芯片")
        lbl.setObjectName("section")
        self.btn_import_pack = QPushButton("导入芯片包 (.pack)")
        self.btn_import_pack.setToolTip(
            "直接导入各芯片官网下载的 Keil CMSIS-Pack（.pack / .zip），"
            "无需安装 Keil，导入后即可在下拉列表中选用新芯片"
        )
        self.btn_import_pack.clicked.connect(self._import_pack_dialog)

        self.btn_manage_packs = QPushButton("管理扩展包")
        self.btn_manage_packs.setToolTip("查看或删除已导入的用户扩展芯片包")
        self.btn_manage_packs.clicked.connect(self._manage_packs_dialog)

        head.addWidget(lbl)
        head.addStretch(1)
        head.addWidget(self.btn_import_pack)
        head.addWidget(self.btn_manage_packs)
        box.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.vendor_combo = QComboBox()
        self.series_combo = QComboBox()
        self.part_combo = QComboBox()
        for cb in (self.vendor_combo, self.series_combo, self.part_combo):
            cb.setMinimumWidth(190)

        self.vendor_combo.currentIndexChanged.connect(self._reload_series)
        self.series_combo.currentIndexChanged.connect(self._reload_parts)
        self.part_combo.currentIndexChanged.connect(self._on_part_changed)
        # 构建期间先屏蔽信号，等文件卡（base_edit）建好后再统一刷新
        self.vendor_combo.blockSignals(True)

        grid.addWidget(QLabel("厂商"), 0, 0)
        grid.addWidget(self.vendor_combo, 0, 1)
        grid.addWidget(QLabel("系列"), 0, 2)
        grid.addWidget(self.series_combo, 0, 3)
        grid.addWidget(QLabel("型号"), 0, 4)
        grid.addWidget(self.part_combo, 0, 5)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(5, 1)

        self.lbl_capacity = QLabel("—")
        self.lbl_capacity.setObjectName("hint")
        self.lbl_base = QLabel("Flash 起始地址 —")
        self.lbl_base.setObjectName("hint")
        grid.addWidget(self.lbl_capacity, 1, 1, 1, 3)
        grid.addWidget(self.lbl_base, 1, 4, 1, 2)
        box.addLayout(grid)

        for v in self._lib.vendors():
            self.vendor_combo.addItem(v)
        self.vendor_combo.blockSignals(False)
        return card

    def _build_file_card(self) -> QFrame:
        card, box = self._card("固件与选项")
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.file_edit = QLineEdit()
        self.file_edit.setPlaceholderText("选择要下载的固件（.hex / .bin / .elf / .axf）")
        self.file_edit.textChanged.connect(self._update_ready)
        self.btn_browse = QPushButton("浏览")
        self.btn_browse.setFixedWidth(64)
        self.btn_browse.clicked.connect(self._browse_file)
        row1.addWidget(QLabel("固件"))
        row1.addWidget(self.file_edit, 1)
        row1.addWidget(self.btn_browse)
        box.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.base_edit = QLineEdit("0x08000000")
        self.base_edit.setFixedWidth(120)
        self.base_edit.setToolTip("BIN 文件没有地址信息，按这里填的地址写入；HEX/ELF 用文件内地址")
        self.base_edit.editingFinished.connect(self._inspect_file)
        lbl_base_hint = QLabel("BIN 起始地址")
        lbl_base_hint.setObjectName("hint")

        self.chk_erase = QCheckBox("全片擦除")
        self.chk_verify = QCheckBox("回读校验")
        self.chk_verify.setChecked(True)
        self.chk_reset = QCheckBox("下载后复位运行")
        self.chk_reset.setChecked(True)

        row2.addWidget(lbl_base_hint)
        row2.addWidget(self.base_edit)
        row2.addSpacing(18)
        row2.addWidget(self.chk_erase)
        row2.addWidget(self.chk_verify)
        row2.addWidget(self.chk_reset)
        row2.addStretch(1)
        box.addLayout(row2)
        return card

    def _build_action_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        self.btn_flash = QPushButton("开始下载")
        self.btn_flash.setObjectName("primary")
        self.btn_flash.setMinimumWidth(140)
        self.btn_flash.clicked.connect(self._start_flash)

        self.btn_cancel = QPushButton("中止")
        self.btn_cancel.setFixedWidth(64)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._request_cancel)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self.lbl_state = QLabel("就绪")
        self.lbl_state.setObjectName("status")
        self.lbl_state.setMinimumWidth(150)
        self.lbl_pct = QLabel("0%")
        self.lbl_pct.setObjectName("pct")
        self.lbl_pct.setFixedWidth(40)
        self.lbl_pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        row.addWidget(self.btn_flash)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.progress, 1)
        row.addWidget(self.lbl_pct)
        row.addWidget(self.lbl_state)
        return row

    def _build_log_card(self) -> QFrame:
        card, box = self._card(None)
        head = QHBoxLayout()
        lbl = QLabel("日志")
        lbl.setObjectName("section")
        btn_clear = QPushButton("清空")
        btn_clear.setFixedWidth(64)
        btn_clear.clicked.connect(lambda: self.log_view.clear())
        btn_save = QPushButton("保存")
        btn_save.setFixedWidth(64)
        btn_save.clicked.connect(self._save_log)
        head.addWidget(lbl)
        head.addStretch(1)
        head.addWidget(btn_clear)
        head.addWidget(btn_save)
        box.addLayout(head)

        self.log_view = QTextEdit()
        self.log_view.setObjectName("log")
        self.log_view.setReadOnly(True)
        self.log_view.document().setMaximumBlockCount(4000)
        box.addWidget(self.log_view, 1)
        return card

    # ------------------------------------------------------------------ 线程
    def _start_worker(self) -> None:
        self._thread = QThread(self)
        self._worker = Programmer(self._lib)
        self._worker.moveToThread(self._thread)
        self.sig_refresh_probes.connect(self._worker.refresh_probes)
        self.sig_connect.connect(self._worker.connect_probe)
        self.sig_disconnect.connect(self._worker.disconnect_probe)
        self.sig_flash.connect(self._worker.flash)
        # 中止必须直连：worker 线程正阻塞在 flash() 里，走队列的信号只有等
        # flash() 返回才会被处理，点中止要等全部写完才生效。
        self.sig_cancel.connect(self._worker.request_cancel, Qt.ConnectionType.DirectConnection)
        self._worker.log.connect(self._append_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.state.connect(self.lbl_state.setText)
        self._worker.connected.connect(self._on_connected)
        self._worker.finished.connect(self._on_finished)
        self._worker.speed_changed.connect(self._on_speed_changed)
        self._worker.probes_found.connect(self._on_probes_found)
        self._thread.start()

    # ------------------------------------------------------------------ 探针
    def _refresh_probes(self) -> None:
        if self._busy or self._refreshing_probes:
            return
        self._refreshing_probes = True
        self.btn_refresh.setEnabled(False)
        self.sig_refresh_probes.emit()

    def _on_probes_found(self, items: list) -> None:
        self._refreshing_probes = False
        self.btn_refresh.setEnabled(not self._busy)

        current = self.probe_combo.currentData()
        self.probe_combo.blockSignals(True)
        self.probe_combo.clear()
        for label, key in items:
            self.probe_combo.addItem(label, key)
        if current is not None:
            idx = self.probe_combo.findData(current)
            if idx >= 0:
                self.probe_combo.setCurrentIndex(idx)
        self.probe_combo.blockSignals(False)

        if items:
            self._append_log("info", "找到 %d 个探针" % len(items))
        else:
            self._append_log("warn", "未检测到 CMSIS-DAP 探针，请确认已插入并被识别")
        self._update_ready()

    def _on_probe_changed(self) -> None:
        uid = self.probe_combo.currentData()
        if self._connected and uid is not None and uid != self._connected_probe:
            self.sig_disconnect.emit()
        self._update_ready()

    def _toggle_connect(self) -> None:
        if self._connected:
            self.sig_disconnect.emit()
            return
        chip = self._chip
        uid = self.probe_combo.currentData()
        if chip is None or self.probe_combo.count() == 0:
            return
        self._connected_probe = uid or ""
        self._set_busy(True)
        self.sig_connect.emit(
            uid or "",
            chip,
            self._frequency(),
            self._connect_mode(),
            self.chk_safe.isChecked(),
        )

    # ------------------------------------------------------------------ 芯片与扩展包
    def _refresh_status_bar(self) -> None:
        user_cnt = len(self._lib.user_packs())
        extra = "（含 %d 个扩展包）" % user_cnt if user_cnt else ""
        self.statusBar().showMessage(
            "型号库 %d 个%s · pyOCD %s · 就绪"
            % (len(self._lib.chips), extra, _pyocd_version())
        )

    def _reload_vendors(self, select_vendor: str = "") -> None:
        prev = select_vendor or self.vendor_combo.currentText()
        self.vendor_combo.blockSignals(True)
        self.vendor_combo.clear()
        for v in self._lib.vendors():
            self.vendor_combo.addItem(v)
        idx = self.vendor_combo.findText(prev)
        if idx >= 0:
            self.vendor_combo.setCurrentIndex(idx)
        self.vendor_combo.blockSignals(False)
        self._reload_series()
        self._refresh_status_bar()

    def _import_pack_dialog(self) -> bool:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入 Keil CMSIS-Pack 芯片包",
            "",
            "CMSIS-Pack 芯片包 (*.pack *.zip);;所有文件 (*.*)",
        )
        if not path:
            return False
        return self._import_pack_from_path(path)

    def _import_pack_from_path(self, path: str) -> bool:
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = self._lib.import_pack(path)
        except PackImportError as e:
            QApplication.restoreOverrideCursor()
            self._append_log("error", "导入芯片包失败：%s" % e)
            QMessageBox.warning(self, "导入失败", str(e))
            return False
        except Exception as e:
            QApplication.restoreOverrideCursor()
            self._append_log("error", "导入芯片包异常：%s" % e)
            QMessageBox.warning(self, "导入失败", "导入芯片包时发生错误：\n%s" % e)
            return False
        else:
            QApplication.restoreOverrideCursor()

        action = "更新" if res.replaced else "导入"
        self._append_log(
            "ok",
            "已%s芯片包 %s（%s v%s）：新增 %d 个型号、%d 个算法"
            % (action, res.pack_key, res.vendor, res.version, res.chip_count, res.algo_count),
        )
        self._reload_vendors(select_vendor=res.vendor)
        QMessageBox.information(
            self,
            "导入成功",
            "已%s芯片包：%s（v%s）\n厂商：%s\n型号数：%d 个（%d 个烧录算法）\n\n已自动切换到该厂商，重启软件仍保留。"
            % (action, res.name, res.version, res.vendor, res.chip_count, res.algo_count),
        )
        return True

    def _manage_packs_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("管理扩展芯片包")
        dlg.resize(680, 380)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)

        hint = QLabel("扩展包目录：%s" % app_paths.user_data_dir())
        hint.setObjectName("hint")
        hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(hint)

        table = QTableWidget(0, 5, dlg)
        table.setHorizontalHeaderLabels(["厂商", "包名", "版本", "型号数", "导入时间"])
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setSelectionMode(QTableWidget.SingleSelection)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        lay.addWidget(table, 1)

        btn_row = QHBoxLayout()
        btn_add = QPushButton("导入 .pack ...")
        btn_del = QPushButton("删除选中")
        btn_close = QPushButton("关闭")
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_del)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        def fill_table():
            packs = self._lib.user_packs()
            table.setRowCount(len(packs))
            for r, p in enumerate(packs):
                it0 = QTableWidgetItem(p.get("vendor", ""))
                it0.setData(Qt.UserRole, p.get("pack_key", ""))
                table.setItem(r, 0, it0)
                table.setItem(r, 1, QTableWidgetItem(p.get("name", p.get("pack_key", ""))))
                table.setItem(r, 2, QTableWidgetItem(p.get("version", "")))
                table.setItem(r, 3, QTableWidgetItem(str(p.get("chip_count", 0))))
                table.setItem(r, 4, QTableWidgetItem(p.get("imported_at", "")))
            btn_del.setEnabled(len(packs) > 0)

        def on_add():
            if self._import_pack_dialog():
                fill_table()

        def on_del():
            row = table.currentRow()
            if row < 0:
                QMessageBox.information(dlg, "提示", "请先选中要删除的扩展包")
                return
            item0 = table.item(row, 0)
            pack_key = item0.data(Qt.UserRole) if item0 else ""
            name_txt = table.item(row, 1).text() if table.item(row, 1) else pack_key
            ans = QMessageBox.question(
                dlg,
                "确认删除",
                "确定删除扩展芯片包「%s」吗？\n删除后内置芯片不受影响，可随时重新导入。" % name_txt,
            )
            if ans != QMessageBox.Yes:
                return
            cur_pack = self._chip.pack if self._chip else ""
            removed = self._lib.remove_user_pack(pack_key)
            if self._connected and cur_pack == pack_key:
                self.sig_disconnect.emit()
            self._append_log("info", "已删除扩展芯片包 %s（移除 %d 个型号）" % (pack_key, removed))
            self._reload_vendors()
            fill_table()

        btn_add.clicked.connect(on_add)
        btn_del.clicked.connect(on_del)
        btn_close.clicked.connect(dlg.accept)
        fill_table()
        dlg.exec()

    def _reload_series(self) -> None:
        vendor = self.vendor_combo.currentText()
        self.series_combo.blockSignals(True)
        self.series_combo.clear()
        for s in self._lib.series(vendor):
            self.series_combo.addItem(s)
        self.series_combo.blockSignals(False)
        _prefer(self.series_combo, ("STM32F103", "STM32F407", "HC32F460", "HC32F4A0",
                                    "AT32F425", "CH32F203"))
        self._reload_parts()

    def _reload_parts(self) -> None:
        vendor = self.vendor_combo.currentText()
        series = self.series_combo.currentText()
        self.part_combo.blockSignals(True)
        self.part_combo.clear()
        for c in self._lib.parts(vendor, series):
            self.part_combo.addItem(c.part, c.part)
        self.part_combo.blockSignals(False)
        _prefer(self.part_combo, ("STM32F103C8", "STM32F407ZG", "HC32F460PETB",
                                  "HC32F4A0SGTB", "AT32F425C8T7", "CH32F203C8"))
        self._on_part_changed()

    def _on_part_changed(self) -> None:
        vendor = self.vendor_combo.currentText()
        series = self.series_combo.currentText()
        part = self.part_combo.currentText()
        self._chip = self._lib.find(vendor, series, part)
        if self._chip:
            self.lbl_capacity.setText(self._chip.capacity_text)
            self.lbl_base.setText("Flash 起始地址 %s" % self._chip.base_text)
            self.base_edit.setText(self._chip.base_text)
        else:
            self.lbl_capacity.setText("—")
            self.lbl_base.setText("Flash 起始地址 —")
        # 换了芯片型号，之前建立的连接（目标类型不同）必须作废
        if self._connected and self._chip and self._connected_part != self._chip.part:
            self.sig_disconnect.emit()
        self._inspect_file()
        self._update_ready()

    # ------------------------------------------------------------------ 文件
    def _browse_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择固件", "",
            "固件文件 (*.hex *.bin *.elf *.axf);;所有文件 (*.*)")
        if path:
            self.file_edit.setText(path)
            self._append_log("info", "已选择 %s" % path)
            self._inspect_file()

    def _inspect_file(self) -> None:
        """选中文件或修改 BIN 地址后先解析一遍，把大小和地址范围摆到日志里，出错早发现。"""
        path = self.file_edit.text().strip()
        if not path or not os.path.isfile(path):
            return
        chip = self._chip
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == ".bin":
                base = fwmod.parse_address(self.base_edit.text())
            else:
                base = chip.flash_base if chip is not None else 0
            fw = fwmod.load(path, base)
        except Exception as e:
            self._append_log("error", "固件解析失败：%s" % e)
            return
        self._append_log("info", "  %s，%d 段，共 %d 字节，地址 %s"
                         % (fw.file_type, len(fw.segments), fw.total_size, fw.span_text))
        if chip is not None:
            ok, msg = fwmod.check_range(fw, chip.flash_base, chip.flash_size)
            if not ok:
                self._append_log("warn", "  " + msg)

    def _frequency(self) -> int:
        """界面上的 kHz 数值转成 Hz，非法输入回落到 1 MHz。"""
        text = self.speed_combo.currentText().strip().replace("_", "").replace(",", "")
        try:
            khz = float(text)
        except ValueError:
            khz = 1000.0
        return max(10_000, min(10_000_000, int(khz * 1000)))

    def _connect_mode(self) -> str:
        return self.mode_combo.currentData() or "auto"

    def _base_address(self) -> int:
        return fwmod.parse_address(self.base_edit.text())

    # ------------------------------------------------------------------ 烧录
    def _start_flash(self) -> None:
        path = self.file_edit.text().strip()
        if not path:
            QMessageBox.warning(self, "提示", "请先选择固件文件")
            return
        if not os.path.isfile(path):
            QMessageBox.warning(self, "提示", "文件不存在：\n%s" % path)
            return
        chip = self._chip
        if chip is None:
            QMessageBox.warning(self, "提示", "请选择目标芯片型号")
            return
        if self.probe_combo.count() == 0:
            QMessageBox.warning(self, "提示", "未检测到调试探针")
            return
        uid = self.probe_combo.currentData() or ""

        ext = os.path.splitext(path)[1].lower()
        if ext == ".bin":
            try:
                base_addr = self._base_address()
            except fwmod.FirmwareError as e:
                QMessageBox.warning(self, "提示", str(e))
                return
        else:
            base_addr = chip.flash_base

        params = {
            "path": path,
            "chip": chip,
            "base": base_addr,
            "verify": self.chk_verify.isChecked(),
            "chip_erase": self.chk_erase.isChecked(),
            "reset": self.chk_reset.isChecked(),
            "frequency": self._frequency(),
            "probe_uid": uid,
            "connect_mode": self._connect_mode(),
            "safe_mode": self.chk_safe.isChecked(),
        }
        self._connected_probe = uid
        self._append_log("info", "—— 开始下载 %s → %s ——" % (os.path.basename(path), chip.part))
        self._flashing = True
        self._set_busy(True, cancellable=True)
        self.progress.setValue(0)
        self.lbl_pct.setText("0%")
        self.sig_flash.emit(params)

    def _request_cancel(self) -> None:
        """点中止：先把按钮锁死给出反馈，再通知后台停。"""
        self.btn_cancel.setEnabled(False)
        self.lbl_state.setText("正在中止…")
        self.sig_cancel.emit()

    def _on_speed_changed(self, hz: int) -> None:
        """自动降速后，把上面的速度框同步成实际在用的值。"""
        khz = max(1, int(round(hz / 1000.0)))
        if self.speed_combo.currentText().strip() != str(khz):
            self.speed_combo.setCurrentText(str(khz))

    def _on_progress(self, value: int) -> None:
        self.progress.setValue(max(0, min(100, value)))
        self.lbl_pct.setText("%d%%" % max(0, min(100, value)))

    def _on_connected(self, ok: bool, name: str) -> None:
        self._connected = ok
        self.btn_connect.setText("断开" if ok else "连接")
        self.lbl_probe_state.setText("已连接 %s" % name if ok else "未连接")
        self._connected_part = name if ok else ""
        if not ok:
            self._connected_probe = ""
        # 烧录流程里也会触发连接，此时不要解除忙碌状态
        if not self._flashing:
            self._set_busy(False)
        self._update_ready()

    def _on_finished(self, ok: bool, msg: str) -> None:
        self._flashing = False
        self._set_busy(False)
        self._update_ready()
        if ok:
            self.statusBar().showMessage("下载成功 · %s" % msg, 8000)
        elif msg == CANCEL_TEXT:
            # 中止不是故障，别用红色失败文案吓人
            self.statusBar().showMessage("已中止 · 连接已断开，点开始下载会自动重连", 8000)
        else:
            self.statusBar().showMessage("下载失败 · %s" % msg, 8000)

    def _set_busy(self, busy: bool, cancellable: bool = False) -> None:
        self._busy = busy
        for w in (self.btn_flash, self.btn_browse, self.btn_refresh,
                  self.btn_import_pack, self.btn_manage_packs,
                  self.probe_combo, self.mode_combo, self.chk_safe,
                  self.vendor_combo, self.series_combo, self.part_combo,
                  self.chk_erase, self.chk_verify, self.chk_reset,
                  self.base_edit, self.file_edit, self.speed_combo):
            w.setEnabled(not busy)
        if not busy and self._refreshing_probes:
            self.btn_refresh.setEnabled(False)
        self.btn_connect.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy and cancellable)
        if not busy:
            self._update_ready()

    def _update_ready(self) -> None:
        has_probe = self.probe_combo.count() > 0
        has_file = bool(self.file_edit.text().strip())
        self.btn_flash.setEnabled(not self._busy and has_probe and has_file
                                  and self._chip is not None)
        self.btn_connect.setEnabled(not self._busy and has_probe and self._chip is not None)

    # ------------------------------------------------------------------ 日志
    def _append_log(self, level: str, text: str) -> None:
        color = LOG_COLORS.get(level, theme.TEXT)
        cursor = self.log_view.textCursor()
        cursor.movePosition(QTextCursor.End)

        ts = QTextCharFormat()
        ts.setForeground(QColor("#9AA6B8"))
        cursor.insertText("%s  " % time.strftime("%H:%M:%S"), ts)

        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if level == "error":
            fmt.setFontWeight(QFont.DemiBold)
        cursor.insertText(text + "\n", fmt)

        self.log_view.setTextCursor(cursor)
        self.log_view.ensureCursorVisible()

    def _save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "保存日志", time.strftime("daplink_%Y%m%d_%H%M%S.log"),
            "日志文件 (*.log *.txt)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.log_view.toPlainText())
            self._append_log("ok", "日志已保存到 %s" % path)
        except OSError as e:
            self._append_log("error", "保存失败：%s" % e)

    # ------------------------------------------------------------------ 关闭
    def _shutdown_worker(self) -> None:
        try:
            if self._flashing:
                self.sig_cancel.emit()
            if self._thread.isRunning():
                self.sig_disconnect.emit()
                self._thread.quit()
                self._thread.wait(3000)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        self._shutdown_worker()
        super().closeEvent(event)
