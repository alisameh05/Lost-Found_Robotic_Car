#include <Arduino.h>
#include <SoftwareSerial.h>

// Motor driver pins matching Arduino_IDE_Code/Arduino_Bluetooth_Car.ino
constexpr uint8_t PIN_IN1 = 11;
constexpr uint8_t PIN_IN2 = 10;
constexpr uint8_t PIN_IN3 = 9;
constexpr uint8_t PIN_IN4 = 8;
constexpr uint8_t PIN_ENA = 5;
constexpr uint8_t PIN_ENB = 6;

// HC-05 BLE UART pins: HC-05 TX -> Uno D2 (RX), HC-05 RX -> Uno D3 (TX)
constexpr uint8_t PIN_BT_RX = 2;
constexpr uint8_t PIN_BT_TX = 3;
constexpr unsigned long BT_BAUD = 9600UL;

// HC-SR04 ultrasonic advisory pins matching firmware/UNO_PROXIMITY.md
constexpr uint8_t PIN_TRIG = 12;
constexpr uint8_t PIN_ECHO = 13;
constexpr unsigned long PROX_INTERVAL_MS = 250UL;
// Only rejects spikes inside the 10 us trigger window; genuine HC-SR04 echo edges come later.
constexpr unsigned long ECHO_MIN_RISE_DELAY_US = 20UL;
constexpr unsigned long ECHO_RISE_TIMEOUT_US = 2000UL;
constexpr unsigned long ECHO_MIN_PULSE_US = 60UL;
constexpr unsigned long ECHO_FALL_TIMEOUT_US = 25000UL;
constexpr unsigned long PROX_MAX_MM = 6000UL;

constexpr uint8_t MOTOR_SPEED = 200;
constexpr unsigned long DEADMAN_MS = 600UL;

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

void stepProximity() {
  switch (proxState) {
    case PROX_IDLE: {
      if (bt.available() == 0 && (millis() - lastProxMs >= PROX_INTERVAL_MS)) {
        lastProxMs = millis();

        // A connected HC-SR04 holds Echo LOW between pings. Echo stays a plain INPUT (as in
        // firmware/uno/proximity.cpp); if it is stuck HIGH, report an error and skip this trigger.
        // An unplugged sensor never produces a valid echo and fails closed via the rise/fall timeouts.
        if (digitalRead(PIN_ECHO) != LOW) {
          bt.print(F("\nD:ERR\n"));
          break;
        }

        digitalWrite(PIN_TRIG, LOW);
        delayMicroseconds(2);
        digitalWrite(PIN_TRIG, HIGH);
        delayMicroseconds(10);
        digitalWrite(PIN_TRIG, LOW);
        proxStateUs = micros();
        proxState = PROX_WAIT_RISE;
      }
      break;
    }
    case PROX_WAIT_RISE: {
      if (digitalRead(PIN_ECHO) == HIGH) {
        const unsigned long nowUs = micros();
        if (nowUs - proxStateUs < ECHO_MIN_RISE_DELAY_US) {
          // Reject crosstalk or contact-bounce spikes before the 8-cycle 40 kHz burst finishes.
          proxState = PROX_IDLE;
          bt.print(F("\nD:ERR\n"));
        } else {
          echoRiseUs = nowUs;
          proxState = PROX_WAIT_FALL;
        }
      } else if (micros() - proxStateUs >= ECHO_RISE_TIMEOUT_US) {
        proxState = PROX_IDLE;
        bt.print(F("\nD:ERR\n"));
      }
      break;
    }
    case PROX_WAIT_FALL: {
      if (digitalRead(PIN_ECHO) == LOW) {
        const unsigned long durationUs = micros() - echoRiseUs;
        proxState = PROX_IDLE;
        const unsigned long mm = (durationUs * 343UL + 1000UL) / 2000UL;
        if (durationUs >= ECHO_MIN_PULSE_US && mm >= 1UL && mm <= PROX_MAX_MM) {
          bt.print(F("\nD:"));
          bt.print(mm);
          bt.print('\n');
        } else {
          bt.print(F("\nD:ERR\n"));
        }
      } else if (micros() - echoRiseUs >= ECHO_FALL_TIMEOUT_US) {
        proxState = PROX_IDLE;
        bt.print(F("\nD:ERR\n"));
      }
      break;
    }
  }
}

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
  Serial.println(F("UNO_SERIAL_TERMINAL_READY"));
}

void loop() {
  if (moving && (millis() - lastDriveMs >= DEADMAN_MS)) {
    stopMotors();
    bt.write('S');
  }

  while (bt.available() > 0) {
    const int raw = bt.read();
    switch (raw) {
      case 'F':
      case 'f':
        applyDirection(LOW, HIGH, HIGH, LOW);
        bt.write('F');
        break;
      case 'B':
      case 'b':
        applyDirection(HIGH, LOW, LOW, HIGH);
        bt.write('B');
        break;
      case 'L':
      case 'l':
        applyDirection(HIGH, LOW, HIGH, LOW);
        bt.write('L');
        break;
      case 'R':
      case 'r':
        applyDirection(LOW, HIGH, LOW, HIGH);
        bt.write('R');
        break;
      case 'S':
      case 's':
        stopMotors();
        bt.write('S');
        break;
      default:
        break;
    }
  }

  stepProximity();
}
