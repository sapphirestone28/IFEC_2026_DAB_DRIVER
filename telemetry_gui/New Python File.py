import serial
import struct
import time
import csv
from datetime import datetime

# --- CONFIG ---
PORT = 'COM9'
BAUD = 115200   # <-- MATCH THIS TO YOUR SysConfig SCI BAUD SETTING. Verify, don't assume.

try:
    ser = serial.Serial(PORT, BAUD, timeout=1)
except Exception as e:
    print(f"Error opening serial port: {e}")
    exit(1)

payload_fmt = '<HHhhfffffh'
payload_size = struct.calcsize(payload_fmt)  # should be 30

filename = datetime.now().strftime("DAB_TestLog_%Y%m%d_%H%M%S.csv")
print(f"Listening for telemetry on {ser.name} at {BAUD} baud...")
print(f"Logging data to: {filename}")
print(f"Expected payload size: {payload_size} bytes")
print("Press Ctrl+C to stop.")

packet_count = 0
drop_count = 0
start_time = time.time()

with open(filename, mode='w', newline='') as f:
    writer = csv.writer(f)
    writer.writerow([
        "Time_s", "Mode",
        "Vbus_RAW", "Vbat_RAW", "Ibus_RAW", "Ibat_RAW",
        "MCU_Vbus_V", "MCU_Vbat_V", "MCU_Ibus_A", "MCU_Ibat_A", "MCU_Phase_deg"
    ])

    while True:
        try:
            b0 = ser.read(1)
            if b0 != b'\xAA':
                continue  # resync: keep scanning byte-by-byte, don't assume alignment

            b1 = ser.read(1)
            if b1 != b'\x55':
                continue  # false positive on 0xAA, go back to scanning

            payload = ser.read(payload_size)
            if len(payload) != payload_size:
                drop_count += 1
                print(f"Packet dropped (got {len(payload)}/{payload_size} bytes). Total drops: {drop_count}")
                continue

            (vbus_raw, vbat_raw, ibus_raw, ibat_raw,
             mcu_vbus_V, mcu_vbat_V, mcu_ibus_A, mcu_ibat_A,
             mcu_phase_pu, mode) = struct.unpack(payload_fmt, payload)

            phase_deg = 360 * mcu_phase_pu
            t_now = time.time() - start_time
            packet_count += 1

            writer.writerow([
                f"{t_now:.4f}", mode,
                vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                f"{mcu_vbus_V:.4f}", f"{mcu_vbat_V:.4f}",
                f"{mcu_ibus_A:.4f}", f"{mcu_ibat_A:.4f}", f"{phase_deg:.4f}"
            ])

            if packet_count % 20 == 0:
                f.flush()  # periodic flush so you don't lose data on a crash

            print(f"[{packet_count:5d}] Mode:{mode:2d} | "
                  f"RAW(Vbus={vbus_raw:5d} Vbat={vbat_raw:5d} Ibus={ibus_raw:6d} Ibat={ibat_raw:6d}) | "
                  f"Vbus:{mcu_vbus_V:6.1f}V Vbat:{mcu_vbat_V:6.1f}V "
                  f"Ibus:{mcu_ibus_A:6.2f}A Ibat:{mcu_ibat_A:6.2f}A | Phase:{phase_deg:7.2f}deg")

        except KeyboardInterrupt:
            print(f"\nExiting. Logged {packet_count} packets, {drop_count} dropped.")
            ser.close()
            break