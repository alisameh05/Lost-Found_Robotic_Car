#include <Arduino.h>
#include <SoftwareSerial.h>

// ==========================================
// 1. PIN DEFINITIONS (Verified Wiring)
// ==========================================
// L298N Motor Driver
constexpr uint8_t PIN_IN1 = 11;
constexpr uint8_t PIN_IN2 = 10;
constexpr uint8_t PIN_IN3 = 9;
constexpr uint8_t PIN_IN4 = 8;
constexpr uint8_t PIN_ENA = 5;   // PWM (remove ENA jumper)
constexpr uint8_t PIN_ENB = 6;   // PWM (remove ENB jumper)

// HC-05 Bluetooth Module (SoftwareSerial)
constexpr uint8_t PIN_BT_RX = 2; // Connect to HC-05 TX
constexpr uint8_t PIN_BT_TX = 3; // Connect to HC-05 RX
constexpr unsigned long BT_BAUD = 9600UL;

// HC-SR04 Ultrasonic Sensor (Advisory only; never stops motors)
constexpr uint8_t PIN_TRIG = 12;
constexpr uint8_t PIN_ECHO = 13;

// ==========================================
// 2. TUNABLE SETTINGS
// ==========================================
constexpr uint8_t MOTOR_SPEED = 200; // 0..255 PWM speed

// false = send 'w' once to keep moving until you send 'x'
// true  = auto-stop after DEADMAN_MS if no new command arrives
constexpr bool USE_DEADMAN_STOP = false;
constexpr unsigned long DEADMAN_MS = 600UL;

// Ultrasonic advisory reporting (non-blocking)
constexpr bool PRINT_DISTANCE_TO_BT = true;
constexpr unsigned long PROX_INTERVAL_MS = 500UL;
constexpr unsigned long ECHO_RISE_TIMEOUT_US = 10000UL;
constexpr unsigned long ECHO_MIN_PULSE_US = 60UL;
constexpr unsigned long ECHO_FALL_TIMEOUT_US = 35000UL;
constexpr unsigned long PROX_MAX_MM = 5000UL;

// ==========================================
// 3. RUNTIME STATE
// ==========================================
enum ProxState : uint8_t {
  PROX_IDLE,
  PROX_WAIT_RISE,
  PROX_WAIT_FALL,
};

SoftwareSerial bt(PIN_BT_RX, PIN_BT_TX);

bool moving = false;
unsigned long lastDriveMs = 0;
ProxState proxState = PROX_IDLE;
unsigned long lastProxMs = 0;
unsigned long proxStateUs = 0;
unsigned long echoRiseUs = 0;

// ==========================================
// 4. MOTOR CONTROL FUNCTIONS
// ==========================================
void stopMotors() {
  analogWrite(PIN_ENA, 0);
  analogWrite(PIN_ENB, 0);
  digitalWrite(PIN_IN1, LOW);
  digitalWrite(PIN_IN2, LOW);
  digitalWrite(PIN_IN3, LOW);
  digitalWrite(PIN_IN4, LOW);
  moving = false;
}

void applyDirection(uint8_t in1, uint8_t in2, uint8_t in3, uint8_t in4) {
  analogWrite(PIN_ENA, 0);
  analogWrite(PIN_ENB, 0);
  digitalWrite(PIN_IN1, in1);
  digitalWrite(PIN_IN2, in2);
  digitalWrite(PIN_IN3, in3);
  digitalWrite(PIN_IN4, in4);
  analogWrite(PIN_ENA, MOTOR_SPEED);
  analogWrite(PIN_ENB, MOTOR_SPEED);
  moving = true;
  lastDriveMs = millis();
}

void cancelPendingPing() {
  if (proxState != PROX_IDLE) {
    proxState = PROX_IDLE;
    lastProxMs = millis();
  }
}

void handleCommand(int raw) {
  switch (raw) {
    case 'W':
    case 'w':
      cancelPendingPing();
      applyDirection(LOW, HIGH, HIGH, LOW);
      bt.println(F("W"));
      Serial.println(F("CMD: W (Forward)"));
      break;

    case 'S':
    case 's':
      cancelPendingPing();
      applyDirection(HIGH, LOW, LOW, HIGH);
      bt.println(F("S"));
      Serial.println(F("CMD: S (Backward)"));
      break;

    case 'A':
    case 'a':
      cancelPendingPing();
      applyDirection(HIGH, LOW, HIGH, LOW);
      bt.println(F("A"));
      Serial.println(F("CMD: A (Left)"));
      break;

    case 'D':
    case 'd':
      cancelPendingPing();
      applyDirection(LOW, HIGH, LOW, HIGH);
      bt.println(F("D"));
      Serial.println(F("CMD: D (Right)"));
      break;

    case 'X':
    case 'x':
      cancelPendingPing();
      stopMotors();
      bt.println(F("X"));
      Serial.println(F("CMD: X (Stop)"));
      break;

    default:
      // Ignore CR, LF, spaces, and unknown characters
      break;
  }
}

// ==========================================
// 5. NON-BLOCKING HC-SR04 ADVISORY READER
// ==========================================
void printProxError(const __FlashStringHelper* code) {
  if (PRINT_DISTANCE_TO_BT) bt.println(code);
  Serial.println(code);
}

void stepProximity() {
  switch (proxState) {
    case PROX_IDLE: {
      if (bt.available() == 0 && (millis() - lastProxMs >= PROX_INTERVAL_MS)) {
        lastProxMs = millis();

        if (digitalRead(PIN_ECHO) != LOW) {
          printProxError(F("D:ERR(HIGH)"));
          break;
        }

        digitalWrite(PIN_TRIG, LOW);
        delayMicroseconds(2);
        digitalWrite(PIN_TRIG, HIGH);
        delayMicroseconds(12);
        digitalWrite(PIN_TRIG, LOW);
        proxStateUs = micros();
        proxState = PROX_WAIT_RISE;
      }
      break;
    }

    case PROX_WAIT_RISE: {
      if (digitalRead(PIN_ECHO) == HIGH) {
        echoRiseUs = micros();
        proxState = PROX_WAIT_FALL;
      } else if (micros() - proxStateUs >= ECHO_RISE_TIMEOUT_US) {
        proxState = PROX_IDLE;
        printProxError(F("D:ERR(NORISE)"));
      }
      break;
    }

    case PROX_WAIT_FALL: {
      if (digitalRead(PIN_ECHO) == LOW) {
        const unsigned long durationUs = micros() - echoRiseUs;
        proxState = PROX_IDLE;
        const unsigned long mm = (durationUs * 343UL + 1000UL) / 2000UL;
        if (durationUs >= ECHO_MIN_PULSE_US && mm >= 1UL && mm <= PROX_MAX_MM) {
          if (PRINT_DISTANCE_TO_BT) {
            bt.print(F("D:"));
            bt.print(mm);
            bt.println(F("mm"));
          }
          Serial.print(F("D:"));
          Serial.print(mm);
          Serial.println(F(" mm"));
        } else {
          printProxError(F("D:ERR(RANGE)"));
        }
      } else if (micros() - echoRiseUs >= ECHO_FALL_TIMEOUT_US) {
        proxState = PROX_IDLE;
        printProxError(F("D:ERR(TIMEOUT)"));
      }
      break;
    }
  }
}

// ==========================================
// 6. SETUP & LOOP
// ==========================================
void setup() {
  pinMode(PIN_IN1, OUTPUT);
  pinMode(PIN_IN2, OUTPUT);
  pinMode(PIN_IN3, OUTPUT);
  pinMode(PIN_IN4, OUTPUT);
  pinMode(PIN_ENA, OUTPUT);
  pinMode(PIN_ENB, OUTPUT);
  stopMotors();

  pinMode(PIN_TRIG, OUTPUT);
  digitalWrite(PIN_TRIG, LOW);
  pinMode(PIN_ECHO, INPUT);

  Serial.begin(115200);
  bt.begin(BT_BAUD);

  Serial.println(F("BT_CAR_READY (Commands: w, s, a, d, x)"));
  bt.println(F("READY"));
}

void loop() {
  if (USE_DEADMAN_STOP && moving && (millis() - lastDriveMs >= DEADMAN_MS)) {
    stopMotors();
    bt.println(F("X"));
    Serial.println(F("CMD: X (Auto-stop)"));
  }

  // Commands from Bluetooth Serial Monitor (D2/D3)
  while (bt.available() > 0) {
    handleCommand(bt.read());
  }

  // Also allow testing w/s/a/d/x from Arduino IDE USB Serial Monitor
  while (Serial.available() > 0) {
    handleCommand(Serial.read());
  }

  stepProximity();
}
