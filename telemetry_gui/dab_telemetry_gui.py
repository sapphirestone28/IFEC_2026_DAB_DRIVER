import sys
import time
import csv
import struct
from datetime import datetime
from collections import deque

import serial
import serial.tools.list_ports
from PyQt6 import QtCore, QtWidgets, QtGui
import pyqtgraph as pg

# Configure pyqtgraph styling
pg.setConfigOption('background', '#18181b')
pg.setConfigOption('foreground', '#d4d4d8')
pg.setConfigOptions(antialias=True)

PAYLOAD_FMT = '<HHhhfffffh'
PAYLOAD_SIZE = struct.calcsize(PAYLOAD_FMT)  # 30 bytes


class SerialReaderThread(QtCore.QThread):
    # Emits parsed data: 
    # (t_now, mode, vbus_raw, vbat_raw, ibus_raw, ibat_raw, 
    #  vbus_V, vbat_V, ibus_A, ibat_A, phase_deg, packet_count, drop_count, raw_log_line)
    data_received = QtCore.pyqtSignal(tuple)
    error_occurred = QtCore.pyqtSignal(str)

    def __init__(self, port, baud, csv_path):
        super().__init__()
        self.port = port
        self.baud = baud
        self.csv_path = csv_path
        self._running = True

    def run(self):
        try:
            ser = serial.Serial(self.port, self.baud, timeout=0.1)
        except Exception as e:
            self.error_occurred.emit(f"Failed to open {self.port}: {e}")
            return

        packet_count = 0
        drop_count = 0
        start_time = time.time()

        try:
            with open(self.csv_path, mode='w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    "Time_s", "Mode",
                    "Vbus_RAW", "Vbat_RAW", "Ibus_RAW", "Ibat_RAW",
                    "MCU_Vbus_V", "MCU_Vbat_V", "MCU_Ibus_A", "MCU_Ibat_A", "MCU_Phase_deg"
                ])

                while self._running:
                    # Sync byte 0
                    b0 = ser.read(1)
                    if not b0:
                        continue
                    if b0 != b'\xAA':
                        continue

                    # Sync byte 1
                    b1 = ser.read(1)
                    if not b1 or b1 != b'\x55':
                        continue

                    # Read payload
                    payload = ser.read(PAYLOAD_SIZE)
                    if len(payload) != PAYLOAD_SIZE:
                        drop_count += 1
                        continue

                    # Unpack payload
                    (vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                     mcu_vbus_V, mcu_vbat_V, mcu_ibus_A, mcu_ibat_A,
                     mcu_phase_pu, mode) = struct.unpack(PAYLOAD_FMT, payload)

                    phase_deg = 360.0 * mcu_phase_pu
                    t_now = time.time() - start_time
                    packet_count += 1

                    # Log to CSV
                    writer.writerow([
                        f"{t_now:.4f}", mode,
                        vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                        f"{mcu_vbus_V:.4f}", f"{mcu_vbat_V:.4f}",
                        f"{mcu_ibus_A:.4f}", f"{mcu_ibat_A:.4f}", f"{phase_deg:.4f}"
                    ])

                    if packet_count % 20 == 0:
                        f.flush()

                    # Exact terminal string formatting from your screenshot
                    log_line = (f"[{packet_count:5d}] Mode:{mode:6d} | "
                                f"RAW(Vbus={vbus_raw:5d} Vbat={vbat_raw:5d} Ibus={ibus_raw:6d} Ibat={ibat_raw:6d}) | "
                                f"Vbus:{mcu_vbus_V:6.1f}V Vbat:{mcu_vbat_V:6.1f}V "
                                f"Ibus:{mcu_ibus_A:6.2f}A Ibat:{mcu_ibat_A:6.2f}A | Phase:{phase_deg:7.2f}deg")

                    data_tuple = (
                        t_now, mode,
                        vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                        mcu_vbus_V, mcu_vbat_V, mcu_ibus_A, mcu_ibat_A, phase_deg,
                        packet_count, drop_count, log_line
                    )
                    self.data_received.emit(data_tuple)

        except Exception as e:
            self.error_occurred.emit(f"Serial worker error: {e}")
        finally:
            if ser.is_open:
                ser.close()

    def stop(self):
        self._running = False
        self.wait(1000)


class DABTelemetryApp(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("DAB Telemetry & System Monitor")
        self.resize(1400, 850)

        self.MAX_SAMPLES = 500

        # Ring buffers for graphs
        self.time_buf = deque(maxlen=self.MAX_SAMPLES)
        self.vbus_buf = deque(maxlen=self.MAX_SAMPLES)
        self.vbat_buf = deque(maxlen=self.MAX_SAMPLES)
        self.ibus_buf = deque(maxlen=self.MAX_SAMPLES)
        self.ibat_buf = deque(maxlen=self.MAX_SAMPLES)
        self.phase_buf = deque(maxlen=self.MAX_SAMPLES)

        self.worker = None

        self._init_ui()
        self._apply_styles()
        self.refresh_ports()

    def _init_ui(self):
        central_widget = QtWidgets.QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QtWidgets.QHBoxLayout(central_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(10)

        # ================= LEFT SIDEBAR =================
        sidebar = QtWidgets.QWidget()
        sidebar.setFixedWidth(360)
        sidebar_layout = QtWidgets.QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(10)

        # 1. Connection Panel
        conn_group = QtWidgets.QGroupBox("Serial Port")
        conn_layout = QtWidgets.QFormLayout(conn_group)

        self.port_combo = QtWidgets.QComboBox()
        self.refresh_btn = QtWidgets.QPushButton("Scan")
        self.refresh_btn.setFixedWidth(60)
        self.refresh_btn.clicked.connect(self.refresh_ports)

        port_box = QtWidgets.QHBoxLayout()
        port_box.addWidget(self.port_combo)
        port_box.addWidget(self.refresh_btn)

        self.baud_combo = QtWidgets.QComboBox()
        self.baud_combo.addItems(["9600", "57600", "115200", "230400", "460800", "921600"])
        self.baud_combo.setCurrentText("115200")

        self.toggle_btn = QtWidgets.QPushButton("Start Acquisition")
        self.toggle_btn.clicked.connect(self.toggle_connection)
        self.toggle_btn.setFixedHeight(34)

        conn_layout.addRow("Port:", port_box)
        conn_layout.addRow("Baud:", self.baud_combo)
        conn_layout.addRow(self.toggle_btn)
        sidebar_layout.addWidget(conn_group)

        # 2. Values Display (Both Raw and Scaled)
        val_group = QtWidgets.QGroupBox("Live Values (Eng + RAW)")
        val_layout = QtWidgets.QGridLayout(val_group)
        val_layout.setVerticalSpacing(8)

        self.lbl_vbus = self._create_metric_label("0.0 V", "#38bdf8")
        self.lbl_vbat = self._create_metric_label("0.0 V", "#818cf8")
        self.lbl_ibus = self._create_metric_label("0.0 A", "#4ade80")
        self.lbl_ibat = self._create_metric_label("0.0 A", "#fbbf24")
        self.lbl_phase = self._create_metric_label("0.0°", "#f43f5e")
        self.lbl_mode = self._create_metric_label("0", "#e2e8f0")

        self.lbl_raw_vbus = QtWidgets.QLabel("raw: ---")
        self.lbl_raw_vbat = QtWidgets.QLabel("raw: ---")
        self.lbl_raw_ibus = QtWidgets.QLabel("raw: ---")
        self.lbl_raw_ibat = QtWidgets.QLabel("raw: ---")

        for lbl in [self.lbl_raw_vbus, self.lbl_raw_vbat, self.lbl_raw_ibus, self.lbl_raw_ibat]:
            lbl.setStyleSheet("color: #a1a1aa; font-family: Consolas, monospace; font-size: 12px;")

        # Grid placement: Name | Scaled | RAW
        val_layout.addWidget(QtWidgets.QLabel("Vbus:"), 0, 0)
        val_layout.addWidget(self.lbl_vbus, 0, 1)
        val_layout.addWidget(self.lbl_raw_vbus, 0, 2)

        val_layout.addWidget(QtWidgets.QLabel("Vbat:"), 1, 0)
        val_layout.addWidget(self.lbl_vbat, 1, 1)
        val_layout.addWidget(self.lbl_raw_vbat, 1, 2)

        val_layout.addWidget(QtWidgets.QLabel("Ibus:"), 2, 0)
        val_layout.addWidget(self.lbl_ibus, 2, 1)
        val_layout.addWidget(self.lbl_raw_ibus, 2, 2)

        val_layout.addWidget(QtWidgets.QLabel("Ibat:"), 3, 0)
        val_layout.addWidget(self.lbl_ibat, 3, 1)
        val_layout.addWidget(self.lbl_raw_ibat, 3, 2)

        val_layout.addWidget(QtWidgets.QLabel("Phase:"), 4, 0)
        val_layout.addWidget(self.lbl_phase, 4, 1)

        val_layout.addWidget(QtWidgets.QLabel("Mode:"), 5, 0)
        val_layout.addWidget(self.lbl_mode, 5, 1)

        sidebar_layout.addWidget(val_group)

        # 3. Status
        stat_group = QtWidgets.QGroupBox("Session Info")
        stat_layout = QtWidgets.QFormLayout(stat_group)
        self.lbl_packets = QtWidgets.QLabel("0")
        self.lbl_drops = QtWidgets.QLabel("0")
        self.lbl_file = QtWidgets.QLabel("None")
        self.lbl_file.setWordWrap(True)
        self.lbl_file.setStyleSheet("font-size: 11px; color: #a1a1aa;")

        stat_layout.addRow("Packets:", self.lbl_packets)
        stat_layout.addRow("Dropped:", self.lbl_drops)
        stat_layout.addRow("Log CSV:", self.lbl_file)
        sidebar_layout.addWidget(stat_group)

        sidebar_layout.addStretch()
        main_layout.addWidget(sidebar)

        # ================= RIGHT SIDE (Plots + Terminal Console) =================
        right_splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)

        # Plots container
        plots_widget = QtWidgets.QWidget()
        plots_layout = QtWidgets.QVBoxLayout(plots_widget)
        plots_layout.setContentsMargins(0, 0, 0, 0)
        plots_layout.setSpacing(4)

        # 1. Voltages
        self.p_volt = pg.PlotWidget(title="<b>Voltages (V)</b>")
        self.p_volt.showGrid(x=True, y=True, alpha=0.3)
        self.p_volt.addLegend(offset=(10, 10))
        self.curve_vbus = self.p_volt.plot(pen=pg.mkPen('#38bdf8', width=2), name="Vbus")
        self.curve_vbat = self.p_volt.plot(pen=pg.mkPen('#818cf8', width=2), name="Vbat")
        plots_layout.addWidget(self.p_volt)

        # 2. Currents
        self.p_curr = pg.PlotWidget(title="<b>Currents (A)</b>")
        self.p_curr.showGrid(x=True, y=True, alpha=0.3)
        self.p_curr.addLegend(offset=(10, 10))
        self.curve_ibus = self.p_curr.plot(pen=pg.mkPen('#4ade80', width=2), name="Ibus")
        self.curve_ibat = self.p_curr.plot(pen=pg.mkPen('#fbbf24', width=2), name="Ibat")
        plots_layout.addWidget(self.p_curr)

        # 3. Phase
        self.p_phase = pg.PlotWidget(title="<b>Phase Shift (°)</b>")
        self.p_phase.showGrid(x=True, y=True, alpha=0.3)
        self.p_phase.addLegend(offset=(10, 10))
        self.curve_phase = self.p_phase.plot(pen=pg.mkPen('#f43f5e', width=2), name="Phase")
        plots_layout.addWidget(self.p_phase)

        right_splitter.addWidget(plots_widget)

        # Terminal Console Container
        term_widget = QtWidgets.QWidget()
        term_layout = QtWidgets.QVBoxLayout(term_widget)
        term_layout.setContentsMargins(0, 5, 0, 0)
        term_layout.setSpacing(4)

        term_bar = QtWidgets.QHBoxLayout()
        term_title = QtWidgets.QLabel("<b>Live Packet Stream</b>")
        self.chk_autoscroll = QtWidgets.QCheckBox("Auto-scroll")
        self.chk_autoscroll.setChecked(True)
        self.btn_clear_log = QtWidgets.QPushButton("Clear Console")
        self.btn_clear_log.setFixedHeight(22)
        self.btn_clear_log.clicked.connect(lambda: self.log_console.clear())

        term_bar.addWidget(term_title)
        term_bar.addStretch()
        term_bar.addWidget(self.chk_autoscroll)
        term_bar.addWidget(self.btn_clear_log)
        term_layout.addLayout(term_bar)

        self.log_console = QtWidgets.QPlainTextEdit()
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumBlockCount(500)  # keeps terminal fast, discards lines past 500
        self.log_console.setFont(QtGui.QFont("Consolas", 9))
        self.log_console.setStyleSheet("""
            QPlainTextEdit {
                background-color: #000000;
                color: #e4e4e7;
                border: 1px solid #27272a;
                border-radius: 4px;
            }
        """)
        term_layout.addWidget(self.log_console)

        right_splitter.addWidget(term_widget)
        # Allocate height: 75% for graphs, 25% for terminal
        right_splitter.setSizes([600, 200])

        main_layout.addWidget(right_splitter, stretch=1)

    def _create_metric_label(self, default_text, color):
        lbl = QtWidgets.QLabel(default_text)
        lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        lbl.setStyleSheet(f"font-size: 16px; font-weight: bold; color: {color};")
        return lbl

    def _apply_styles(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #09090b;
            }
            QGroupBox {
                border: 1px solid #27272a;
                border-radius: 6px;
                margin-top: 10px;
                padding-top: 10px;
                color: #38bdf8;
                font-weight: bold;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                subcontrol-position: top left;
                padding: 0 4px;
            }
            QLabel {
                color: #d4d4d8;
                font-size: 13px;
            }
            QComboBox {
                background-color: #27272a;
                color: #f4f4f5;
                border: 1px solid #3f3f46;
                padding: 4px;
                border-radius: 4px;
            }
            QPushButton {
                background-color: #2563eb;
                color: white;
                font-weight: bold;
                border-radius: 4px;
                padding: 4px 8px;
            }
            QPushButton:hover {
                background-color: #1d4ed8;
            }
            QCheckBox {
                color: #a1a1aa;
                font-size: 11px;
            }
            QSplitter::handle {
                background-color: #27272a;
                height: 4px;
            }
        """)

    def refresh_ports(self):
        current_selection = self.port_combo.currentText()
        self.port_combo.clear()
        ports = serial.tools.list_ports.comports()
        for p in ports:
            self.port_combo.addItem(p.device)
        if current_selection in [self.port_combo.itemText(i) for i in range(self.port_combo.count())]:
            self.port_combo.setCurrentText(current_selection)

    def toggle_connection(self):
        if self.worker is None or not self.worker.isRunning():
            port = self.port_combo.currentText()
            if not port:
                QtWidgets.QMessageBox.warning(self, "Warning", "No serial port selected!")
                return

            baud = int(self.baud_combo.currentText())
            csv_name = datetime.now().strftime("DAB_TestLog_%Y%m%d_%H%M%S.csv")
            self.lbl_file.setText(csv_name)

            self.time_buf.clear()
            self.vbus_buf.clear()
            self.vbat_buf.clear()
            self.ibus_buf.clear()
            self.ibat_buf.clear()
            self.phase_buf.clear()

            self.worker = SerialReaderThread(port, baud, csv_name)
            self.worker.data_received.connect(self.handle_packet)
            self.worker.error_occurred.connect(self.handle_error)
            self.worker.start()

            self.toggle_btn.setText("Stop Acquisition")
            self.toggle_btn.setStyleSheet("background-color: #dc2626;")
            self.port_combo.setEnabled(False)
            self.baud_combo.setEnabled(False)
            self.refresh_btn.setEnabled(False)
        else:
            self.stop_acquisition()

    def stop_acquisition(self):
        if self.worker:
            self.worker.stop()
            self.worker = None

        self.toggle_btn.setText("Start Acquisition")
        self.toggle_btn.setStyleSheet("background-color: #2563eb;")
        self.port_combo.setEnabled(True)
        self.baud_combo.setEnabled(True)
        self.refresh_btn.setEnabled(True)

    def handle_packet(self, data):
        (t_now, mode, vbus_raw, vbat_raw, ibus_raw, ibat_raw,
         vbus_V, vbat_V, ibus_A, ibat_A, phase_deg,
         packet_count, drop_count, log_line) = data

        # 1. Update text displays (Value + Raw)
        self.lbl_vbus.setText(f"{vbus_V:6.1f} V")
        self.lbl_vbat.setText(f"{vbat_V:6.1f} V")
        self.lbl_ibus.setText(f"{ibus_A:6.2f} A")
        self.lbl_ibat.setText(f"{ibat_A:6.2f} A")
        self.lbl_phase.setText(f"{phase_deg:6.2f}°")
        self.lbl_mode.setText(f"{mode}")

        self.lbl_raw_vbus.setText(f"[{vbus_raw:5d}]")
        self.lbl_raw_vbat.setText(f"[{vbat_raw:5d}]")
        self.lbl_raw_ibus.setText(f"[{ibus_raw:5d}]")
        self.lbl_raw_ibat.setText(f"[{ibat_raw:5d}]")

        self.lbl_packets.setText(str(packet_count))
        self.lbl_drops.setText(str(drop_count))

        # 2. Append to terminal window
        self.log_console.appendPlainText(log_line)
        if self.chk_autoscroll.isChecked():
            cursor = self.log_console.textCursor()
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
            self.log_console.setTextCursor(cursor)

        # 3. Update Plots
        self.time_buf.append(t_now)
        self.vbus_buf.append(vbus_V)
        self.vbat_buf.append(vbat_V)
        self.ibus_buf.append(ibus_A)
        self.ibat_buf.append(ibat_A)
        self.phase_buf.append(phase_deg)

        t_list = list(self.time_buf)
        self.curve_vbus.setData(t_list, list(self.vbus_buf))
        self.curve_vbat.setData(t_list, list(self.vbat_buf))
        self.curve_ibus.setData(t_list, list(self.ibus_buf))
        self.curve_ibat.setData(t_list, list(self.ibat_buf))
        self.curve_phase.setData(t_list, list(self.phase_buf))

    def handle_error(self, message):
        self.stop_acquisition()
        QtWidgets.QMessageBox.critical(self, "Serial Error", message)

    def closeEvent(self, event):
        self.stop_acquisition()
        event.accept()


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    window = DABTelemetryApp()
    window.show()
    sys.exit(app.exec())