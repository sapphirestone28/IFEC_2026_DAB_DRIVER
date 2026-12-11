// #############################################################################
//  FILE:   main.c
//  TITLE:  1kW DAB Closed-Loop Controller (CC-CP-CV & V2G)
// #############################################################################

#include "driverlib.h"
#include "device.h"
#include "board.h"
#include "c2000ware_libraries.h"

#include "dab_hal.h"
#include "dab_scaling.h"
#include "dab_filter.h"
#include "dab_control.h"
#include "dab_telemetry.h"

// ---------------------------------------------------------
// BUILD-TIME MODE SELECT (rebuild after changing)
//   1 = Closed loop (PI: CC-CP-CV / V2G)
//   0 = Open loop  (manual phase via test_phase / test_direction)
// ---------------------------------------------------------
#define CLOSED_LOOP_MODE        1

// 1 = start automatically after the 5 s boot window (standalone flash run)
// 0 = wait for enable_gate_drivers = 1 from CCS Expressions (debug session)
#define AUTO_START              1

// Phase limits. 1 pu = 360 deg; 0.25 pu = 90 deg (DAB peak-power point)
#define PHASE_MAX_PU            0.25f           // hard backstop + DAC full scale
#define OPENLOOP_PHASE_MAX_DEG  35.0f           // manual test limit
#define DEG_TO_PU               0.0027777778f   // 1/360

// Hardware DAC on ePWM7B: 0..0.25 pu -> CMPB 240..0
#define DAC_PERIOD_TICKS        240.0f
#define DAC_PU_GAIN             960.0f          // DAC_PERIOD_TICKS / PHASE_MAX_PU

// ---------------------------------------------------------
// GLOBALS
// ---------------------------------------------------------
DAB_HAL_RawSensors_t dab_sensors;
extern DAB_Measurements_t dab_meas;

volatile float current_phase_command = 0.0f;
volatile int   current_direction = 1;

// Profiling Variables
volatile uint32_t isr_start_time = 0;
volatile uint32_t isr_end_time = 0;
volatile uint32_t isr_total_cycles = 0;

// Hardware Controls (Edit in CCS Expressions!)
volatile int clear_hardware_faults = 0; // Set to 1 (with drivers OFF) to clear a latched trip
volatile int enable_gate_drivers   = 0; // Set to 1 to start, 0 to stop. Forced to 0 on any fault.

// Internal run state: written ONLY by the main-loop state machine
volatile int control_running = 0;

// Open-Loop Manual Test Variables (used only when CLOSED_LOOP_MODE == 0)
volatile float test_phase = 0.0f; // Degrees (clamped 0 to OPENLOOP_PHASE_MAX_DEG)
volatile int test_direction = 1;  // 1 = Charge (G2V), -1 = Discharge (V2G)

// Master Variables sent to Hardware
volatile float active_phase_pu = 0.0f;
volatile int active_direction = 1;

// ---------------------------------------------------------
// THE 50 kHz FAST ISR
// ---------------------------------------------------------
// Force the ISR to execute from high-speed RAM instead of Flash
#pragma CODE_SECTION(DAB_Fast_ISR, ".TI.ramfunc");
__interrupt void DAB_Fast_ISR(void)
{
    GPIO_writePin(myGPIOdebug, 1); // Start ISR Profiling
    isr_start_time = CPUTimer_getTimerCount(myCPUTIMER0_BASE);

    // 1. Read Raw Sensors
    DAB_HAL_readSensors(&dab_sensors);

    // 2. Filter Voltages (filters always run, so they are settled at enable)
    float smooth_V_bus_raw = DAB_Run_Voltage_Filter(&filt_V_bus, dab_sensors.V_bus_raw);
    float smooth_V_bat_raw = DAB_Run_Voltage_Filter(&filt_V_bat, dab_sensors.V_bat_raw);

    // 3. Scale and populate dab_meas
    DAB_Scale_Sensors(smooth_V_bus_raw, smooth_V_bat_raw, &dab_sensors, &dab_meas);

    // 4. Filter Currents
    dab_meas.I_bus_A = DAB_Run_Fast_IIR(&filt_I_bus, dab_meas.I_bus_A);
    dab_meas.I_bat_A = DAB_Run_Fast_IIR(&filt_I_bat, dab_meas.I_bat_A);

    // Refresh PUs based on filtered current (Multiplication for FPU speed!)
    dab_meas.I_bus_pu = dab_meas.I_bus_A * I_BASE_INV;
    dab_meas.I_bat_pu = dab_meas.I_bat_A * I_BASE_INV;
    dab_meas.P_bat_W  = dab_meas.V_bat_V * dab_meas.I_bat_A;
    dab_meas.P_bat_pu = dab_meas.P_bat_W * P_BASE_INV;

    // =========================================================
    // 5. CONTROL
    //    Local (non-volatile) outputs: no casting away volatile.
    //    Control runs ONLY while PWM is enabled -> no integrator windup.
    // =========================================================
    float phase_pu = 0.0f;
    int   dir      = 1;

    if (control_running)
    {
#if CLOSED_LOOP_MODE
        // --> CLOSED LOOP: PI controllers calculate phase and direction
        DAB_Run_Control(&dab_meas, &phase_pu, &dir);
#else
        // --> OPEN LOOP: manual phase from CCS
        float ph_deg = test_phase;
        if (ph_deg > OPENLOOP_PHASE_MAX_DEG) ph_deg = OPENLOOP_PHASE_MAX_DEG;
        if (ph_deg < 0.0f)                   ph_deg = 0.0f;
        phase_pu = ph_deg * DEG_TO_PU;
        dir      = test_direction;
#endif
    }
    // else: PWM off -> hold zero phase, controller idle

    // Backstop clamp: protects hardware and keeps the DAC mapping in range
    if (phase_pu > PHASE_MAX_PU) phase_pu = PHASE_MAX_PU;
    if (phase_pu < 0.0f)         phase_pu = 0.0f;
    // Keep -1 / 0 (standby) / +1. Standby must reach the HAL as 0.
    if (dir > 1)  dir = 1;
    if (dir < -1) dir = -1;

    active_phase_pu  = phase_pu;
    active_direction = dir;
    current_phase_command = phase_pu;
    current_direction     = dir;

    // 6. Send commands to Hardware
    DAB_HAL_updatePhaseShift(phase_pu, dir);

    // 7. Clear Interrupts
    ADC_clearInterruptStatus(myADC1_BASE, ADC_INT_NUMBER1);
    ADC_clearInterruptStatus(myADC2_BASE, ADC_INT_NUMBER1);

    isr_end_time = CPUTimer_getTimerCount(myCPUTIMER0_BASE);
    isr_total_cycles = isr_start_time - isr_end_time; // down-counter

    GPIO_writePin(myGPIOdebug, 0); // End ISR Profiling
    Interrupt_clearACKGroup(INTERRUPT_ACK_GROUP1);
}

// ---------------------------------------------------------
// UTILITY
// ---------------------------------------------------------
void delay_loop(void)
{
    DEVICE_DELAY_US(100000); // 100 ms
}

// ---------------------------------------------------------
// MAIN
// ---------------------------------------------------------
void main(void)
{
    Device_init();
    Device_initGPIO();
    Interrupt_initModule();
    Interrupt_initVectorTable();
    Board_init();
    C2000Ware_libraries_init();

    DAB_HAL_Init();
    DAB_Filter_Init();
    DAB_Control_Init(); // Initializes PI controllers
    DAB_Telemetry_Init();

    // Using ADCA (myADC1) trigger
    Interrupt_register(INT_myADC1_1, &DAB_Fast_ISR);

    // PWM off, controller idle, no start request before interrupts go live
    DAB_HAL_disablePWM();
    control_running     = 0;
    enable_gate_drivers = 0;

    EINT;
    ERTM;

    // 5 s boot window: both LEDs blink together. Apply HV now.
    int boot_timer;
    GPIO_writePin(LED_DEBUG, 0);
    GPIO_writePin(LED_DEBUG_2, 0);
    for (boot_timer = 0; boot_timer < 50; boot_timer++)
    {
        GPIO_togglePin(LED_DEBUG);
        GPIO_togglePin(LED_DEBUG_2);
        delay_loop(); // 50 * 100 ms = 5 s
    }

    // Clear any EMI noise trips from HV switch-on.
    DAB_HAL_clearHardwareTrips();
    clear_hardware_faults = 0;

#if AUTO_START
    // Standalone (no debugger): request start once. Main loop resets PI
    // and enables drivers. A fault latches OFF until the MCU is reset.
    enable_gate_drivers = 1;
#endif
    GPIO_writePin(LED_DEBUG, 0);
    GPIO_writePin(LED_DEBUG_2, 0);

    // LED map:
    //   Running/idle, no fault : LED_DEBUG blinks (heartbeat), LED_DEBUG_2 off
    //   Fault latched          : heartbeat stops;
    //                            LED_DEBUG   solid = over-current (DCAEVT1)
    //                            LED_DEBUG_2 solid = over-voltage (DCBEVT1)

    while (1)
    {
        // =========================================================
        // 1. FAULT MANAGEMENT
        // =========================================================
        uint16_t tz_flags = EPWM_getTripZoneFlagStatus(myEPWM4_BASE);

        if ((tz_flags & EPWM_TZ_FLAG_OST) != 0)
        {
            // Hardware has already forced PWMs off. Latch software state OFF
            // and drop the start request so nothing auto-restarts.
            if (control_running)
            {
                DINT;
                DAB_HAL_disablePWM();
                control_running = 0;
                EINT;
            }
            enable_gate_drivers = 0;

            GPIO_writePin(LED_DEBUG,   ((tz_flags & EPWM_TZ_FLAG_DCAEVT1) != 0) ? 1 : 0);
            GPIO_writePin(LED_DEBUG_2, ((tz_flags & EPWM_TZ_FLAG_DCBEVT1) != 0) ? 1 : 0);

            // Manual clear from CCS (drivers are guaranteed OFF here)
            if (clear_hardware_faults == 1)
            {
                DAB_HAL_clearHardwareTrips();
                clear_hardware_faults = 0;
            }
        }
        else
        {
            clear_hardware_faults = 0;      // nothing latched
            GPIO_togglePin(LED_DEBUG);      // heartbeat
            GPIO_writePin(LED_DEBUG_2, 0);

            // =====================================================
            // 2. GATE DRIVER MANAGEMENT (edge-triggered, not every loop)
            // =====================================================
            if ((enable_gate_drivers == 1) && (control_running == 0))
            {
                // START: reset PI states, then enable. Atomic w.r.t. the ISR.
                DINT;
                DAB_Control_Init();
                control_running = 1;
                DAB_HAL_enablePWM();
                EINT;
            }
            else if ((enable_gate_drivers == 0) && (control_running == 1))
            {
                // STOP
                DINT;
                DAB_HAL_disablePWM();
                control_running = 0;
                EINT;
            }
        }

        // =========================================================
        // 3. HARDWARE DAC (ePWM7B duty) -> multimeter
        //    0.0..0.25 pu -> CMPB 240..0. Phase is clamped in the ISR,
        //    so this cannot underflow.
        // =========================================================
        float dac_pu = active_phase_pu; // single read of ISR-owned value
        uint16_t dac_cmpb = (uint16_t)(DAC_PERIOD_TICKS - (dac_pu * DAC_PU_GAIN));
        EPWM_setCounterCompareValue(myEPWM7_BASE, EPWM_COUNTER_COMPARE_B, dac_cmpb);

        // =========================================================
        // 4. TELEMETRY
        // =========================================================
        DAB_Telemetry_Transmit_Binary(&dab_sensors, &dab_meas,
                                      current_phase_command, current_direction);

        delay_loop();
    }
}