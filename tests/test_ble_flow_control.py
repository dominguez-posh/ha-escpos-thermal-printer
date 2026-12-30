"""Flow control and the early acknowledgement of a Crafts&Co 4777 (firmware V3.1.10)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from bleak.uuids import normalize_uuid_str
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.escpos_printer.capabilities.ble_profiles import get_ble_profiles
from custom_components.escpos_printer.printer import ble_transport
from custom_components.escpos_printer.printer.ble_transport import BlePrinterLink

_CREDITS = 5
_STOP = b"\x10\xff\xf1\x45"


class _Printer:
    """Takes five packets at a time and loses data when it is sent more."""

    def __init__(self, *, early_ack: bool, credit_uuid: str = "ff03") -> None:
        self.early_ack = early_ack
        self.pending = self.most_pending = 0
        self.raster = bytearray()
        self.raster_size = 0
        self.stops = 0
        self.status_after_print = b"\x00"
        self.reply = self.credit = lambda *_: None
        self.write_char = SimpleNamespace(
            uuid=normalize_uuid_str("ff02"),
            properties=["write-without-response"],
            max_write_without_response_size=244,
        )
        credit = SimpleNamespace(uuid=normalize_uuid_str(credit_uuid), properties=["notify"])
        chars = {char.uuid: char for char in (self.write_char, credit)}
        self.services = [SimpleNamespace(get_characteristic=chars.get)]

    async def start_notify(self, _char, callback) -> None:
        self.credit = callback
        callback(None, bytearray([1, _CREDITS]))

    def _take_packet(self) -> None:
        self.pending -= 1
        self.credit(None, bytearray(b"\x01\x01"))

    async def write_gatt_char(self, _char, payload, *, response) -> None:
        loop = asyncio.get_running_loop()
        self.pending += 1
        self.most_pending = max(self.most_pending, self.pending)
        loop.call_later(0.001, self._take_packet)
        status = self.status_after_print if self.stops else b"\x00"
        answer = {b"\x10\xff\x40": status, b"\x10\xff\x20\xf0": b"D1_LJ20C_KS"}.get(payload)
        if payload.startswith(b"\x1dv0"):
            self.raster_size = 8 + 48 * int.from_bytes(payload[6:8], "little")
        if len(self.raster) < self.raster_size:
            self.raster += payload
            if len(self.raster) == self.raster_size and self.early_ack:
                answer = b"OK"
        elif payload == _STOP:
            self.stops += 1
            if not self.early_ack:
                answer = b"OK"
        if answer is not None:
            loop.call_soon(self.reply, None, bytearray(answer))


@pytest.mark.parametrize("rows", [40, 318])
@pytest.mark.parametrize("early_ack", [True, False])
async def test_4777_print_follows_credits_and_is_confirmed(rows, early_ack):
    printer = _Printer(early_ack=early_ack)
    link = BlePrinterLink(printer, printer.write_char, "CRAFTS&CO|4777_BLE")
    printer.reply = link.received
    raster = b"\x1dv0\x00" + (48).to_bytes(2, "little") + rows.to_bytes(2, "little")
    raster += bytes(range(48)) * rows
    with patch.object(ble_transport, "_PRINT_TIMEOUT", 1):
        await link.enable_flow_control()
        await link.print_job(get_ble_profiles()["craftsco_4777"], raster, 80, None)
    assert bytes(printer.raster) == raster
    assert printer.stops == 1
    assert printer.most_pending <= _CREDITS


async def test_paper_running_out_during_the_print_fails_it():
    printer = _Printer(early_ack=True)
    printer.status_after_print = b"\x04"
    link = BlePrinterLink(printer, printer.write_char, "CRAFTS&CO|4777_BLE")
    printer.reply = link.received
    raster = b"\x1dv0\x00\x30\x00\x28\x00" + bytes(48 * 40)
    await link.enable_flow_control()
    with pytest.raises(HomeAssistantError):
        await link.print_job(get_ble_profiles()["craftsco_4777"], raster, 80, None)


async def test_printer_that_stops_granting_credits_fails_the_print():
    printer = _Printer(early_ack=True)
    link = BlePrinterLink(printer, printer.write_char)
    await link.enable_flow_control()
    printer.credit = lambda *_: None
    with patch.object(ble_transport, "_CREDIT_TIMEOUT", 0.05), pytest.raises(TimeoutError):
        await link.write(bytes(180 * (_CREDITS + 1)))


async def test_printer_without_credits_is_paced_by_time():
    printer = _Printer(early_ack=True, credit_uuid="ff04")
    link = BlePrinterLink(printer, printer.write_char)
    await link.enable_flow_control()
    with patch.object(ble_transport.asyncio, "sleep") as sleep:
        await link.write(bytes(600))
    assert sleep.await_count == 3
