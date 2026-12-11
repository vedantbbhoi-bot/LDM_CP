#include <Arduino.h>
#include <DHT.h>

static constexpr uint32_t LINK_BAUD = 921600;
static constexpr uint8_t PIR_PIN = 13;
static constexpr bool PIR_ENABLED = false;  // Set true only after the labeled PASS/FAIL example set is ready.
static constexpr uint8_t DHT_PIN = 4;
static constexpr uint32_t PIR_DEBOUNCE_MS = 50;
static constexpr uint32_t SETTLE_MS = 1000;
static constexpr uint32_t LOCKOUT_MS = 2500;
static constexpr uint32_t ACK_TIMEOUT_MS = 500;
static constexpr uint32_t BURST_SILENCE_TIMEOUT_MS = 4000;
static constexpr uint32_t DHT_INTERVAL_MS = 5000;
static constexpr size_t FRAME_BYTES = 320U * 240U * 2U;
static constexpr size_t UART_CHUNK = 512;

DHT dht(DHT_PIN, DHT22);

enum class CycleStage : uint8_t { Idle, Settling, WaitingForAck, Streaming };
enum class CameraReadStage : uint8_t { Line, Payload, Trailer };

static CycleStage cycleStage = CycleStage::Idle;
static CameraReadStage cameraReadStage = CameraReadStage::Line;
static bool cycleActive = false;
static bool burstActive = false;
static bool ackReceived = false;
static bool lockoutActive = false;
static uint8_t triggerAttempts = 0;
static uint8_t frameIndex = 0;
static size_t payloadRemaining = 0;
static uint32_t settleDeadline = 0;
static uint32_t ackDeadline = 0;
static uint32_t lastCameraByteMs = 0;
static uint32_t lockoutDeadline = 0;
static uint32_t lastDhtPollMs = 0;
static char camLine[96];
static size_t camLineLength = 0;
static bool camLineOverflow = false;
static char trailer[32];
static char expectedTrailer[32];
static size_t trailerLength = 0;
static size_t trailerExpectedLength = 0;
static bool sawPirCandidate = false;
static bool stablePirState = false;
static bool candidatePirState = false;
static uint32_t pirCandidateSince = 0;
static char usbLine[48];
static size_t usbLineLength = 0;
static const char *lastHostVerdict = "";

static bool deadlineReached(uint32_t now, uint32_t deadline) {
  return static_cast<int32_t>(now - deadline) >= 0;
}

static void writeUsbText(const char *text) {
  Serial.write(reinterpret_cast<const uint8_t *>(text), strlen(text));
}

static void finishCycle() {
  cycleStage = CycleStage::Idle;
  cycleActive = false;
  burstActive = false;
  ackReceived = false;
  lockoutActive = true;
  lockoutDeadline = millis() + LOCKOUT_MS;
}

static void requestTrigger() {
  const uint32_t now = millis();
  if (cycleActive || (lockoutActive && !deadlineReached(now, lockoutDeadline))) {
    return;
  }
  lockoutActive = false;
  cycleActive = true;
  cycleStage = CycleStage::Settling;
  settleDeadline = now + SETTLE_MS;
}

static void handleUsbCommand() {
  usbLine[usbLineLength] = '\0';
  if (strcmp(usbLine, "MANUAL_TRIG") == 0) {
    requestTrigger();
  } else if (strcmp(usbLine, "<<RES:PASS>>") == 0) {
    lastHostVerdict = "PASS";
  } else if (strcmp(usbLine, "<<RES:FAIL>>") == 0) {
    lastHostVerdict = "FAIL";
  }
  usbLineLength = 0;
}

static void serviceUsbCommands() {
  while (Serial.available() > 0) {
    const char value = static_cast<char>(Serial.read());
    if (value == '\r') {
      continue;
    }
    if (value == '\n') {
      handleUsbCommand();
      continue;
    }
    if (usbLineLength + 1 < sizeof(usbLine)) {
      usbLine[usbLineLength++] = value;
    } else {
      usbLineLength = 0;
    }
  }
}

static bool parseFrameHeader(const char *line, uint8_t *index) {
  unsigned parsedIndex = 0;
  unsigned parsedLength = 0;
  char canonical[48];
  if (sscanf(line, "<<IMG_START:%u:%u>>", &parsedIndex, &parsedLength) != 2 ||
      parsedIndex > 2 || parsedLength != FRAME_BYTES) {
    return false;
  }
  snprintf(canonical, sizeof(canonical), "<<IMG_START:%u:%u>>", parsedIndex, parsedLength);
  if (strcmp(canonical, line) != 0) {
    return false;
  }
  *index = static_cast<uint8_t>(parsedIndex);
  return true;
}

static void beginFrame(uint8_t index) {
  char header[48];
  const int length = snprintf(header, sizeof(header), "<<IMG_START:%u:%u>>\n",
                              index, static_cast<unsigned>(FRAME_BYTES));
  if (length <= 0 || static_cast<size_t>(length) >= sizeof(header)) {
    writeUsbText("<<CAM_ERROR:FRAME_HEADER>>\n");
    finishCycle();
    return;
  }
  Serial.write(reinterpret_cast<const uint8_t *>(header), static_cast<size_t>(length));
  frameIndex = index;
  payloadRemaining = FRAME_BYTES;
  trailerLength = 0;
  const int expectedLength = snprintf(expectedTrailer, sizeof(expectedTrailer), "\n<<IMG_END:%u>>\n", index);
  if (expectedLength <= 0 || static_cast<size_t>(expectedLength) >= sizeof(trailer)) {
    writeUsbText("<<CAM_ERROR:FRAME_TRAILER_CONFIG>>\n");
    finishCycle();
    return;
  }
  trailerExpectedLength = static_cast<size_t>(expectedLength);
  cameraReadStage = CameraReadStage::Payload;
  burstActive = true;
  cycleStage = CycleStage::Streaming;
}

static void handleCameraLine() {
  if (camLineOverflow) {
    camLineOverflow = false;
    camLineLength = 0;
    return;
  }
  camLine[camLineLength] = '\0';
  if (strcmp(camLine, "ACK") == 0) {
    ackReceived = true;
    camLineLength = 0;
    return;
  }
  if (strcmp(camLine, "BURST_DONE") == 0) {
    writeUsbText("<<BURST_DONE>>\n");
    cameraReadStage = CameraReadStage::Line;
    if (cycleActive || burstActive) {
      finishCycle();
    }
    camLineLength = 0;
    return;
  }
  if (strncmp(camLine, "<<CAM_ERROR:", 12) == 0) {
    writeUsbText(camLine);
    writeUsbText("\n");
    cameraReadStage = CameraReadStage::Line;
    finishCycle();
    camLineLength = 0;
    return;
  }
  uint8_t index = 0;
  if (parseFrameHeader(camLine, &index)) {
    beginFrame(index);
  }
  // All other lines include ESP32 boot noise and are intentionally discarded.
  camLineLength = 0;
}

static void forwardCameraBytes(const uint8_t *buffer, size_t length) {
  size_t sent = 0;
  while (sent < length) {
    const size_t written = Serial.write(buffer + sent, length - sent);
    if (written == 0) {
      delay(1);
    } else {
      sent += written;
    }
  }
}

static void serviceCameraUart() {
  uint8_t buffer[UART_CHUNK];
  while (Serial2.available() > 0) {
    lastCameraByteMs = millis();
    if (cameraReadStage == CameraReadStage::Payload) {
      const size_t count = min(static_cast<size_t>(Serial2.available()),
                               min(sizeof(buffer), payloadRemaining));
      const size_t readCount = Serial2.readBytes(buffer, count);
      if (readCount == 0) {
        return;
      }
      forwardCameraBytes(buffer, readCount);
      payloadRemaining -= readCount;
      if (payloadRemaining == 0) {
        cameraReadStage = CameraReadStage::Trailer;
        trailerLength = 0;
      }
      continue;
    }

    const int next = Serial2.read();
    if (next < 0) {
      return;
    }
    const char value = static_cast<char>(next);
    if (cameraReadStage == CameraReadStage::Trailer) {
      if (trailerLength < trailerExpectedLength) {
        trailer[trailerLength++] = value;
      }
      if (trailerLength == trailerExpectedLength) {
        if (memcmp(trailer, expectedTrailer, trailerExpectedLength) != 0) {
          char error[48];
          snprintf(error, sizeof(error), "<<CAM_ERROR:FRAME_TRAILER:%u>>\n", frameIndex);
          writeUsbText(error);
        } else {
          forwardCameraBytes(reinterpret_cast<const uint8_t *>(trailer), trailerExpectedLength);
        }
        cameraReadStage = CameraReadStage::Line;
        trailerLength = 0;
      }
      continue;
    }

    if (value == '\n') {
      if (camLineLength > 0 && camLine[camLineLength - 1] == '\r') {
        --camLineLength;
      }
      handleCameraLine();
    } else if (camLineLength + 1 < sizeof(camLine)) {
      camLine[camLineLength++] = value;
    } else {
      camLineOverflow = true;
    }
  }
}

static void serviceTriggerState() {
  const uint32_t now = millis();
  if (cycleStage == CycleStage::Settling && deadlineReached(now, settleDeadline)) {
    writeUsbText("<<EVENT:TRIG>>\n");
    Serial2.print("TRIG\n");
    lastCameraByteMs = now;
    triggerAttempts = 1;
    ackReceived = false;
    ackDeadline = now + ACK_TIMEOUT_MS;
    cycleStage = CycleStage::WaitingForAck;
  }

  if (cycleStage == CycleStage::WaitingForAck) {
    if (ackReceived) {
      ackReceived = false;
      cycleStage = CycleStage::Streaming;
      return;
    }
    if (deadlineReached(now, ackDeadline)) {
      if (triggerAttempts < 2) {
        Serial2.print("TRIG\n");
        lastCameraByteMs = now;
        ++triggerAttempts;
        ackDeadline = now + ACK_TIMEOUT_MS;
      } else {
        writeUsbText("<<CAM_ERROR:ACK_TIMEOUT>>\n");
        finishCycle();
      }
    }
  }
}

static void servicePir() {
  if (!PIR_ENABLED) {
    return;
  }
  const bool reading = digitalRead(PIR_PIN) == HIGH;
  const uint32_t now = millis();
  if (!sawPirCandidate) {
    sawPirCandidate = true;
    candidatePirState = reading;
    stablePirState = reading;
    pirCandidateSince = now;
    return;
  }
  if (reading != candidatePirState) {
    candidatePirState = reading;
    pirCandidateSince = now;
  }
  if (candidatePirState != stablePirState && now - pirCandidateSince >= PIR_DEBOUNCE_MS) {
    stablePirState = candidatePirState;
    if (stablePirState) {
      requestTrigger();
    }
  }
}

static void serviceDht() {
  const uint32_t now = millis();
  if (now - lastDhtPollMs < DHT_INTERVAL_MS) {
    return;
  }
  lastDhtPollMs = now;
  const float temperature = dht.readTemperature();
  const float humidity = dht.readHumidity();
  if (isnan(temperature) || isnan(humidity) || cycleActive || burstActive) {
    return;
  }
  char packet[64];
  const int length = snprintf(packet, sizeof(packet), "<<ENV:temp=%.1f,hum=%.1f>>\n",
                              temperature, humidity);
  if (length > 0 && static_cast<size_t>(length) < sizeof(packet)) {
    writeUsbText(packet);
  }
}

static void serviceBurstTimeout() {
  const bool waitingForFirstFrame = cycleActive && cycleStage == CycleStage::Streaming && !burstActive;
  if (!burstActive && !waitingForFirstFrame) {
    return;
  }
  if (millis() - lastCameraByteMs >= BURST_SILENCE_TIMEOUT_MS) {
    writeUsbText("<<CAM_ERROR:BURST_SILENCE_TIMEOUT>>\n");
    cameraReadStage = CameraReadStage::Line;
    camLineLength = 0;
    payloadRemaining = 0;
    trailerLength = 0;
    finishCycle();
  }
}

void setup() {
  pinMode(PIR_PIN, PIR_ENABLED ? INPUT : INPUT_PULLDOWN);
  Serial.setRxBufferSize(4096);
  Serial.setTxBufferSize(8192);
  Serial.begin(LINK_BAUD);
  Serial2.setRxBufferSize(8192);
  Serial2.setTxBufferSize(2048);
  Serial2.begin(LINK_BAUD, SERIAL_8N1, 16, 17);
  dht.begin();
  candidatePirState = digitalRead(PIR_PIN) == HIGH;
  stablePirState = candidatePirState;
  pirCandidateSince = millis();
  sawPirCandidate = true;
  lastCameraByteMs = millis();
  lastDhtPollMs = millis();
}

void loop() {
  serviceUsbCommands();
  serviceCameraUart();
  servicePir();
  serviceTriggerState();
  serviceBurstTimeout();
  serviceDht();
  delay(1);
}
