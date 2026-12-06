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
#include <esp_random.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <inttypes.h>
#include <lwip/sockets.h>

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

constexpr size_t MAX_JPEG_BYTES = 120 * 1024;
constexpr int JPEG_QUALITY = 14;
constexpr uint16_t HTTP_PORT = 80;
constexpr uint16_t STREAM_PORT = 81;

constexpr char STREAM_CONTENT_TYPE[] = "multipart/x-mixed-replace; boundary=frame";
constexpr char STREAM_BOUNDARY[] = "\r\n--frame\r\n";
constexpr char STREAM_PART_HEADER[] =
    "Content-Type: image/jpeg\r\n"
    "Content-Length: %u\r\n"
    "X-LAF-Boot-Id: %s\r\n"
    "X-LAF-Capture-Seq: %" PRIu64 "\r\n"
    "X-LAF-Capture-Us: %" PRIu64 "\r\n\r\n";

constexpr char INDEX_HTML_FMT[] = R"HTML(<!doctype html>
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
  <ul id="status">
    <li>Sensor PID: <code>0x%04x</code></li>
    <li>Resolution: <code>%s</code>%s</li>
    <li>JPEG quality: <code>%d</code></li>
    <li>PSRAM: <code>%s</code></li>
    <li>Boot ID: <code>%s</code></li>
  </ul>
  <img id="stream" alt="ESP32-CAM live stream">
  <script>
    document.getElementById("stream").src =
      window.location.protocol + "//" + window.location.hostname + ":81/stream";
  </script>
</body>
</html>
)HTML";

SemaphoreHandle_t cameraMutex = nullptr;
bool cameraReady = false;
bool cameraHasPsram = false;
bool serversStarted = false;
unsigned int sensorPid = 0;
char bootId[33] = {0};
uint64_t captureSeq = 0;

bool ensureJpegBuffer(uint8_t **buf, size_t *cap, size_t needed) {
  if (needed == 0 || needed > MAX_JPEG_BYTES) {
    return false;
  }
  if (*buf != nullptr && *cap >= needed) {
    return true;
  }
  const size_t targetCap = cameraHasPsram ? MAX_JPEG_BYTES : needed;
  const uint32_t caps = (cameraHasPsram ? MALLOC_CAP_SPIRAM : MALLOC_CAP_INTERNAL) | MALLOC_CAP_8BIT;
  uint8_t *resized = static_cast<uint8_t *>(heap_caps_realloc(*buf, targetCap, caps));
  if (!resized && cameraHasPsram) {
    resized = static_cast<uint8_t *>(heap_caps_realloc(*buf, needed, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    if (resized) {
      *buf = resized;
      *cap = needed;
      return true;
    }
  }
  if (!resized) {
    return false;
  }
  *buf = resized;
  *cap = targetCap;
  return true;
}

bool captureCameraJpeg(uint8_t **buf, size_t *bufCap, size_t *outSize, uint64_t *outSeq, uint64_t *outUs) {
  *outSize = 0;
  *outSeq = 0;
  *outUs = 0;
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    return false;
  }
  const uint64_t nowUs = static_cast<uint64_t>(esp_timer_get_time());
  bool ok = false;
  if (fb->format == PIXFORMAT_JPEG && fb->len > 0 && fb->len <= MAX_JPEG_BYTES) {
    if (ensureJpegBuffer(buf, bufCap, fb->len)) {
      memcpy(*buf, fb->buf, fb->len);
      *outSize = fb->len;
      captureSeq += 1;
      *outSeq = captureSeq;
      *outUs = nowUs;
      ok = true;
    }
  }
  esp_camera_fb_return(fb);
  return ok;
}

esp_err_t indexHandler(httpd_req_t *req) {
  char html[1536];
  const char *resolutionLabel = cameraHasPsram ? "640x480" : "320x240";
  const char *fallbackNote = cameraHasPsram ? "" : " (fallback: PSRAM not found)";
  const int written = snprintf(
      html,
      sizeof(html),
      INDEX_HTML_FMT,
      sensorPid,
      resolutionLabel,
      fallbackNote,
      JPEG_QUALITY,
      cameraHasPsram ? "yes" : "no",
      bootId);
  if (written <= 0 || static_cast<size_t>(written) >= sizeof(html)) {
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Status page overflow");
  }
  httpd_resp_set_type(req, "text/html; charset=utf-8");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, html, static_cast<ssize_t>(written));
}

void enableTcpNoDelay(httpd_req_t *req) {
  const int sock = httpd_req_to_sockfd(req);
  if (sock >= 0) {
    const int one = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
  }
}

esp_err_t clockHandler(httpd_req_t *req) {
  enableTcpNoDelay(req);
  const uint64_t rxUs = static_cast<uint64_t>(esp_timer_get_time());
  char reqToken[65] = {0};
  bool hasReqToken = false;
  const size_t reqLen = httpd_req_get_hdr_value_len(req, "X-LAF-Request");
  if (reqLen > 0) {
    if (reqLen > 64) {
      return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "X-LAF-Request too long");
    }
    if (httpd_req_get_hdr_value_str(req, "X-LAF-Request", reqToken, sizeof(reqToken)) != ESP_OK) {
      return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid X-LAF-Request");
    }
    for (size_t i = 0; reqToken[i] != '\0'; ++i) {
      const unsigned char ch = static_cast<unsigned char>(reqToken[i]);
      if (ch < 32 || ch > 126) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Invalid X-LAF-Request");
      }
    }
    hasReqToken = true;
  }

  char rxHdr[24];
  char txHdr[24];
  char body[160];
  const uint64_t txUs = static_cast<uint64_t>(esp_timer_get_time());
  snprintf(rxHdr, sizeof(rxHdr), "%" PRIu64, rxUs);
  snprintf(txHdr, sizeof(txHdr), "%" PRIu64, txUs);
  const int bodyLen = snprintf(
      body,
      sizeof(body),
      "{\"boot_id\":\"%s\",\"camera_rx_us\":%" PRIu64 ",\"camera_tx_us\":%" PRIu64 "}",
      bootId,
      rxUs,
      txUs);
  if (bodyLen <= 0 || static_cast<size_t>(bodyLen) >= sizeof(body)) {
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Clock response overflow");
  }

  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "Connection", "close");
  httpd_resp_set_hdr(req, "X-LAF-Boot-Id", bootId);
  httpd_resp_set_hdr(req, "X-LAF-Clock-Rx-Us", rxHdr);
  httpd_resp_set_hdr(req, "X-LAF-Clock-Tx-Us", txHdr);
  if (hasReqToken) {
    httpd_resp_set_hdr(req, "X-LAF-Request", reqToken);
  }
  return httpd_resp_send(req, body, static_cast<ssize_t>(bodyLen));
}

esp_err_t captureHandler(httpd_req_t *req) {
  enableTcpNoDelay(req);
  if (!cameraMutex || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Camera busy");
  }
  uint8_t *buf = nullptr;
  size_t bufCap = 0;
  size_t jpegSize = 0;
  uint64_t seq = 0;
  uint64_t capUs = 0;
  const bool ok = captureCameraJpeg(&buf, &bufCap, &jpegSize, &seq, &capUs);
  xSemaphoreGive(cameraMutex);
  if (!ok) {
    heap_caps_free(buf);
    return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "Capture failed");
  }
  char seqHdr[24];
  char usHdr[24];
  snprintf(seqHdr, sizeof(seqHdr), "%" PRIu64, seq);
  snprintf(usHdr, sizeof(usHdr), "%" PRIu64, capUs);
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  httpd_resp_set_hdr(req, "X-LAF-Boot-Id", bootId);
  httpd_resp_set_hdr(req, "X-LAF-Capture-Seq", seqHdr);
  httpd_resp_set_hdr(req, "X-LAF-Capture-Us", usHdr);
  const esp_err_t res = httpd_resp_send(req, reinterpret_cast<const char *>(buf), static_cast<ssize_t>(jpegSize));
  heap_caps_free(buf);
  return res;
}

esp_err_t streamHandler(httpd_req_t *req) {
  enableTcpNoDelay(req);
  esp_err_t res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) {
    return res;
  }
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  uint8_t *buf = nullptr;
  size_t bufCap = 0;
  char partBlock[320];
  const size_t boundaryLen = strlen(STREAM_BOUNDARY);
  memcpy(partBlock, STREAM_BOUNDARY, boundaryLen);
  while (true) {
    if (!cameraMutex || xSemaphoreTake(cameraMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
      res = ESP_FAIL;
      break;
    }
    size_t jpegSize = 0;
    uint64_t seq = 0;
    uint64_t capUs = 0;
    const bool ok = captureCameraJpeg(&buf, &bufCap, &jpegSize, &seq, &capUs);
    xSemaphoreGive(cameraMutex);
    if (!ok) {
      res = ESP_FAIL;
      break;
    }
    const int headerLen = snprintf(
        partBlock + boundaryLen,
        sizeof(partBlock) - boundaryLen,
        STREAM_PART_HEADER,
        static_cast<unsigned>(jpegSize),
        bootId,
        seq,
        capUs);
    if (headerLen <= 0 || boundaryLen + static_cast<size_t>(headerLen) >= sizeof(partBlock)) {
      res = ESP_FAIL;
      break;
    }
    res = httpd_resp_send_chunk(req, partBlock, boundaryLen + static_cast<size_t>(headerLen));
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, reinterpret_cast<const char *>(buf), static_cast<ssize_t>(jpegSize));
    }
    if (res != ESP_OK) {
      break;
    }
  }
  heap_caps_free(buf);
  return res;
}

bool startCameraServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = HTTP_PORT;
  config.ctrl_port = 32768;
  config.max_uri_handlers = 6;
  config.max_open_sockets = 4;
  config.lru_purge_enable = true;
  config.recv_wait_timeout = 2;
  config.send_wait_timeout = 2;
  config.task_priority = tskIDLE_PRIORITY + 6;

  httpd_handle_t cameraHttpd = nullptr;
  if (httpd_start(&cameraHttpd, &config) != ESP_OK) {
    return false;
  }
  const httpd_uri_t indexUri = { .uri = "/", .method = HTTP_GET, .handler = indexHandler, .user_ctx = nullptr };
  const httpd_uri_t captureUri = { .uri = "/capture", .method = HTTP_GET, .handler = captureHandler, .user_ctx = nullptr };
  const httpd_uri_t clockUri = { .uri = "/clock", .method = HTTP_GET, .handler = clockHandler, .user_ctx = nullptr };
  if (httpd_register_uri_handler(cameraHttpd, &indexUri) != ESP_OK ||
      httpd_register_uri_handler(cameraHttpd, &captureUri) != ESP_OK ||
      httpd_register_uri_handler(cameraHttpd, &clockUri) != ESP_OK) {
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

  snprintf(
      bootId,
      sizeof(bootId),
      "%08" PRIx32 "%08" PRIx32 "%08" PRIx32 "%08" PRIx32,
      esp_random(),
      esp_random(),
      esp_random(),
      esp_random());

  cameraHasPsram = psramFound();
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
  config.pixel_format = PIXFORMAT_JPEG;
  config.frame_size = cameraHasPsram ? FRAMESIZE_VGA : FRAMESIZE_QVGA;
  config.jpeg_quality = JPEG_QUALITY;
  config.fb_count = cameraHasPsram ? 2 : 1;
  config.grab_mode = cameraHasPsram ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
  config.fb_location = cameraHasPsram ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;

  const esp_err_t camErr = esp_camera_init(&config);
  if (camErr != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x\n", static_cast<unsigned>(camErr));
    return;
  }

  sensor_t *sensor = esp_camera_sensor_get();
  if (sensor) {
    sensorPid = static_cast<unsigned int>(sensor->id.PID);
    if (sensor->set_whitebal) {
      sensor->set_whitebal(sensor, 1);
    }
    if (sensor->set_awb_gain) {
      sensor->set_awb_gain(sensor, 1);
    }
    if (sensor->set_exposure_ctrl) {
      sensor->set_exposure_ctrl(sensor, 1);
    }
    if (sensor->set_aec2) {
      sensor->set_aec2(sensor, 1);
    }
    if (sensor->set_gain_ctrl) {
      sensor->set_gain_ctrl(sensor, 1);
    }
    if (sensor->set_lenc) {
      sensor->set_lenc(sensor, 1);
    }
    if (sensor->set_vflip) {
      sensor->set_vflip(sensor, 0);
    }
    if (sensor->set_hmirror) {
      sensor->set_hmirror(sensor, 0);
    }
    const char *resolutionLabel = cameraHasPsram ? "640x480" : "320x240";
    if (!cameraHasPsram) {
      Serial.println(F("WARNING: PSRAM not found; falling back to 320x240 QVGA with 1 DRAM frame buffer"));
    }
    Serial.printf("Camera sensor PID: 0x%04x (PSRAM: %s)\n", sensorPid, cameraHasPsram ? "yes" : "no");
    Serial.printf("Camera config: resolution=%s, pixel_format=JPEG, jpeg_quality=%d, fb_count=%d, boot_id=%s\n",
                  resolutionLabel, JPEG_QUALITY, config.fb_count, bootId);
  } else {
    Serial.println(F("Camera sensor metadata unavailable"));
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
