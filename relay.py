#!/usr/bin/env python3
from time import sleep
import nfc
from nfc.clf import RemoteTarget, LocalTarget, TimeoutError, BrokenLinkError
import argparse
import usb1 as libusb
import json
from time import time
fromhex = bytearray.fromhex

parser = argparse.ArgumentParser(
    description='Relay felica exchange.', epilog='v2.3',
    formatter_class=argparse.RawTextHelpFormatter)


parser.add_argument('-l', '--log', action='store_true',
                    help='show nfc.clf log (debug)')
parser.add_argument('-s', '--system-code',
                    help='polling system code (default: FFFF)', default='FFFF')
parser.add_argument('-t', '--timeout', type=float, default=1.0,
                    help='exchange timeout [s] (default: 1s)')
parser.add_argument('--timeout-card', type=float,
                    help='card exchange timeout [s]')
parser.add_argument('--timeout-reader', type=float,
                    help='reader exchange timeout [s]')
parser.add_argument('-r', '--replace', nargs=2, metavar=('OLD', 'NEW'),  # action="append", default=list(),
                    help='replace exchange hex')
parser.add_argument('-d', '--replace-decimal', nargs=2, metavar=('OLD', 'NEW'), type=int,
                    help='replace exchange decimal (2byte little endian)')
parser.add_argument('-e', '--replace-text', nargs=2, metavar=('OLD', 'NEW'),
                    help='replace exchange text')
parser.add_argument('-c', '--continue-emulation', action='store_true',
                    help='continue emulation after exchange termination')
parser.add_argument('--device-card',
                    help='card device')
parser.add_argument('--device-reader',
                    help='reader device')
parser.add_argument('--card-rcs300', action='store_true',
                    help='use an RC-S300 (instead of RC-S380) on the card\n'
                         'reader side (emulator side stays RC-S380)')
parser.add_argument('--fast-device-detection', action='store_true',
                    help='an experimental feature')
parser.add_argument('--ignore-polling', action='store_true',
                    help='ignore Polling command')
parser.add_argument('--ignore-write-v2', action='store_true',
                    help='ignore Write v2 command')
parser.add_argument('--block-write-response', action='store_true',
                    help='block Write response')
parser.add_argument('--show-time', action='store_true',
                    help='show command response time\nno compatibility with FelicaReplay')

args = parser.parse_args()


LOG = args.log


if len(args.system_code) != 4:
    print('Illegal System Code')
    exit(-1)

system_code = int(args.system_code, 16)


TIMEOUT = args.timeout
TIMEOUT_R = TIMEOUT_E = TIMEOUT
if args.timeout_card is not None:
    TIMEOUT_R = args.timeout_card
print('TIMEOUT CARD\t', TIMEOUT_R, 's')
if args.timeout_reader is not None:
    TIMEOUT_E = args.timeout_reader
print('TIMEOUT READER\t', TIMEOUT_E, 's')


REPLACE = args.replace
if REPLACE:
    REPLACE = REPLACE[0].lower(), REPLACE[1].lower()

if args.replace_decimal:
    do, dn = args.replace_decimal
    assert 0 <= do < 0x10000 and 0 <= dn < 0x10000
    ro = '%02x%02x' % (do % 0x100, do // 0x100)
    rn = '%02x%02x' % (dn % 0x100, dn // 0x100)
    REPLACE = (ro, rn)

REPLACE_TEXT = None
if args.replace_text:
    to, tn = args.replace_text
    REPLACE_TEXT = (to.encode(), tn.encode())

CONTINUE_EMULATION = args.continue_emulation

DEVICE_CARD = args.device_card
DEVICE_READER = args.device_reader
CARD_RCS300 = args.card_rcs300

if CARD_RCS300:
    from rcs300 import RCS300, RCS300Error
    # Card side is an RC-S300 driven over libusb; only the emulator side needs
    # an explicit nfcpy device.
    if DEVICE_CARD:
        print('--device-card is ignored with --card-rcs300')
elif DEVICE_CARD or DEVICE_READER:
    if not (DEVICE_CARD and DEVICE_READER):
        print('Specific both devices for now')
        exit(-1)

FAST_DEVICE_DETECTION = args.fast_device_detection


IGNORE_POLLING = args.ignore_polling
IGNORE_WRITE_V2 = args.ignore_write_v2

BLOCK_WRITE_RESPONSE = args.block_write_response


SHOW_TIME = args.show_time


def enablelogging():
    import logging
    logging.basicConfig(level=logging.DEBUG)
    logging_level = logging.getLogger().getEffectiveLevel()
    logging.getLogger("nfc.clf").setLevel(logging_level)


def disablelogging():
    import logging
    logging.basicConfig(level=logging.ERROR)
    logging_level = logging.getLogger().getEffectiveLevel()
    logging.getLogger("nfc.clf").setLevel(logging_level)


# Card <-> [ R/W <-> relay <-> Emu ] <-> Reader/Writer
if CARD_RCS300:
    # The card side is the RC-S300 (opened directly in the loop below); here we
    # only need to locate the RC-S380 that acts as the emulator side.
    device_r = None
    if DEVICE_READER:
        device_e = DEVICE_READER
    else:
        print('Scanning Devices...')
        device_e = None
        break_ = False
        for b in range(1, 10):
            for d in range(50):
                device = f'usb:{b:03d}:{d:03d}'
                try:
                    nfc.ContactlessFrontend(device).close()
                    device_e = device
                    break_ = True
                    break
                except OSError:
                    pass
            if break_:
                break
        if device_e is None:
            print('No RC-S380 (emulator) Device')
            exit(-1)
elif DEVICE_CARD or DEVICE_READER:
    device_r, device_e = DEVICE_CARD, DEVICE_READER
else:
    if FAST_DEVICE_DETECTION:
        with libusb.USBContext() as context:
            devices = ['usb:%03x:%03x' % (d.getBusNumber(), d.getDeviceAddress())
                       for d in context.getDeviceList(skip_on_error=True)
                       if d.getVendorID() == 0x054c and d.getProductID() in (0x06c1, 0x06c3)]
    else:
        print('Scanning Devices...')

        devices = []

        break_ = False
        for b in range(1, 10):
            for d in range(50):
                device = f'usb:{b:03d}:{d:03d}'
                try:
                    nfc.ContactlessFrontend(device)
                    devices.append(device)
                    if len(devices) == 2:
                        break_ = True
                        break
                except OSError:
                    pass
            if break_:
                break

    if len(devices) == 0:
        print('No Device')
        exit(-1)

    if len(devices) == 1:
        print('Not Enough Devices')
        exit(-1)

    if len(devices) > 2:
        print('Exceed devices')
        exit(-1)

    assert len(devices) == 2

    if nfc.ContactlessFrontend(devices[0]).sense(RemoteTarget("212F")) is None:
        device_e, device_r = devices
    else:
        device_r, device_e = devices


print('DEVICE CARD\t', 'RC-S300 (libusb)' if CARD_RCS300 else device_r)
print('DEVICE READER\t', device_e)

if LOG:
    enablelogging()

while True:
    clf_e = nfc.ContactlessFrontend(device_e)

    if CARD_RCS300:
        card = RCS300()

        try:  # Polling doubles as card detection for the RC-S300.
            idm, pmm, sys = card.poll(
                system_code=system_code, request_code=1, timeout=2.0)
        except (RCS300Error, TimeoutError):
            print('No Card')
            card.close()
            clf_e.close()
            if CONTINUE_EMULATION:
                continue  # keep waiting for a card instead of quitting
            exit(-1)

        print('Request System Code')
        for s in card.request_system_code():
            print('%04x' % s, end=' ')
        print()

        card_exchange = card.exchange
        card_close = card.close
    else:
        clf_r = nfc.ContactlessFrontend(device_r)

        target_r = clf_r.sense(RemoteTarget("212F"))

        if target_r is None:
            print('No Card')
            exit(-1)

        print('target_r', target_r)

        tag_r = nfc.tag.activate(clf_r, target_r)

        print('Tag', tag_r)

        if isinstance(tag_r, nfc.tag.tt3_sony.FelicaStandard):
            print('Request System Code')
            for sys in tag_r.request_system_code():
                print('%04x' % sys, end=' ')
            print()

        idm, pmm, sys = tag_r.polling(system_code=system_code, request_code=1)

        card_exchange = clf_r.exchange
        card_close = clf_r.close

    print('Polling to %02x' % system_code)

    print('idm pmm sys')
    print('<>', json.dumps(
        {'idm': idm.hex(), 'pmm': pmm.hex(), 'sys': sys.hex()}))

    sensf_res = b'\x01' + idm + pmm + sys

    print('sensf_res', sensf_res.hex())

    print('Emulator Start')

    if LOG:
        target_e = clf_e.listen(LocalTarget(
            "212F", sensf_res=sensf_res), timeout=60.)
        if target_e is None:
            print('No Reader')
            exit(-1)
    else:
        target_e = None
        try:
            while target_e is None:
                target_e = clf_e.listen(LocalTarget(
                    "212F", sensf_res=sensf_res), timeout=.5)
        except KeyboardInterrupt:
            exit(-1)

    print('target_e', target_e)

    tt3_cmd = target_e.tt3_cmd
    rsp_e = (len(tt3_cmd) + 1).to_bytes(1, "big") + tt3_cmd

    print('Initial Response')
    if SHOW_TIME:
        print(time(), end='\t')
    print('<<', rsp_e.hex())

    while True:
        try:  # Card <-> my R/W
            rsp_r = card_exchange(rsp_e, TIMEOUT_R)
            if REPLACE:
                if REPLACE[0] in rsp_r.hex():
                    print('Replaced')
                rsp_r = fromhex(rsp_r.hex().replace(REPLACE[0], REPLACE[1]))
            if REPLACE_TEXT:
                rsp_r = rsp_r.replace(REPLACE_TEXT[0], REPLACE_TEXT[1])
            if SHOW_TIME:
                print(time(), end='\t')
            print('>>', rsp_r.hex())

            if BLOCK_WRITE_RESPONSE:
                if rsp_r[1] == 0x17:
                    print('Blocking Write Response')
                    rsp_r = None

        except TimeoutError:
            rsp_r = None
            print('TIMEOUT Card')

        try:  # Emu <-> Reader/Writer
            while True:
                rsp_e = clf_e.exchange(rsp_r, TIMEOUT_E)
                if SHOW_TIME:
                    print(time(), end='\t')
                print('<<', rsp_e.hex())
                if IGNORE_POLLING:
                    if rsp_e[1] == 0x00:
                        print('Ignoring Polling Command')
                        rsp_r = None
                        continue
                if IGNORE_WRITE_V2:
                    if rsp_e[1] == 0x46:
                        print('Ignoring Write v2 Command')
                        rsp_r = None
                        continue
                break

        except TimeoutError:
            print('TIMEOUT Reader')
            break

        except BrokenLinkError:
            print('Exchange Finished')
            break

    card_close()
    clf_e.close()

    if not CONTINUE_EMULATION:
        break
