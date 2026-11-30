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

constexpr uint8_t MOTOR_SPEED = 200;
constexpr unsigned long DEADMAN_MS = 600UL;

SoftwareSerial bt(PIN_BT_RX, PIN_BT_TX);

bool moving = false;
unsigned long lastDriveMs = 0;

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

void setup() {
  pinMode(PIN_IN1, OUTPUT);
  pinMode(PIN_IN2, OUTPUT);
  pinMode(PIN_IN3, OUTPUT);
  pinMode(PIN_IN4, OUTPUT);
  pinMode(PIN_ENA, OUTPUT);
  pinMode(PIN_ENB, OUTPUT);
  stopMotors();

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
}
