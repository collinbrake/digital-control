import time
import math
from machine import Pin, I2C, Timer

# =========================================================
# I2C
# =========================================================

i2c = I2C(
    1,
    scl=Pin(19),
    sda=Pin(18),
    freq=400_000
)

# =========================================================
# Distance sensor
# =========================================================

DIST_ADDR = 0x40
REG_DIST = 0x5E

# =========================================================
# DAC
# =========================================================

DAC_ADDR = 0x60

# Active-low latch
latch_n = Pin(20, Pin.OUT, value=1)

# Pre-allocated DAC message buffer.
# This is important because the ISR should not create
# a new bytearray every time it executes.
dac_buf = bytearray(6)

# =========================================================
# Global val
# =========================================================

val = 0
T = 50          # control period (ms)
k = 0           # sample count
r = 0
e = 0
A = 0.5         # step amplitude (cm)
offset = 6.5
dist_cm = 0
i2c_error_count = 0

# closed-loop controller state variables (from closed_loop.py)
u1km1 = 0
u1km2 = 0
e1km1 = 0
e1km2 = 0

# open-loop controller state variables (from open_loop.py)
u2km1 = 0
u2km2 = 0
r2km1 = 0
r2km2 = 0

# plant model state variables (from README.md)
ymkm1 = 0
ymkm2 = 0

# =========================================================
# Timer ISR
# =========================================================

def timer_isr(timer):
    # Ctrl-C can land inside this hard-IRQ (it fires 1000x/s)
    # instead of the main loop; catch it here so it stops the
    # timer cleanly instead of repeating every tick forever.
    try:
        _timer_isr_body(timer)
    except KeyboardInterrupt:
        timer.deinit()


def _timer_isr_body(timer):

    global dac_buf
    global k
    global r
    global e
    global val
    global dist_cm
    global u1km1
    global u1km2
    global e1km1
    global e1km2
    global u2km1
    global u2km2
    global r2km1
    global r2km2
    global ymkm1
    global ymkm2
    global i2c_error_count

    # -------------------------------------------------
    # Read distance sensor
    #
    # On failure, keep the last known dist_cm; a truly
    # stuck bus will also fail the DAC write below, which
    # is what trips the error counter and stops the timer.
    # -------------------------------------------------

    try:
        raw = i2c.readfrom_mem(
            DIST_ADDR,
            REG_DIST,
            2
        )
        dist_cm = (raw[0] * 16 + raw[1]) / 64
    except OSError:
        pass

    # k must advance once per tick regardless of I2C outcome,
    # since it stands in for real elapsed time in the chirp below
    k += 1

    # -------------------------------------------------
    # Bridged-T control (manual Fig. 8.2)
    #
    #   r_ol ---> [ F(z) ] -------------------+---> (+)
    #     |                                   |      |
    #     +-----> [ F(z) ] -> [ G(z) ] -> (+) v     (+) -> u -> DAC
    #                                      ^         ^
    #                                  (-) |         |
    #                            dist_cm --+-> [D(z)]+
    # -------------------------------------------------

    r_ol = A
    if k < 300:
        r_ol = 0

    # Open-loop controller F(z) (exact same difference equation as open_loop.py)
    u2 = 1.72*u2km1 - 0.7396*u2km2 + 14.29*r_ol - 27.57*r2km1 + 13.53*r2km2

    # Simulated plant model G(z) from README.md:
    # a1 = -1.92894, a2 = 0.946607, b1 = 0.00998879, b2 = -0.00861729
    ym = 1.92894*ymkm1 - 0.946607*ymkm2 + 0.00998879*u2km1 - 0.00861729*u2km2

    u2km2 = u2km1
    u2km1 = u2
    r2km2 = r2km1
    r2km1 = r_ol
    ymkm2 = ymkm1
    ymkm1 = ym

    # Reference for closed-loop error includes resting sensor offset
    r = ym + offset

    e = r - dist_cm

    # Closed-loop controller D(z) (exact same difference equation as closed_loop.py)
    u1 = u1km1 + 1.0*e - 0.75*e1km1

    u1 = max(-15.0, min(15.0, u1))

    u1km2 = u1km1
    u1km1 = u1
    e1km2 = e1km1
    e1km1 = e

    # Combine closed-loop and feedforward control signals
    u = max(-15.0, min(15.0, u1 + u2))

    val = -u / 15 * 4095 # align the coil direction with DAC

    # 12-bit DAC: anything beyond 4095 spills into the config bits of the high byte
    val = max(-4095, min(4095, int(val)))

    if val > 0:
        vp = val
        vn = 0
    else:
        vp = 0
        vn = -val

    # -----------------------------------------------------
    # Split vp into two 8-bit bytes
    #
    # hip = four MSBs of the 12-bit value
    # lop = eight LSBs
    # -----------------------------------------------------

    hip = int(vp / 256)
    lop = int(vp) % 256

    # -----------------------------------------------------
    # Split vn into two 8-bit bytes
    # -----------------------------------------------------

    hin = int(vn / 256)
    lon = int(vn) % 256

    # -----------------------------------------------------
    # Create DAC message frame
    #
    # Byte 0: 0x08 -> VOUT1 write command
    # Bytes 1-2: VOUT1 data
    #
    # Byte 3: 0x00 -> VOUT0 write command
    # Bytes 4-5: VOUT0 data
    # -----------------------------------------------------

    dac_buf[0] = 0x08
    dac_buf[1] = hip
    dac_buf[2] = lop

    dac_buf[3] = 0x00
    dac_buf[4] = hin
    dac_buf[5] = lon

    # -----------------------------------------------------
    # Send message to DAC
    # -----------------------------------------------------

    try:
        i2c.writeto(DAC_ADDR, dac_buf, True)
        i2c_error_count = 0
    except OSError:
        i2c_error_count += 1
        if i2c_error_count >= 10:
            timer.deinit()
        return

    # -----------------------------------------------------
    # Assert and de-assert active-low latch
    #
    # LOW  -> latch asserted
    # HIGH -> latch released
    # -----------------------------------------------------

    latch_n.value(0)
    latch_n.value(1)

    file.write(str(k) + "," + str(dist_cm) + "," + str(val) + "," + str(u) + "," + str(r) + "\r\n")

# =========================================================
# CSV logging
# =========================================================

file = open("data.csv", "w")
file.write("k,dist_cm,dac_i2c,u1,r\r\n")

# =========================================================
# Check I2C devices
# =========================================================

print("I2C devices found:")

for address in i2c.scan():
    print(hex(address))

# =========================================================
# Start timer
# =========================================================

timer = Timer(-1)

timer.init(
    freq=1000/T,
    mode=Timer.PERIODIC,
    callback=timer_isr
)

try:

    while True:
        # -------------------------------------------------
        # Print (throttled; USB-serial print on every
        # iteration blocks the loop far longer than 1 ms)
        # -------------------------------------------------

        print(
            k,
            dist_cm,
            val,
            r
        )

        time.sleep(1)

except KeyboardInterrupt:

    dac_buf[0] = 0x08
    dac_buf[1] = 0
    dac_buf[2] = 0

    dac_buf[3] = 0x00
    dac_buf[4] = 0
    dac_buf[5] = 0

    # -----------------------------------------------------
    # Send message to DAC
    # -----------------------------------------------------

    try:
        i2c.writeto(DAC_ADDR, dac_buf, True)
        i2c_error_count = 0
    except OSError:
        i2c_error_count += 1
        if i2c_error_count >= 10:
            timer.deinit()

    # -----------------------------------------------------
    # Assert and de-assert active-low latch
    #
    # LOW  -> latch asserted
    # HIGH -> latch released
    # -----------------------------------------------------

    latch_n.value(0)
    latch_n.value(1)
    print("Stopping...")

finally:

    timer.deinit()
    file.close()
