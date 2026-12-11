# Industrial Visual Inspector (IVI)

IVI inspects one metal washer or nut at a time. An ESP32-CAM with an RHYX M21-45 / GC2145 captures three raw RGB565 QVGA frames, an ESP32-WROOM-DA DevKit forwards them over UART and USB, and a local Ollama Qwen-VL model classifies the clearest image. The FastAPI dashboard shows the verdict, defect region, zoom crop, environment readings, and audit history.

The implementation follows the attached IVI PRD v2.0. It uses a wired camera path; it does not require Wi-Fi for capture or inference.

## Initial connection and safe power-up

**Leave USB unplugged while making or changing wiring.** Use the DevKit VIN pin as the 5V source from the single laptop USB 3 connection. Join all grounds on the breadboard. Do not power the CAM from 3V3.

| From | To | Notes |
| --- | --- | --- |
| DevKit VIN | Breadboard 5V rail | Laptop USB 3 power through the DevKit |
| DevKit GND | Breadboard GND rail | Common ground |
| CAM 5V | Breadboard 5V rail | Never connect this to 3V3 |
| CAM GND beside 5V | Breadboard GND rail | Use this GND; avoid the GND/R pin near U0R |
| Two 10 µF capacitors | Across CAM 5V and GND | In parallel; positive legs to 5V, stripe/negative legs to GND |
| One 104 (0.1 µF) ceramic capacitor | Across CAM 5V and GND | In parallel with the two electrolytics, close to the CAM pins |
| DevKit D17 / GPIO17 / TX2 | CAM U0R / GPIO3 | DevKit TX to CAM RX; UART2 runtime link |
| DevKit D16 / GPIO16 / RX2 | CAM U0T / GPIO1 | CAM TX to DevKit RX; UART2 runtime link |
| PIR VCC | Breadboard 5V rail | Set the HC-SR501 delay potentiometer fully counter-clockwise |
| PIR GND | Breadboard GND rail | Common ground |
| PIR OUT | DevKit D13 / GPIO13 | 3.3V logic input |
| DHT22 + | DevKit 3V3 | Three-pin module with onboard pull-up |
| DHT22 − | Breadboard GND rail | Common ground |
| DHT22 OUT / DATA | DevKit D4 / GPIO4 | Do not connect DHT22 to the CAM |

For the initial power-off setup, make the power, ground, capacitor, PIR, and DHT22 connections first. Add the D17/D16 runtime wires after camera flashing, as described below. Before connecting USB, inspect both rails and every jumper for a short, reversed electrolytic, or a wire in an adjacent breadboard row.

> **USB overcurrent stop condition:** if Windows shows “The USB Composite Device has malfunctioned and exceeded the power limits of its hub port,” unplug USB immediately. Do not click Reset or retry power until the board, breadboard rails, capacitors, and cable have been checked with power disconnected and the short/overcurrent cause corrected.

## Firmware requirements

- Arduino IDE 2.x with **esp32 by Espressif Systems 3.x** installed.
- Arduino board target for the camera firmware: **AI Thinker ESP32-CAM**. Select the USB serial port belonging to the DevKit when using the DevKit as the upload bridge.
- Arduino board target for the DevKit firmware: **ESP32-WROOM-DA Module** for the 30-pin WROOM-DA board used in this build. Use the exact matching target if the installed board is identified differently.
- Install **DHT sensor library by Adafruit** (and its Adafruit Unified Sensor dependency) from Arduino Library Manager before compiling the DevKit sketch.
- The ESP32-CAM must have PSRAM enabled/present. The firmware stops with a camera error packet if PSRAM is absent or camera initialization fails.

## Flash the ESP32-CAM through the DevKit (no FTDI adapter)

Use the connection sequence in order. Do not move wires while USB power is connected.

### Phase 1 — prepare the camera upload connection

1. Unplug the laptop USB cable.
2. Disconnect both operational UART2 jumpers from the CAM: **DevKit D17/TX2 → CAM U0R** and **DevKit D16/RX2 → CAM U0T**. These must be out before connecting the temporary UART0 upload wires.
3. Connect **DevKit EN → GND**. This holds the DevKit’s ESP32 in reset so its USB-UART bridge can program the CAM.
4. Connect **CAM IO0 → CAM GND**, using the CAM GND pin beside 5V. This holds the CAM ESP32 in its serial bootloader.
5. Connect **DevKit TX0 / GPIO1 → CAM U0R** and **DevKit RX0 / GPIO3 → CAM U0T**. TX and RX are crossed as shown.
6. Check that the grounds are common and that there is no connection from CAM 5V to GND. Then connect USB to the laptop.
7. In Arduino IDE choose **AI Thinker ESP32-CAM**, the DevKit USB serial port (for example COM3), and an upload speed of 115200 for a reliable first flash. Press **RST on the CAM** once while IO0 is grounded, then click **Upload** for `firmware/esp32_cam/esp32_cam.ino`.

### Phase 2 — remove temporary flash jumpers

1. Wait until Arduino IDE reports upload success.
2. **Unplug USB before touching any jumper.**
3. Remove **CAM IO0 → CAM GND**, then remove **DevKit EN → GND**.
4. Remove the temporary **DevKit TX0 → CAM U0R** and **DevKit RX0 → CAM U0T** jumpers.
5. Restore the operational UART2 wires: **DevKit D17/TX2 → CAM U0R** and **DevKit D16/RX2 → CAM U0T**.
6. After checking the wiring, reconnect USB and press **RST on the CAM and DevKit**. The camera firmware is now in runtime mode.

### Phase 3 — flash the ESP32 DevKit

1. Confirm **DevKit EN → GND is removed** and **CAM IO0 → GND is removed**. The DevKit must be able to boot normally for its own firmware upload.
2. In Arduino IDE select **ESP32-WROOM-DA Module** and the DevKit’s USB serial port.
3. Upload `firmware/esp32_devkit/esp32_devkit.ino`. The D17/D16 runtime wires are on UART2 and do not use the USB programming UART0 pins.
4. Wait for upload success. Unplug USB before any further wiring change, then press **RST on both boards** after the operational links are in place.

### Phase 4 — final operational connection

With USB unplugged, the final setup must have all wiring from the initial connection table, specifically:

- **DevKit D17/TX2 → CAM U0R**
- **DevKit D16/RX2 ← CAM U0T**
- **PIR OUT → DevKit D13 / GPIO13**
- **DHT22 DATA → DevKit D4 / GPIO4**
- **Two 10 µF + one 104 capacitor in parallel across CAM 5V/GND** (electrolytic positive to 5V and stripe/negative to GND)
- DevKit VIN to 5V rail, DevKit GND to ground rail, CAM 5V/GND to those same rails, PIR VCC/GND to 5V/GND, and DHT22 +/− to 3V3/GND.
- No **EN→GND**, no **IO0→GND**, and no temporary TX0/RX0 flash jumpers.

After a final short check, connect the one USB cable to a laptop USB 3 port rated for at least 900 mA. If Windows reports overcurrent, disconnect power at once and do not continue until the electrical fault is fixed.

## Ollama and Qwen-VL setup

Install Ollama for Windows from [ollama.com/download](https://ollama.com/download), then open PowerShell and pull both configured models:

```powershell
ollama pull qwen2.5vl:7b
ollama pull qwen2.5vl:3b
```

Keep the Ollama service running. If it is not already running as a Windows background service, start it in a separate PowerShell window:

```powershell
ollama serve
```

The server calls `http://localhost:11434/api/generate`, prefers `qwen2.5vl:7b`, then tries `qwen2.5vl:3b`, and finally compares against `dataset/golden_reference.png` using the local OpenCV SSIM fallback. A successful first “good” nut label in the dashboard also creates that golden reference. Use a stable camera position, background, and lighting for useful SSIM comparisons.

Optional settings are environment variables. For example:

```powershell
$env:IVI_SERIAL_PORT = "COM3"
$env:IVI_OLLAMA_MODEL = "qwen2.5vl:7b"
$env:IVI_OLLAMA_FALLBACK_MODEL = "qwen2.5vl:3b"
$env:IVI_RGB565_BIG_ENDIAN = "true"
$env:IVI_TEMP_ALERT_HIGH_C = "40"
$env:IVI_HUMIDITY_ALERT_HIGH_PCT = "80"
```

Leave `IVI_SERIAL_PORT` unset or set it to `auto` to use the USB-UART auto-detection helper. When several serial ports match, set the COM port explicitly.

## Python 3.14 setup on Windows

Install 64-bit Python 3.14 with the Python Launcher (`py`) and confirm it is available:

```powershell
py -3.14 --version
```

From the repository root, create and activate a virtual environment, then install the server dependencies:

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r server\requirements.txt
```

If PowerShell blocks local activation scripts, start a Command Prompt and activate with:

```bat
.venv\Scripts\activate.bat
```

The dependency set includes prebuilt Windows/Python 3.14 wheels for NumPy, OpenCV, Pillow, and the FastAPI stack. SSIM is implemented with OpenCV and does not require SciPy.

## Start the inspection system

1. Finish Phase 4 wiring with USB unplugged; connect USB only after the short/overcurrent check passes.
2. Start Ollama and confirm both Qwen models have been pulled.
3. Open PowerShell at the repository root, activate `.venv`, and set `IVI_SERIAL_PORT` if auto-detection is ambiguous.
4. Start the local server:

   ```powershell
   python -m uvicorn app:app --app-dir server --host 127.0.0.1 --port 8000
   ```

5. Open [http://127.0.0.1:8000](http://127.0.0.1:8000). A green serial indicator means the DevKit USB link is open.
6. Place one washer or nut in the marked inspection region. Trigger with the PIR after the object is still, or click **Manual Test Trigger**. The controller waits 1000 ms, takes one three-frame burst, chooses the sharpest frame, and returns PASS/REVIEW/FAIL/TIMEOUT.
7. Use the **Good**, **Defective**, or **Empty** label buttons to save the selected part frame under `dataset/`. The first Good label seeds the golden reference. Captures and annotated/zoomed results go to `captures/`; CSV audit rows go to `logs/inspections.csv`.

The dashboard keeps Good/Defective/Empty labels under `dataset/` and also copies Good/Defective images into `training_images/pass/` and `training_images/fail/`. Once there are at least four PASS and two FAIL examples, the server supplies those six as few-shot references on future Qwen-VL requests. This guides inference but does not fine-tune model weights. The dashboard displays when all six references are active; details are in [training_images/README.md](training_images/README.md).

Stop the server with `Ctrl+C`. The hardware is designed for the one-hour continuous session in PRD v2.0; inspect temperature and the USB power state during initial bring-up.

## Protocol and operating notes

## Camera probe error `0x106`

`ESP_ERR_NOT_SUPPORTED` occurs before frame-size or pixel-format settings are applied: the camera driver did not identify a supported sensor on SCCB. This sketch already uses the GC2145-compatible RGB565 path, but that setting alone cannot repair an undetected sensor. With USB unplugged, reseat the camera flex cable squarely in its connector and lock the latch; inspect the flex and connector for damage or contamination, then reconnect power and press CAM RST. Confirm Arduino IDE is compiling this sketch for **AI Thinker ESP32-CAM** and that the installed Espressif ESP32 core includes GC2145 support. The installed core used for this repository build has GC2145 support enabled. If the same probe error persists after a careful reseat, the camera module, flex, pinout, or power path needs hardware diagnosis; do not keep retrying if Windows reports a USB overcurrent/power-limit alert.

- CAM UART0 and DevKit UART2 use 921600 baud, 8N1 at runtime. The DevKit USB serial link also uses 921600 baud.
- PIR auto-triggering is intentionally disabled in `esp32_devkit.ino` (`PIR_ENABLED = false`) while the washer reference set is being collected. Manual Test Trigger remains available. Reflash the DevKit after this setting changes; enable PIR only after the four PASS and two FAIL examples are collected and reviewed.
- Each camera frame is exactly 153,600 bytes: 320 × 240 RGB565, big-endian by default. The endianness can be changed with `IVI_RGB565_BIG_ENDIAN`.
- A frame burst carries three images and is followed by `<<BURST_DONE>>`. The DevKit only sends environmental text while no trigger/burst is active. Its 4000 ms safety timeout releases a stalled burst only after camera traffic goes silent for that interval.
- Confidence from 0.40 through 0.60 is shown as REVIEW and counts as a failure. The DevKit receives PASS only for PASS; REVIEW, FAIL, EMPTY, and TIMEOUT are sent as FAIL feedback.
- For washers, the VLM checks for bending, warping, a deformed center hole, cracks, chips, and corrosion. For nuts, it checks for thread damage, cracks, chips, severe deformation, and corrosion. Results depend on focus, lighting, camera-to-part distance, and representative reference images.

## Repository layout

```text
industrial-visual-inspector/
├── README.md
├── firmware/
│   ├── esp32_cam/esp32_cam.ino
│   └── esp32_devkit/esp32_devkit.ino
├── server/
│   ├── requirements.txt
│   ├── config.py
│   ├── serial_bridge.py
│   ├── image_utils.py
│   ├── vlm_inspector.py
│   ├── app.py
│   └── static/index.html
├── dataset/{good,defective,empty}/
├── training_images/{pass,fail}/
├── captures/
└── logs/inspections.csv
```
