#!/usr/bin/env python3
"""Hcalory BLE heater control library supporting W1 and HBH-3/HBH1S models.

W1 protocol from: https://github.com/evanfoster/hcalory-control
HBH-3/HBH1S protocol from: https://github.com/tottorollo/ESP32-Hcalory-HBH1S-bluetooth

HBH-3 / HBH1S UUIDs:
  Service:        0000bd39-0000-1000-8000-00805f9b34fb
  Write char:     0000bdf7-0000-1000-8000-00805f9b34fb
  Notify char:    0000bdf8-0000-1000-8000-00805f9b34fb
"""
import argparse
import asyncio
import dataclasses
import enum
import json
import logging
from typing import Any

import bleak
import bleak_retry_connector
from bleak import BleakError

logger = logging.getLogger(__name__)


class ListableEnum(enum.Enum):
    @classmethod
    def list(cls) -> list[str]:
        return list(cls.__members__.keys())


class Command(bytes, ListableEnum):
    stop_heat = bytes.fromhex(
        "0210001d0019000400520300000200010001"
        "000e040000090000000000000000010e"
    )
    start_heat = bytes.fromhex(
        "0210001d0019000400520300000200010001"
        "000e040000090000000000000000020f"
    )
    fan_only = bytes.fromhex(
        "0210001d0019000400520300000200010001"
        "000e0400000900000000000000000815"
    )
    pump_data = bytes.fromhex(
        "021000190015000400520300000200010001"
        "000a0a0000050d35001505006b"
    )


class W1Command(bytes, ListableEnum):
    # W1 command bytes from original hcalory-control
    command_header = bytes.fromhex("000200010001000e040000090000000000000000")
    stop_heat = command_header + bytes.fromhex("010e")
    start_heat = command_header + bytes.fromhex("020f")
    up = command_header + bytes.fromhex("0310")
    down = command_header + bytes.fromhex("0411")
    gear = command_header + bytes.fromhex("0714")
    thermostat = command_header + bytes.fromhex("0613")
    pump_data = command_header + bytes.fromhex("000d")


class HeaterState(int, ListableEnum):
    off = 0
    cooldown = 65
    cooldown_starting = 67
    cooldown_received = 69
    ignition_received = 128
    ignition_starting = 129
    igniting = 131
    running = 133
    heating = 135
    error = 255
    # HBH-3/HBH1S states exposed for parity (numeric aliases for W1 states)
    hbh3_off = 0
    hbh3_heating = 2
    hbh3_fan_only = 3

    @classmethod
    def _missing_(cls, value: Any) -> "HeaterState":
        """Return an anonymous state for unknown numeric values instead of failing."""
        if isinstance(value, int):
            member = int.__new__(cls, value)
            member._name_ = f"unknown_{value}"
            member._value_ = value
            return member
        return None

    @property
    def display_name(self) -> str:
        return self.name.replace("hbh3_", "").replace("_", " ").title()


class HeaterMode(int, ListableEnum):
    """Mode values returned by the heater."""

    off = 0
    thermostat = 1
    gear = 2
    ignition_failed = 8
    # HBH-3/HBH1S fan-only mode
    hbh3_fan_only = 3

    @classmethod
    def _missing_(cls, value: Any) -> "HeaterMode":
        """Return an anonymous mode for unknown numeric values."""
        if isinstance(value, int):
            member = int.__new__(cls, value)
            member._name_ = f"unknown_{value}"
            member._value_ = value
            return member
        return None

    @property
    def display_name(self) -> str:
        return self.name.replace("hbh3_", "").replace("_", " ").title()


@dataclasses.dataclass
class HeaterResponse:
    # Common fields
    heater_state: HeaterState
    heater_mode: int
    heater_setting: int
    voltage: float
    body_temperature: float
    ambient_temperature: float
    fan_speed: int
    raw: str
    model: str

    def asdict(self) -> dict[str, Any]:
        state = self.heater_state
        mode = self.heater_mode
        return {
            "heater_state": getattr(state, "display_name", state.name if isinstance(state, enum.Enum) else state),
            "heater_mode": getattr(mode, "display_name", mode.name if isinstance(mode, enum.Enum) else mode),
            "heater_setting": self.heater_setting,
            "voltage": self.voltage,
            "body_temperature": self.body_temperature,
            "ambient_temperature": self.ambient_temperature,
            "fan_speed": self.fan_speed,
            "raw": self.raw,
            "model": self.model,
            "running": self.running,
            "cooldown": self.cooldown,
            "preheating": self.preheating,
        }

    @property
    def cooldown(self) -> bool:
        match self.heater_state:
            case (
                HeaterState.cooldown_received
                | HeaterState.cooldown_starting
                | HeaterState.cooldown
            ):
                return True
        return False

    @property
    def preheating(self) -> bool:
        match self.heater_state:
            case (
                HeaterState.ignition_received
                | HeaterState.ignition_starting
                | HeaterState.igniting
                | HeaterState.heating
                | HeaterState.hbh3_heating
            ):
                return True
        return False

    @property
    def running(self) -> bool:
        match self.heater_state:
            case (
                HeaterState.off
                | HeaterState.cooldown
                | HeaterState.cooldown_received
                | HeaterState.cooldown_starting
                | HeaterState.error
                | HeaterState.hbh3_off
            ):
                return False
            case (
                HeaterState.ignition_received
                | HeaterState.ignition_starting
                | HeaterState.igniting
                | HeaterState.running
                | HeaterState.heating
                | HeaterState.hbh3_heating
                | HeaterState.hbh3_fan_only
            ):
                return True
        return False


class HCaloryHeater:
    # W1 UUIDs
    w1_write_characteristic_id = "0000fff2-0000-1000-8000-00805f9b34fb"
    w1_read_characteristic_id = "0000fff1-0000-1000-8000-00805f9b34fb"
    # HBH-3/HBH1S UUIDs
    hbh3_write_characteristic_id = "0000bdf7-0000-1000-8000-00805f9b34fb"
    hbh3_read_characteristic_id = "0000bdf8-0000-1000-8000-00805f9b34fb"

    def __init__(
        self,
        device: bleak.BLEDevice,
        bluetooth_timeout: float = 30.0,
        max_bluetooth_retry_attempts: int = 20,
        model: str | None = None,
    ):
        self.device: bleak.BLEDevice = device
        self.bluetooth_timeout: float = bluetooth_timeout
        self.max_bluetooth_retry_attempts = max_bluetooth_retry_attempts
        self._data_pump_queue: asyncio.Queue[bytearray] = asyncio.Queue()
        self.heater_response: HeaterResponse | None = None
        self.bleak_client: bleak.BleakClient | None = None
        self._intentional_disconnect: bool = False
        self._reconnect_event: asyncio.Event = asyncio.Event()
        self._reconnect_event.clear()
        self._connect_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._sequence: int = 21
        self.model: str = model or "auto"
        self._detected_model: str | None = None

    @property
    def write_characteristic_id(self) -> str:
        if self._detected_model == "w1":
            return self.w1_write_characteristic_id
        # Auto or HBH-3 use HBH-3 characteristic.
        return self.hbh3_write_characteristic_id

    @property
    def read_characteristic_id(self) -> str:
        if self._detected_model == "w1":
            return self.w1_read_characteristic_id
        return self.hbh3_read_characteristic_id

    @property
    def is_connected(self) -> bool:
        if self.bleak_client is None:
            return False
        return self.bleak_client.is_connected

    async def start_heat(self):
        await self.send_command(Command.start_heat)

    async def stop_heat(self):
        await self.send_command(Command.stop_heat)

    async def fan_only_mode(self):
        await self.send_command(Command.fan_only)

    async def change_setting_up(self):
        if self._detected_model == "w1":
            await self._send_w1_command(W1Command.up)
        else:
            raise NotImplementedError("change_setting_up not supported on HBH-3")

    async def change_setting_down(self):
        if self._detected_model == "w1":
            await self._send_w1_command(W1Command.down)
        else:
            raise NotImplementedError("change_setting_down not supported on HBH-3")

    async def set_thermostat_mode(self):
        if self._detected_model == "w1":
            await self._send_w1_command(W1Command.thermostat)
        else:
            raise NotImplementedError("set_thermostat_mode not supported on HBH-3")

    async def set_gear_mode(self):
        if self._detected_model == "w1":
            await self._send_w1_command(W1Command.gear)
        else:
            raise NotImplementedError("set_gear_mode not supported on HBH-3")

    async def set_power_level(self, level: int) -> None:
        """Set HBH-3 power level 1-10. Not available on W1."""
        if self._detected_model != "hbh3":
            raise NotImplementedError("set_power_level is only supported on HBH-3")
        if not 1 <= level <= 10:
            raise ValueError("Power level must be 1-10")
        await self._ensure_connection(f"Setting power level {level}")
        assert self.bleak_client is not None
        crc = (level + 0x08) & 0xFF
        payload = (
            bytes.fromhex("021000150011000400520300000200010001000607000001")
            + bytes([level, crc])
        )
        await self.bleak_client.write_gatt_char(
            self.write_characteristic_id, payload, response=False
        )

    def _next_sequence(self) -> int:
        self._sequence += 3
        if self._sequence > 250:
            self._sequence = 21
        return self._sequence

    async def _ensure_connection(self, connection_reason: str = "") -> None:
        if connection_reason:
            connection_reason = f" Reason: {connection_reason}"
        if self._connect_lock.locked():
            logger.debug(
                "Connection to heater %s already ongoing. You'll have to wait!%s",
                self.device.address,
                connection_reason,
            )
        if self.bleak_client is not None and self.bleak_client.is_connected:
            logger.debug(
                "Already connected to %s, connection is ensured.%s",
                self.device.address,
                connection_reason,
            )
            return
        async with self._connect_lock:
            if self.bleak_client is not None and self.bleak_client.is_connected:
                logger.debug(
                    "(Locked) Already connected to %s, connection is ensured.%s",
                    self.device.address,
                    connection_reason,
                )
                return
            try:
                client = await bleak_retry_connector.establish_connection(
                    bleak.BleakClient,
                    self.device,
                    self.device.address,
                    self.handle_disconnect,
                    use_services_cache=True,
                    max_attempts=self.max_bluetooth_retry_attempts,
                    timeout=self.bluetooth_timeout,
                )
                self._intentional_disconnect = False
                self._reconnect_event.set()
                self.bleak_client = client
            except (asyncio.TimeoutError, BleakError):
                logger.exception(
                    "(Locked) Failed to connect to heater %s. This will be retried.%s",
                    self.device.address,
                    connection_reason,
                )
                raise

            # Start notifications
            await self.bleak_client.start_notify(
                self.read_characteristic_id, self.data_pump_handler
            )

            # If model not locked, try HBH-3 handshake first (auto-detect).
            # Once we receive a status response, _parse_response will lock the model.
            if self.model in ("auto", "hbh3"):
                await self._hbh3_handshake()

    async def _hbh3_handshake(self) -> None:
        assert self.bleak_client is not None
        logger.debug("Performing HBH-3 handshake for %s", self.device.address)
        await self._write_raw(bytes.fromhex("0100"))
        await asyncio.sleep(0.5)
        await self._write_raw(
            bytes.fromhex("000200010001000a0c000005010000000012")
        )
        await asyncio.sleep(0.5)
        await self._write_raw(
            bytes.fromhex(
                "0210001d0019000400520300000200010001"
                "000e0400000900000000000000000d"
            )
        )
        await asyncio.sleep(0.3)
        await self._write_raw(
            bytes.fromhex(
                "021000160012000400520300000200010001"
                "00070c00000201000f"
            )
        )
        await asyncio.sleep(0.3)

    async def _write_raw(self, data: bytes) -> None:
        assert self.bleak_client is not None
        await self.bleak_client.write_gatt_char(
            self.write_characteristic_id, data, response=False
        )

    async def _send_w1_command(self, command: W1Command) -> None:
        await self.send_command(Command(command))

    async def get_data(self) -> HeaterResponse:
        if self.model == "w1":
            # Lock to W1 immediately if the user/config says so.
            self._detected_model = "w1"
        await self.send_command(Command.pump_data)
        response = await self._wait_for_status_response()
        self.heater_response = self._parse_response(response)
        assert self.heater_response is not None
        return self.heater_response

    async def _wait_for_status_response(self) -> bytearray:
        """Drain the queue until a usable status packet arrives."""
        for _ in range(20):
            data = await asyncio.wait_for(
                self._data_pump_queue.get(), timeout=10.0
            )
            logger.debug("Queue item (%d bytes): %s", len(data), data.hex())
            # HBH-3 status is 43 bytes, W1 status is at least 32 bytes.
            if len(data) >= 32:
                return data
            # Smaller packets are handshake acks; keep waiting.
        raise asyncio.TimeoutError("No status response received")

    def _parse_response(self, data: bytearray) -> HeaterResponse:
        raw = data.hex()
        logger.debug("Parsing response (%d bytes): %s", len(data), raw)

        if self.model == "hbh3" or (
            self.model == "auto" and len(data) >= 43 and data[:2] == bytes.fromhex("0001")
        ):
            return self._parse_hbh3_response(data)

        if self.model == "w1" or (
            self.model == "auto" and len(data) >= 20
        ):
            return self._parse_w1_response(data)

        raise ValueError(f"Unrecognized response ({len(data)} bytes): {raw}")

    def _parse_hbh3_response(self, data: bytearray) -> HeaterResponse:
        """Parse a 43-byte HBH-3/HBH1S status packet."""
        self._detected_model = "hbh3"
        raw = data.hex()
        # The integration currently expects temperatures in Fahrenheit.
        body_c = int.from_bytes(data[14:16], "big") / 10.0
        ambient_c = int.from_bytes(data[28:30], "little") / 10.0
        body_f = body_c * 9 / 5 + 32
        ambient_f = ambient_c * 9 / 5 + 32
        state_value = data[23]
        state = HeaterState(state_value)
        mode_value = state_value
        mode = HeaterMode(mode_value) if mode_value in (0, 1, 2, 3, 8) else HeaterMode.off
        return HeaterResponse(
            heater_state=state,
            heater_mode=mode,
            heater_setting=data[24] if len(data) > 24 else 0,
            voltage=data[25] / 10.0,
            body_temperature=round(body_f, 1),
            ambient_temperature=round(ambient_f, 1),
            fan_speed=data[22] if len(data) > 22 else 0,
            raw=raw[:86],
            model="hbh3",
        )

    def _parse_w1_response(self, data: bytearray) -> HeaterResponse:
        """Parse the legacy W1 response format."""
        self._detected_model = "w1"
        raw = data.hex()
        try:
            from datastruct import DataStruct, fields

            @dataclasses.dataclass
            class W1HeaterResponse(DataStruct):
                _header: bytes = fields.field("20s")
                heater_state: HeaterState = fields.field("B")
                heater_mode: HeaterMode = fields.field("B")
                heater_setting: int = fields.field("B")
                _mystery: int = fields.field("B")
                _1: ... = fields.padding(1)
                _voltage: int = fields.field("B")
                _2: ... = fields.padding(1)
                _body_temperature: bytes = fields.field("2s")
                _3: ... = fields.padding(1)
                _ambient_temperature: bytes = fields.field("2s")
                _end_junk: bytes = fields.field("7s")

                @property
                def voltage(self) -> float:
                    return self._voltage / 10

                @property
                def body_temperature(self) -> float:
                    return int.from_bytes(self._body_temperature, "big") / 10

                @property
                def ambient_temperature(self) -> float:
                    return int.from_bytes(self._ambient_temperature, "big") / 10

            parsed = W1HeaterResponse.unpack(data)
            return HeaterResponse(
                heater_state=parsed.heater_state,
                heater_mode=parsed.heater_mode,
                heater_setting=parsed.heater_setting,
                voltage=parsed.voltage,
                body_temperature=parsed.body_temperature,
                ambient_temperature=parsed.ambient_temperature,
                fan_speed=0,
                raw=raw,
                model="w1",
            )
        except Exception as exc:
            logger.warning("W1 parse failed: %s", exc)
            raise ValueError(f"Failed to parse W1 response ({len(data)} bytes): {raw}") from exc

    async def disconnect(self) -> None:
        self._intentional_disconnect = True
        assert self.bleak_client is not None
        await self.bleak_client.disconnect()

    async def send_command(self, command: Command):
        logger.debug(
            "Sending %s to heater %s",
            command.name,
            self.device.address,
        )
        async with self._command_lock:
            await self._ensure_connection(f"Sending command {command.name}")
            assert self.bleak_client is not None
            # Use an HBH-3 status poll for pump_data on HBH-3/auto paths;
            # W1 poll only once the model has locked to W1.
            if self.model in ("auto", "hbh3") and self._detected_model != "w1" and command == Command.pump_data:
                seq = self._next_sequence()
                crc = (0x56 + seq) & 0xFF
                payload = (
                    bytes.fromhex("021000190015000400520300000200010001000a0a0000050d")
                    + bytes([seq, 0x05, 0x00, crc])
                )
            else:
                payload = bytes(command)
            await self.bleak_client.write_gatt_char(
                self.write_characteristic_id, payload, response=False
            )
            logger.debug(
                "Sent %s to heater %s",
                command.name,
                self.device.address,
            )

    async def data_pump_handler(
        self, _: bleak.BleakGATTCharacteristic, data: bytearray
    ) -> None:
        await self._data_pump_queue.put(data)

    async def wait_for_reconnect(self, timeout: float = 30.0) -> None:
        async with asyncio.timeout(timeout):
            await self._reconnect_event.wait()

    def handle_disconnect(self, _: bleak.BleakClient) -> None:
        self._reconnect_event.clear()
        if not self._intentional_disconnect:
            logger.warning(
                "Encountered unintentional disconnect from %s.", self.device.address
            )
        else:
            logger.debug(
                "Encountered intentional disconnect from %s", self.device.address
            )


async def run_command(command: Command, address: str) -> None:
    device = await bleak.BleakScanner.find_device_by_address(address, timeout=30.0)
    assert device is not None
    heater = HCaloryHeater(device)
    pre_command_data = await heater.get_data()
    if command == Command.pump_data:
        print(json.dumps(pre_command_data.asdict(), sort_keys=True, indent=4))
        return
    await heater.send_command(command)
    await asyncio.sleep(1)
    post_command_data = await heater.get_data()
    print(
        f"Before command:\n{json.dumps(pre_command_data.asdict(), sort_keys=True, indent=4)}"
    )
    print(
        f"After command:\n{json.dumps(post_command_data.asdict(), sort_keys=True, indent=4)}"
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", type=str, choices=Command.list())
    parser.add_argument(
        "--address", type=str, help="Bluetooth MAC address of heater", required=True
    )
    args = parser.parse_args()
    command = Command[args.command]
    address: str = args.address
    asyncio.run(run_command(command, address))


if __name__ == "__main__":
    main()
