// Self-contained Arduino IDE sketch for AI Thinker ESP32-CAM (GC2145 / OV2640)
// serving local HTTP preview (/), single-frame JPEG (/capture), and MJPEG (:81/stream)
// for Lost & Found ble_terminal mode (unqualified).
//
// Camera initialization and esp_http_server streaming adapted from Espressif CameraWebServer.
// Copyright 2015-2016 Espressif Systems (Shanghai) PTE LTD
// SPDX-License-Identifier: Apache-2.0

#include <Arduino.h>
#include <WiFi.h>
#include <esp_camera.h>
#include <esp_heap_caps.h>
#include <esp_http_server.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <img_converters.h>
#include <inttypes.h>

// Replace with your local Wi-Fi credentials before flashing in Arduino IDE.
// Do not commit real credentials.
#define WIFI_SSID "YOUR_WIFI_SSID"
#define WIFI_PASSWORD "YOUR_WIFI_PASSWORD"

// AI Thinker ESP32-CAM (CAMERA_MODEL_AI_THINKER) GPIO pin definitions
#define PWDN_GPIO_NUM  32
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM  0
#define SIOD_GPIO_NUM  26
#define SIOC_GPIO_NUM  27

#define Y9_GPIO_NUM    35
#define Y8_GPIO_NUM    34
#define Y7_GPIO_NUM    39
#define Y6_GPIO_NUM    36
#define Y5_GPIO_NUM    21
#define Y4_GPIO_NUM    19
#define Y3_GPIO_NUM    18
#define Y2_GPIO_NUM    5
#define VSYNC_GPIO_NUM 25
#define HREF_GPIO_NUM  23
#define PCLK_GPIO_NUM  22

#define LED_GPIO_NUM   4

constexpr size_t MAX_JPEG_BYTES = 64 * 1024;
constexpr uint8_t JPEG_QUALITY = 80;
constexpr uint16_t HTTP_PORT = 80;
constexpr uint16_t STREAM_PORT = 81;

constexpr char STREAM_CONTENT_TYPE[] = "multipart/x-mixed-replace; boundary=frame";
constexpr char STREAM_BOUNDARY[] = "\r\n--frame\r\n";
constexpr char STREAM_PART_HEADER[] = "Content-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n";

constexpr char INDEX_HTML[] = R"HTML(<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>ESP32-CAM Preview</title>
  <style>
    body { font-family: sans-serif; margin: 1.5rem; background: #111; color: #eee; }
    img { display: block; max-width: 100%; border: 1px solid #333; background: #000; }
    code { color: #8be9fd; }
  </style>
</head>
<body>
  <h1>ESP32-CAM Live Preview</h1>
  <p>Stream: <code>:81/stream</code> &middot; Snapshot: <a href="/capture" style="color:#8be9fd">/capture</a></p>
  <img id="stream" alt="ESP32-CAM live stream">
  <script>
    document.getElementById("stream").src =
      window.location.protocol + "//" + window.location.hostname + ":81/stream";
  </script>
</body>
</html>
)HTML";

uint8_t *jpegBuf = nullptr;
SemaphoreHandle_t cameraMutex = nullptr;
bool cameraReady = false;
bool serversStarted = false;

struct JpegWriteState {
  size_t size = 0;
  bool overflow = false;
};

size_t writeJpegChunk(void *context, size_t offset, const void *data, size_t length) {
  auto *state = static_cast<JpegWriteState *>(context);
  if (offset > MAX_JPEG_BYTES || length > MAX_JPEG_BYTES - offset || offset != state->size) {
    state->overflow = true;
    return 0;
  }
  if (length > 0) {
    memcpy(jpegBuf + offset, data, length);
    state->size += length;
  }
  return length;
}

bool captureEncodedJpeg(size_t *outSize) {
  *outSize = 0;
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    return false;
  }
  JpegWriteState state;
  bool encoded = false;
  if (fb->format == PIXFORMAT_JPEG) {
    if (fb->len > 0 && fb->len <= MAX_JPEG_BYTES) {
      memcpy(jpegBuf, fb->buf, fb->len);
      state.size = fb->len;
      encoded = true;
    } else {
      state.overflow = true;
    }
  } else {
    encoded = frame2jpg_cb(fb, JPEG_QUALITY, writeJpegChunk, &state);
  }
  esp_camera_fb_return(fb);
  if (!encoded || state.overflow || state.size == 0) {
    return false;
  }
  *outSize = state.size;
  return true;
}

esp_err_t indexHandler(httpd_req_t *req) {
  httpd_resp_set_type(req, "text/html; charset=utf-8");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, INDEX_HTML, HTTPD_RESP_USE_STRLEN);
}

esp_err_t captureHandler(httpd_req_t *req) {
  if (!cameraMutex || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Camera busy");
  }
  size_t jpegSize = 0;
  const bool ok = captureEncodedJpeg(&jpegSize);
  esp_err_t res = ESP_FAIL;
  if (ok) {
    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
    res = httpd_resp_send(req, reinterpret_cast<const char *>(jpegBuf), jpegSize);
  }
  xSemaphoreGive(cameraMutex);
  if (!ok) {
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Capture failed");
  }
  return res;
}

esp_err_t streamHandler(httpd_req_t *req) {
  esp_err_t res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) {
    return res;
  }
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  char partHeader[96];
  while (true) {
    if (!cameraMutex || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
      delay(10);
      continue;
    }
    size_t jpegSize = 0;
    const bool ok = captureEncodedJpeg(&jpegSize);
    if (!ok) {
      xSemaphoreGive(cameraMutex);
      res = ESP_FAIL;
      break;
    }
    const int headerLen = snprintf(partHeader, sizeof(partHeader), STREAM_PART_HEADER, static_cast<unsigned>(jpegSize));
    if (headerLen <= 0 || static_cast<size_t>(headerLen) >= sizeof(partHeader)) {
      xSemaphoreGive(cameraMutex);
      res = ESP_FAIL;
      break;
    }
    res = httpd_resp_send_chunk(req, STREAM_BOUNDARY, strlen(STREAM_BOUNDARY));
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, partHeader, static_cast<size_t>(headerLen));
    }
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, reinterpret_cast<const char *>(jpegBuf), jpegSize);
    }
    xSemaphoreGive(cameraMutex);
    if (res != ESP_OK) {
      break;
    }
    delay(10);
  }
  return res;
}

bool startCameraServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = HTTP_PORT;
  config.ctrl_port = 32768;
  config.max_uri_handlers = 4;
  config.max_open_sockets = 4;
  config.lru_purge_enable = true;
  config.recv_wait_timeout = 2;
  config.send_wait_timeout = 2;

  httpd_handle_t cameraHttpd = nullptr;
  if (httpd_start(&cameraHttpd, &config) != ESP_OK) {
    return false;
  }
  const httpd_uri_t indexUri = { .uri = "/", .method = HTTP_GET, .handler = indexHandler, .user_ctx = nullptr };
  const httpd_uri_t captureUri = { .uri = "/capture", .method = HTTP_GET, .handler = captureHandler, .user_ctx = nullptr };
  if (httpd_register_uri_handler(cameraHttpd, &indexUri) != ESP_OK ||
      httpd_register_uri_handler(cameraHttpd, &captureUri) != ESP_OK) {
    httpd_stop(cameraHttpd);
    return false;
  }

  httpd_config_t streamConfig = HTTPD_DEFAULT_CONFIG();
  streamConfig.server_port = STREAM_PORT;
  streamConfig.ctrl_port = 32769;
  streamConfig.max_uri_handlers = 2;
  streamConfig.max_open_sockets = 2;
  streamConfig.lru_purge_enable = true;
  streamConfig.recv_wait_timeout = 2;
  streamConfig.send_wait_timeout = 2;

  httpd_handle_t streamHttpd = nullptr;
  if (httpd_start(&streamHttpd, &streamConfig) != ESP_OK) {
    httpd_stop(cameraHttpd);
    return false;
  }
  const httpd_uri_t streamUri = { .uri = "/stream", .method = HTTP_GET, .handler = streamHandler, .user_ctx = nullptr };
  if (httpd_register_uri_handler(streamHttpd, &streamUri) != ESP_OK) {
    httpd_stop(streamHttpd);
    httpd_stop(cameraHttpd);
    return false;
  }
  return true;
}

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println(F("ESP32-CAM Serial Terminal HTTP/MJPEG starting..."));

  const bool hasPsram = psramFound();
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
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_RGB565;
  config.frame_size = FRAMESIZE_QVGA;
  config.jpeg_quality = 12;
  config.fb_count = hasPsram ? 2 : 1;
  config.grab_mode = hasPsram ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
  config.fb_location = hasPsram ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;

  const esp_err_t camErr = esp_camera_init(&config);
  if (camErr != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x\n", static_cast<unsigned>(camErr));
    return;
  }

  const sensor_t *sensor = esp_camera_sensor_get();
  if (sensor) {
    Serial.printf("Camera sensor PID: 0x%04x (PSRAM: %s)\n",
                  static_cast<unsigned>(sensor->id.PID),
                  hasPsram ? "yes" : "no");
  } else {
    Serial.println(F("Camera sensor metadata unavailable"));
  }

  jpegBuf = static_cast<uint8_t *>(
      heap_caps_malloc(MAX_JPEG_BYTES, (hasPsram ? MALLOC_CAP_SPIRAM : MALLOC_CAP_INTERNAL) | MALLOC_CAP_8BIT));
  if (!jpegBuf) {
    Serial.println(F("Failed to allocate 64 KiB JPEG buffer"));
    return;
  }

  cameraMutex = xSemaphoreCreateMutex();
  if (!cameraMutex) {
    Serial.println(F("Failed to create camera mutex"));
    return;
  }
  cameraReady = true;

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("Connecting to Wi-Fi SSID: %s\n", WIFI_SSID);
}

void loop() {
  if (cameraReady && !serversStarted && WiFi.status() == WL_CONNECTED) {
    serversStarted = startCameraServers();
    if (serversStarted) {
      const String ip = WiFi.localIP().toString();
      Serial.printf("Wi-Fi connected. IP: %s\n", ip.c_str());
      Serial.printf("Preview page: http://%s/\n", ip.c_str());
      Serial.printf("Single JPEG:  http://%s/capture\n", ip.c_str());
      Serial.printf("MJPEG stream: http://%s:%u/stream\n", ip.c_str(), STREAM_PORT);
      Serial.printf("Launch app:   ./launch.ps1 -BluetoothTerminal -RobotCameraUrl http://%s:%u/stream\n",
                    ip.c_str(), STREAM_PORT);
    } else {
      Serial.println(F("Failed to start HTTP camera servers"));
    }
  }
  delay(250);
}
