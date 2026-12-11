#include <Arduino.h>
#include "esp_camera.h"

// AI-Thinker ESP32-CAM pinout with the RHYX M21-45 / GC2145 sensor.
static constexpr int PWDN_GPIO_NUM = 32;
static constexpr int RESET_GPIO_NUM = -1;
static constexpr int XCLK_GPIO_NUM = 0;
static constexpr int SIOD_GPIO_NUM = 26;
static constexpr int SIOC_GPIO_NUM = 27;
static constexpr int Y9_GPIO_NUM = 35;
static constexpr int Y8_GPIO_NUM = 34;
static constexpr int Y7_GPIO_NUM = 39;
static constexpr int Y6_GPIO_NUM = 36;
static constexpr int Y5_GPIO_NUM = 21;
static constexpr int Y4_GPIO_NUM = 19;
static constexpr int Y3_GPIO_NUM = 18;
static constexpr int Y2_GPIO_NUM = 5;
static constexpr int VSYNC_GPIO_NUM = 25;
static constexpr int HREF_GPIO_NUM = 23;
static constexpr int PCLK_GPIO_NUM = 22;

static constexpr uint32_t UART_BAUD = 921600;
static constexpr uint32_t XCLK_HZ = 10000000;
static constexpr size_t FRAME_BYTES = 320U * 240U * 2U;
static constexpr size_t WRITE_CHUNK = 4096;
static constexpr uint32_t DUPLICATE_GUARD_MS = 2500;

static char commandLine[32];
static size_t commandLength = 0;
static bool captureBusy = false;
static bool hasCompletedBurst = false;
static uint32_t lastCompletedBurstMs = 0;

static bool initCameraReady();

static bool writeAll(const uint8_t *data, size_t length) {
  size_t written = 0;
  while (written < length) {
    const size_t chunk = min(WRITE_CHUNK, length - written);
    const size_t sent = Serial.write(data + written, chunk);
    if (sent == 0) {
      delay(1);
      continue;
    }
    written += sent;
    yield();
  }
  return true;
}

static void writeText(const char *text) {
  writeAll(reinterpret_cast<const uint8_t *>(text), strlen(text));
}

static bool initCamera() {
  if (!psramFound()) {
    writeText("<<CAM_ERROR:PSRAM_REQUIRED>>\n");
    return false;
  }

  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = XCLK_HZ;
  config.pixel_format = PIXFORMAT_RGB565;
  config.frame_size = FRAMESIZE_QVGA;
  config.fb_location = CAMERA_FB_IN_PSRAM;
  config.fb_count = 1;
  config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  config.jpeg_quality = 12;  // Unused in RGB565 mode.

  const esp_err_t error = esp_camera_init(&config);
  if (error != ESP_OK) {
    char message[48];
    snprintf(message, sizeof(message), "<<CAM_ERROR:INIT:0x%x>>\n", error);
    writeText(message);
    return false;
  }
  return true;
}

static bool sendFrame(uint8_t index, camera_fb_t *frame) {
  if (frame == nullptr || frame->format != PIXFORMAT_RGB565 || frame->len != FRAME_BYTES) {
    writeText("<<CAM_ERROR:FRAME_SIZE_OR_FORMAT>>\n");
    return false;
  }

  char header[48];
  char trailer[32];
  const int headerLength = snprintf(header, sizeof(header), "<<IMG_START:%u:%u>>\n",
                                    index, static_cast<unsigned>(FRAME_BYTES));
  const int trailerLength = snprintf(trailer, sizeof(trailer), "\n<<IMG_END:%u>>\n", index);
  if (headerLength <= 0 || trailerLength <= 0 ||
      static_cast<size_t>(headerLength) >= sizeof(header) ||
      static_cast<size_t>(trailerLength) >= sizeof(trailer)) {
    writeText("<<CAM_ERROR:FRAME_HEADER>>\n");
    return false;
  }

  writeAll(reinterpret_cast<const uint8_t *>(header), static_cast<size_t>(headerLength));
  writeAll(frame->buf, frame->len);
  writeAll(reinterpret_cast<const uint8_t *>(trailer), static_cast<size_t>(trailerLength));
  Serial.flush();
  return true;
}

static void captureBurst() {
  if (captureBusy) {
    return;
  }
  if (!initCameraReady()) {
    writeText("<<CAM_ERROR:INIT_NOT_READY>>\n");
    return;
  }
  captureBusy = true;

  // The camera can hold one previously exposed frame; discard it before the burst.
  camera_fb_t *stale = esp_camera_fb_get();
  if (stale == nullptr) {
    writeText("<<CAM_ERROR:STALE_FRAME>>\n");
    captureBusy = false;
    return;
  }
  esp_camera_fb_return(stale);

  bool complete = true;
  for (uint8_t index = 0; index < 3; ++index) {
    camera_fb_t *frame = esp_camera_fb_get();
    if (frame == nullptr) {
      writeText("<<CAM_ERROR:FRAME_CAPTURE>>\n");
      complete = false;
      break;
    }
    complete = sendFrame(index, frame);
    esp_camera_fb_return(frame);
    if (!complete) {
      break;
    }
    if (index < 2) {
      delay(150);
    }
  }

  if (complete) {
    writeText("BURST_DONE\n");
    Serial.flush();
  }
  lastCompletedBurstMs = millis();
  hasCompletedBurst = true;
  captureBusy = false;
}

static bool initCameraReady() {
  static bool ready = false;
  static bool attempted = false;
  if (!attempted) {
    attempted = true;
    ready = initCamera();
  }
  return ready;
}

static void handleCommandLine() {
  commandLine[commandLength] = '\0';
  if (strcmp(commandLine, "TRIG") == 0) {
    // ACK every retry, but do not accidentally launch a duplicate burst.
    writeText("ACK\n");
    const uint32_t now = millis();
    if (!captureBusy && (!hasCompletedBurst || now - lastCompletedBurstMs >= DUPLICATE_GUARD_MS)) {
      captureBurst();
    }
  }
  commandLength = 0;
}

void setup() {
  Serial.setRxBufferSize(2048);
  Serial.setTxBufferSize(8192);
  Serial.begin(UART_BAUD, SERIAL_8N1);
  delay(50);
  initCameraReady();
}

void loop() {
  while (Serial.available() > 0) {
    const char value = static_cast<char>(Serial.read());
    if (value == '\r') {
      continue;
    }
    if (value == '\n') {
      handleCommandLine();
      continue;
    }
    if (commandLength + 1 < sizeof(commandLine)) {
      commandLine[commandLength++] = value;
    } else {
      commandLength = 0;
    }
  }
  delay(1);
}
