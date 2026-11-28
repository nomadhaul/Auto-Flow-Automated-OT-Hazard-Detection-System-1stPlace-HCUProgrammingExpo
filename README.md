
https://github.com/user-attachments/assets/49b7c399-6c1e-4c03-948c-6cb130cc031f

# Auto Flow ICS — Automated OT Hazard Detection & Suppression

**1st Place — HCU Programming Expo**

## Overview
Auto Flow is a prototype Industrial Control System (ICS) combining a 3-zone infrared sensor array, OpenCV thermal-intensity vision tracking, and a web-based Flask command interface to detect and suppress physical fire hazards using a pan/tilt water turret.

https://github.com/user-attachments/assets/49b7c399-6c1e-4c03-948c-6cb130cc031f

## System Architecture
* **Backend:** Python (Flask API routing, multi-threaded scanner loop, hardware GPIO/PWM control)
* **Computer Vision:** OpenCV (`cv2`) HSV color-space filtering, morphological denoising, and proportional tracking with nozzle parallax compensation
* **Hardware:** Raspberry Pi, Picamera2, dual pan/tilt servos, 3-zone IR sensor array, water pump relay
* **Frontend:** HTML5, CSS3, Vanilla JavaScript (`templates/index.html`)

## Core Capabilities
* **Dual-Mode Operations:** Live switching between autonomous threat detection and manual operator override, with immediate pump cutoff when switching out of autonomous mode.
* **Kinetic Trigger Discipline:** Pump actuation is gated by a strict pixel-error deadband (`<= 20px`) and servo step smoothing to prevent accidental discharge from jitter.
* **Thread-Safe Hardware Control:** Dedicated mutex locks (`hardware_lock` and `state_lock`) isolate camera capture, PWM actuation, pump relay state, and sensor zone toggles across the Flask API and background scanner thread.

## Setup & Configuration
Authentication fails closed if credentials are not provided in the environment:

```bash
pip install -r requirements.txt
export AUTOFLOW_ADMIN_USER="operator"
export AUTOFLOW_ADMIN_PASS="replace-with-strong-secret"
python app.py
