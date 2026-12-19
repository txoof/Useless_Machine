import board
import digitalio
import time
import pwmio
import neopixel
import random




from adafruit_debouncer import Debouncer


##### CONSTANTS  #####
# when True, hardware-affecting writes (servo PWM, NeoPixel) are skipped and
# only logged via print() -- used for safe dry-run testing on real hardware
DRY_RUN = False

# shutoff timeout (seconds)
SHUTDOWN_TIMEOUT = 20

# endstop positions for arm - determine these through trial and error
HOME_LOW = 43
HOME_HIGH = 168.5

# --- Stage 3 TEMPORARY hardware-verification safety clamp ----------------
# Originally tighter than the real HOME_LOW/HOME_HIGH range so the first
# live eased-trajectory hardware test had extra margin before the arm could
# reach the enclosure/limit switches.
# Widened back to equal HOME_LOW/HOME_HIGH at the user's explicit request,
# ahead of the originally planned Stage 4 timing, so the arm can be tested
# at full range and actually reach the limit/direction switches. The user
# is watching live and ready to cut power manually if needed.
# TODO(stage4): remove these TEMP_SAFE_* constants and the clamping code
# structure entirely once Stage 4 confirms clean interrupt/early-break
# behavior with the non-blocking main loop.
TEMP_SAFE_LOW = HOME_LOW
TEMP_SAFE_HIGH = HOME_HIGH
# --- /Stage 3 TEMPORARY hardware-verification safety clamp ---------------

# bottom limit switch for detecting when the arm is "home"
LIMIT_SWITCH_PHY = board.D9

# top direction switch DPDT switch
DIRECTION_SWITCH_PHY = board.D7

# servo PWM
SERVO_PWM_PHY = board.D10

# The latching relay is latched on by the DPDT switch
# After the program has sat idle, send +3v pulse to switch off relay and disconnect battery
RELAY_OFF_PHY = board.D13

# NeoPixel driver PIN
PIXEL_PWM_PHY = board.A1
NUM_PIX = 7
PIX_BRIGHT_MAX = 1
RED = (255, 0, 0)
RED_LT = (240,128,128)
ORANGE = (255, 128, 0)
ORANGE_LT = (255,69,0)
PINK = (255, 20, 147)
YELLOW = (255, 150, 0)
GREEN = (0, 255, 0)
GREEN_DK = (85,107,47)
CYAN = (0, 255, 255)
BLUE = (0, 0, 255)
NAVY = (0, 0, 128)
PURPLE = (180, 0, 255)
BLACK = (0, 0, 0)

# Stage 5: pixel color fade engine. TUNABLE -- seconds for the displayed
# color to (essentially) catch up to a new target after a program
# step/segment change or a parked black-out. Short enough to read as a
# quick, deliberate fade rather than a slow crossfade, but long enough that
# color changes no longer look like an instant hard cut.
FADE_TIME = 0.2

# Stage 6: parked/idle "heartbeat" -- a repeating bright-red/dim-blue pulse
# shown while the arm is parked and waiting (and not yet timed out), so idle
# reads as "alive, waiting" rather than just going dark. It is purely a
# visual target fed into the existing Stage 5 fade engine (set_target_color /
# step_pixel_fade) -- it never touches shutdown_timer or the timeout check,
# and the arm still shuts down on schedule underneath it.
#
# The cycle is a 3-leg piecewise ramp between keyframe colors:
#   dim blue -> bright red       (ramp up, quick)
#   bright red -> dim red        (ramp down, part 1)
#   dim red -> dim blue          (ramp down, part 2, closes the loop)
# Keyframe colors are plain (R, G, B) 0-255 tuples (no separate brightness
# scalar) so the bright-red peak can be driven to full intensity while the
# dim colors stay clearly dimmer for contrast, per explicit request.
HEARTBEAT_BRIGHT_RED = (255, 0, 0)  # TUNABLE: peak color, full intensity
HEARTBEAT_DIM_RED = (40, 0, 0)      # TUNABLE: end of ramp-down part 1
HEARTBEAT_DIM_BLUE = (0, 0, 40)     # TUNABLE: cycle's low point

HEARTBEAT_RAMP_UP_TIME = 1.2    # TUNABLE: seconds, dim blue -> bright red
HEARTBEAT_RAMP_DOWN_1_TIME = 1.5  # TUNABLE: seconds, bright red -> dim red
HEARTBEAT_RAMP_DOWN_2_TIME = 2.3  # TUNABLE: seconds, dim red -> dim blue
# total cycle length, derived from the three leg durations above
HEARTBEAT_PERIOD = (HEARTBEAT_RAMP_UP_TIME + HEARTBEAT_RAMP_DOWN_1_TIME
                     + HEARTBEAT_RAMP_DOWN_2_TIME)

HEARTBEAT_STEP = 0.3  # TUNABLE: seconds between color updates. Coarse on
                      # purpose (not every tick) so the fade engine still
                      # has room to ease between successive targets, and so
                      # set_target_color's change-logging doesn't spam from
                      # a target that's perpetually jittering by a hair


# min and max duty cycle for PWM servo 0.5==0 degrees; 2.5==180 degrees
DUTY_MIN = 0.5 # 0 degrees
DUTY_MAX = 2.5 # 180 degrees

# Program step `speed` values are LITERAL degrees/second, used as the MAXIMUM
# (cap) speed for that segment by the whole-run trapezoidal planner in
# plan_trajectory() -- the arm never exceeds it anywhere in the segment.
# (Before the planner they were each segment's forced MEAN speed, with
# smoothstep peaks of 1.5x that value, so the same numbers now move the arm
# somewhat slower overall.) They are no longer the legacy
# ~0-1 "degrees per loop iteration" values from the old fixed-step motion
# system. This multiplier is applied uniformly to every step so overall
# speed can be tuned with one constant change instead of editing every
# program. 1.0 == use the authored deg/sec values as-is.
# Hardware-verified: the whole-run trapezoidal planner above was confirmed
# smooth on the real servo (no audible/visible phase jumps, the earlier
# surge-brake-surge motion is gone), and 0.85 was tested directly on
# hardware and confirmed as a good working speed -- this is no longer a
# cautious first-test guess.
GLOBAL_SPEED_MULTIPLIER = 0.85

# Maximum servo acceleration/deceleration (deg/sec^2) for the whole-run
# trapezoidal trajectory planner (plan_trajectory). TUNABLE.
# Every speed change -- ramping up from rest, slowing to a lower-capped
# segment (e.g. the final approach into a switch), and stopping at the end
# of a run -- happens at exactly this constant rate.
# Conservative first-hardware-test value: 500 deg/s^2 reaches a 200 deg/sec
# cruise in 0.4s (over 40 deg) and the current 0.5x-multiplied cruise
# speeds (~100-140 deg/sec) in 0.2-0.28s (over 10-20 deg), well within the
# ~125 deg HOME_LOW..HOME_HIGH travel, while staying far below what a
# hobby servo can physically follow (no-load ~0.1-0.2s/60deg). Lower =
# gentler but more of each move is spent ramping; higher = snappier. Raise
# only after hardware verification, like every other speed constant.
MAX_ACCEL_DEG_PER_SEC2 = 500

# max, min angle
ANGLE_MIN = 0
ANGLE_MAX = 180

# soft landing program step for parking arm - this should always be the last
# step for a retreat program
SOFT_LANDING = (None, None, 0.25)

# Stage 8: per-run variety. Each attack/retreat program (except ret_fault)
# is converted ONCE at boot into a descriptor whose numeric fields are
# (lo, hi) ranges, and a concrete program is sampled from it each time a
# program is dispatched (build_descriptor / sample_program). Only the
# numbers inside existing steps vary -- never the step count, order,
# direction, pauses-vs-moves, or colors. All TUNABLE.
#
# Angle jitter for waypoint k is +/- min(ANGLE_JITTER_MAX,
#   ANGLE_JITTER_GAP_FRACTION * gap to previous waypoint,
#   ANGLE_JITTER_GAP_FRACTION * gap to next waypoint,
#   ANGLE_JITTER_GAP_FRACTION * distance to HOME_LOW and to HOME_HIGH).
# With the fraction < 0.5, two neighbours can each move at most
# 0.3 * gap toward each other, so at least 0.4 * gap always separates them
# -- order/direction between consecutive waypoints can never flip or
# collapse, and a jittered angle never leaves HOME_LOW..HOME_HIGH (so the
# safety clamp never alters it). validate_descriptor() re-checks this from
# the worst-case range ends at boot.
ANGLE_JITTER_MAX = 4.0           # degrees, hard cap on any waypoint's jitter
ANGLE_JITTER_GAP_FRACTION = 0.3  # must stay < 0.5 (see above)
# Waypoints within this many degrees of HOME_LOW/HOME_HIGH (the switch
# endpoints, and the HOME_LOW+2 peek-a-boo dips) are NEVER jittered: the
# endpoints must still reach their switches, and the dips must not creep
# closer to the limit switch.
ANGLE_JITTER_STOP_MARGIN = 3.0
# Move speed range: authored deg/sec * (1 +/- SPEED_JITTER_FRAC). For moves
# INTO a stop-margin waypoint (switch approaches / dips) the range is
# one-sided, (1 - SPEED_JITTER_FRAC)..1, so they are never faster than
# authored.
SPEED_JITTER_FRAC = 0.15
# Pause duration range: authored secs * (1 +/- PAUSE_JITTER_FRAC).
# SOFT_LANDING steps are left fixed.
PAUSE_JITTER_FRAC = 0.25

##### /CONSTANTS #####

def heart_beat(t=10):
    # simply outputs a tick to the console; helpful in debugging
    global timer

    if time.monotonic() - timer >= t:
        timer = time.monotonic()
        print(f'tick: {timer}')
        return True
    else:
        return False



##### PIN OBJECTS  #####
limit_switch_pin = digitalio.DigitalInOut(LIMIT_SWITCH_PHY)
limit_switch_pin.direction = digitalio.Direction.INPUT
limit_switch_pin.pull = digitalio.Pull.DOWN
# Debounce the lmit switch - this is critical
limit_switch = Debouncer(limit_switch_pin)

direction_switch_pin = digitalio.DigitalInOut(DIRECTION_SWITCH_PHY)
direction_switch_pin.direction = digitalio.Direction.INPUT
direction_switch_pin.pull = digitalio.Pull.DOWN
# debounce the DPDT direction switch on the outside of the box
direction_switch = Debouncer(direction_switch_pin)

# relay power-off pin 
relay_pin = digitalio.DigitalInOut(RELAY_OFF_PHY)
relay_pin.direction = digitalio.Direction.OUTPUT

# servo pwm OUTPUT
servo = pwmio.PWMOut(SERVO_PWM_PHY, duty_cycle=2**15, frequency=50)


# NeoPixel pwm OUTPUT
pixels = neopixel.NeoPixel(PIXEL_PWM_PHY, NUM_PIX, brightness=PIX_BRIGHT_MAX,
                           auto_write=False)
##### /PIN OBJECTS #####

def send_shutdown_pulse():
    '''Pulse the relay-off pin to release the latching relay and let the
    board power down. This is the one place the pulse itself lives -- the
    normal timed shutdown and the boot-time descriptor-validation failsafe
    both call this instead of toggling relay_pin directly.'''
    print('sending shutdown pulse')
    relay_pin.value = True
    time.sleep(1)
    relay_pin.value = False

def validate_test_override(var_name, value, *desc_dicts):
    '''Stage 9: shared boot-time validation for att_test/ret_test when set to
    a program name (string) rather than a raw program list -- checks the
    name exists in at least one of the given descriptor dicts, and releases
    the relay via send_shutdown_pulse() before failing if not. A typo here
    would otherwise crash at the first attack/retreat with the relay latched
    on, so this runs at boot instead.'''
    if isinstance(value, str) and not any(value in d for d in desc_dicts):
        send_shutdown_pulse()
        raise ValueError(f'{var_name}: unknown program name "{value}"')

def map_range(a, b, s):
    '''Map range (min a, max a) to range (min b, max b) for value s
    '''
    (a1, a2), (b1, b2) = a, b
    return b1 + ((s - a1) * (b2 - b1) / (a2 - a1))

def angle_to_duty(angle, frequency=50):
    '''convert angle between ANGLE_MIN-ANGLE_MAX to a position between DUTY_MIN-DUTY_MAX'''
    pulse_ms = map_range((ANGLE_MIN, ANGLE_MAX), (DUTY_MIN, DUTY_MAX), angle)

    period_ms = 1.0 / frequency * 1000.0
    return int(pulse_ms / (period_ms / 65535.0))

def go_to_angle(dest_angle):
    '''move servo directly to angle'''
    print(f'moving to: {dest_angle}')
    if not DRY_RUN:
        servo.duty_cycle = angle_to_duty(dest_angle)

def clamp_temp_safe(angle):
    '''clamp angle to the Stage 3 TEMPORARY safety band'''
    if angle > TEMP_SAFE_HIGH:
        angle = TEMP_SAFE_HIGH
    if angle < TEMP_SAFE_LOW:
        angle = TEMP_SAFE_LOW
    return angle

def move_direction(from_angle, to_angle):
    '''direction (+1/-1) of a move after safety clamping, 0 if negligible'''
    d = clamp_temp_safe(to_angle) - clamp_temp_safe(from_angle)
    if abs(d) < 0.01:
        return 0
    return 1 if d > 0 else -1

def is_move_step(step):
    '''True if a program step is a real (non-pause, non-degenerate) move'''
    return (not step[2] and step[0] is not None and step[1] is not None
            and step[1] * GLOBAL_SPEED_MULTIPLIER >= 0.0001)

def step_color(step):
    '''color of a program step, BLACK if the step has no color field'''
    try:
        return step[3]
    except IndexError:
        return BLACK

def lerp_color(c0, c1, frac):
    '''linearly interpolate between two (r, g, b) colors, frac in [0.0, 1.0]'''
    r0, g0, b0 = c0
    r1, g1, b1 = c1
    return (r0 + (r1 - r0) * frac,
            g0 + (g1 - g0) * frac,
            b0 + (b1 - b0) * frac)

def heartbeat_color(t):
    '''pulsing target color for the parked/idle heartbeat at time t (seconds,
    e.g. time.monotonic()): a repeating 3-leg ramp dim blue -> bright red
    (up), bright red -> dim red (down, part 1), dim red -> dim blue (down,
    part 2, closing the loop). t is quantized to HEARTBEAT_STEP so the
    target only changes a few times a second instead of every tick -- the
    Stage 5 fade engine (FADE_TIME) then smooths each small step into the
    next, which is what actually makes the pulse look like a continuous
    glide rather than a sequence of jumps.'''
    quantized_t = int(t / HEARTBEAT_STEP) * HEARTBEAT_STEP
    phase = quantized_t % HEARTBEAT_PERIOD

    if phase < HEARTBEAT_RAMP_UP_TIME:
        frac = phase / HEARTBEAT_RAMP_UP_TIME
        c0, c1 = HEARTBEAT_DIM_BLUE, HEARTBEAT_BRIGHT_RED
    elif phase < HEARTBEAT_RAMP_UP_TIME + HEARTBEAT_RAMP_DOWN_1_TIME:
        frac = (phase - HEARTBEAT_RAMP_UP_TIME) / HEARTBEAT_RAMP_DOWN_1_TIME
        c0, c1 = HEARTBEAT_BRIGHT_RED, HEARTBEAT_DIM_RED
    else:
        frac = ((phase - HEARTBEAT_RAMP_UP_TIME - HEARTBEAT_RAMP_DOWN_1_TIME)
                / HEARTBEAT_RAMP_DOWN_2_TIME)
        c0, c1 = HEARTBEAT_DIM_RED, HEARTBEAT_DIM_BLUE

    return lerp_color(c0, c1, frac)

def set_target_color(c):
    '''set the color the fade engine eases current_display_color toward
    (logged only when the target actually changes, to avoid per-tick spam)'''
    global target_color, logged_target_color
    target_color = c
    if c != logged_target_color:
        print(f'color target: {c}')
        logged_target_color = c

def step_pixel_fade():
    '''ease current_display_color a bit closer to target_color, based on
    real elapsed time since the last call (same time-based approach as the
    servo trajectory sampling, not a fixed per-frame step), and write the
    result to the strip (skipped in DRY_RUN, matching the existing pattern).
    Call this every tick anywhere a run loop polls/samples -- run_trajectory,
    pause, and the main loop -- so fades stay smooth regardless of which
    loop currently has control.'''
    global current_display_color, last_pixel_time
    now = time.monotonic()
    dt = 0.0 if last_pixel_time is None else now - last_pixel_time
    last_pixel_time = now

    frac = min(dt / FADE_TIME, 1.0) if FADE_TIME > 0 else 1.0
    r, g, b = current_display_color
    tr, tg, tb = target_color
    r += (tr - r) * frac
    g += (tg - g) * frac
    b += (tb - b) * frac
    current_display_color = (r, g, b)

    if not DRY_RUN:
        pixels.fill((int(round(r)), int(round(g)), int(round(b))))
        pixels.show()

def plan_trajectory(start_angle, steps):
    '''plan ONE trapezoidal (constant-acceleration) velocity profile across a
    whole run of consecutive, same-direction move steps -- the same
    junction-speed technique CNC/3D-printer motion planners use.

    The caller (main loop) guarantees `steps` is non-empty, every step is a
    real move (is_move_step), every segment has non-negligible length, and
    all segments move in the same direction. Pause steps and direction
    reversals are run boundaries, so every run starts AND ends at rest.

    Each step's authored deg/sec (x GLOBAL_SPEED_MULTIPLIER) is a hard speed
    CAP for that segment -- not a forced average as with the old
    per-segment smoothstep -- so a low final-approach value is a true
    ceiling on how fast the arm can be moving anywhere in that last
    segment, including where it touches the switch, and the profile then
    decelerates to v=0 at the final waypoint.

    Constant-acceleration phases only (acceleration steps between +A, 0 and
    -A, i.e. infinite jerk at phase changes). This is a deliberate
    simplification over a jerk-limited S-curve; velocity is continuous
    everywhere and acceleration never reverses sign at a waypoint unless
    the speed caps actually require it.

    All waypoint angles are clamped with clamp_temp_safe() BEFORE planning,
    so every planned position lies between two clamped waypoints (each
    segment's position is monotonic between its clamped endpoints).

    Returns a list of segments, each a tuple:
        (start_angle, dest_angle, direction, length, v_start, v_peak,
         t_accel, t_cruise, t_decel, d_accel, d_cruise, duration, color)
    '''
    a = MAX_ACCEL_DEG_PER_SEC2

    # clamped waypoint geometry + per-segment caps
    angles = [clamp_temp_safe(start_angle)]
    caps = []
    for s in steps:
        angles.append(clamp_temp_safe(s[0]))
        caps.append(s[1] * GLOBAL_SPEED_MULTIPLIER)
    n = len(caps)
    lengths = [abs(angles[k + 1] - angles[k]) for k in range(n)]

    # junction speeds v[0..n]: rest at both ends of the run; each interior
    # junction capped by the slower of its two adjoining segments
    v = [0.0] * (n + 1)
    for k in range(1, n):
        v[k] = min(caps[k - 1], caps[k])

    # forward pass: can't arrive faster than accelerating at A from the
    # previous junction allows
    for k in range(1, n + 1):
        lim = (v[k - 1] * v[k - 1] + 2 * a * lengths[k - 1]) ** 0.5
        if v[k] > lim:
            v[k] = lim
    # backward pass: can't be faster than what can still brake at A to the
    # next junction's speed (this is what makes the final approach begin
    # slowing down early enough to reach its cap, and then reach zero).
    # Running backward after forward preserves the forward constraint.
    for k in range(n - 1, -1, -1):
        lim = (v[k + 1] * v[k + 1] + 2 * a * lengths[k]) ** 0.5
        if v[k] > lim:
            v[k] = lim
    v[0] = 0.0
    v[n] = 0.0

    segments = []
    for k in range(n):
        L = lengths[k]
        vs = v[k]
        ve = v[k + 1]
        # highest speed reachable inside this segment given entry/exit
        # speeds, capped by the segment's authored speed
        vp = ((2 * a * L + vs * vs + ve * ve) / 2) ** 0.5
        if vp > caps[k]:
            vp = caps[k]
        # float-safety: never let the peak fall below either end speed
        if vp < vs:
            vp = vs
        if vp < ve:
            vp = ve
        t1 = (vp - vs) / a
        t3 = (vp - ve) / a
        d1 = (vp * vp - vs * vs) / (2 * a)
        d3 = (vp * vp - ve * ve) / (2 * a)
        d2 = L - d1 - d3
        if d2 < 0.0:
            d2 = 0.0
        t2 = d2 / vp
        direction = 1 if angles[k + 1] > angles[k] else -1
        segments.append((angles[k], angles[k + 1], direction, L, vs, vp,
                         t1, t2, t3, d1, d2, t1 + t2 + t3,
                         step_color(steps[k])))
    return segments

def segment_position(seg, tau):
    '''angle along a planned segment `tau` seconds after entering it'''
    (start, dest, direction, L, vs, vp, t1, t2, t3, d1, d2, dur, _) = seg
    a = MAX_ACCEL_DEG_PER_SEC2
    if tau <= 0.0:
        s = 0.0
    elif tau < t1:
        s = vs * tau + 0.5 * a * tau * tau
    elif tau < t1 + t2:
        s = d1 + vp * (tau - t1)
    elif tau < dur:
        u = tau - t1 - t2
        s = d1 + d2 + vp * u - 0.5 * a * u * u
    else:
        return dest
    if s > L:
        s = L
    if s < 0.0:
        s = 0.0
    return start + direction * s

def run_trajectory(current_angle, segments, attack, fault_retreat=False):
    '''execute a planned multi-waypoint run, sampling the profile against
    real elapsed time once per loop iteration. Polls the limit/direction
    switches before EVERY servo write and aborts the whole run immediately
    on a relevant change, exactly like the old per-segment rotate_to_angle.

    Args:
        current_angle (real): angle the arm is at when the run starts
        segments (list): output of plan_trajectory()
        attack (bool): True - arm moves out (ccw), False - arm moves in (cw)
        fault_retreat (bool): True while running the Stage 7 fault retreat.
            The direction switch is deliberately NOT allowed to abort it
            (it is still in the attack position, which would otherwise
            cancel a retreat on the first tick); the limit switch still
            ends it as normal.

    Returns:
        (current_angle, break_out, limit_hit): the last angle actually
        commanded (clamped), whether the run was aborted by a switch
        change, and whether that abort was caused by the bottom limit
        switch (as opposed to the direction switch)
    '''
    def check_angle(angle):
        '''clamp angle to the Stage 3 TEMPORARY safety range (see
        TEMP_SAFE_LOW/TEMP_SAFE_HIGH constants)'''
        return clamp_temp_safe(angle)

    # all segments in a run share one direction (run boundary otherwise)
    direction = segments[0][2]
    total = 0.0
    for seg in segments:
        total += seg[11]

    break_out = False
    breakout_msg = None
    limit_hit = False

    print(f'TRAJECTORY: {len(segments)} segment(s), {total:.3f}s, '
          f'accel {MAX_ACCEL_DEG_PER_SEC2} deg/s^2')
    for seg in segments:
        print(f'  -> {seg[1]}; v_in {seg[4]:.1f} peak {seg[5]:.1f} '
              f'deg/sec; {seg[11]:.3f}s')

    seg_idx = 0
    seg_t0 = 0.0  # run-relative time at which segments[seg_idx] begins
    set_target_color(segments[0][12])

    start_time = time.monotonic()

    while True:
        limit_switch.update()
        direction_switch.update()

        # Stage 4: the direction switch aborts based on the PROGRAM's intent
        # (attack vs retreat), regardless of which way the arm is physically
        # moving -- attack programs contain downward runs (peek-a-boo dips)
        # and retreat programs contain upward runs (just-checking), and a
        # user flip during those must be caught immediately too.
        if attack == True and direction_switch.value == True:
            break_out = True
            breakout_msg = 'direction switch changed to "True" '

        if (attack == False and not fault_retreat
                and direction_switch.value == False):
            break_out = True
            breakout_msg = 'direction switch changed to "False"'

        # the bottom limit switch can only be newly hit while moving down
        if direction == -1 and limit_switch.value == True:
            break_out = True
            limit_hit = True
            breakout_msg = 'bottom limit siwtch hit'

        if break_out:
            print(f'{breakout_msg}')
            break

        elapsed = time.monotonic() - start_time

        # advance to the segment containing `elapsed` (time is monotonic,
        # so the index only ever moves forward)
        while (seg_idx < len(segments) - 1
               and elapsed >= seg_t0 + segments[seg_idx][11]):
            seg_t0 += segments[seg_idx][11]
            seg_idx += 1
            set_target_color(segments[seg_idx][12])

        # ease the displayed pixel color toward the current target every
        # tick, sampled against real elapsed time just like the servo
        # position below, instead of jumping straight to it
        step_pixel_fade()

        current_angle = check_angle(
            segment_position(segments[seg_idx], elapsed - seg_t0))

        if DRY_RUN:
            print(f'  t={elapsed:.3f} seg={seg_idx} angle={current_angle:.2f}')
        else:
            servo.duty_cycle = angle_to_duty(current_angle)

        if elapsed >= total:
            break

    current_angle = check_angle(current_angle)
    print('')
    return current_angle, break_out, limit_hit

def pause(s, attack, fault_retreat=False):
    '''pause for s seconds using monotonic timer, polling switches every tick.
    Breaks out as soon as the direction switch disagrees with the running
    program (True during an attack, False during a retreat) -- the same
    intent rule run_trajectory uses. (Comparing against the switch value
    captured at pause START would miss a flip that happened during the
    preceding move and leave the full pause to run out.)

    Args:
        s(real): seconds to pause
        attack(bool): True if the running program is an attack
        fault_retreat(bool): True during the Stage 7 fault retreat -- the
            direction switch does not cancel the pause (see run_trajectory)

    Returns:
        bool: true if pause was interrupted by a switch state change
    '''
    t = time.monotonic()
    break_out = False
    breakout_msg = None

    print(f'pausing for {s} seconds')
    while time.monotonic() - t < s:
        limit_switch.update()
        direction_switch.update()
        step_pixel_fade()

        if not fault_retreat and direction_switch.value == attack:
            # attack and switch True, or retreat and switch False
            breakout_msg = 'user changed switch, pause canceled'
            break_out = True

        if break_out:
            print(breakout_msg)
            break

    return break_out

def find_index(current_angle, program, attack=True):
    '''find the first tuple who's 0th element is closest to current_angle

    Args:
        current_angle(real): angle of arm
        program(list of tuple): attack/retreat program
        attack(bool): true - search for first element that is >= current_angle
                      false - search for first element that is <= current_angle
    '''

    # for attack
    for i, val in enumerate(program):
        try:
            if attack:
                if val[0] >= current_angle:
                    break
            else:
                if val[0] <= current_angle:
                    break
        except TypeError:
            next

    return i

def _near_stop(angle):
    '''True if a waypoint is within ANGLE_JITTER_STOP_MARGIN of (or beyond)
    HOME_LOW/HOME_HIGH -- such waypoints are never angle-jittered'''
    return (angle - HOME_LOW < ANGLE_JITTER_STOP_MARGIN
            or HOME_HIGH - angle < ANGLE_JITTER_STOP_MARGIN)

def build_descriptor(program):
    '''Stage 8: convert a fixed program into a descriptor: same steps, same
    shape, but each jittered numeric field becomes a (lo, hi) range (fixed
    fields stay plain values; None and colors pass through). See the
    ANGLE/SPEED/PAUSE_JITTER constants for the bounds.'''
    frac = ANGLE_JITTER_GAP_FRACTION
    # indices of waypoint (angle-bearing) steps; pauses are skipped so a
    # waypoint's neighbours are the waypoints before/after it in the program
    wp = [k for k, s in enumerate(program) if s[0] is not None]
    desc = []
    for k, step in enumerate(program):
        if step == SOFT_LANDING:
            desc.append(step)
            continue
        angle, speed, pause_s = step[0], step[1], step[2]
        rest = tuple(step[3:])  # color, if present (3-tuples stay 3-tuples)

        if angle is not None:
            if _near_stop(angle):
                bound = 0.0
            else:
                pos = wp.index(k)
                bound = min(ANGLE_JITTER_MAX,
                            frac * (angle - HOME_LOW),
                            frac * (HOME_HIGH - angle))
                if pos > 0:
                    bound = min(bound,
                                frac * abs(angle - program[wp[pos - 1]][0]))
                if pos < len(wp) - 1:
                    bound = min(bound,
                                frac * abs(program[wp[pos + 1]][0] - angle))
            if bound > 0:
                angle = (angle - bound, angle + bound)

        if speed is not None and not pause_s:
            if step[0] is not None and _near_stop(step[0]):
                speed = (speed * (1 - SPEED_JITTER_FRAC), speed)
            else:
                speed = (speed * (1 - SPEED_JITTER_FRAC),
                         speed * (1 + SPEED_JITTER_FRAC))

        if pause_s:
            pause_s = (pause_s * (1 - PAUSE_JITTER_FRAC),
                       pause_s * (1 + PAUSE_JITTER_FRAC))

        desc.append((angle, speed, pause_s) + rest)
    return desc

def _range_ends(f):
    '''(lo, hi) of a descriptor field, whether ranged or fixed'''
    return f if isinstance(f, tuple) else (f, f)

def validate_descriptor(name, program, desc):
    '''Stage 8 boot-time sanity check, from worst-case range ends: every pair
    of consecutive waypoints keeps its original direction with > 0.01 deg
    to spare (move_direction's threshold), jittered angles stay inside
    HOME_LOW..HOME_HIGH, and speeds/pauses stay positive. Raises ValueError
    -- deterministic for the fixed program tables, so it can only fire on a
    bad edit to them or to the jitter constants.'''
    prev_k = None
    for k, step in enumerate(program):
        d = desc[k]
        if len(d) != len(step):
            raise ValueError(f'{name} step {k}: shape changed')
        if step[2]:
            if _range_ends(d[2])[0] <= 0:
                raise ValueError(f'{name} step {k}: pause not positive')
        if step[1] is not None and not step[2]:
            if _range_ends(d[1])[0] <= 0:
                raise ValueError(f'{name} step {k}: speed not positive')
        if step[0] is None:
            continue
        lo, hi = _range_ends(d[0])
        if isinstance(d[0], tuple) and (lo < HOME_LOW or hi > HOME_HIGH):
            raise ValueError(f'{name} step {k}: jitter leaves home range')
        if prev_k is not None:
            plo, phi = _range_ends(desc[prev_k][0])
            orig = step[0] - program[prev_k][0]
            if orig > 0 and not lo - phi > 0.01:
                raise ValueError(f'{name} step {k}: order not preserved')
            if orig < 0 and not plo - hi > 0.01:
                raise ValueError(f'{name} step {k}: order not preserved')
            if orig == 0 and (plo != phi or lo != hi):
                raise ValueError(f'{name} step {k}: equal waypoints jittered')
        prev_k = k
    return desc

def sample_program(desc):
    '''Stage 8: draw one concrete program (plain list of step tuples, exactly
    the format the dispatch/planner code has always consumed) from a
    descriptor. Called once per dispatch, never per step/tick.'''
    def pick(f):
        if isinstance(f, tuple):
            return random.uniform(f[0], f[1])
        return f
    program = []
    for d in desc:
        if d == SOFT_LANDING:
            program.append(d)
        else:
            program.append((pick(d[0]), pick(d[1]), pick(d[2])) + tuple(d[3:]))
    return program

def print_program(program):
    '''log a sampled program compactly'''
    parts = []
    for s in program:
        if s[2]:
            parts.append(f'pause {s[2]:.2f}s')
        elif s[0] is not None:
            parts.append(f'{s[0]:.1f}@{s[1]:.0f}')
    print('  steps: ' + ', '.join(parts))



##### STATES #####
# explicit machine states - the main loop dispatches on a single `state`
# variable holding one of these instead of a pile of booleans
STATE_IDLE = 'IDLE'
STATE_ATTACK = 'ATTACK'
STATE_RETREAT = 'RETREAT'
# Stage 7: FAULT path, not part of the normal attack->retreat flow. Entered
# only when the bottom limit switch trips during an ATTACK (e.g. a Peek A
# Boo dip reaching the home stop). Runs ret_fault straight home, ignoring
# the direction switch, then normal dispatch resumes.
STATE_FAULT_RETREAT = 'FAULT_RETREAT'
STATE_SHUTDOWN = 'SHUTDOWN'
##### /STATES #####

##### GLOBALS  #####
# Attack/Retreat routines
# Format: [(angle, speed, pause, color), ()]
# angle(real: 0-180),
# speed(real): LITERAL degrees/second, the MAXIMUM speed for the segment
#              (see plan_trajectory), scaled by GLOBAL_SPEED_MULTIPLIER. Cruise segments
#              ~150-280 deg/sec; final approach into a switch ~40-80.
# sec. pause(real)
# color(3-tuple of int)
## TODO:  move to external file


# coy
att_peek_a_boo = [(62, 100, None, PINK), (None, None, 1, PINK),
              (HOME_LOW+2, 220, None, CYAN), (None, None, .5, CYAN),
              (70, 100, None, PINK), (None, None, 1, PINK),
              (HOME_LOW+2, 220, None, CYAN), (None, None, .5, CYAN),
              (HOME_HIGH-10, 200, None, ORANGE),
              (HOME_HIGH, 70, None, ORANGE)]

# standard in and out
att_standard = [(90, 220, None, RED),
                   (110, 200, None, RED),
                   (HOME_HIGH - 15, 200, None, RED),
                   (HOME_HIGH, 70, None, RED)]

#hurry up and wait
att_hurry_wait = [(90, 250, None, GREEN),
                  (130, 250, None, GREEN),
                  (150, 250, None, GREEN),
                  (None, None, 4, GREEN_DK),
                  (HOME_HIGH, 60, None, GREEN)]


att_ever_slower = [(90, 180, None, RED),
                   (110, 140, None, RED_LT),
                   (130, 100, None, ORANGE_LT),
                   (145, 70, None, ORANGE),
                   (150, 50, None, PINK),
                   (HOME_HIGH, 40, None, PINK)]

# Stage 9: hardware-verified attack patterns, now in att_dict below and so
# in normal random rotation. They are built and validated at boot the same
# way as the rest of att_dict (see att_desc_dict below).

# fake-out: lunge partway, genuinely reverse (the planner stops at the
# reversal, so it reads as a feint), brief beat, then commit to the switch.
# The reversal dips back to 85 -- far above HOME_LOW, so it can never reach
# the limit switch.
att_fake_out = [(130, 220, None, RED),
                (85, 180, None, PURPLE),
                (None, None, .4, PURPLE),
                (HOME_HIGH - 12, 250, None, RED),
                (HOME_HIGH, 70, None, RED)]

# multi-stage: slow, creeping graduated advances with short holds, then a
# fast decisive lunge that still drops to a normal final-approach cap for
# the last 10 degrees into the switch.
att_stalk_pounce = [(70, 60, None, NAVY),
                    (None, None, .6, NAVY),
                    (90, 50, None, NAVY),
                    (None, None, .6, NAVY),
                    (110, 50, None, PURPLE),
                    (None, None, 1.0, PURPLE),
                    (HOME_HIGH - 10, 280, None, RED),
                    (HOME_HIGH, 80, None, RED)]

att_dict = {'A.Standard': att_standard,
            'A.Peek A Boo': att_peek_a_boo,
            'A.Hurry Up and Wait': att_hurry_wait,
            'A.Ever Slower': att_ever_slower,
            'A.Fake Out': att_fake_out,
            'A.Stalk and Pounce': att_stalk_pounce}

att_test_dict = {}


ret_standard = [(150, 220, None, BLUE),
                (70, 220, None, BLUE),
                (60, 160, None, BLUE),
                (50, 110, None, BLUE),
                (HOME_LOW, 60, None, BLUE),
                (None, None, .25)]

ret_ever_slower = [(150, 180, None, RED),
                   (145, 140, None, RED_LT),
                   (130, 100, None, ORANGE_LT),
                   (80, 70, None, ORANGE),
                   (50, 50, None, PINK),
                   (HOME_LOW, 40, None, BLUE),
                   (None, None, .25)]

ret_just_checking = [(150, 160, None, BLUE),
                     (None, None, 1, NAVY),
                     (120, 160, None, BLUE),
                     (None, None, 1, NAVY),
                     (50, 230, None, BLUE),
                     (None, None, .5, NAVY),
                     (62, 100, None, RED),
                     (None, None, 1.25, NAVY),
                     (50, 60, None, BLUE),
                     (None, None, .5, NAVY),
                     (62, 100, None, RED),
                     (None, None, 1.25, NAVY),
                     (50, 60, None, BLUE),
                     (None, None, .5),
                     (100, 200, None, PINK),
                     (None, None, 1.25, NAVY),
                     (50, 150, None, BLUE),
                     (HOME_LOW, 60, None, BLUE)]

ret_aggressive = [(150, 280, None, NAVY),
               (70, 280, None, NAVY),
               (50, 200, None, NAVY),
               (HOME_LOW, 70, None, NAVY),
               (None, None, 0.25)] # all retreat programs need this at the end to ensure it stops



ret_dict = {'R.Standard': ret_standard,
            'R.Aggressive': ret_aggressive,
            'R.Just Checking, Don\'t Trust Ya': ret_just_checking,
            'R.Ever Slower': ret_ever_slower}

# Stage 7 fault retreat: NOT in ret_dict, never chosen randomly.
# One direct move home (no choreography, no upward moves, no holds) capped
# at a final-approach speed, then the standard settle. It ends the same way
# a normal retreat does: the limit-switch check in run_trajectory stops the
# arm wherever the switch is pressed. Its last step is SOFT_LANDING, like
# every retreat (the normal retreat dispatch enforces this for ret_dict
# programs; ret_fault bypasses that dispatch, so it carries it explicitly).
ret_fault = [(HOME_LOW, 60, None, YELLOW),
             (None, None, 0.25)]

# Stage 8: randomized descriptors, built and validated once at boot from the
# fixed programs above (same names/keys as att_dict/ret_dict). Each dispatch
# samples a fresh concrete program from the chosen descriptor. ret_fault is
# deliberately NOT here -- the safety path stays fixed and deterministic.
att_desc_dict = {}
ret_desc_dict = {}
# Stage 9: descriptors for any on-probation attacks (att_test_dict). Same
# build/validate pipeline, kept separate so they stay out of random rotation.
# Currently empty -- all Stage 9 patterns have graduated into att_dict.
att_test_desc_dict = {}
try:
    for _name, _prog in att_dict.items():
        att_desc_dict[_name] = validate_descriptor(_name, _prog,
                                                   build_descriptor(_prog))
    for _name, _prog in att_test_dict.items():
        att_test_desc_dict[_name] = validate_descriptor(
            _name, _prog, build_descriptor(_prog))
    for _name, _prog in ret_dict.items():
        ret_desc_dict[_name] = validate_descriptor(_name, _prog,
                                                   build_descriptor(_prog))
except ValueError:
    # A bad descriptor here means the relay is latched (that's what's
    # powering this board) with no path to the main loop's shutdown logic.
    # Pulse the relay off the same way a normal timed shutdown does before
    # giving up -- there's no recovering from a bad descriptor at boot, but
    # the board must not be left stuck on and draining the battery.
    send_shutdown_pulse()
    raise

# Set default programs
att_default = 'A.Standard'
ret_default = 'R.Standard'

# set these equal to a particular program to override random choice
# set to `None` for random choice
# att_test may also be a program NAME (string) from att_dict or
# att_test_dict; a freshly jittered program is then sampled from its
# descriptor on every attack. att_test_dict is currently empty (no attacks
# on probation); use a name from att_dict, e.g.
#   att_test = 'A.Fake Out'
# ret_test may likewise be a program NAME (string) from ret_dict; a freshly
# jittered program is then sampled from its descriptor on every retreat, e.g.
#   ret_test = 'R.Aggressive'
att_test = None
ret_test = None

# a bad name here is caught at boot (relay released via send_shutdown_pulse)
# instead of crashing at the first attack/retreat with the relay latched on
validate_test_override('att_test', att_test, att_desc_dict, att_test_desc_dict)
validate_test_override('ret_test', ret_test, ret_desc_dict)

# last state of limit switch
limit_switch_last = None
# last state of direction switch
direction_switch_last = None
# last value of parked (for transition logging only)
parked_last = None

# global timer
timer = time.monotonic()

# shutdown timer
shutdown_timer = time.monotonic()

# current machine state - arm starts parked and idle
state = STATE_IDLE

# Stage 7: set when the limit switch trips during an ATTACK; consumed by the
# next dispatch, which enters STATE_FAULT_RETREAT instead of reading switches
fault_retreat_pending = False

first_run = True

# program being (or last) run. Defined up front so nothing can ever read it
# before assignment -- e.g. booting with the direction switch already in the
# retreat position makes a RETREAT the very first dispatch, before any attack
# has assigned a program, which used to crash with NameError while the relay
# was latched on.
program = None

# set initial angle
current_angle = HOME_LOW + 1

color = BLACK

# Stage 5 pixel fade engine state: what's actually shown right now vs. what
# the current program step/segment (or parked idle) wants shown, and the
# bookkeeping step_pixel_fade() needs to interpolate between them over time.
current_display_color = BLACK
target_color = BLACK
last_pixel_time = None
logged_target_color = None
##### /GLOBALS #####

# make sure the arm is parked to start
go_to_angle(current_angle)
time.sleep(.1)


while True:
    if heart_beat(1.5):
        if state != STATE_SHUTDOWN:
            print(f'time to shutdown: {time.monotonic() - shutdown_timer - SHUTDOWN_TIMEOUT}')
        if state == STATE_SHUTDOWN:
            print('idle: relay off')
    limit_switch.update()
    direction_switch.update()

    parked = True if limit_switch.value and direction_switch.value else False
    timedout = True if time.monotonic() - shutdown_timer >= SHUTDOWN_TIMEOUT else False

    parked_changed = parked != parked_last

    if parked_changed:
        print(f'parked state transition: {parked}')
        parked_last = parked
        if parked:
            # Stage 4: always give a full SHUTDOWN_TIMEOUT after the arm
            # parks. Previously the timer was only reset when a run was
            # aborted, so a run that completed normally (or a long unparked
            # idle) left it stale and the relay could fire almost at once.
            shutdown_timer = time.monotonic()
        timedout = False

    if parked == False:
        # reset the shutdown timer
        # shutdown_timer = time.monotonic()
        # leave the shutdown state if the arm is no longer parked
        timedout = False
        if state == STATE_SHUTDOWN:
            state = STATE_IDLE
    else:
        # Stage 6: while parked and still within the pre-shutdown window,
        # show the slow hue-cycling heartbeat instead of holding at BLACK.
        # `timedout` and `state` were already finalized above (including the
        # parked_changed reset), so this purely overlays the existing
        # shutdown_timer/timedout logic rather than affecting it.
        if timedout or state == STATE_SHUTDOWN:
            if parked_changed:
                print('parked: easing pixels to BLACK')
            set_target_color(BLACK)
        else:
            if parked_changed:
                print('parked: easing pixels to heartbeat')
            set_target_color(heartbeat_color(time.monotonic()))

    # ease the displayed pixel color toward whatever the current target is
    # (set above when parked, or by the attack/retreat program below) --
    # unconditional so fades keep progressing on every main-loop tick too,
    # not just while a trajectory/pause is actively running
    step_pixel_fade()

    if parked and timedout and state != STATE_SHUTDOWN:
        send_shutdown_pulse()
        state = STATE_SHUTDOWN

    if fault_retreat_pending:
        # Stage 7 FAULT: the limit switch tripped mid-attack. Takes priority
        # over the switch-based dispatch below, which would otherwise see the
        # direction switch still in the attack position and restart an
        # attack from the hard stop.
        fault_retreat_pending = False
        msg = '**********FAULT RETREAT (limit switch hit during attack)**********'
        state = STATE_FAULT_RETREAT
        program = ret_fault
    elif direction_switch.value == False:
        msg = '**********ATTACK!**********'
        state = STATE_ATTACK

        # always run standard program on first run
        if first_run:
            print(f'first run after boot using default program: {att_default}')
            program = sample_program(att_desc_dict[att_default])
        else:
            program_name = random.choice(list(att_dict.keys()))
            print(f'PROGRAM: {program_name}')
            program = sample_program(att_desc_dict[program_name])
        print_program(program)


        # override with test attack
        if att_test:
            print('using test attack program')
            if isinstance(att_test, str):
                print(f'TEST PROGRAM: {att_test}')
                if att_test in att_test_desc_dict:
                    program = sample_program(att_test_desc_dict[att_test])
                else:
                    program = sample_program(att_desc_dict[att_test])
                print_program(program)
            else:
                program = att_test
    elif direction_switch.value == True and limit_switch.value == False:
        msg = '**********RETREAT!**********'
        state = STATE_RETREAT

        # always run standard program on boot
        if first_run:
            print(f'first run after boot using default program: {ret_default}')
            program = sample_program(ret_desc_dict[ret_default])
            # set first_run to False
            first_run = False
        else:
            program_name = random.choice(list(ret_dict.keys()))
            print(f'PROGRAM: {program_name}')
            program = sample_program(ret_desc_dict[program_name])
        print_program(program)


        # override with test retreat
        if ret_test:
            print('using test retreat program')
            if isinstance(ret_test, str):
                print(f'TEST PROGRAM: {ret_test}')
                program = sample_program(ret_desc_dict[ret_test])
                print_program(program)
            else:
                program = ret_test

        # every retreat must end with SOFT_LANDING. Checked on the program
        # actually selected for THIS run (after the ret_test override), and
        # never mutated in place -- a new list is built instead, so neither
        # ret_test nor any other shared program table can be altered.
        if not program or program[-1] != SOFT_LANDING:
            program = program + [SOFT_LANDING]
    else:
        msg = 'none'
        if state != STATE_SHUTDOWN:
            state = STATE_IDLE

    if state in (STATE_ATTACK, STATE_RETREAT, STATE_FAULT_RETREAT):
        print(msg)

        attacking = state == STATE_ATTACK
        # fault retreat walks exactly like a retreat (attacking False), but
        # with the direction-switch aborts disabled
        faulted = state == STATE_FAULT_RETREAT

        program_index = find_index(current_angle=current_angle,
                        program=program, attack=attacking)
        program_slice = program[program_index:]

        # Walk the program. Pause steps run as before. Each maximal stretch
        # of consecutive same-direction move steps is planned as ONE
        # trapezoidal trajectory (plan_trajectory) that starts and ends at
        # rest -- so pause steps and direction reversals are still real
        # full stops, exactly as before -- and executed by run_trajectory,
        # which can abort the whole run on a switch change.
        n_steps = len(program_slice)
        step_num = 0
        break_out = False
        limit_hit = False
        while step_num < n_steps:
            # reset shutdown_timer while loop is running
            # shutdown_timer = time.monotonic()
            i = program_slice[step_num]

            # check if this program step is a pause step
            if i[2]:
                color = step_color(i)
                set_target_color(color)
                break_out = pause(i[2], attacking, faulted)
                step_num += 1
            elif (not is_move_step(i)
                    or move_direction(current_angle, i[0]) == 0):
                # degenerate move (negligible distance/speed after
                # clamping): no-op, same as the old rotate_to_angle guard.
                # It also forces a stop on both sides, as before, since it
                # is never folded into a run.
                color = step_color(i)
                set_target_color(color)
                print(f'MOVE to {i[0]}; negligible distance/speed, no-op')
                current_angle = clamp_temp_safe(current_angle)
                step_num += 1
            else:
                run_dir = move_direction(current_angle, i[0])
                run = [i]
                last_angle = i[0]
                j = step_num + 1
                while (j < n_steps and is_move_step(program_slice[j])
                       and move_direction(last_angle, program_slice[j][0])
                       == run_dir):
                    run.append(program_slice[j])
                    last_angle = program_slice[j][0]
                    j += 1
                segments = plan_trajectory(current_angle, run)
                color = segments[-1][12]
                current_angle, break_out, limit_hit = run_trajectory(
                    current_angle, segments, attacking, faulted)
                step_num = j

            if break_out:
                print('breaking out of attack/retreat program')
                # reset the shutdown timer to start counting down after
                # program is executed
                shutdown_timer = time.monotonic()
                # Stage 7 FAULT detection: the limit switch belongs to the
                # home position and should only be reached by a retreat. If
                # it trips during an ATTACK, abandon the rest of the attack
                # (the `break` below skips all remaining moves/holds) and
                # flag a fault retreat for the very next dispatch.
                if limit_hit and state == STATE_ATTACK:
                    print('FAULT: limit switch hit during attack -- '
                          'abandoning attack, fault retreat to home')
                    fault_retreat_pending = True
                break

    if limit_switch.value != limit_switch_last:
        print(f'limit switch state: {limit_switch.value}')
        limit_switch_last = limit_switch.value
    if direction_switch.value != direction_switch_last:
        print(f'direction switch state: {direction_switch.value}')
        direction_switch_last = direction_switch.value
