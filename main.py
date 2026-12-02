#!/usr/bin/env python3
"""Touchline application: display, buttons, VL53L8CX and workout controller."""

import argparse
import logging
import struct
import time
from collections import Counter
from pathlib import Path

from Touchline import config

from .config import Settings, save_settings
from .detection import active_readings, orient_grid
from .interface import MENU_ITEMS, create_matrix, render_frame
from .navigation import Navigation
from .workout import Phase, WorkoutSession

LOG = logging.getLogger("touchline")


def parse_args():
    """Standard argument parsing"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-file", default="/var/lib/touchline/settings.json")
    parser.add_argument("--log-level", choices=("INFO", "DEBUG"), default="INFO")
    parser.add_argument("--log-file", help="append detailed logs to this file")
    args = parser.parse_args()
    args.next_pin = config.NEXT_PIN
    args.ok_pin = config.OK_PIN
    pins = (args.next_pin, args.ok_pin)
    if (
        any(
            type(pin) is not int or pin < 0 or pin > 27 or pin in (2, 3) for pin in pins
        )
        or len(set(pins)) != 2
    ):
        parser.error(
            "config.py must define two distinct BCM pins in 0..27, "
            "excluding I2C pins 2 and 3"
        )
    try:
        config.create_detector()
    except ValueError as exc:
        parser.error(str(exc))
    return args


def make_sensor(hz):
    """Function to create the sensor"""
    import board
    import busio
    import vl53lxcx

    def find_firmware(name, required_size):
        """Return the path to the sensor firmware"""
        # Version 0.0.5 truncates paths containing dots before searching sys.path.
        path = Path(vl53lxcx.__file__).resolve().parent / Path(name).name
        try:
            size = path.stat().st_size
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Sensor firmware not found at {path}; reinstall circuitpython-vl53lxcx==0.0.5"
            ) from exc
        if size != required_size:
            raise ValueError(
                f"Sensor firmware has incorrect size: {path} ({size} bytes)"
            )
        return str(path)

    # Open I2C for communication
    LOG.info("Sensor init: opening I2C; target=0x29 resolution=8x8 frequency=%s Hz", hz)
    i2c = busio.I2C(board.SCL, board.SDA)

    # Attempt to create the sensor object
    try:
        # Overwrite _find_file to be our local function
        original_find_file = vl53lxcx._find_file
        vl53lxcx._find_file = find_firmware

        try:
            # Construct the sensor; the caller handles initialization failures.
            sensor = vl53lxcx.VL53L8CX(i2c)
        finally:
            # Ensure we always reset the find_file function
            vl53lxcx._find_file = original_find_file

        # Check to see if the sensor was created and is responding
        LOG.info("Sensor init: probing device")
        if not sensor.is_alive():
            raise OSError("VL53L8CX not responding")
        LOG.info("Sensor init: loading firmware and configuring ranging")

        # Initialize the sensor with the required config
        sensor.init()
        sensor.resolution = vl53lxcx.RESOLUTION_8X8
        sensor.ranging_freq = hz

        # Begin ranging measurements
        if not sensor.start_ranging(
            {vl53lxcx.DATA_DISTANCE_MM, vl53lxcx.DATA_TARGET_STATUS}
        ):
            raise OSError("Sensor did not start ranging with the requested data")
        LOG.info("Sensor init: ranging started; awaiting frames")

    # If our initialization fails, release I2C.
    except (OSError, RuntimeError, ValueError, IndexError, struct.error):
        try:
            i2c.deinit()
        except (OSError, RuntimeError) as exc:
            LOG.warning("Could not release I2C after initialization failure: %s", exc)
        raise

    # Return the initialized sensor and I2C bus; initialization failures raise above.
    return sensor, i2c


def close_sensor(sensor, i2c):
    """Stop measurements and release I2C."""
    # Ensure the sensor isn't already released
    if sensor is not None:
        try:
            # Stop measurements
            sensor.stop_ranging()
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.warning("Could not stop sensor: %s", exc)

    # Ensure that I2C isn't already released
    if i2c is not None:
        try:
            # Stop I2C
            i2c.deinit()
        except (OSError, RuntimeError) as exc:
            LOG.warning("Could not release I2C: %s", exc)


def check_sensor_ready(sensor):
    """Returns True if the sensor is ready to return data, False if it failed."""
    # Try twice with a short delay between attempts, then make one final attempt.
    for attempt in (1, 2):
        try:
            return sensor.check_data_ready()
        except OSError as exc:
            LOG.warning(
                "Sensor data-ready check failed: %s; retrying (%d/2)", exc, attempt
            )
            # Give it a bit and try again.
            time.sleep(0.05)

    # If those attempts fail, try one more time and return the result
    return sensor.check_data_ready()


class SensorGrid(list):
    """Distance/valid grid retaining the driver's original per-zone statuses."""

    def __init__(self, rows, statuses):
        super().__init__(rows)
        self.statuses = statuses


def _frame_values(values):
    """Return at most 256 frame values, or None for missing frame data."""
    if values is None:
        return None

    return list(values[:256])


def read_grid(sensor):
    """Pull data from the sensor into the grid"""
    from vl53lxcx import STATUS_VALID

    # Pull the ranging data and split into distances and statuses
    data = sensor.get_ranging_data()
    distances = getattr(data, "distance_mm", None)
    statuses = getattr(data, "target_status", None)

    # Check to ensure we have both distances and statuses
    if distances is None or statuses is None:
        LOG.warning(
            "Bad sensor frame: missing data distances=%s target_status=%s",
            _frame_values(distances),
            _frame_values(statuses),
        )
        raise ValueError("Sensor frame missing distance or target status data")

    # Check to ensure we have all the grid values we need for both
    if len(distances) != 64 or len(statuses) != 64:
        LOG.warning(
            "Bad sensor frame: incorrect lengths distances=%d target_status=%d "
            "distance_mm=%s target_status_values=%s (values capped at 256)",
            len(distances),
            len(statuses),
            _frame_values(distances),
            _frame_values(statuses),
        )
        raise ValueError("Sensor frame must contain 64 distances and target statuses")

    # Log status counts and the number of positive distances.
    LOG.debug(
        "Sensor frame status_counts=%s positive_distances=%d",
        dict(sorted(Counter(statuses).items())),
        sum(value > 0 for value in distances),
    )

    # Split the 1D list of individual distances into a 2D array of rows of distances
    rows = [
        [(distances[y * 8 + x], statuses[y * 8 + x] == STATUS_VALID) for x in range(8)]
        for y in range(8)
    ]
    # Return a SensorGrid object of the rows and the statuses in the correct form
    return SensorGrid(rows, [list(statuses[y * 8 : y * 8 + 8]) for y in range(8)])


def log_bad_frame(grid, detector, context):
    """Log frames with no valid active-zone measurements."""

    # Orient and count the valid readings
    oriented = orient_grid(grid, detector.rotation)
    count = len(active_readings(oriented, detector.dead_zones))

    # There is nothing to log when at least one active-zone reading is valid.
    if count:
        return

    # Pull statuses
    statuses = getattr(grid, "statuses", None)

    # Check to make sure we have statuses, then orient them properly.
    if statuses is not None:
        statuses = orient_grid(statuses, detector.rotation)

    # Log the erroneous frame with some extra data
    LOG.warning(
        "Sensor frame with no valid active zones (%s): active_valid=%d rotation=%d "
        "assumed_distance_mm=%d dead_zones=%s distance_mm=%s valid=%s target_status=%s",
        context,
        count,
        detector.rotation,
        detector.config.max_distance_mm,
        sorted(detector.dead_zones),
        [[distance for distance, _ in row] for row in oriented],
        [[valid for _, valid in row] for row in oriented],
        statuses,
    )


class ButtonInput:
    """Translate debounced NEXT and OK taps and holds into navigation events."""

    def __init__(self, buttons, debounce=0.05, next_hold=0.7, ok_hold=1.5):
        self.buttons = buttons
        self.debounce = debounce
        self.hold = {"next": next_hold, "ok": ok_hold}

        # Create dictionaries of button names and the times they were pressed or changed at.
        self.raw = {name: False for name in buttons}
        self.stable = dict(self.raw)
        self.changed_at = {name: 0.0 for name in buttons}
        self.pressed_at = {name: None for name in buttons}
        self.held = {name: False for name in buttons}

    def poll(self, now):
        """Poll the button and assign events"""
        events = []
        # Iterate through each button
        for name, button in self.buttons.items():
            # Check if it's pressed
            pressed = button.is_pressed

            # Update the raw state and timestamp when the physical reading changes.
            if pressed != self.raw[name]:
                self.raw[name] = pressed
                self.changed_at[name] = now

            # If pressed is different than the debounced state, and it's been that way longer than debounce time
            if (
                pressed != self.stable[name]
                and now - self.changed_at[name] >= self.debounce
            ):
                # Set the debounced state to whether it's pressed or not
                self.stable[name] = pressed

                # If it is, log and set the time for the button to be now
                if pressed:
                    LOG.info("Button pressed: %s", name.upper())
                    self.pressed_at[name] = now

                # Otherwise, decide whether the release ends a hold or a tap.
                else:
                    # Make sure it's not already being held
                    if not self.held[name]:
                        # Check to see if the held time has been met
                        if (
                            self.changed_at[name] - self.pressed_at[name]
                            >= self.hold[name]
                        ):
                            # Log and add the event to the tracker
                            LOG.info("Button held: %s", name.upper())
                            events.append("prev" if name == "next" else "hold")

                        # Otherwise, it's just a press and we add that to events to be processed.
                        else:
                            events.append(name)

                    # Flag this as a held event, and reset the held so we don't continue sending commands
                    self.pressed_at[name] = None
                    self.held[name] = False

            # Final check to see if it's held
            if (
                pressed
                and self.stable[name]
                and not self.held[name]
                and now - self.pressed_at[name] >= self.hold[name]
            ):
                # Map the held button to its navigation event.
                self.held[name] = True
                LOG.info("Button held: %s", name.upper())
                events.append("prev" if name == "next" else "hold")

        # Finally, return found events.
        return events


def handle_button(event, session, now, menu):
    """Handle button events"""
    # When OK button is held, put us into STANDBY mode.
    if event == "hold":
        if session.phase == Phase.STANDBY:
            session.confirm(now)
        else:
            session.standby()
        return None

    # If the current phase is STANDBY, then OK brings us out.
    if session.phase == Phase.STANDBY:
        if event == "ok":
            session.confirm(now)
        return None

    # Workout selection phase, so handle prev and next and ok events.
    if session.phase == Phase.SELECT:
        if event in ("prev", "next"):
            session.select_delta(-1 if event == "prev" else 1)
        elif event == "ok":
            session.confirm(now)
        return None

    # If we're in the menu during a workout (shown by a menu index)
    if menu is not None:
        # If our index is above the amount of menu items, we're in the confirmation window for completing a set early.
        if menu >= len(MENU_ITEMS):
            # Prev/Next cancel and return to the main menu.
            if event in ("prev", "next"):
                return menu - len(MENU_ITEMS)

            # OK executes the selected confirmation action.
            if event == "ok":
                if menu - len(MENU_ITEMS) == 2:
                    if not session.complete_set():
                        LOG.info("No active set to complete")
                        return None
                    LOG.info("Set manually marked complete; no splits were added")
                else:
                    session.reset()
                return None

        # Move to the previous or next menu item.
        if event in ("prev", "next"):
            return (menu + (-1 if event == "prev" else 1)) % len(MENU_ITEMS)

        # If we register a ok event
        if event == "ok":
            # If the index is 1, then provide extra rest and close
            if menu == 1:
                if not session.extra_rest(now):
                    LOG.info("Extra rest is only available before departure")
                    return menu
            # If we're on any of the others, move to the submenu for completing a set and ending a workout
            elif menu in (2, 3):
                return menu + len(MENU_ITEMS)

            # Resume closes the workout menu and returns to the workout view.
            return None

    # Outside the menu, prev/next open the workout menu at its first item.
    elif event in ("prev", "next"):
        return 0
    # If event is 'ok', then send a confirm to the session
    elif event == "ok":
        session.confirm(now)

    # If nothing else is flagged, then just stay where we currently are.
    return menu


def run(args):
    """Main entry function"""
    from gpiozero import Button

    # Configure all the required variables
    session = WorkoutSession()
    settings = config.load_settings(args.settings_file, Settings())
    detector = config.create_detector()
    LOG.info(
        "Sensor config: %s rotation=%s dead_zones=%s hz=%s",
        detector.config,
        detector.rotation,
        sorted(detector.dead_zones),
        config.RANGING_HZ,
    )
    navigation = Navigation()
    matrix = create_matrix()
    matrix.brightness = settings.brightness
    buttons = {}
    sensor = None
    i2c = None
    connected_at = 0.0
    menu = None
    retry_at = 0.0
    last_draw = 0.0
    ready_frames = 0
    usable_frames = 0
    last_frame_at = None
    previous_report = time.monotonic()
    stage = "idle"

    # Initialize peripherals and run the main loop, with cleanup in all exit paths.
    try:
        for name in ("next", "ok"):
            buttons[name] = Button(getattr(args, f"{name}_pin"), pull_up=True)
        inputs = ButtonInput(buttons)
        canvas = matrix.CreateFrameCanvas()
        while True:
            # Start processing button inputs
            now = time.monotonic()
            for event in inputs.poll(now):
                # More settings screens
                if navigation.screen != "workout" or event == "hold":
                    previous_screen = navigation.screen
                    previous_settings = settings
                    settings = navigation.button(
                        event,
                        session,
                        settings,
                        lambda value: save_settings(args.settings_file, value),
                    )
                    if navigation.error:
                        LOG.error("Settings not changed: %s", navigation.error)

                    # Load the current brightness from the settings file
                    if settings != previous_settings:
                        matrix.brightness = settings.brightness

                    # Process a selected workout
                    if previous_screen == "select" and navigation.screen == "workout":
                        session.confirm(now)

                    # Holding OK closes the workout menu before entering standby.
                    if event == "hold":
                        menu = None

                # Handle every other button on the other screens
                else:
                    menu = handle_button(event, session, now, menu)
                    if session.phase == Phase.SELECT:
                        navigation.screen = "home"

            # Try to re-initialize sensor after short delay
            if sensor is None and now >= retry_at:
                try:
                    stage = "initialization"
                    sensor, i2c = make_sensor(config.RANGING_HZ)
                    connected_at = time.monotonic()
                    ready_frames = usable_frames = 0
                    last_frame_at = None
                    LOG.info("Sensor initialized; waiting for frames")
                except (OSError, RuntimeError, ValueError, IndexError, struct.error):
                    LOG.exception(
                        "Sensor connection failed during %s; retrying in 2 seconds",
                        stage,
                    )
                    retry_at = time.monotonic() + 2
                now = time.monotonic()

            # If we have a sensor
            if sensor is not None:
                try:
                    # First stage is a data check
                    stage = "data-ready check"
                    ready = check_sensor_ready(sensor)
                    now = time.monotonic()

                    if ready:
                        # Next is an actual frame read
                        stage = "frame read"
                        ready_frames += 1
                        grid = read_grid(sensor)
                        last_frame_at = now
                        readings = active_readings(
                            orient_grid(grid, detector.rotation), detector.dead_zones
                        )

                        # Count successfully read frames; a frame without active readings is logged separately.
                        valid_count = len(readings)
                        usable_frames += 1
                        if not valid_count:
                            log_bad_frame(
                                grid, detector, f"workout frame {ready_frames}"
                            )

                        # Log some information for debugging purposes
                        LOG.debug(
                            "Sensor frame active_valid=%d/%d near=%d",
                            valid_count,
                            64 - len(detector.dead_zones),
                            sum(
                                value <= detector.config.enter_mm for value in readings
                            ),
                        )

                        # Check for events from the detector, passing in the current grid
                        event = detector.update(grid, now)

                        # If there is one, process it accordingly.
                        if event:
                            session.sensor_event(event, now)
                            if session.phase in (Phase.BREAK, Phase.COMPLETE):
                                menu = None

                    # If the sensor times out, log and flag it for retrying.
                    if (
                        detector.check_timeout(now)
                        and now - connected_at >= detector.config.frame_timeout
                    ):
                        LOG.error(
                            "Sensor timeout: ready_frames=%d usable_frames=%d "
                            "last_frame_age=%s timeout=%.2fs; reconnecting",
                            ready_frames,
                            usable_frames,
                            "never"
                            if last_frame_at is None
                            else f"{now - last_frame_at:.2f}s",
                            detector.config.frame_timeout,
                        )
                        close_sensor(sensor, i2c)
                        sensor = None
                        i2c = None
                        detector.invalidate()
                        retry_at = now + 2

                # Deal with any errors we come across
                except (OSError, RuntimeError, ValueError, IndexError, struct.error):
                    now = time.monotonic()
                    LOG.exception(
                        "Sensor failure during %s after %.2fs: ready_frames=%d "
                        "usable_frames=%d; reconnecting",
                        stage,
                        now - connected_at,
                        ready_frames,
                        usable_frames,
                    )
                    close_sensor(sensor, i2c)
                    sensor = None
                    i2c = None
                    detector.invalidate()
                    retry_at = now + 2

                # Log the sensor status every 30 seconds, rather than every loop.
                if now - previous_report >= 30:
                    LOG.info(
                        "Sensor status: connected=%s ready_frames=%d usable_frames=%d "
                        "fault=%s occupied=%s",
                        sensor is not None,
                        ready_frames,
                        usable_frames,
                        detector.fault,
                        detector.occupied,
                    )
                    previous_report = now

            # Update the screen
            if now - last_draw >= 0.1:
                canvas.SetImage(
                    render_frame(
                        session,
                        detector,
                        now,
                        menu,
                        navigation=navigation,
                        settings=settings,
                    )
                )
                canvas = matrix.SwapOnVSync(canvas)
                last_draw = now

            # Slight sleep to not run the loop as fast as possible
            time.sleep(0.02)
    finally:
        # If everything breaks, shutdown all peripherals.
        close_sensor(sensor, i2c)
        for button in buttons.values():
            button.close()
        matrix.Clear()


def main():
    args = parse_args()
    handlers = [logging.StreamHandler()]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    try:
        run(args)
    except KeyboardInterrupt:
        LOG.info("Stopping")


if __name__ == "__main__":
    main()
