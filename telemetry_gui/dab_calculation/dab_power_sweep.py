"""Dual-Active Bridge (DAB) Power & Current Two-Parameter Sweep (Phase Shift & V2).

Implements the Single-Phase-Shift (SPS) steady-state DAB equations from the
TI reference design (TIDUES0F, Section 2.3.4):
  - Eq. (6):  P = N * V1 * V2 * phi * (pi - |phi|) / (2 * pi^2 * Fs * L)
  - Eq. (7):  i1 = 0.5 * (2 * phi - (1 - d) * pi) * I_base
  - Eq. (8):  i2 = 0.5 * (2 * d * phi + (1 - d) * pi) * I_base
  - Eq. (9):  d = N * V2 / V1
  - Eq. (10): I_base = V1 / (omega * L),  where omega = 2 * pi * Fs
  - Eq. (11): phi_ZVS,pri > (1 - 1/d) * pi / 2
  - Eq. (12): phi_ZVS,sec > (1 - d) * pi / 2
  - Eq. (14): I_P_RMS = sqrt((1/3) * (i1^2 + i2^2 + (1 - 2*phi/pi) * i2 * i1))
  - Eq. (15): I_S_RMS = N * I_P_RMS
"""

import argparse
import csv
import math
import os
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib
import numpy as np

# Default operating parameters
V1_DEFAULT = 300.0          # Primary DC voltage [V]
V2_MIN_DEFAULT = 230.0      # Secondary DC voltage min [V]
V2_MAX_DEFAULT = 300.0      # Secondary DC voltage max [V]
F_SW_DEFAULT = 100e3        # Switching frequency [Hz] (100 kHz)
L_LEAK_DEFAULT = 135e-6     # Leakage / coupling inductance [H] (135 uH)
N_TURNS_DEFAULT = 1.0       # Transformer turns ratio N = Np / Ns
PHASE_MIN_DEG = 0.0         # Minimum phase shift [deg]
PHASE_MAX_DEG = 90.0        # Maximum phase shift [deg]


def calc_dab_point(v1: float, v2: float, f_sw: float, L: float, phase_deg: float, N: float = 1.0) -> dict:
    """Calculate steady-state DAB power, currents, and ZVS status for one operating point."""
    omega = 2.0 * math.pi * f_sw
    phi = math.radians(phase_deg)
    d = N * v2 / v1
    i_base = v1 / (omega * L)
    p_base = (v1 ** 2) / (omega * L)

    # Eq. (6): Exact square-wave DAB active power transfer
    power_w = (N * v1 * v2 * phi * (math.pi - abs(phi))) / (2.0 * (math.pi ** 2) * f_sw * L)

    # Eq. (1): Fundamental sinusoidal approximation (for comparison)
    power_sin_w = (N * v1 * v2 * math.sin(phi)) / (omega * L)

    # Eq. (7) & (8): Inductor currents at switching instants
    i1 = 0.5 * (2.0 * phi - (1.0 - d) * math.pi) * i_base
    i2 = 0.5 * (2.0 * d * phi + (1.0 - d) * math.pi) * i_base
    i_peak = max(abs(i1), abs(i2))

    # Eq. (14) & (15): Transformer primary and secondary RMS currents
    rms_sq = (1.0 / 3.0) * (i1 ** 2 + i2 ** 2 + (1.0 - (2.0 * abs(phi)) / math.pi) * i2 * i1)
    ip_rms = math.sqrt(max(0.0, rms_sq))
    is_rms = N * ip_rms

    # Eq. (11) & (12): Minimum phase shift for ZVS (neglecting Coss)
    phi_zvs_pri_rad = max(0.0, 0.5 * (1.0 - 1.0 / d) * math.pi)
    phi_zvs_sec_rad = max(0.0, 0.5 * (1.0 - d) * math.pi)
    phi_zvs_pri_deg = math.degrees(phi_zvs_pri_rad)
    phi_zvs_sec_deg = math.degrees(phi_zvs_sec_rad)

    # For positive phase shift, primary ZVS needs i2 > 0, secondary ZVS needs i1 > 0
    zvs_pri = (phi > 0.0) and (i2 > 0.0)
    zvs_sec = (phi > 0.0) and (i1 > 0.0)

    i_in_avg = power_w / v1 if v1 > 0 else 0.0
    i_out_avg = power_w / v2 if v2 > 0 else 0.0

    return {
        "V1_V": v1,
        "V2_V": v2,
        "N": N,
        "f_sw_Hz": f_sw,
        "L_H": L,
        "phase_deg": phase_deg,
        "phase_rad": phi,
        "d": d,
        "I_base_A": i_base,
        "P_base_W": p_base,
        "P_W": power_w,
        "P_sin_W": power_sin_w,
        "i1_A": i1,
        "i2_A": i2,
        "I_peak_A": i_peak,
        "Ip_rms_A": ip_rms,
        "Is_rms_A": is_rms,
        "I_in_avg_A": i_in_avg,
        "I_out_avg_A": i_out_avg,
        "phi_ZVS_pri_deg": phi_zvs_pri_deg,
        "phi_ZVS_sec_deg": phi_zvs_sec_deg,
        "ZVS_pri": zvs_pri,
        "ZVS_sec": zvs_sec,
        "ZVS_full": zvs_pri and zvs_sec,
    }


def run_sweep(v1: float, v2_list: np.ndarray, phase_deg_list: np.ndarray,
              f_sw: float, L: float, N: float) -> list[dict]:
    """Sweep V2 and phase shift and return all computed operating points."""
    rows = []
    for v2 in v2_list:
        for phase_deg in phase_deg_list:
            rows.append(calc_dab_point(v1, float(v2), f_sw, L, float(phase_deg), N))
    return rows


def save_csv(rows: list[dict], csv_path: Path) -> None:
    """Write full 2D sweep results to CSV."""
    if not rows:
        return
    fieldnames = list(rows[0].keys())
    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                k: (f"{v:.6g}" if isinstance(v, float) else v)
                for k, v in r.items()
            })


def print_summary(v1: float, v2_vals: np.ndarray, phase_vals: np.ndarray,
                  f_sw: float, L: float, N: float) -> None:
    """Print parameter overview, ZVS limits, and power/current sweep tables."""
    omega = 2.0 * math.pi * f_sw
    i_base = v1 / (omega * L)
    p_base = (v1 ** 2) / (omega * L)

    print("=" * 78)
    print("DAB Power & Current Two-Parameter Sweep (Single Phase Shift)")
    print("=" * 78)
    print(f"  V1       = {v1:.1f} V")
    print(f"  V2       = {v2_vals[0]:.1f} V to {v2_vals[-1]:.1f} V")
    print(f"  f_sw     = {f_sw / 1e3:.1f} kHz   (omega*L = {omega * L:.2f} ohm)")
    print(f"  L        = {L * 1e6:.1f} uH")
    print(f"  N (Np/Ns)= {N:.2f}")
    print(f"  Phase    = {phase_vals[0]:.1f} deg to {phase_vals[-1]:.1f} deg")
    print(f"  I_base   = {i_base:.3f} A,  P_base = {p_base:.2f} W")
    print("-" * 78)

    # Summary by V2
    print("\n[1] Effect of V2: Max Power (at 90 deg), ZVS Boundary, and RMS Current")
    print(f"{'V2 (V)':>7} {'d=N*V2/V1':>10} {'Pmax@90d (W)':>13} {'ZVS_sec (deg)':>14} "
          f"{'P@ZVS (W)':>10} {'Ip_rms@30d (A)':>15} {'Ip_rms@90d (A)':>15}")
    for v2 in v2_vals:
        pt_90 = calc_dab_point(v1, float(v2), f_sw, L, 90.0, N)
        pt_30 = calc_dab_point(v1, float(v2), f_sw, L, 30.0, N)
        zvs_deg = pt_90["phi_ZVS_sec_deg"]
        pt_zvs = calc_dab_point(v1, float(v2), f_sw, L, zvs_deg, N)
        print(f"{v2:7.1f} {pt_90['d']:10.4f} {pt_90['P_W']:13.2f} {zvs_deg:14.2f} "
              f"{pt_zvs['P_W']:10.2f} {pt_30['Ip_rms_A']:15.3f} {pt_90['Ip_rms_A']:15.3f}")

    # Power matrix (V2 vs Phase)
    print("\n[2] Output Power P [W] across Phase Shift (deg) and V2 (V)")
    header = f"{'V2 \\ Phi':>9} |" + "".join(f"{ph:8.0f}°" for ph in phase_vals)
    print(header)
    print("-" * len(header))
    for v2 in v2_vals:
        vals = [calc_dab_point(v1, float(v2), f_sw, L, float(ph), N)["P_W"] for ph in phase_vals]
        print(f"{v2:7.1f} V |" + "".join(f"{val:9.2f}" for val in vals))

    # RMS Current matrix (V2 vs Phase)
    print("\n[3] Primary RMS Current Ip_rms [A] across Phase Shift (deg) and V2 (V)")
    print(header)
    print("-" * len(header))
    for v2 in v2_vals:
        vals = [calc_dab_point(v1, float(v2), f_sw, L, float(ph), N)["Ip_rms_A"] for ph in phase_vals]
        print(f"{v2:7.1f} V |" + "".join(f"{val:9.3f}" for val in vals))
    print("=" * 78)


def create_plots(v1: float, f_sw: float, L: float, N: float,
                 out_path: Path, show: bool = False) -> None:
    """Generate 2x2 summary plots for the 2-parameter (phase, V2) sweep."""
    if not show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    phases_fine = np.linspace(0.0, 90.0, 181)
    v2_curves = np.arange(230.0, 301.0, 10.0)
    v2_grid = np.linspace(230.0, 300.0, 71)

    P_grid = np.zeros((len(v2_grid), len(phases_fine)))
    Ip_grid = np.zeros_like(P_grid)
    for i, v2 in enumerate(v2_grid):
        for j, ph in enumerate(phases_fine):
            pt = calc_dab_point(v1, float(v2), f_sw, L, float(ph), N)
            P_grid[i, j] = pt["P_W"]
            Ip_grid[i, j] = pt["Ip_rms_A"]

    fig, axes = plt.subplots(2, 2, figsize=(13, 9.5))
    fig.suptitle(
        f"DAB Converter Two-Parameter Sweep  |  "
        f"V1 = {v1:.0f} V, V2 = 230–300 V, f = {f_sw/1e3:.0f} kHz, "
        f"L = {L*1e6:.0f} µH, N = {N:.2g}",
        fontsize=13, fontweight="bold",
    )

    cmap = plt.cm.viridis
    colors = cmap(np.linspace(0.05, 0.92, len(v2_curves)))

    # Panel 1: Power vs Phase for V2 steps + ZVS boundary
    ax = axes[0, 0]
    zvs_ph_pts, zvs_p_pts = [], []
    for c, v2 in zip(colors, v2_curves):
        pts = [calc_dab_point(v1, float(v2), f_sw, L, float(ph), N) for ph in phases_fine]
        ax.plot(phases_fine, [p["P_W"] for p in pts], color=c, lw=1.8, label=f"V2 = {v2:.0f} V")
        zvs_deg = pts[0]["phi_ZVS_sec_deg"]
        pt_zvs = calc_dab_point(v1, float(v2), f_sw, L, zvs_deg, N)
        zvs_ph_pts.append(zvs_deg)
        zvs_p_pts.append(pt_zvs["P_W"])

    ax.plot(zvs_ph_pts, zvs_p_pts, "r--o", lw=1.8, ms=4, label="Secondary ZVS boundary")
    ax.set_title("Power vs. Phase Shift (by V2)")
    ax.set_xlabel("Phase Shift φ [deg]")
    ax.set_ylabel("Transferred Power P [W]")
    ax.set_xlim(0, 90)
    ax.set_ylim(0, None)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, ncol=2, loc="upper left")

    # Panel 2: 2D Contour / Heatmap of Power over (Phase, V2)
    ax = axes[0, 1]
    PH, V2G = np.meshgrid(phases_fine, v2_grid)
    cf = ax.contourf(PH, V2G, P_grid, levels=20, cmap="plasma")
    cs = ax.contour(PH, V2G, P_grid, levels=np.arange(100, 900, 100), colors="white", linewidths=0.8, alpha=0.8)
    ax.clabel(cs, fmt="%d W", fontsize=8)
    zvs_curve_deg = [max(0.0, math.degrees(0.5 * (1.0 - (N * v2 / v1)) * math.pi)) for v2 in v2_grid]
    ax.plot(zvs_curve_deg, v2_grid, "c--", lw=2.0, label="ZVS boundary (left = hard sw.)")
    fig.colorbar(cf, ax=ax, label="Power P [W]")
    ax.set_title("Power Map P(φ, V2) [W]")
    ax.set_xlabel("Phase Shift φ [deg]")
    ax.set_ylabel("Secondary Voltage V2 [V]")
    ax.legend(fontsize=8, loc="lower right")

    # Panel 3: Primary RMS Current vs Phase
    ax = axes[1, 0]
    for c, v2 in zip(colors, v2_curves):
        pts = [calc_dab_point(v1, float(v2), f_sw, L, float(ph), N) for ph in phases_fine]
        ax.plot(phases_fine, [p["Ip_rms_A"] for p in pts], color=c, lw=1.8, label=f"V2 = {v2:.0f} V")
    ax.set_title("Primary RMS Current vs. Phase Shift")
    ax.set_xlabel("Phase Shift φ [deg]")
    ax.set_ylabel("Primary RMS Current Ip_rms [A]")
    ax.set_xlim(0, 90)
    ax.set_ylim(0, None)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, ncol=2, loc="upper left")

    # Panel 4: Power & RMS Current vs V2 at fixed Phase Shifts
    ax = axes[1, 1]
    fixed_phases = [10.0, 20.0, 30.0, 45.0, 60.0, 90.0]
    ph_colors = plt.cm.coolwarm(np.linspace(0.1, 0.95, len(fixed_phases)))
    for c, ph in zip(ph_colors, fixed_phases):
        p_vs_v2 = [calc_dab_point(v1, float(v2), f_sw, L, ph, N)["P_W"] for v2 in v2_grid]
        ax.plot(v2_grid, p_vs_v2, color=c, lw=2.0, label=f"φ = {ph:.0f}°")
    ax.set_title("Power vs. V2 at Fixed Phase Shifts (Linear in V2)")
    ax.set_xlabel("Secondary Voltage V2 [V]")
    ax.set_ylabel("Transferred Power P [W]")
    ax.set_xlim(230, 300)
    ax.set_ylim(0, None)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, ncol=2, loc="upper left")

    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_path, dpi=180)
    if show:
        plt.show()
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="DAB two-parameter (phase & V2) power sweep.")
    parser.add_argument("--v1", type=float, default=V1_DEFAULT, help="Primary voltage V1 [V]")
    parser.add_argument("--v2-min", type=float, default=V2_MIN_DEFAULT, help="Min secondary voltage V2 [V]")
    parser.add_argument("--v2-max", type=float, default=V2_MAX_DEFAULT, help="Max secondary voltage V2 [V]")
    parser.add_argument("--v2-step", type=float, default=10.0, help="V2 step size [V]")
    parser.add_argument("--freq", type=float, default=F_SW_DEFAULT, help="Switching frequency [Hz]")
    parser.add_argument("--inductance", type=float, default=L_LEAK_DEFAULT, help="Inductance L [H]")
    parser.add_argument("--turns-ratio", type=float, default=N_TURNS_DEFAULT, help="Turns ratio N = Np/Ns")
    parser.add_argument("--phase-step", type=float, default=1.0, help="Phase step for CSV export [deg]")
    parser.add_argument("--show", action="store_true", help="Display plots interactively")
    args = parser.parse_args()

    out_dir = Path(__file__).resolve().parent
    v2_summary = np.arange(args.v2_min, args.v2_max + 1e-9, args.v2_step)
    phase_table = np.arange(PHASE_MIN_DEG, PHASE_MAX_DEG + 1e-9, 15.0)
    phase_csv = np.arange(PHASE_MIN_DEG, PHASE_MAX_DEG + 1e-9, args.phase_step)

    print_summary(args.v1, v2_summary, phase_table, args.freq, args.inductance, args.turns_ratio)

    rows = run_sweep(args.v1, v2_summary, phase_csv, args.freq, args.inductance, args.turns_ratio)
    csv_path = out_dir / "dab_sweep_results.csv"
    save_csv(rows, csv_path)

    plot_path = out_dir / "dab_power_sweep_plots.png"
    create_plots(args.v1, args.freq, args.inductance, args.turns_ratio, plot_path, show=args.show)

    print(f"\nSaved CSV sweep table : {csv_path}")
    print(f"Saved sweep plots     : {plot_path}")


if __name__ == "__main__":
    main()
