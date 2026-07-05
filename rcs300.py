#!/usr/bin/env python3
"""Minimal RC-S300 (PaSoRi) driver for the *card reader* side of FelicaRelay.

nfcpy does not support the RC-S300 because it speaks a CCID / APDU based
protocol instead of the ``port100`` protocol used by the RC-S380.  This module
drives the RC-S300 directly over libusb (python-libusb1 -- the very same
``usb1`` dependency FelicaRelay already uses) and exposes just enough of the
nfcpy ``ContactlessFrontend`` / ``Tag`` surface for the relay's card side:

    polling(system_code, request_code) -> (idm, pmm, sys)
    request_system_code()              -> [int, ...]
    exchange(frame, timeout)           -> response frame
    close()

``frame`` and the returned response are raw, length-prefixed FeliCa frames,
exactly like ``nfc.clf.ContactlessFrontend.exchange`` uses on a tt3 target, so
the RC-S300 can be dropped straight into the existing relay loop.

Only the reader/writer (card) side can be an RC-S300; the emulator side must
stay an RC-S380 because the RC-S300 cannot do card emulation.

Windows note: like the RC-S380, the RC-S300 must be bound to the WinUSB driver
with Zadig for libusb to open it.

Protocol references (reverse engineered, no official public spec):
  https://sakura-system.com/?p=3023  (RC-S300 operating commands)
  https://sakura-system.com/?p=3120  (FeliCa access via CommunicateThruEx)
"""
import struct
import time

import usb1 as libusb

try:
    # Reuse nfcpy's TimeoutError so the relay's ``except TimeoutError`` handles
    # a non-responding card identically for both RC-S380 and RC-S300.
    from nfc.clf import TimeoutError as NfcTimeoutError
except Exception:  # pragma: no cover - nfcpy should always be available
    class NfcTimeoutError(Exception):
        pass


SONY_VID = 0x054c
RC_S300_PIDS = (0x0dc8, 0x0dc9)  # RC-S300/S, RC-S300/P

# RC-S300 operating command sub-codes (StartTransparentSession et al.)
_OP_START_SESSION = 0x81
_OP_END_SESSION = 0x82
_OP_RF_OFF = 0x83
_OP_RF_ON = 0x84


class RCS300Error(IOError):
    """RC-S300 responded with an unexpected / error status."""


def _ber_length(buf, i):
    """Decode a BER length starting at ``buf[i]``. Return (length, next_index)."""
    b = buf[i]
    if b < 0x80:
        return b, i + 1
    n = b & 0x7f
    return int.from_bytes(buf[i + 1:i + 1 + n], 'big'), i + 1 + n


class RCS300:
    def __init__(self, context=None):
        self._own_context = context is None
        self.context = context if context is not None else libusb.USBContext()
        if self._own_context:
            try:
                self.context.open()
            except Exception:
                pass  # already open / lazily initialised

        self.handle = None
        self.seq = 0
        self.product_id = None
        self._idm = b''

        handle = None
        for pid in RC_S300_PIDS:
            handle = self.context.openByVendorIDAndProductID(
                SONY_VID, pid, skip_on_error=True)
            if handle is not None:
                self.product_id = pid
                break
        if handle is None:
            raise RCS300Error(
                'RC-S300 not found (VID 054c, PID 0dc8/0dc9). Is it connected '
                'and bound to the WinUSB driver with Zadig?')
        self.handle = handle

        device = handle.getDevice()
        # The RC-S300 is a composite device: interface 0 is the CCID / smart
        # card class (0x0B, owned by the OS driver) and interface 1 is a
        # vendor-specific interface (0xFF) that carries the raw command
        # protocol used here. Prefer the vendor interface, like the WebUSB
        # implementations do -- the CCID interface cannot be claimed.
        self.interface = self.ep_out = self.ep_in = None
        candidates = []  # (is_vendor, iface_no, ep_out, ep_in)
        for setting in device.iterSettings():
            outs, ins = [], []
            for ep in setting.iterEndpoints():
                if (ep.getAttributes() & 0x03) != 0x02:  # bulk endpoints only
                    continue
                (ins if ep.getAddress() & 0x80 else outs).append(ep.getAddress())
            if outs and ins:
                candidates.append((setting.getClass() == 0xff,
                                   setting.getNumber(), outs[0], ins[0]))
        if not candidates:
            raise RCS300Error('RC-S300 bulk endpoints not found')
        # vendor-specific interfaces first
        candidates.sort(key=lambda c: not c[0])
        _, self.interface, self.ep_out, self.ep_in = candidates[0]

        try:
            self.handle.setAutoDetachKernelDriver(True)
        except Exception:
            pass  # unsupported on Windows; not needed there
        try:
            self.handle.claimInterface(self.interface)
        except libusb.USBErrorAccess:
            raise RCS300Error(
                'Cannot claim the RC-S300 interface (LIBUSB_ERROR_ACCESS). The '
                'RC-S300 is still bound to its default driver. Replace it with '
                'WinUSB using Zadig (SONY RC-S300 / PaSoRi, VID 054C PID '
                '0DC8/0DC9 -- NOT the RC-S380).')

        self._init_device()

    # -- low level CCID framing --------------------------------------------
    def _xfr(self, payload, timeout_ms=1000):
        """Send one CCID XfrBlock (0x6b) and read the whole response body."""
        self.seq = (self.seq + 1) & 0xff
        header = struct.pack('<BIBB', 0x6b, len(payload), 0x00, self.seq)
        header += b'\x00\x00\x00'  # reserved
        self.handle.bulkWrite(self.ep_out, header + bytes(payload), timeout_ms)

        data = bytes(self.handle.bulkRead(self.ep_in, 0x10000, timeout_ms))
        if len(data) < 10:
            raise RCS300Error('short RC-S300 response: %s' % data.hex())
        declared = struct.unpack('<I', data[1:5])[0]  # response header length
        body = data[10:]
        while len(body) < declared:  # long responses may span transfers
            body += bytes(self.handle.bulkRead(self.ep_in, 0x10000, timeout_ms))
        return body[:declared]

    def _apdu(self, apdu, timeout_ms=1000):
        """Send an APDU, verify the trailing SW is 9000, return the data part."""
        resp = self._xfr(apdu, timeout_ms)
        if len(resp) < 2 or resp[-2:] != b'\x90\x00':
            raise RCS300Error('RC-S300 APDU failed: %s' % resp.hex())
        return resp[:-2]

    def _op(self, sub_code):
        """Run an RC-S300 operating command (FF 50 00 00 02 <code> 00 00)."""
        return self._apdu(bytes([0xff, 0x50, 0x00, 0x00, 0x02, sub_code, 0x00, 0x00]))

    def _init_device(self):
        try:
            self._op(_OP_END_SESSION)  # clear any stale session
        except RCS300Error:
            pass
        self._op(_OP_START_SESSION)
        self._op(_OP_RF_OFF)
        self._op(_OP_RF_ON)
        time.sleep(0.1)  # let the RF field power up the card before polling

    def poll(self, system_code=0xffff, request_code=1, timeout=1.0, interval=0.05):
        """Poll repeatedly until a card answers or ``timeout`` seconds elapse."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.polling(
                    system_code=system_code, request_code=request_code)
            except (RCS300Error, NfcTimeoutError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(interval)

    # -- FeliCa exchange ----------------------------------------------------
    def _communicate_thru(self, frame, timeout):
        """Send a raw FeliCa frame via CommunicateThruEx, return the response
        frame. Raises NfcTimeoutError when the card does not answer."""
        to_us = int(max(timeout, 0.0) * 1_000_000)
        to_us = min(max(to_us, 1000), 0xffffffff)

        # FeliCa request header + command:
        #   5F 46 04 <timeout us, 4B LE>  95 82 <frame len, 2B BE> <felica frame>
        req = (b'\x5f\x46\x04' + struct.pack('<I', to_us)
               + b'\x95\x82' + struct.pack('>H', len(frame)) + bytes(frame))
        # CommunicateThruEx: FF 50 00 01 00 <req len, 2B BE> <req> 00 00 00
        apdu = (b'\xff\x50\x00\x01\x00' + struct.pack('>H', len(req)) + req
                + b'\x00\x00\x00')

        try:
            resp = self._apdu(apdu, timeout_ms=max(1000, to_us // 1000 + 500))
        except RCS300Error:
            # No/failed RF transaction: surface as a timeout like nfcpy does.
            raise NfcTimeoutError('RC-S300 CommunicateThruEx: no response')
        return self._extract_response_frame(resp)

    @staticmethod
    def _extract_response_frame(resp):
        """Pull the received FeliCa frame out of the 0x97 data object."""
        n = len(resp)
        i = 0
        while i < n:
            if resp[i] == 0x97 and i + 1 < n:
                length, j = _ber_length(resp, i + 1)
                value = resp[j:j + length]
                # A valid FeliCa frame's LEN byte equals its own length.
                if length and len(value) == length and value[0] == length:
                    return value
            i += 1
        raise NfcTimeoutError('RC-S300: no FeliCa response frame in reply')

    def exchange(self, frame, timeout):
        """Drop-in for clf.exchange on a tt3 target."""
        return self._communicate_thru(frame, timeout)

    # -- higher level helpers ----------------------------------------------
    def polling(self, system_code=0xffff, request_code=1):
        sc = system_code & 0xffff
        cmd = bytes([0x00, (sc >> 8) & 0xff, sc & 0xff, request_code & 0xff, 0x00])
        frame = bytes([len(cmd) + 1]) + cmd  # prepend FeliCa LEN byte
        resp = self._communicate_thru(frame, 0.5)
        # resp = LEN 01 IDm(8) PMm(8) [RequestData(2)]
        if len(resp) < 18 or resp[1] != 0x01:
            raise RCS300Error('unexpected polling response: %s' % resp.hex())
        idm = resp[2:10]
        pmm = resp[10:18]
        sys = resp[18:20] if len(resp) >= 20 else sc.to_bytes(2, 'big')
        self._idm = idm
        return idm, pmm, sys

    @property
    def idm(self):
        return self._idm

    def request_system_code(self):
        if not self._idm:
            return []
        cmd = bytes([0x0c]) + self._idm  # Request System Code
        frame = bytes([len(cmd) + 1]) + cmd
        try:
            resp = self._communicate_thru(frame, 0.5)
        except NfcTimeoutError:
            return []
        # resp = LEN 0D IDm(8) num(1) SystemCode(2)*num
        if len(resp) < 11 or resp[1] != 0x0d:
            return []
        num = resp[10]
        out, p = [], 11
        for _ in range(num):
            if p + 2 > len(resp):
                break
            out.append(int.from_bytes(resp[p:p + 2], 'big'))
            p += 2
        return out

    def sense(self, system_code=0xffff):
        """Return truthy when a card is present, None otherwise (nfcpy-like)."""
        try:
            self.polling(system_code=system_code, request_code=1)
            return True
        except (RCS300Error, NfcTimeoutError):
            return None

    def close(self):
        if self.handle is not None:
            for op in (_OP_RF_OFF, _OP_END_SESSION):
                try:
                    self._op(op)
                except Exception:
                    pass
            try:
                self.handle.releaseInterface(self.interface)
            except Exception:
                pass
            try:
                self.handle.close()
            except Exception:
                pass
            self.handle = None
        if self._own_context:
            try:
                self.context.close()
            except Exception:
                pass
