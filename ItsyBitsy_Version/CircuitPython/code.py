import board
import digitalio
import time
# import pulseio
import pwmio
import neopixel
from os import urandom
import random




from adafruit_debouncer import Debouncer


##### CONSTANTS  #####
# when True, hardware-affecting writes (servo PWM, NeoPixel) are skipped and
# only logged via print() -- used for safe dry-run testing on real hardware
DRY_RUN = False

# shutoff timeout (seconds)
SHUTDOWN_TIMEOUT = 10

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
PIX_BRIGHT_MIN = 0.01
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


# min and max duty cycle for PWM servo 0.5==0 degrees; 2.5==180 degrees
DUTY_MIN = 0.5 # 0 degrees
DUTY_MAX = 2.5 # 180 degrees

# min and max step size for rotating servo (degrees)
RESOLUTION_MIN = 0.04 # smallest angle steps to take when moving
RESOLUTION_MAX = 6 # largest angle steps to take when moving

# Program step `speed` values are LITERAL degrees/second (the mean speed of
# each eased segment in rotate_to_angle()). They are no longer the legacy
# ~0-1 "degrees per loop iteration" values from the old fixed-step motion
# system. This multiplier is applied uniformly to every step so overall
# speed can be tuned with one constant change instead of editing every
# program. 1.0 == use the authored deg/sec values as-is.
# Deliberately reduced to 0.5 for the first hardware test of the new
# literal-deg/sec speed data -- the fastest program's ~280 deg/sec cruise
# speed may approach or exceed the real servo's physical slew rate, and
# there's no position feedback to detect desync if it does. Raise back
# toward 1.0 once confirmed the servo isn't struggling/lagging at these
# new speeds.
GLOBAL_SPEED_MULTIPLIER = 0.5

# max, min angle
ANGLE_MIN = 0
ANGLE_MAX = 180

# soft landing program step for parking arm - this should always be the last
# step for a retreat program
SOFT_LANDING = (None, None, 0.25)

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

def ease_profile(t, a=0.0, b=0.0):
    '''cubic Hermite position profile on [0, 1], t clamped to [0, 1].
    `a`/`b` are the normalized start/end velocity: 0 means ease that end
    to/from a full stop, 1 means the segment's own nominal deg/sec with no
    easing at all, and a fractional value in between is used at a
    flow-through waypoint to match a shared waypoint's blended velocity
    when the two adjoining segments have different nominal speeds (see
    main loop). Both 0 == smoothstep; both 1 == linear. Monotonic and
    bounded by [0, 1] whenever a and b are each in [0, 1].'''
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (a + b - 2) * t * t * t + (3 - 2 * a - b) * t * t + a * t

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

def rotate_to_angle(current_angle, dest_angle, attack, speed=100,
                    ease_in=0.0, ease_out=0.0):
    '''rotate from current_angle to dest_angle at speed, following a real
    elapsed-time, eased (smoothstep) trajectory. Still a single blocking
    call per move (the main loop itself is not made non-blocking until
    Stage 4).

    Args:
        current_angle (real): angle between SERVO_MIN and SERVO_MAX
        dest_angle (real): angle between SERVO_MIN and SERVO_MAX
        attack (bool): True - arm moves out (ccw), False - arm moves in (cw)
        speed (real): literal degrees/second (mean speed of the eased
                      segment), scaled by GLOBAL_SPEED_MULTIPLIER
        ease_in, ease_out (real, [0, 1]): normalized start/end velocity
                      passed straight through to ease_profile -- 0 eases
                      fully to/from a stop, 1 is no easing at this
                      segment's own nominal speed, and a fractional value
                      matches a shared waypoint's blended velocity at a
                      flow-through boundary (see main loop)
    '''
    def check_angle(angle):
        '''clamp angle to the Stage 3 TEMPORARY safety range (see
        TEMP_SAFE_LOW/TEMP_SAFE_HIGH constants) rather than the real
        HOME_LOW/HOME_HIGH, for initial hardware verification'''
        return clamp_temp_safe(angle)

    # set the direction multiplier (positive is attack, negative retreat)
    direction = 1 if current_angle < dest_angle else -1

    break_out = False

    breakout_msg = None

    # clamp both ends of the interpolation basis to the Stage 3 safety
    # band -- clamping only dest_angle (and relying on the per-step output
    # clamp below) would let the eased curve's math be built from an
    # unclamped start, so early-t steps could compute outside the intended
    # band even though the final write happens to get clamped. Since
    # ease_profile is monotonic and bounded by its two endpoints,
    # clamping both start_angle and dest_angle here guarantees the whole
    # curve stays within [TEMP_SAFE_LOW, TEMP_SAFE_HIGH].
    start_angle = check_angle(current_angle)
    dest_angle = check_angle(dest_angle)
    distance = abs(dest_angle - start_angle)
    deg_per_sec = speed * GLOBAL_SPEED_MULTIPLIER

    # guard against a zero/near-zero distance move or a degenerate
    # speed/deg_per_sec (which would divide by ~0) -- just no-op
    if distance < 0.01 or deg_per_sec < 0.0001:
        print(f'ROTATE to {dest_angle}; negligible distance/speed, no-op')
        return check_angle(current_angle), break_out

    duration = distance / deg_per_sec

    print(f'ROTATE to {dest_angle}; speed: {speed}; deg/sec: {deg_per_sec}; '
          f'duration: {duration:.3f}s; ease_in: {ease_in}; ease_out: {ease_out}')

    start_time = time.monotonic()

    while True:
        limit_switch.update()
        direction_switch.update()
        # print(f'direction: {direction}\nattack: {attack}\ndirection_switch: {direction_switch.value}\n')

        if direction == 1 and attack == True and direction_switch.value == True:
            break_out = True
            breakout_msg = 'direction switch changed to "True" '

        if direction == -1 and attack == False and direction_switch.value == False:
            break_out = True
            breakout_msg = 'direction switch changed to "False"'

        if direction == -1 and limit_switch.value == True:
            break_out = True
            breakout_msg = 'bottom limit siwtch hit'


        if break_out:
            print(f'{breakout_msg}')
            break

        else:
            elapsed = time.monotonic() - start_time
            t = min(elapsed / duration, 1.0)
            eased = ease_profile(t, ease_in, ease_out)
            current_angle = start_angle + (dest_angle - start_angle) * eased

            # if over-run in positive or negative, set to max or min as appropriate
            current_angle = check_angle(current_angle)
            if DRY_RUN:
                # full eased curve for inspection, one line per step
                print(f'  t={t:.3f} eased={eased:.3f} angle={current_angle:.2f}')
            else:
                servo.duty_cycle = angle_to_duty(current_angle)

            if t >= 1.0:
                break

    current_angle = check_angle(current_angle)
    print('')
    return current_angle, break_out

def pause(s):
    '''pause for s seconds using monotonic timer (non blocking)
    change in direction_switch will break out of pause

    Args:
        s(real): seconds to pause

    Returns:
        bool: true if pause was interrupted by a switch state change
    '''
    t = time.monotonic()
    limit_switch.update()
    direction_switch.update()

    direction_switch_current = direction_switch.value
    break_out = False
    breakout_msg = None

    print(f'pausing for {s} seconds')
    while time.monotonic() - t < s:
        limit_switch.update()
        direction_switch.update()

        if direction_switch.value != direction_switch_current:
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



##### STATES #####
# explicit machine states - the main loop dispatches on a single `state`
# variable holding one of these instead of a pile of booleans
STATE_IDLE = 'IDLE'
STATE_ATTACK = 'ATTACK'
STATE_RETREAT = 'RETREAT'
STATE_SHUTDOWN = 'SHUTDOWN'
##### /STATES #####

##### GLOBALS  #####
# Attack/Retreat routines
# Format: [(angle, speed, pause, color), ()]
# angle(real: 0-180),
# speed(real): LITERAL degrees/second (mean speed of the eased segment),
#              scaled globally by GLOBAL_SPEED_MULTIPLIER. Cruise segments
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

att_array = [att_standard, att_peek_a_boo, att_hurry_wait, att_ever_slower]
att_dict = {'A.Standard': att_standard,
            'A.Peek A Boo': att_peek_a_boo,
            'A.Hurry Up and Wait': att_hurry_wait,
            'A.Ever Slower': att_ever_slower}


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
                   # (HOME_LOW - 5, .01, None, PINK),
                   (HOME_LOW, 40, None, BLUE),
                   (None, None, .25)]

                   # (90, .3, None, RED),
                   # (110, .2, None, RED_LT),
                   # (130, .1, None, ORANGE_LT),
                   # (145, .05, None, ORANGE),
                   # (150, .02, None, PINK),
                   # (HOME_HIGH, .01, None, PINK)]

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



ret_array = [ret_standard, ret_aggressive, ret_just_checking, ret_ever_slower]
ret_dict = {'R.Standard': ret_standard,
            'R.Aggressive': ret_aggressive,
            'R.Just Checking, Don\'t Trust Ya': ret_just_checking,
            'R.Ever Slower': ret_ever_slower}

# Set default programs
att_default = 'A.Standard'
ret_default = 'R.Standard'

# set these equal to a particular program to override random choice
# set to `None` for random choice
att_test = None
ret_test = None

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

first_run = True

# set initial angle
current_angle = HOME_LOW + 1

color = BLACK
seed = int.from_bytes(urandom(4), 'big')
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

    if parked == False:
        # reset the shutdown timer
        # shutdown_timer = time.monotonic()
        # leave the shutdown state if the arm is no longer parked
        timedout = False
        if state == STATE_SHUTDOWN:
            state = STATE_IDLE
    else:
        if parked_changed:
            print('parked: setting pixels to BLACK')
        if not DRY_RUN:
            pixels.fill(BLACK)
            pixels.show()

    if parked and timedout and state != STATE_SHUTDOWN:
        print('sending shutdown pulse')
        relay_pin.value = True
        time.sleep(1)
        relay_pin.value = False
        state = STATE_SHUTDOWN

    if direction_switch.value == False:
        seed = int.from_bytes(urandom(4), 'big')
        msg = '**********ATTACK!**********'
        state = STATE_ATTACK

        # always run standard program on first run
        if first_run:
            print(f'first run after boot using default program: {att_default}')
            program = att_dict[att_default]
        else:
            # program = random.choice(att_array)
            program_name = random.choice(list(att_dict.keys()))
            print(f'PROGRAM: {program_name}')
            program = att_dict[program_name]


        # override with test attack
        if att_test:
            print('using test attack program')
            program = att_test
    elif direction_switch.value == True and limit_switch.value == False:
        seed = int.from_bytes(urandom(4), 'big')
        msg = '**********RETREAT!**********'
        state = STATE_RETREAT

        if not program[-1] == SOFT_LANDING:
            program.append(SOFT_LANDING)
        # always run standard program on boot
        if first_run:
            print(f'first run after boot using default program: {ret_default}')
            program = ret_dict[ret_default]
            # set first_run to False
            first_run = False
        else:
            program_name = random.choice(list(ret_dict.keys()))
            print(f'PROGRAM: {program_name}')
            program = ret_dict[program_name]


        # override with test retreat
        if ret_test:
            print('using test attack program')
            program = ret_test
    else:
        msg = 'none'
        if state != STATE_SHUTDOWN:
            state = STATE_IDLE

    if state in (STATE_ATTACK, STATE_RETREAT):
        print(msg)

        attacking = state == STATE_ATTACK

        program_index = find_index(current_angle=current_angle,
                        program=program, attack=attacking)
        program_slice = program[program_index:]

        # direction of the previous move step (0 after a pause/no-op), used
        # so consecutive same-direction waypoints blend instead of each
        # easing to a full stop
        prev_dir = 0

        # entry velocity factor (ease_profile's `a`) for the next move
        # step's ease-in, carried forward from the previous step's
        # flow-through velocity-matching below -- 0.0 (ease fully from a
        # stop) unless overridden by a flow-through waypoint
        next_ease_in = 0.0

        for step_num, i in enumerate(program_slice):
            # reset shutdown_timer while loop is running
            # shutdown_timer = time.monotonic()

            try:
                color = i[3]
            except IndexError:
                color = BLACK
            print(f'color: {color}')
            if not DRY_RUN:
                pixels.fill(color)
                pixels.write()
            # check if this program step is a pause step
            if i[2]:
                break_out = pause(i[2])
                prev_dir = 0
                next_ease_in = 0.0
            else:
                this_dir = move_direction(current_angle, i[0])
                if prev_dir == 0 or prev_dir != this_dir:
                    ease_in = 0.0
                else:
                    ease_in = next_ease_in
                ease_out = 0.0
                next_ease_in = 0.0
                if step_num + 1 < len(program_slice):
                    nxt = program_slice[step_num + 1]
                    if (this_dir != 0 and is_move_step(i) and is_move_step(nxt)
                            and move_direction(i[0], nxt[0]) == this_dir):
                        # flow-through waypoint: the arm doesn't stop, but
                        # consecutive segments can still have different
                        # nominal speeds, so match both segments to the
                        # slower one's velocity at the shared waypoint
                        # rather than letting each keep its own speed
                        # (which would still jerk even without a full
                        # stop). v/speed_X stays in [0, 1] since
                        # v == min(speed_this, speed_next).
                        speed_this = i[1]
                        speed_next = nxt[1]
                        v = min(speed_this, speed_next)
                        ease_out = v / speed_this
                        next_ease_in = v / speed_next
                current_angle, break_out = rotate_to_angle(current_angle=current_angle,
                                           dest_angle=i[0],
                                           attack=attacking,
                                           speed=i[1],
                                           ease_in=ease_in,
                                           ease_out=ease_out)
                prev_dir = this_dir

            if break_out:
                print('breaking out of attack/retreat program')
                # reset the shutdown timer to start counting down after
                # program is executed
                shutdown_timer = time.monotonic()
                break

    if limit_switch.value != limit_switch_last:
        print(f'limit switch state: {limit_switch.value}')
        limit_switch_last = limit_switch.value
    if direction_switch.value != direction_switch_last:
        print(f'direction switch state: {direction_switch.value}')
        direction_switch_last = direction_switch.value
