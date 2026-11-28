import hmac
import math
import os
import threading
import time
from functools import wraps

import cv2
import numpy as np
import RPi.GPIO as GPIO
from flask import Flask, Response, jsonify, render_template, request
from gpiozero import OutputDevice
from picamera2 import Picamera2

app = Flask(__name__)

# Credentials loaded from environment variables (fail-closed if unset)
ADMIN_USER = os.environ.get("AUTOFLOW_ADMIN_USER")
ADMIN_PASS = os.environ.get("AUTOFLOW_ADMIN_PASS")

# Physical servo duty-cycle safety bounds
PAN_MIN, PAN_MAX = 4.0, 11.0
TILT_MIN, TILT_MAX = 2.5, 9.0
VALID_ZONES = {"LEFT", "CENTER", "RIGHT"}
VALID_MODES = {"auto", "manual"}


def check_auth(username, password):
    if not ADMIN_USER or not ADMIN_PASS:
        return False
    if username is None or password is None:
        return False
    return (
        hmac.compare_digest(username, ADMIN_USER)
        and hmac.compare_digest(password, ADMIN_PASS)
    )


def authenticate():
    return Response(
        "Authentication required.",
        401,
        {"WWW-Authenticate": 'Basic realm="Auto Flow ICS"'},
    )


def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)
    return decorated


def parse_duty_cycle(raw_value, min_val, max_val):
    if raw_value is None or raw_value == "keep":
        return None
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError("Duty cycle must be numeric or 'keep'.") from exc
    if not math.isfinite(value) or not (min_val <= value <= max_val):
        raise ValueError(f"Duty cycle must be between {min_val} and {max_val}.")
    return value


class FireScanner:
    def __init__(self):
        # Hardware pins (BCM numbering)
        self.IR_LEFT = 19
        self.IR_CENTER = 21
        self.IR_RIGHT = 18
        self.SERVO_PAN = 24
        self.SERVO_TILT = 25

        # System state and concurrency locks
        self.auto_mode = False
        self.sensor_state = {"LEFT": True, "CENTER": True, "RIGHT": True}
        self.current_frame = None
        self.hardware_lock = threading.Lock()
        self.state_lock = threading.Lock()

        # Servo and tracking variables
        self.current_pan = 7.5
        self.current_tilt = 7.5
        self.smooth_cx = 200
        self.smooth_cy = 150
        self.target_memory_frames = 0
        self.last_known_box = None

        # HSV thermal/intensity filter thresholds
        self.lower_fire_hsv = np.array([0, 80, 220])
        self.upper_fire_hsv = np.array([30, 255, 255])

        print("Initializing camera...")
        self.picam2 = Picamera2()
        config = self.picam2.create_still_configuration(main={"size": (400, 300)})
        self.picam2.configure(config)
        self.picam2.start()
        time.sleep(2)

        print("Initializing servos and suppression relay...")
        self.pump = OutputDevice(16)
        self.pump.off()

        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        GPIO.setup([self.IR_LEFT, self.IR_CENTER, self.IR_RIGHT], GPIO.IN)
        GPIO.setup([self.SERVO_PAN, self.SERVO_TILT], GPIO.OUT)

        self.pwm_pan = GPIO.PWM(self.SERVO_PAN, 50)
        self.pwm_tilt = GPIO.PWM(self.SERVO_TILT, 50)
        self.pwm_pan.start(0)
        self.pwm_tilt.start(0)

        self.center_servos()
        print("System ready.")

    def set_pump(self, active):
        with self.hardware_lock:
            if active:
                self.pump.on()
            else:
                self.pump.off()

    def center_servos(self):
        with self.hardware_lock:
            self.pwm_pan.ChangeDutyCycle(7.5)
            self.pwm_tilt.ChangeDutyCycle(7.5)
            self.current_pan = 7.5
            self.current_tilt = 7.5
            time.sleep(0.5)
            self.pwm_pan.ChangeDutyCycle(0)
            self.pwm_tilt.ChangeDutyCycle(0)

    def aim_camera(self, zone=None, tilt_duty=None, raw_pan=None):
        with self.hardware_lock:
            target_pan = raw_pan if raw_pan is not None else self.current_pan
            if zone == "LEFT":
                target_pan = 10.5
            elif zone == "RIGHT":
                target_pan = 4.5
            elif zone == "CENTER":
                target_pan = 7.5
            target_tilt = tilt_duty if tilt_duty is not None else self.current_tilt

            # Enforce physical duty-cycle limits before driving PWM
            target_pan = max(PAN_MIN, min(PAN_MAX, target_pan))
            target_tilt = max(TILT_MIN, min(TILT_MAX, target_tilt))

            step = 0.15
            delay = 0.015

            while abs(self.current_pan - target_pan) > step:
                self.current_pan += step if self.current_pan < target_pan else -step
                self.pwm_pan.ChangeDutyCycle(self.current_pan)
                time.sleep(delay)
            self.current_pan = target_pan
            self.pwm_pan.ChangeDutyCycle(self.current_pan)

            while abs(self.current_tilt - target_tilt) > step:
                self.current_tilt += step if self.current_tilt < target_tilt else -step
                self.pwm_tilt.ChangeDutyCycle(self.current_tilt)
                time.sleep(delay)
            self.current_tilt = target_tilt
            self.pwm_tilt.ChangeDutyCycle(self.current_tilt)

            time.sleep(0.2)
            self.pwm_pan.ChangeDutyCycle(0)
            self.pwm_tilt.ChangeDutyCycle(0)

    def get_raw_frame(self):
        with self.hardware_lock:
            frame = self.picam2.capture_array()
            if frame is not None:
                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
                frame = cv2.flip(frame, -1)
            return frame

    def find_thermal_blobs(self, frame):
        hsv_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        blurred = cv2.GaussianBlur(hsv_frame, (9, 9), 0)

        mask = cv2.inRange(blurred, self.lower_fire_hsv, self.upper_fire_hsv)
        mask = cv2.erode(mask, None, iterations=2)
        mask = cv2.dilate(mask, None, iterations=2)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        verified_fires = []
        for c in contours:
            if 20 < cv2.contourArea(c) < 3000:
                x, y, w, h = cv2.boundingRect(c)
                verified_fires.append((x, y, w, h))

        return verified_fires

    def set_web_frame(self, frame, target_box=None, is_memory=False):
        if frame is not None:
            display_frame = frame.copy()
            cv2.line(display_frame, (190, 150), (210, 150), (0, 255, 0), 2)
            cv2.line(display_frame, (200, 140), (200, 160), (0, 255, 0), 2)

            if target_box is not None:
                x, y, w, h = target_box
                box_color = (0, 165, 255) if is_memory else (0, 0, 255)

                # Nozzle parallax offsets for right-mounted discharge tube
                TARGET_OFFSET_X = -35
                TARGET_OFFSET_Y = 30

                target_cx = max(0, min(399, x + w // 2 + TARGET_OFFSET_X))
                target_base_y = max(0, min(295, y + h + TARGET_OFFSET_Y))

                cv2.rectangle(display_frame, (x, y), (x + w, y + h), box_color, 2)
                cv2.arrowedLine(
                    display_frame,
                    (200, 150),
                    (target_cx, target_base_y),
                    (0, 255, 0),
                    2,
                    tipLength=0.1,
                )
                cv2.circle(display_frame, (target_cx, target_base_y), 4, (0, 255, 255), -1)

            _, buffer = cv2.imencode(".jpg", display_frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            self.current_frame = buffer.tobytes()

    def capture_and_verify(self, zone):
        print(f"Heat detected on {zone} sensor. Verifying...")
        for tilt in [7.5, 6.0, 4.5]:
            with self.state_lock:
                if not self.auto_mode:
                    return False

            self.aim_camera(zone, tilt_duty=tilt)
            time.sleep(0.6)

            frame = self.get_raw_frame()
            if frame is not None:
                verified_fires = self.find_thermal_blobs(frame)

                if verified_fires:
                    largest_fire = max(verified_fires, key=lambda item: item[2] * item[3])
                    self.set_web_frame(frame, largest_fire)
                    print(f"Confirmed hazard in {zone} zone.")
                    return True
                self.set_web_frame(frame)
        self.center_servos()
        return False

    def mitigate_fire(self):
        print("Engaging autonomous mitigation.")

        last_heat = time.time()
        pump_active = False

        KP_PAN = 0.005
        KP_TILT = 0.005
        TARGET_OFFSET_X = -35
        TARGET_OFFSET_Y = 30

        while True:
            with self.state_lock:
                if not self.auto_mode:
                    print("Manual override engaged. Halting autonomous mitigation.")
                    self.set_pump(False)
                    break

            frame = self.get_raw_frame()
            heat_found = any(
                GPIO.input(pin) == 0 for pin in [self.IR_LEFT, self.IR_CENTER, self.IR_RIGHT]
            )

            if frame is not None:
                verified_fires = self.find_thermal_blobs(frame)
                active_target = None
                is_memory = False

                if verified_fires:
                    heat_found = True
                    self.target_memory_frames = 15
                    active_target = max(verified_fires, key=lambda item: item[2] * item[3])
                    self.last_known_box = active_target
                elif self.target_memory_frames > 0:
                    self.target_memory_frames -= 1
                    active_target = self.last_known_box
                    is_memory = True

                if active_target is not None:
                    self.set_web_frame(frame, active_target, is_memory)

                    x, y, w, h = active_target
                    raw_cx = max(0, min(399, x + (w // 2) + TARGET_OFFSET_X))
                    raw_base_y = max(0, min(295, y + h + TARGET_OFFSET_Y))

                    self.smooth_cx = int((0.85 * self.smooth_cx) + (0.15 * raw_cx))
                    self.smooth_cy = int((0.85 * self.smooth_cy) + (0.15 * raw_base_y))

                    error_x = self.smooth_cx - 200
                    error_y = self.smooth_cy - 150

                    if abs(error_x) <= 20 and abs(error_y) <= 20:
                        if not pump_active:
                            self.set_pump(True)
                            print("Target locked. Actuating suppression pump.")
                            pump_active = True

                        with self.hardware_lock:
                            self.pwm_pan.ChangeDutyCycle(0)
                            self.pwm_tilt.ChangeDutyCycle(0)
                    else:
                        if pump_active:
                            self.set_pump(False)
                            print("Target shifted. Pausing pump to re-align.")
                            pump_active = False

                        new_pan = max(4.5, min(10.5, self.current_pan + (error_x * KP_PAN)))
                        new_tilt = max(2.5, min(7.5, self.current_tilt - (error_y * KP_TILT)))

                        with self.hardware_lock:
                            move_required = False
                            if abs(new_pan - self.current_pan) > 0.15:
                                self.pwm_pan.ChangeDutyCycle(new_pan)
                                self.current_pan = new_pan
                                move_required = True

                            if abs(new_tilt - self.current_tilt) > 0.15:
                                self.pwm_tilt.ChangeDutyCycle(new_tilt)
                                self.current_tilt = new_tilt
                                move_required = True

                            if move_required:
                                time.sleep(0.04)
                            else:
                                self.pwm_pan.ChangeDutyCycle(0)
                                self.pwm_tilt.ChangeDutyCycle(0)
                else:
                    if pump_active:
                        self.set_pump(False)
                        print("Target lost. Holding position.")
                        pump_active = False

                    self.set_web_frame(frame)
                    with self.hardware_lock:
                        self.pwm_pan.ChangeDutyCycle(0)
                        self.pwm_tilt.ChangeDutyCycle(0)

            if heat_found:
                last_heat = time.time()
            elif (time.time() - last_heat) >= 10:
                print("Hazard cleared. Returning to standby.")
                self.set_pump(False)
                self.center_servos()
                break

            time.sleep(0.02)

    def run_scan(self):
        print("Scanner active. Monitoring IR zones.")
        while True:
            try:
                frame = self.get_raw_frame()
                self.set_web_frame(frame)

                with self.state_lock:
                    is_auto = self.auto_mode
                    zones = dict(self.sensor_state)

                if is_auto:
                    if zones["CENTER"] and GPIO.input(self.IR_CENTER) == 0:
                        if self.capture_and_verify("CENTER"):
                            self.mitigate_fire()
                        time.sleep(2)
                    elif zones["LEFT"] and GPIO.input(self.IR_LEFT) == 0:
                        if self.capture_and_verify("LEFT"):
                            self.mitigate_fire()
                        time.sleep(2)
                    elif zones["RIGHT"] and GPIO.input(self.IR_RIGHT) == 0:
                        if self.capture_and_verify("RIGHT"):
                            self.mitigate_fire()
                        time.sleep(2)
                time.sleep(0.05)
            except Exception as e:
                print(f"Scanner loop error: {e}")
                time.sleep(1)


# --- FLASK ROUTES ---
scanner = FireScanner()


@app.route("/")
@requires_auth
def index():
    return render_template("index.html")


@app.route("/video_feed")
@requires_auth
def video_feed():
    def generate():
        while True:
            if scanner.current_frame:
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                    + scanner.current_frame
                    + b"\r\n"
                )
            time.sleep(0.05)

    return Response(generate(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/api/mode/<mode>", methods=["POST"])
@requires_auth
def set_mode(mode):
    if mode not in VALID_MODES:
        return jsonify(error="Invalid mode. Expected 'auto' or 'manual'."), 400
    with scanner.state_lock:
        scanner.auto_mode = mode == "auto"
    return jsonify(mode=mode)


@app.route("/api/camera/move", methods=["POST"])
@requires_auth
def move_camera():
    try:
        p_duty = parse_duty_cycle(request.args.get("pan"), PAN_MIN, PAN_MAX)
        t_duty = parse_duty_cycle(request.args.get("tilt"), TILT_MIN, TILT_MAX)
    except ValueError as err:
        return jsonify(error=str(err)), 400

    scanner.aim_camera(raw_pan=p_duty, tilt_duty=t_duty)
    return jsonify(status="ok")


@app.route("/api/pump/<state>", methods=["POST"])
@requires_auth
def control_pump(state):
    if state not in {"on", "off"}:
        return jsonify(error="Invalid state. Expected 'on' or 'off'."), 400
    scanner.set_pump(state == "on")
    return jsonify(status="ok")


@app.route("/api/sensor/<zone>/toggle", methods=["POST"])
@requires_auth
def toggle_sensor(zone):
    if zone not in VALID_ZONES:
        return jsonify(error="Invalid zone. Expected LEFT, CENTER, or RIGHT."), 400
    with scanner.state_lock:
        scanner.sensor_state[zone] = not scanner.sensor_state[zone]
        new_state = scanner.sensor_state[zone]
    return jsonify(state=new_state)


if __name__ == "__main__":
    if not ADMIN_USER or not ADMIN_PASS:
        print("WARNING: AUTOFLOW_ADMIN_USER or AUTOFLOW_ADMIN_PASS not set; all auth will fail closed.")
    host = os.environ.get("AUTOFLOW_HOST", "127.0.0.1")
    port = int(os.environ.get("AUTOFLOW_PORT", "5000"))
    threading.Thread(target=scanner.run_scan, daemon=True).start()
    app.run(host=host, port=port, threaded=True)
