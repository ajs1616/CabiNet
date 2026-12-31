#!/usr/bin/env python3
"""
sas_host.py — the SAS backup-channel host service.

The missing production runner for the validated SAS stack: opens the serial
loop, runs SASPoller with the TITO host (ticket capture/redemption ledger)
wired in, and logs machine-state edges to stderr (journald when run as
cabinet-sas.service). Mirrors G2S/g2s_host.py's role for the SAS side —
one file, stdlib + the three pinned deps (pyserial, crcmod, loguru).

Built for the "backup channel" reality: the RS232 HAT and the machine may
not be wired yet. The runner opens the port with retry-forever (a missing
/dev node never crash-loops systemd), polls into the silence at the SAS
floor, and reports ONLINE/OFFLINE edges plus a low-rate heartbeat instead
of per-poll spam (GR-01/GR-02: a dark link is the daily home case — it must
be quiet in the journal and truthful about being offline).

Usage:
    python3 sas_host.py /dev/ttyAMA0                 # Pi 5 PL011 header UART
    python3 sas_host.py /dev/ttyAMA0 --address 3
    python3 sas_host.py --mock --max-polls 50        # no-hardware smoke test

The Pi 5 gotcha this file exists to remember: /dev/serial0 is the DEBUG
connector (ttyAMA10) — the GPIO14/15 header UART behind the RS232 HAT is
/dev/ttyAMA0 (dtparam=uart0=on), and it must be the PL011, never the
mini-UART: the SAS wakeup bit is mark/space parity per byte.
"""

import argparse
import collections
import getpass
import json
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from loguru import logger

from core.sas_protocol import (SASProtocol, SASCommandBuilder,
                               MULTIDENOM_AWARE_POLLS,
                               MULTIDENOM_BASE_MIN_DATA, DENOM_CODE_CENTS)
from core.sas_poller import MeterSpec, SASPoller
from core.sas_implied_ack import ImpliedAckTransport
from core.sas_machine_info import (parse_enabled_game_numbers,
                                   parse_machine_id,
                                   parse_current_player_denom,
                                   parse_enabled_player_denoms,
                                   build_extended_game_info_poll,
                                   parse_extended_game_info,
                                   denom_code_cents)
from core.sas_meters import (SAS_FAST_POLL, SAS_POLL_FLOOR,
                             build_enabled_features_poll, build_meter_poll,
                             build_receive_date_time_poll, parse_date_time,
                             parse_enabled_features, parse_meters_10_15,
                             parse_single_meter, parse_total_games)
from core.sas_handpay_reset import (HANDPAY_PENDING_EXCEPTION,
                                    HANDPAY_RESET_EXCEPTION)
from core.hub_ticket_client import HubTicketAuthority, KeepAliveHTTPClient
from core.sas_ticket_store import DEFAULT_SYSTEM_ID, TicketStore
from core.sas_tito_host import (SASTITOHost, TicketCaptureOutcome,
                                validation_machine_id,
                                CMD_SET_EXTENDED_TICKET_DATA,
                                CMD_SET_TICKET_DATA,
                                build_set_extended_ticket_data,
                                build_set_ticket_data,
                                parse_ticket_data_flag)
from core.sas_bonus import (MAX_BONUS_CREDITS, build_legacy_bonus_poll,
                            classify_bonus_reply)
from modules.aft.open_transfer import OpenTransferJournal
from core.sas_machine_info import read_extended_validation_status
from modules.aft.aft_handler import (
    AFTHost, AFTTransferRequest, TRANSFER_TYPE_HOST_TO_EGM,
    TRANSFER_TYPE_EGM_TO_HOST, TRANSFER_TYPE_WIN_TO_HOST,
    TRANSFER_CODE_FULL_ONLY, TRANSFER_CODE_PARTIAL_OK, TRANSFER_FLAGS_NONE,
    ALL_OF_IT_CENTS, HOST_CASHOUT_CONTROLLABLE, HOST_CASHOUT_ENABLED,
    HOST_CASHOUT_HARD, KEY_MODE_MACHINE, KeyModeStore,
    make_transaction_id, AFT_ST_IN_HOUSE_ENABLED, AVAIL_XFER_FROM_EGM,
    describe_available_transfers, describe_aft_status)

HEARTBEAT_SEC = 300          # journal proof-of-life cadence while silent
OPEN_RETRY_SEC = 30          # serial-open retry (HAT/device not present yet)
CHIRP_MIN_RUN = 3            # loop-break chirps in a row before we tell the
#                              hub "the machine is not hearing this Pi"
CHIRP_FRESH_SEC = 5.0        # ...and the last one must be this recent. A
#                              chirp lands in roughly one read window in
#                              four, so a chirping machine shows one a second.
REPORT_SEC = 1               # hub report + command-pull cadence. Was 5, which
#                              made this the DOMINANT command latency (a command
#                              waits up to REPORT_SEC to be PULLED into the next
#                              report reply before it reaches the wire — 97-98%
#                              of a live-measured ~4s button->wire, 2026-07-09).
#                              At 1s: button->wire ~0.6s avg / ~1.2s worst, and
#                              the verdict round-trip halves too. SAS_STALE_SEC
#                              (hub, 20s) stays valid — just 20 missed reports
#                              instead of ~4. Proper fix is a decoupled command
#                              poll (keeps state reports cheap); this is the
#                              one-line 4-5x win first.
#: Adaptive report cadence (2026-07-22, dev-floor experiment): while a
#: command sequence is IN FLIGHT the report loop tightens to FAST_REPORT_SEC
#: so the NEXT queued command is pulled (and each tournament stage handoff
#: closed) in ~0.25s instead of a full 1s — on top of the event-driven
#: verdict return. Driven by REAL pending work (a command received or a
#: result produced) so the dormancy law holds: after FAST_WINDOW_SEC of
#: quiet it relaxes to REPORT_SEC. Still HTTP-only (no serial), and a DOWN
#: hub always uses the slow cadence (never burst-retries a dead endpoint).
FAST_REPORT_SEC = 0.25       # tightened cadence during an active sequence
FAST_WINDOW_SEC = 3.0        # stay fast this long after the last activity
AFT_STATUS_SEC = 30          # poll-thread AFT (73/FF + asset) status cache
#                              refresh cadence — a registration swap is rare,
#                              so read it seldom to keep the journal quiet and
#                              steady-state at ~5 polls/s (GR-01/02)
MACHINE_INFO_RETRY_SEC = 30  # a FAILED machine-info/census attempt retries on
#                              this floor (bounded, like AFT_STATUS_SEC). A
#                              SUCCESSFUL read goes IDLE — no periodic re-read
#                              (dormancy law) — until something re-arms it: an
#                              offline drop, an LP09 toggle, a 0x3C/0x8C
#                              machine event, or the hub's read_machine_info
#                              command. See machine_info_read in main().
MACHINE_INFO_BUSY_SEC = 2.0  # busy-frame (SAS 6.02 §4.1) answer to the 0x1F -> retry
#                              SOON: the boot-busy chirp window rides the
#                              first online flip, so the bringup census can
#                              land on a machine that is awake but not ready
#                              — a short retry, not a consumed 30s attempt.
MACHINE_INFO_SETTLE_SEC = 2.0  # 0x3C/0x8C -> census re-read delay: an event
#                              burst (a player flipping through a multi-game
#                              menu) coalesces into ONE re-read after the
#                              last event, not one census per flip.

TICKET_HEADER_SETTLE_SEC = 2.0  # a machine event that says "my setup changed"
#                              -> one more ticket-header attempt this long
#                              after it. Events can only bring the attempt
#                              FORWARD, so a burst is one try and a machine
#                              that repeats an event cannot hold it off.
TICKET_HEADER_LOST_EVENTS = (     # SASExceptionInfo.event names that mean the
    "meters_reset",                # machine may no longer hold our ticket text.
    "validation_id_not_configured",  # 0x7A: its meters were reset (RAM clear).
    "config_changed")              # 0x3F: SAS 6.02 §15 — "whenever validation
#                              configuration is cancelled for any reason, the
#                              gaming machine should revert to its defaults
#                              ... for all data previously sent using long
#                              polls 7B, 7C and 7D", and it "must issue
#                              exception 3F" then (and every fifteen seconds
#                              until it is configured). 0x3C: an operator
#                              changed its options.
TICKET_HEADER_RETRY_SEC = (5.0, 10.0, 20.0, 40.0, 60.0)  # wait after the 1st,
#                              2nd... failed header attempt in a row; the last
#                              value repeats for as long as the machine is
#                              online and the header is not on it. A silent
#                              attempt holds polling up for about 0.3 s (two
#                              50 ms first-byte timeouts and the 200 ms gap
#                              between the two polls).

# The rig's fixed 20-byte AFT registration key. A freshly RAM-cleared machine
# is keyless, so the host must ALWAYS supply a key at 73/00 + 73/01 (the
# register poll requires exactly 20 outbound key bytes); the machine echoes it
# back (BB2 live-proven) and auto_register then ADOPTS the echoed key for
# transfers. Deterministic across the one home rig so a re-register after a RAM
# clear yields the same key. Override with --aft-key (40 hex chars).
DEFAULT_AFT_KEY = b"CasinoNet-AFT-rig001"   # exactly 20 bytes
assert len(DEFAULT_AFT_KEY) == 20

# AFT amount ceiling — the 5-byte BCD wire maximum ($99,999,999.99), NOT an
# artificial spend cap. This is a PROTOCOL-CORRECTNESS guard: cents_to_bcd5()
# can only encode 10 decimal digits, so a value above this can't ride the wire.
# It is DELIBERATELY not a smaller "sane amount" limit — collector machines
# routinely hold well over $10k (big banks, jackpots), and a cash-out-to-wallet
# must never be capped below what the machine actually holds (that was the old
# $10,000 bug — it rejected a full cash-out with "cash out at the machine").
# The machine's own configured max governs; the House bank may go negative, so
# this is not a funds check either. The hub mirrors this ceiling at the
# /api/sas/command edge (g2s_host.SAS_AFT_MAX_CENTS); this re-checks it on the
# poll thread (the last gate before credits move on the wire).
MAX_AFT_CENTS = 9_999_999_999   # 5-byte BCD max = $99,999,999.99

# ---------------------------------------------------------------------------
# Meter poll rotation (house-economy design §A2/§E) — the floor-hold
# formula's SAS inputs. Every meter_interval (5 s default) the poll thread
# sweeps these long polls:
#
#   0x1A  current credits   (existing, live-proven — the hub's Floor term)
#   0x0F  composite         (§4.4.1: cancelled / coin-in / coin-out / drop /
#                            jackpot / games-played — six 4-byte BCD meters
#                            in ONE frame; the jackpot meter alone is long
#                            poll 14, which is not swept)
#   0x46  bills-in          (credit amount of accepted bills — the B term)
#
# All three are type-R frames issued by SASPoller._sweep_meters on the POLL
# thread (the only transport toucher), one after another within one sweep.
# They used to go out about 25 ms apart, which a BB2 takes; since v0.3.13
# the transport holds every poll to the machine's polling rate (SAS 6.02
# §2.3.3: 200 ms, or 40 ms where the machine supports it). The park loop
# in stop_or_heartbeat holds the poll thread BEFORE poll_once, so a
# hub-disabled machine sweeps nothing (no wire traffic while parked). Per
# SAS 6.02 §4.4 a machine that doesn't implement 0x0F/0x46 answers silence and
# the sweep simply skips those readings (BENCH #5 decides the
# fallback-to-singles question — nothing breaks meanwhile).
#
# REPORT KEY CONTRACT — the hub's hold formula reads these EXACT keys out of
# the report's meters dict. Values are RAW credit-unit counters straight off
# the wire: the HUB owns denom scaling, first-sight baselining, deltas and
# the 8-digit BCD rollover rule; the satellite NEVER does wrap math.
#
#   "0x1A"         current credits           (existing hex key, unchanged)
#   "0x46"         bills-in, credit amount   (existing hex-key convention)
#   "cancelled"    cancelled credits      }
#   "coinIn"       coin in  (wagered)     }  flattened from the 0x0F
#   "coinOut"      coin out (player won)  }  composite — the hub ingest
#   "totalDrop"    total drop             }  clamps every meter VALUE to a
#   "jackpot"      jackpot                }  scalar, so a dict-valued
#   "gamesPlayed"  games played           }  composite would arrive as
#                                            stringified garbage (design §A2)
#
# Label keys stay <=16 chars (the hub clamps meter KEYS to 16 chars).
COMPOSITE_METER_KEYS = {
    "cancelled_credits": "cancelled",
    "coin_in": "coinIn",
    "coin_out": "coinOut",
    "total_drop": "totalDrop",
    "jackpot": "jackpot",
    "games_played": "gamesPlayed",
}


def _lenient(parser):
    """Wrap a sas_meters parser so a wrong-shaped (but CRC-valid) answer
    yields None — the poller's sweep skips a None reading — instead of a
    ValueError that would kill the poll loop. Corrupt-BCD nibbles already
    come back as None from the parsers themselves (a bad read is skipped,
    never fabricated into a number)."""
    def decode(data):
        try:
            return parser(data)
        except ValueError:
            return None
    return decode


#: The satellite's polled meter set, passed to SASPoller in main() (the
#: core's DEFAULT_METERS stays 0x1A-only for bare/bench constructions).
#: 0x1A keeps its default decoder — bit-for-bit the live-proven behavior.
POLLED_METERS = [
    MeterSpec(0x1A, "current_credits"),
    MeterSpec(0x0F, "accounting", decode=_lenient(parse_meters_10_15)),
    MeterSpec(0x46, "credit_amount_of_bills",
              decode=_lenient(parse_single_meter)),
]


def meter_report_key(key):
    """A stats["last_meters"] key -> its report-dict key: label keys (0x0F
    composite components) pass through, int command codes render '0x%02X'."""
    return key if isinstance(key, str) else f"0x{key:02X}"


def ingest_meter_reading(last_meters, addr, meter_code, value):
    """Fold one on_meter delivery into last_meters ({(addr, key): raw}).

    A dict value is the 0x0F composite: each known component flattens to its
    short label key (COMPOSITE_METER_KEYS); None components (corrupt BCD)
    and unknown labels are skipped WITHOUT touching the last good value.
    Scalar deliveries keep the existing (addr, command-int) key. Values are
    stored RAW — a rollover-shaped drop (an 8-digit BCD counter wrapping
    99999999 -> small) passes straight through; the hub adjudicates
    wrap-vs-RAM-clear (design §B2/§B3).

    Returns [(key, old, new)] for every entry that actually changed, so the
    caller owns meterChanges counting + change logging. Single writer: the
    poll thread (the reporter thread only reads — same lock-free
    two-thread pattern as before)."""
    if isinstance(value, dict):
        items = [(COMPOSITE_METER_KEYS.get(label), v)
                 for label, v in value.items()]
    else:
        items = [(meter_code, value)]
    changes = []
    for key, v in items:
        if key is None or v is None:
            continue
        old = last_meters.get((addr, key))
        if old != v:
            last_meters[(addr, key)] = v
            changes.append((key, old, v))
    return changes


def make_on_meter(stats):
    """Build main()'s on_meter callback around a stats dict (module-level so
    tests drive the REAL production path). Keeps the existing meterChanges
    counting: +1 per changed key; the first sight of a key stores + counts
    silently (inventory, not news)."""
    def on_meter(addr, meter_code, value):
        for key, old, new in ingest_meter_reading(
                stats["last_meters"], addr, meter_code, value):
            stats["meter_changes"] += 1
            if old is not None:      # first sweep is inventory, not news
                logger.info("📊 addr {} meter {}: {} -> {}",
                            addr, meter_report_key(key), old, new)
    return on_meter


def feed_handpay_latch(on_meter, latch):
    """Wrap main()'s on_meter so the handpay latch also sees the two
    readings a key-off at the machine is judged on: current credits (long
    poll 1A) and Total Jackpot (in the 0F meters)."""
    def fed(addr, meter_code, value):
        on_meter(addr, meter_code, value)
        if meter_code == 0x1A:
            latch.on_credits(value)
        elif isinstance(value, dict) and "jackpot" in value:
            latch.on_jackpot(value.get("jackpot"))
    return fed


def parse_handpay_record(data):
    """One handpay record (long poll 1B, SAS 6.02 Table 7.8): progressive
    group, level, amount (5 BCD), partial pay (2 BCD), reset ID, ten unused
    bytes. `data` is what follows the command byte, without the CRC.
    Returns {"group", "level", "amount", "partial", "resetId", "kind",
    "inCents"}, or None for a record that is short, all zero (the queue
    is drained, §7.8.1) or not BCD where it must be.

    `amount` is the handpay as the machine gives it: in CENTS when part of
    it is a progressive win (level 01 to 20), otherwise in the machine's
    accounting denomination units ("inCents" says which). `kind`:
    "progressive", "win" (level 00), "topWin" (40) or "cancelledCredits"
    (80, a cash-out too big for the machine to pay). `resetId` 1 means
    the machine can put this one on the credit meter (§14.1).

    Checked against four records a WMS Bluebird 2 gave on 2026-11-16 and
    17, the amounts known from the machine's own G2S side: 00 00 |
    00 01 07 50 00 | 00 00 | 01 was the $10,750.00 win."""
    data = bytes(data or b"")
    if len(data) < 10 or not any(data[:10]):
        return None

    def bcd(chunk):
        n = 0
        for b in chunk:
            hi, lo = b >> 4, b & 0x0F
            if hi > 9 or lo > 9:
                return None
            n = n * 100 + hi * 10 + lo
        return n
    amount, partial = bcd(data[2:7]), bcd(data[7:9])
    if amount is None or partial is None:
        return None
    level = data[1]
    kind = ("progressive" if 0x01 <= level <= 0x20 else
            {0x00: "win", 0x40: "topWin", 0x80: "cancelledCredits"}
            .get(level, "win"))
    return {"group": data[0], "level": level, "amount": amount,
            "partial": partial, "resetId": data[9], "kind": kind,
            "inCents": kind == "progressive"}


class HandpayLatch:
    """C3 pendingHandpay latch — the HANDPAY banner state for the hub/UI.

    Latched ON when exception 0x51 (handpay pending) comes off the FIFO;
    latched OFF on exception 0x52 (handpay was reset — key, fob or remote),
    on exception 0x55 (the player cancelled the handpay request), on a
    handpay_reset hub command the machine acked (ok=true), or when the
    machine answers such a command "not currently in a handpay condition".
    Until v0.3.15 only the 52 and the acked reset cleared it: a cancelled
    request, or a 52 that was lost, left HANDPAY on the hub until the
    satellite restarted, and the reset button answered "no handpay"
    without clearing it (SAS 6.02 audit, item 24). It is
    STATE, not an event: it survives report cycles until the handpay is
    actually cleared. Single writer (the POLL thread — exception dispatch
    and run_hub_command both live there) with a lock-free reader (the
    reporter thread snapshots .pending — one dict-slot swap, same
    two-thread pattern as stats["last_meters"]). Edges log ONCE each: a
    re-raised 0x51 while latched (the machine re-asks every 15 s, §7.8.1)
    neither re-logs nor resets the 'since' timestamp."""

    # WHAT BECAME OF IT (v0.3.28). The latch used to say only that a
    # handpay was pending. A machine with no G2S side had no amount on
    # the hub and nothing was booked when the win was paid by hand. The
    # record the machine gives (long poll 1B) is now kept with the latch,
    # and when the handpay ends `last` says how:
    #   "credit"     put on the credit meter: by the hub's reset (A8 with
    #                the credit-meter method, then 94), or with the
    #                machine's own reset-to-credit key;
    #   "hand"       paid by the attendant: the handpay key at the
    #                machine, or the hub's own reset when the machine
    #                does not offer the credit meter for this handpay (a
    #                cash-out it could not pay, no printer). This is the
    #                one the hub books;
    #   "unknown"    keyed off at the machine and the meters do not say
    #                which. Not booked;
    #   "cancelled"  the player cancelled the request (exception 55);
    #   "gone"       the machine says it is in no handpay.
    #
    # WHICH KEY (the owner, 2026-11-18: "im pretty sure the SAS knows it
    # was keyed to credits too"). SAS has no message naming the key; the
    # machine says it by where it counts the win: "Jackpot handpay resets
    # to the credit meter are accounted for by the gaming machine in the
    # coin out meter, not the jackpot meter" (SAS 6.02 §14.2), and Total
    # Jackpot is "the cumulative sum of all credits paid by an attendant"
    # (Appendix G). So a key-off at the machine is "hand" when the
    # jackpot meter rose by the win, "credit" when the credit meter did.
    # The owner's Bluebird 2 bears it out: on 2026-11-18 its jackpot
    # meter read 1,075,000, the one win cleared with the handpay key,
    # and none of the three reset to credits. A machine that gives no
    # jackpot meter is judged on the credit meter alone. Both are read
    # at least KEY_OFF_SETTLE_SEC after the reset.

    # A key-off at the machine is judged on a credit-meter reading taken
    # at least this long after the machine said the handpay was reset, so
    # that a reading from the moment of the reset, before the credit
    # meter has the win, is not taken for "it did not go there". Getting
    # that wrong would book a win to a wallet that is also on the meter.
    KEY_OFF_SETTLE_SEC = 3.0

    def __init__(self, denom_cents=None, settle_sec=None,
                 clock=time.monotonic):
        # denom_cents: a callable giving the machine's accounting
        # denomination in cents (or None), for a record given in cents
        self._denom_cents = denom_cents or (lambda: None)
        self._settle_sec = (self.KEY_OFF_SETTLE_SEC if settle_sec is None
                            else settle_sec)
        self._clock = clock
        self._settle_at = 0.0
        self.pending = None   # {"since": iso-local, "code": "0x51", ...}
        self.last = None      # the handpay that ended last, see above
        self._seq = 0
        self._credits = None        # newest 0x1A reading, in credits
        self._resetting = False     # a hub reset is running
        self._reset_rec = None      # its handpay, once the 0x52 has come
        self._orphan = None         # a hub reset paid by hand, no record
        self._settling = None       # a key-off waiting for the meters
        self._jackpot = None        # newest Total Jackpot reading
        self._after = {}            # readings taken since the wait ended

    def on_exception(self, code: int) -> None:
        """Feed every dispatched exception code through here (poll thread)."""
        if code == HANDPAY_PENDING_EXCEPTION:
            if self.pending is None:
                self.pending = {
                    "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "code": f"0x{HANDPAY_PENDING_EXCEPTION:02X}",
                    "creditsAtLockup": self._credits,
                    "jackpotAtLockup": self._jackpot}
                logger.info("🧾 handpay latch ON (0x51) — pending since {}",
                            self.pending["since"])
        elif code == HANDPAY_RESET_EXCEPTION and self.pending is not None:
            if self._resetting:
                # the hub's own reset. Where it went (credit meter, or
                # paid by hand) is known when the reset returns: kept
                # for on_reset_ok.
                self._reset_rec, self.pending = self.pending, None
            else:
                # keyed off at the machine: by hand, unless the credit
                # meter shows it went there
                self._settling, self.pending = self.pending, None
                self._settle_at = self._clock() + self._settle_sec
                self._after = {}
            logger.info("🧾 handpay latch cleared (0x52 handpay was reset)")
        elif code == HANDPAY_CANCELLED_EXCEPTION and self.pending is not None:
            self._finish("cancelled", "the player cancelled the request")
            logger.info("🧾 handpay latch cleared (0x55 the player cancelled "
                        "the handpay request)")

    def on_info(self, record) -> None:
        """The handpay record collected for the pending 0x51 (poll
        thread). The first one stands: a re-asked 0x51 repeats it."""
        if record and self.pending is not None \
                and "amount" not in self.pending:
            self.pending = dict(self.pending, **record)
            logger.info("🧾 handpay record: {} {} {}{}", record["kind"],
                        record["amount"],
                        "cents" if record["inCents"] else "credits",
                        "" if record["resetId"] else
                        " (cannot go on the credit meter)")

    def on_credits(self, credits) -> None:
        """Every current-credits reading (long poll 1A), in credits."""
        if not isinstance(credits, int) or isinstance(credits, bool):
            return
        self._credits = credits
        self._reading("credits", credits)

    def on_jackpot(self, credits) -> None:
        """Every Total Jackpot reading (in the 0F meters), in credits."""
        if not isinstance(credits, int) or isinstance(credits, bool):
            return
        self._jackpot = credits
        self._reading("jackpot", credits)

    # how long a key-off waits for a jackpot-meter reading it expects
    # before it is judged on the credit meter alone
    JACKPOT_WAIT_SEC = 20.0

    def _reading(self, which, value) -> None:
        self._orphan_reading(which, value)
        rec = self._settling
        if rec is None or self._clock() < self._settle_at:
            return
        self._after[which] = value
        if "credits" not in self._after:
            return
        has_jackpot = isinstance(rec.get("jackpotAtLockup"), int)
        if has_jackpot and "jackpot" not in self._after and \
                self._clock() < self._settle_at + self.JACKPOT_WAIT_SEC:
            return                      # its jackpot reading is still due
        self._settling = None
        amount = rec.get("amount")
        if isinstance(amount, int) and amount > 0 and rec.get("inCents"):
            denom = self._denom_cents()      # a progressive is in cents
            amount = amount / denom if denom else None

        def rose(before, after):
            # By more than half the win. Half, not all: a bet placed
            # between the reset and the reading takes a little off the
            # credit meter. With no amount to go by, any rise.
            if not isinstance(before, int) or not isinstance(after, int):
                return False
            return after - before >= amount / 2 if amount \
                else after > before
        on_credit_meter = rose(rec.get("creditsAtLockup"),
                               self._after["credits"])
        if rec.get("kind") == "cancelledCredits":
            # a cash-out the machine could not pay: it was not a win to
            # put back on the meter
            how = "hand"
        elif has_jackpot and "jackpot" in self._after:
            by_attendant = rose(rec["jackpotAtLockup"],
                                self._after["jackpot"])
            how = ("credit" if on_credit_meter else
                   "hand" if by_attendant else "unknown")
        else:
            how = "credit" if on_credit_meter else "hand"
        self._publish(rec, how, "keyed off at the machine")

    def _orphan_reading(self, which, value) -> None:
        """A hub reset paid a handpay by hand while this satellite held
        no record of it (it was restarted during the lockup, or the
        record was dropped). A cash-out the machine could not pay is the
        credit meter itself: what left the meter with the reset is what
        was paid. Judged on the first credits reading taken at least the
        settle time after the reset."""
        rec = self._orphan
        if rec is None or which != "credits" \
                or self._clock() < rec["at"]:
            return
        self._orphan = None
        before = rec["credits"]
        paid = before - value if isinstance(before, int) else 0
        if paid <= 0:
            logger.warning("🧾 the hub's reset paid a handpay by hand, no "
                           "record of it was held and the credit meter "
                           "does not show an amount ({} -> {}) — NOT "
                           "booked", before, value)
            return
        self._publish({"since": rec["since"],
                       "code": f"0x{HANDPAY_PENDING_EXCEPTION:02X}",
                       "group": 0, "level": 0x80, "amount": paid,
                       "partial": 0, "resetId": 0,
                       "kind": "cancelledCredits", "inCents": False,
                       "creditsAtLockup": before},
                      "hand", "the hub's reset (amount from the credit "
                      "meter)")

    def begin_reset(self) -> None:
        """A hub handpay_reset is about to run: a 0x52 that arrives
        inside it is that reset's, not a key at the machine."""
        self._resetting = True

    def end_reset(self) -> None:
        self._resetting = False

    def on_reset_failed(self) -> None:
        """The hub's reset did not go through, yet a 0x52 came while it
        ran: somebody keyed the handpay off at the machine in the same
        second. Judged like any key-off at the machine."""
        if self._reset_rec is not None:
            self._settling, self._reset_rec = self._reset_rec, None
            self._settle_at = self._clock() + self._settle_sec
            self._after = {}

    def _finish(self, how, by) -> None:
        rec, self.pending = self.pending, None
        self._publish(rec, how, by)

    def _publish(self, rec, how, by) -> None:
        self._seq += 1
        self.last = dict(rec, how=how, by=by, seq=self._seq,
                         clearedAt=time.strftime("%Y-%m-%dT%H:%M:%S"))
        logger.info("🧾 handpay ended: {} ({})", how, by)

    def on_reset_ok(self, to_credit_meter: bool = True) -> None:
        """A handpay_reset hub command came back ok=true (poll thread).
        The handpay ends here, whether its 0x52 was drained in the
        reset's confirm window or not (a confirm-window miss must not
        leave a stale HANDPAY banner after a machine-acked reset).

        to_credit_meter says where it went. True: on the credit meter,
        nothing to book. False: the machine did not offer the credit
        meter (a cash-out it could not pay), the reset was a standard
        one and the handpay was PAID BY HAND with the hub as the
        attendant — the hub books it, as it books the handpay key."""
        rec, self._reset_rec = self._reset_rec, None
        if rec is None and self.pending is not None:
            rec, self.pending = self.pending, None
            logger.info("🧾 handpay latch cleared (handpay_reset acked)")
        how = "credit" if to_credit_meter else "hand"
        if rec is not None:
            self._publish(rec, how, "the hub's reset")
        elif not to_credit_meter:
            # paid by hand, and no record here to say how much
            self._orphan = {"since": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "credits": self._credits,
                            "at": self._clock() + self._settle_sec}

    def on_no_handpay(self) -> None:
        """The machine answered the reset itself (94) "not currently in
        a handpay condition" (code 02). That is its own word that there
        is nothing pending. (Code 02 to A8 alone is not: a Bluebird 1
        gives it while locked up on a cash-out it could not pay.)"""
        self.on_reset_failed()
        if self.pending is not None:
            self._finish("gone", "the machine says it is in no handpay")
            logger.info("🧾 handpay latch cleared (the machine says it is "
                        "not in a handpay)")


HANDPAY_CANCELLED_EXCEPTION = 0x55   # player has cancelled the handpay request
# Shutdown / startup (lock / unlock): how many times the poll is sent while
# the machine answers busy or nothing, and how long a busy machine is given.
LOCK_TRIES = 3
LOCK_RETRY_SEC = 0.5


def classify_type_s(reply, address) -> str:
    """The machine's answer to a type S long poll that asks for no data
    (shutdown 01, startup 02, game enable 09, legacy bonus 8A):

      "ack"     the bare address (SAS 6.02 Table 7.4b)
      "nack"    the address ORed with 0x80: the poll did not validate
      "busy"    [address][00] (§4.1): the machine cannot take it just now,
                and the host is to send it again later
      "silent"  nothing, or anything else

    Busy is tested first. Its first byte IS the address, so a test for the
    address alone calls a machine that declined the command an ack."""
    if not reply:
        return "silent"
    if len(reply) == 2 and reply[0] == address and reply[1] == 0x00:
        return "busy"
    if len(reply) == 1 and reply[0] == (address | 0x80):
        return "nack"
    if len(reply) == 1 and reply[0] == address:
        return "ack"
    return "silent"


def parse_ticket_data_reply(value):
    """C2 exact-shape guard for the report reply's "ticketData" key —
    the ticket-header target the hub pushes to every machine's printed
    tickets. The contract shape is {"propName": str, "line1": str,
    "line2": str, "titleCash": str|null, "expireDays": int, "rev": int};
    anything else — non-dict, junk types, bool/negative rev, an unset/
    blank propName — returns None and changes NOTHING (same discipline as
    the sasEnabled exact-bool gate). titleCash may ride as null or be
    absent (both mean 'no title'). expireDays is the printed-ticket
    expiration in days (0 = never — the collector-right default): ABSENT
    means an old hub and rides as 0, but a PRESENT junk value (bool,
    float, outside the one-byte 0x7D range 0..255) rejects the whole
    dict — partially trusting a malformed push is how wrong bytes reach
    the wire. Strings are stripped, blank line1/line2/titleCash normalize
    to ''/None (the applier omits them — C1: never push empty over
    existing machine config), and every value is clamped to the hub-side
    64-char tenant bound defensively."""
    if not isinstance(value, dict):
        return None
    prop = value.get("propName")
    line1 = value.get("line1")
    line2 = value.get("line2")
    title = value.get("titleCash")
    rev = value.get("rev")
    exp = value.get("expireDays", 0)
    if not isinstance(prop, str) or not prop.strip():
        return None
    if not isinstance(line1, str) or not isinstance(line2, str):
        return None
    if title is not None and not isinstance(title, str):
        return None
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
        return None
    if exp is None:
        exp = 0
    if not isinstance(exp, int) or isinstance(exp, bool) \
            or not 0 <= exp <= 255:
        return None
    title = (title or "").strip()[:64] or None
    return {"propName": prop.strip()[:64], "line1": line1.strip()[:64],
            "line2": line2.strip()[:64], "titleCash": title,
            "expireDays": exp, "rev": rev}


def _restricted_moved(res) -> int:
    """The restricted amount the machine CONFIRMED in a transfer result, in
    cents; 0 when the transfer did not complete or the figure is
    unreadable (the same rule the cashable amount follows)."""
    final = getattr(res, "final", None)
    if not getattr(res, "ok", False) or final is None \
            or final.restricted_cents is None:
        return 0
    return int(final.restricted_cents)


# ---------------------------------------------------------------------------
# A cash-out pull the machine cannot make just yet
# ---------------------------------------------------------------------------
PULL_RETRY_GAP_SEC = 1.0        # from the end of one try to the next
PULL_RETRY_MAX_SEC = 30.0       # the longest a command may ask us to keep on

#: What one try can end in that says "not now" and nothing more: nothing
#: was sent to the machine.
PULL_RETRY_OUTCOMES = frozenset({"lock_failed", "timeout",
                                 "unresolved_earlier"})
#: ...and a transfer the machine refused with status 87, "unable to perform
#: transfers at this time (door open, tilt, disabled, cashout in progress,
#: etc.)" (SAS 6.02 Table 8.3e): every refusal is a final "transfer
#: failed", so nothing moved. From the document; no machine on this floor
#: has answered a pull that way yet.
PULL_RETRY_STATUSES = frozenset({0x87})


class PullRetry:
    """The cash-out pull (hub command aft_cashout_pull) that is waiting to
    be tried again.

    A pull is the hub asking the machine for all its credits, for a player
    who tapped CASH OUT TO WALLET on the screen. A machine in the middle of
    a game, or just coming out of a handpay, does not lock for a transfer
    at that moment, and until v0.3.28 that was the whole answer: "game lock
    never confirmed", about a second after the tap. The owner, 2026-11-18:
    "why doesnt the hub hold it for up to 15 seconds and retry when
    available", then "im not sure i want it as a hold... but a retry
    queue.. it shouldnt be paused".

    So a pull whose command carries retrySec is KEPT when a try ends in
    "not now", and tried again PULL_RETRY_GAP_SEC later, until it works,
    the machine gives a real answer, or retrySec has passed since the first
    try began. Between tries nothing is held: the poll loop runs as usual
    and the machine is not locked (each try asks for the lock, waits about
    a second for it and cancels the request, exactly as a single try
    always has; v0.3.29). The hub hears nothing until the end, and then
    hears ONE result under the command's id, with `tries` and `waitedSec`
    added when there was more than one try.

    One pull waits at a time. A different pull arriving takes its place,
    and a disarm that says dropPull (the player carded out) drops it.
    Either way the pull that was waiting is answered at once as cancelled,
    so nothing lands later for a player who has gone. A command without
    retrySec is tried once, as before.

    Poll thread only."""

    def __init__(self, gap=None, clock=time.monotonic):
        self.gap = PULL_RETRY_GAP_SEC if gap is None else gap
        self.clock = clock
        self._cur = None    # {"cmd", "began", "tries", "nextAt", "last"}

    @staticmethod
    def window(cmd) -> float:
        """How long this command asks to be kept trying, in seconds."""
        sec = cmd.get("retrySec")
        if isinstance(sec, bool) or not isinstance(sec, (int, float)) \
                or not sec > 0:
            return 0.0
        return float(min(sec, PULL_RETRY_MAX_SEC))

    @staticmethod
    def not_now(result) -> bool:
        """Did this try end in "not now"? (Anything else is an answer.)"""
        if result.get("ok"):
            return False
        if result.get("outcome") in PULL_RETRY_OUTCOMES:
            return True
        return (result.get("outcome") == "refused"
                and result.get("transferStatus") in PULL_RETRY_STATUSES)

    @property
    def waiting(self):
        """The command waiting for its next try, or None."""
        cur = self._cur
        return cur["cmd"] if cur and cur["nextAt"] is not None else None

    def start(self, cmd):
        """Call before a try of `cmd`. When a DIFFERENT pull was waiting,
        `cmd` takes its place and the result to report for the one that
        was waiting comes back; otherwise None."""
        cur = self._cur
        if cur is not None and cur["cmd"].get("id") == cmd.get("id"):
            cur["tries"] += 1
            cur["nextAt"] = None
            return None
        replaced = self.drop("a newer cash-out request took its place")
        self._cur = {"cmd": cmd, "began": self.clock(), "tries": 1,
                     "nextAt": None, "last": None}
        return replaced

    def finish(self, cmd, result):
        """Call with the result of a try of `cmd`. Returns the result to
        report, or None: the pull is kept and will be tried again."""
        cur = self._cur
        if cur is None or cur["cmd"].get("id") != cmd.get("id"):
            return result
        now = self.clock()
        if self.not_now(result) \
                and now + self.gap <= cur["began"] + self.window(cmd):
            cur["last"] = result
            cur["nextAt"] = now + self.gap
            return None
        self._cur = None
        if cur["tries"] > 1:
            waited = now - cur["began"]
            result = dict(
                result, tries=cur["tries"], waitedSec=round(waited, 1),
                detail=f"{result.get('detail') or result.get('outcome')} "
                       f"(try {cur['tries']}, {waited:.0f} s after it was "
                       "asked)")
        return result

    def due(self):
        """The waiting command once its next try is due, else None."""
        cur = self._cur
        if cur is None or cur["nextAt"] is None \
                or self.clock() < cur["nextAt"]:
            return None
        return cur["cmd"]

    def drop(self, why):
        """Stop waiting. Returns the result to report for the pull that
        was waiting (cancelled: nothing was sent), or None when none was."""
        cur = self._cur
        if cur is None or cur["nextAt"] is None:
            return None
        self._cur = None
        last = cur["last"] or {}
        return dict(
            last, ok=False, outcome="cancelled", amountCents=0,
            restrictedCents=0, result="cancelled", tries=cur["tries"],
            waitedSec=round(self.clock() - cur["began"], 1),
            when=time.strftime("%Y-%m-%dT%H:%M:%S"),
            detail=f"not sent: {why} (the machine's last answer: "
                   f"{last.get('detail') or last.get('outcome') or '-'})")


# ---------------------------------------------------------------------------
# The machine's clock (SAS 6.02 §7.17 long poll 7F, §7.18 long poll 7E)
# ---------------------------------------------------------------------------
CLOCK_CHECK_SEC = 86400         # once a day, and whenever the machine comes up
CLOCK_RETRY_SEC = 300           # after a check the machine was too busy for
CLOCK_LEAVE_SEC = 6 * 3600      # after one that cannot succeed just now
CLOCK_TOLERANCE_SEC = 5         # closer than this is "in step"


def satellite_clock_synced():
    """Is THIS computer's clock set from a time source? True, False, or
    None when that cannot be told (no timedatectl).

    A Pi has no clock battery. One that started without a time source
    carries on from the last time it saved, which can be months back, and
    must not hand that to a machine as the time."""
    try:
        out = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=3).stdout.strip().lower()
    except (OSError, subprocess.SubprocessError):
        return None
    return {"yes": True, "no": False}.get(out)


def sync_machine_clock(transport, address, protocol,
                       synced=satellite_clock_synced,
                       tolerance=CLOCK_TOLERANCE_SEC,
                       clock=datetime.now, sleep=time.sleep,
                       pace=SAS_POLL_FLOOR) -> dict:
    """Read the machine's date and time (long poll 7E) and, when it is off
    by more than `tolerance` seconds, set it (long poll 7F, type S).

    Why (AJ, 2026-11-17: "for logs sake ... its probably better to keep the
    machine in sync"): the machine's clock is what it prints on a ticket
    and writes in its own logs and in every validation record. Nothing here
    set it or looked at it. It is wrong after a RAM clear and on a machine
    with a dead clock battery.

    Returns {"state", "driftSec", "machineTime", "detail"}. state is:

      in_step      within tolerance; nothing sent but the read
      set          it was off, and the machine acknowledged the new time
      not_trusted  it is off, but this satellite's own clock is not set
                   from a time source, so the machine's was left alone
      unread       the machine did not answer 7E (it may not keep a clock)
      refused / busy / silent   what the machine answered to 7F

    The time sent is this satellite's local time, which is what the
    machine shows and prints. A machine kept right some other way (a WMS
    Bluebird 2 over G2S) simply reads in_step."""
    out = {"state": "unread", "driftSec": None, "machineTime": None,
           "detail": "the machine did not answer the clock read (7E)"}
    resp = transport.transact(build_meter_poll(address, 0x7E))
    packet = protocol.parse_packet(resp) if resp else None
    if packet is None or packet.address != address \
            or packet.command != 0x7E:
        return out
    try:
        theirs = parse_date_time(packet.data)
    except ValueError as e:
        out["detail"] = f"the machine's clock read does not parse ({e})"
        return out
    drift = (theirs - clock()).total_seconds()
    out.update(driftSec=round(drift), machineTime=theirs.isoformat())
    how = (f"{abs(round(drift))} s "
           + ("ahead of" if drift > 0 else "behind") + " this satellite")
    if abs(drift) <= tolerance:
        out.update(state="in_step", detail=f"machine clock {how}")
        return out
    if synced() is not True:
        out.update(state="not_trusted",
                   detail=f"machine clock is {how}, but this satellite's "
                          "own clock is not set from a time source, so the "
                          "machine's was left alone")
        return out
    sleep(pace)
    when = clock().replace(microsecond=0)
    answer = classify_type_s(
        transport.transact(build_receive_date_time_poll(address, when)),
        address)
    out.update(
        state={"ack": "set", "nack": "refused"}.get(answer, answer),
        detail=(f"machine clock was {how}; set to {when.isoformat()}"
                if answer == "ack" else
                f"machine clock is {how}; setting it got: {answer}"))
    return out


CASHOUT_REQUEST = 0x6A          # AFT request for host cashout
CASHOUT_WIN_REQUEST = 0x6B      # AFT request for host to cash out win
# Transfers that move no money: a zero-amount answer to a 6A/6B we are not
# taking, and the zero-amount transfer that sets the host cashout enable.
# Their end is logged, never sent to the hub as a result.
NO_MONEY_KINDS = ("aft_cashout_decline", "aft_host_cashout_enable")


def describe_host_cashout(status) -> str:
    """The host cashout status byte of a 0x74 answer, in words."""
    if status is None:
        return "unknown"
    if status & HOST_CASHOUT_ENABLED:
        words = "ON, " + ("hard" if status & HOST_CASHOUT_HARD else "soft")
    else:
        words = "off"
    return words + (", host controlled"
                    if status & HOST_CASHOUT_CONTROLLABLE
                    else ", set at the machine")


def answer_cashout_request(aft_host, code, armed, account_id, on_wire=None):
    """Answer one host-cashout request from the machine: exception 6A (the
    player pressed CASH OUT) or 6B (a win has to be cashed out). SAS 6.02
    §8.7. Returns the result record for the hub, or None when there is
    nothing to tell it (a request nobody was armed for, declined).

    EVERY request gets an answer. The machine repeats the exception every
    800 ms and gives the host eight seconds; with no answer it then cashes
    out some other way if its mode is soft, and TILTS if its mode is hard.
    Until v0.3.14 a request we were not going to take was simply left: the
    player stood through the eight seconds on every cash-out with nobody
    carded in. Now:

      armed, 6A   the credit meter goes to the host: the amounts are read
                  with 0x74 and asked for exactly, type 80 (as before).
      armed, 6B   the win goes to the host: type 90, every amount field
                  all 9s with partial transfer allowed, which the document
                  defines as "the entire win amount". (It used to be
                  answered like a 6A, with type 80 for whatever was on the
                  credit meter, which a machine must refuse with 87.)
      otherwise   declined: the same transfer type with every amount zero,
                  "to instruct the gaming machine to perform the cashout by
                  whatever other means are available". The machine prints
                  its ticket, or pays the win to the meter, at once.

    What is credited is only what the machine's final status says moved."""
    win = code == CASHOUT_WIN_REQUEST
    rec = {"id": f"cashout-{int(time.time() * 1000)}", "type": "aft_cashout",
           "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "accountId": account_id if armed else None}
    # The machine's asset number, so the 0x72 can be built (it carries a
    # registration key of all zeros, or the machine's own if the machine
    # has refused those). With no asset number nothing can be sent, not
    # even a decline, and the machine falls back by itself.
    ok_reg, _reg, reg_detail = aft_host.prepare_transfer()
    if not ok_reg:
        logger.warning("🏦 host-cashout request 0x{:02X} cannot be answered"
                       " — {}", code, reg_detail)
        if not armed:
            return None
        rec.update(ok=False, amountCents=0,
                   outcome=("asset_unknown" if "no asset" in reg_detail
                            else "not_registered"),
                   detail=f"cannot cash out — {reg_detail}",
                   result="rejected")
        return rec
    why_not = None if armed else ("not_armed", "nobody is armed for a "
                                  "cash-out to the wallet")
    cashable = restricted_now = 0
    if armed and not win:
        # Full cashable off the machine (0x74/FF read-only interrogate).
        ls = aft_host.read_lock_status()
        cashable = (ls.current_cashable_cents
                    if ls and ls.current_cashable_cents else 0)
        # restricted promotional credit comes back too, as restricted: the
        # hub credits it to the wallet's restricted balance, never to cash
        restricted_now = (ls.current_restricted_cents
                          if ls and ls.current_restricted_cents else 0)
        if cashable + restricted_now <= 0:
            why_not = ("no_credits", "machine reports no cashable credits")
        elif cashable + restricted_now > MAX_AFT_CENTS:
            why_not = ("over_ceiling",
                       f"cashable {cashable}c over the {MAX_AFT_CENTS}c "
                       "ceiling — cash out at the machine")
    if why_not is not None:
        declined = aft_host.transfer(
            AFTTransferRequest(
                transaction_id=make_transaction_id(),
                transfer_type=(TRANSFER_TYPE_WIN_TO_HOST if win
                               else TRANSFER_TYPE_EGM_TO_HOST),
                transfer_code=TRANSFER_CODE_FULL_ONLY,
                transfer_flags=TRANSFER_FLAGS_NONE, zero_ok=True),
            require_lock=False, kind="aft_cashout_decline", on_wire=on_wire)
        told = ("the machine was told to cash out another way"
                if declined.ok else
                f"the decline did not go through ({declined.detail}); the "
                "machine falls back by itself after eight seconds")
        logger.info("🏦 host-cashout request 0x{:02X} declined ({}) — {}",
                    code, why_not[1], told)
        if not armed:
            return None
        rec.update(ok=False, outcome=why_not[0], amountCents=0,
                   detail=f"{why_not[1]}; {told}", result="rejected")
        return rec
    if win:
        req = AFTTransferRequest(
            transaction_id=make_transaction_id(),
            transfer_type=TRANSFER_TYPE_WIN_TO_HOST,
            cashable_cents=ALL_OF_IT_CENTS,
            restricted_cents=ALL_OF_IT_CENTS,
            nonrestricted_cents=ALL_OF_IT_CENTS,
            transfer_code=TRANSFER_CODE_PARTIAL_OK,
            transfer_flags=TRANSFER_FLAGS_NONE)
        asked = "the whole win"
    else:
        req = AFTTransferRequest(
            transaction_id=make_transaction_id(),
            transfer_type=TRANSFER_TYPE_EGM_TO_HOST,
            cashable_cents=cashable, restricted_cents=restricted_now,
            transfer_code=TRANSFER_CODE_FULL_ONLY,
            transfer_flags=TRANSFER_FLAGS_NONE)
        asked = f"{cashable}c"
    logger.info("🏦 host-cashout: pulling {} EGM->host (acct {})", asked,
                rec["accountId"] or "-")
    res = aft_host.transfer(req, require_lock=False, kind="aft_cashout",
                            account_id=rec.get("accountId"),
                            cmd_id=rec["id"], on_wire=on_wire)
    # Credit ONLY what the MACHINE confirmed left the machine — NEVER the
    # requested amount. If the completion parsed no amount (res.final
    # missing, or its cashable BCD field unreadable) credit NOTHING
    # (amountCents=0) even when the status byte said success: a wallet
    # credit is irreversible, so an unconfirmed amount is left for a meter
    # check, never back-filled with the figure we asked for.
    confirmed = (res.final.cashable_cents
                 if res.final is not None
                 and res.final.cashable_cents is not None else None)
    credited = confirmed if res.ok and confirmed is not None else 0
    rcredited = _restricted_moved(res)
    # res.request, not req: a machine that refused the key of all zeros
    # was sent the transfer again under a new id (AFTHost.transfer), and
    # that id is the one in its history.
    rec.update(ok=res.ok, outcome=res.outcome.value,
               txnId=res.request.transaction_id, amountCents=credited,
               restrictedCents=rcredited, keySent=aft_host.key_sent,
               detail=(res.detail if credited or rcredited or not res.ok
                       else res.detail + " — amount UNCONFIRMED, NOT "
                       "credited (verify meters)"),
               result="ack" if res.ok else res.outcome.value)
    if win:
        rec["win"] = True
    logger.info("🏦 host-cashout {} -> {} ({})", asked, res.outcome.value,
                res.detail)
    return rec


def link_down_reason(state):
    """Why a command must not be sent to this machine right now, or None.

    `state` is the poller's MachineState. Not answering polls is reason
    enough; a machine that is chirping gets the more useful sentence."""
    if getattr(state, "chirp_run", 0) > 0:
        return ("the machine is not hearing the Pi (it is sending its "
                "loop-break chirp): check the Pi's transmit line")
    if not state.online:
        return "the machine is not answering polls"
    return None


def late_transfer_record(ended):
    """The hub result record for a transfer that ENDED after its own
    command had already answered "unconfirmed" (AFTHost.service_open).

    Same shape and `type` as the record the live path sends, with the SAME
    txnId: the hub books a transfer by its transaction id, exactly once, so
    this is what debits the funding account for a push that landed late, or
    credits the wallet for a cash-out that did. A new `id`, because the
    first verdict for the original command id has already been read."""
    rec = ended.get("rec")
    if not rec:
        return None
    out = {"id": f"late-{rec['txnId']}", "type": rec["kind"],
           "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "ok": bool(ended["ok"]), "outcome": ended["outcome"],
           "txnId": rec["txnId"], "amountCents": int(ended["amountCents"]),
           "detail": f"settled late — {ended['detail']}",
           "result": "ack" if ended["ok"] else ended["outcome"],
           "late": True}
    if rec.get("kind") == "aft_transfer":
        out["cents"] = rec.get("cents")
        out["creditType"] = rec.get("creditType") or "cashable"
    else:
        out["restrictedCents"] = int(ended.get("restrictedCents") or 0)
    if rec.get("accountId"):
        out["accountId"] = rec["accountId"]
    if rec.get("cmdId"):
        out["lateFor"] = rec["cmdId"]
    return out


def note_transfer_end(ended, reporter) -> None:
    """Log the END of a followed-up transfer and hand it to the hub."""
    if (ended.get("rec") or {}).get("kind") in NO_MONEY_KINDS:
        logger.info("🏦 AFT {} (txn {}) ended late: {} — {}",
                    ended["rec"]["kind"], ended["rec"].get("txnId"),
                    ended.get("outcome"), ended.get("detail"))
        return
    record = late_transfer_record(ended)
    if record is None:
        logger.warning("🏦 AFT: {} — txn {} for {}c. Nothing booked; check "
                       "it against the hub by hand", ended.get("detail"),
                       ended.get("txnId"), ended.get("amountCents"))
        return
    (logger.info if record["ok"] else logger.warning)(
        "🏦 AFT transfer {} ({}) ended late: {} for {}c — {}",
        record["txnId"], record["type"], record["outcome"],
        record["amountCents"], ended["detail"])
    if reporter is not None:
        reporter.record_result(record)


def note_ticket_capture(addr, result, recent_events) -> None:
    """Log one 0x3D/0x3E capture, whatever it found.

    A record the machine marks as a handpay or as a ticket that was
    redeemed is NOT a ticket (SAS 6.02 Table 15.13c) and was not stored.
    It gets its own words here and a line on the hub's event tape, so
    nobody goes looking for a ticket that was never one."""
    if result.outcome is TicketCaptureOutcome.NOT_A_TICKET:
        what = result.detail.split(" — ")[0]
        logger.info("🧾 addr {} validation record that is not a ticket: "
                    "{} for {} cents — {}", addr, result.validation_number,
                    result.amount_cents, result.detail)
        recent_events.appendleft({
            "code": "0x4D", "label": f"validation record, not a ticket: {what}",
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")})
        return
    if not result.ok:
        # nothing was captured: do not call that a ticket being issued
        logger.info("🎫 addr {} ticket read found nothing ({}): {}", addr,
                    result.outcome.value, result.detail)
        return
    logger.info("🎫 addr {} ticket issued: {}", addr, result)


class TicketHeaderState:
    """C2 ticket-header push state — the rev-gated bridge between the
    hub's report reply and the 0x7C/0x7D wire write.

    Threading (the house two-thread pattern): the REPORTER thread swaps
    .target (one atomic dict-slot write via on_reply) and reads
    applied_rev/detail for the snapshot; everything else — the session
    counter, the attempt gate, the verdict — is POLL-thread-only.

    The gate: an apply is due when the hub's rev differs from the last
    APPLIED rev AND one of these holds:
      * this (online-session, rev) pair has not been attempted yet;
      * the last attempt failed and its wait is over (TICKET_HEADER_RETRY_SEC:
        5 s, 10 s, 20 s, 40 s, then every 60 s);
      * the machine said its setup changed (on_machine_event), and
        TICKET_HEADER_SETTLE_SEC have passed since.
    applied_rev lives in memory only, so a satellite restart re-applies
    once — a harmless idempotent write of the same text.

    ⭐ WHY IT KEEPS TRYING (2026-11-16). It used to be ONE attempt per rev
    per online-session: "a failure retries only on the next rev bump or the
    next machine rejoin". AJ RAM-cleared his Bluebird 2 and this is its Pi's
    log:

        12:33:53.762  SAS machine ONLINE (0x31, 0x34, 0x7A meters reset)
        12:33:56.112  ticket header NOT applied: silence on 0x7C and 0x7D
        12:34:30.835  0x3F validation ID not configured -> seeded
        12:36:01      0x3C operator changed configuration (three times)
        12:40:55      cash out ticket printed

    The cleared machine answered neither ticket-data poll two seconds after
    it came up, and it never dropped off the link again, so the one attempt
    was the only attempt. The hub showed the header as not applied for the
    rest of the session, a ticket was printed in that state, and nothing
    short of a satellite restart would have sent it.

    A failed attempt is cheap and a missing header is not, so there is no
    "give up" any more — only a wait that grows to a minute."""

    def __init__(self, clock=time.monotonic):
        self.target = None       # validated reply dict | None
        self.applied_rev = None  # last rev the machine ACKed
        self.detail = "no ticket header received from the hub yet"
        self.failures = 0        # failed attempts in a row (poll thread)
        self.tries = 0           # attempts since the header was last on
        self._clock = clock
        self._session = 0        # bumped on every machine-online edge
        self._attempted = None   # (session, rev) of the last wire attempt
        self._again_at = None    # clock time one more attempt is due | None
        # The ticket expiry (days) the machine reported in its 0x7B answer
        # right after the header last went on. SAS has no poll that reads
        # the header TEXT back, but the expiry travels with it: a machine
        # that drops its ticket settings goes back to its own expiry too.
        self.expiry_baseline = None

    def on_reply(self, value) -> None:
        """Reporter thread: ingest the raw reply value (junk = no-op)."""
        parsed = parse_ticket_data_reply(value)
        if parsed is not None:
            self.target = parsed

    def on_online(self) -> None:
        """Poll thread: machine-online edge — re-arms one attempt.

        ⭐ ALSO CLEARS applied_rev (2026-07-26). Bumping the session alone
        only re-armed a rev that FAILED last session; a rev that SUCCEEDED
        stayed latched in applied_rev, and `due()` short-circuits on
        `rev == applied_rev`. So after a machine RAM CLEAR the satellite
        still believed the header was applied and never re-pushed it — the
        cabinet came back up printing its factory placeholders while the hub
        showed the header as applied (AJ, 2026-07-26: "when a fresh machine
        joins they dont get the ticket info... my ram cleared machine is
        back to the generic machine default").

        Nothing on the wire tells us a RAM clear happened, so we cannot
        detect it — we can only stop assuming the machine kept our text
        across an offline edge. Re-applying is a harmless idempotent write
        of the same text, and a header that goes on costs one 7C/7D per
        rejoin (one that does not is tried again — see the class note)."""
        self._session += 1
        self.applied_rev = None
        self.failures = 0
        self.tries = 0
        self._again_at = None

    def on_machine_event(self, lost=False) -> None:
        """Poll thread: the machine said its own setup changed, so one more
        attempt is due TICKET_HEADER_SETTLE_SEC from now — or sooner, if
        one was already due sooner. An event never moves an attempt LATER:
        a burst costs one attempt, and a machine that repeats an event
        (0x3F comes every fifteen seconds until it is configured) cannot
        hold the attempt off. The wait after a failure starts over.

        lost=True is for the events that mean the machine may no longer
        hold our text even though it ACKed it earlier (it reset its meters,
        it has no validation ID, an operator changed its options): the
        header is sent again whether or not it was applied. lost=False only
        hurries a header that is still missing."""
        if lost:
            self.applied_rev = None
        self.failures = 0
        settled = self._clock() + TICKET_HEADER_SETTLE_SEC
        self._again_at = (settled if self._again_at is None
                          else min(self._again_at, settled))

    def on_expiry_report(self, days) -> bool:
        """Poll thread: the expiry the machine reports NOW (a periodic 0x7B
        read). If it is no longer what the machine reported when the header
        went on, its ticket settings have changed under us: send the header
        again. True when that was triggered.

        Compared with the machine's OWN earlier report, not with the hub's
        setting — a machine that clamps or ignores the value we set would
        otherwise be re-sent the header on every read for ever."""
        if days is None or self.expiry_baseline is None \
                or self.applied_rev is None or days == self.expiry_baseline:
            return False
        self.expiry_baseline = None
        self.on_machine_event(lost=True)
        return True

    def due(self):
        """Poll thread: the target dict if an apply attempt is due now,
        else None. Never due for the already-applied rev (same rev never
        re-sends). An already-attempted (session, rev) is due again only
        once its wait is over."""
        t = self.target
        if t is None or t["rev"] == self.applied_rev:
            return None
        if self._attempted == (self._session, t["rev"]) and (
                self._again_at is None or self._clock() < self._again_at):
            return None
        return t

    def mark_attempted(self, rev: int) -> None:
        """Poll thread, BEFORE the wire try — so even an apply that raises
        past record_result burns this attempt instead of hot-looping."""
        self._attempted = (self._session, rev)
        self._again_at = None
        self.tries += 1

    def retry_in(self):
        """Seconds until the next attempt of a failed header, or None."""
        if self._again_at is None:
            return None
        return max(0.0, self._again_at - self._clock())

    def record_result(self, rev: int, ok: bool, detail: str) -> None:
        """Poll thread: the attempt's verdict (rides the snapshot). A
        failure books the next attempt."""
        if ok:
            self.applied_rev = rev
            self.failures = 0
            self.tries = 0
            self._again_at = None
        else:
            self.expiry_baseline = None
            self.failures += 1
            wait = TICKET_HEADER_RETRY_SEC[
                min(self.failures, len(TICKET_HEADER_RETRY_SEC)) - 1]
            self._again_at = self._clock() + wait
        self.detail = detail

    def snapshot(self):
        """Reporter thread: the C2 snapshot block, shape-stable in every
        state: {"appliedRev": int|null, "detail": str}."""
        return {"appliedRev": self.applied_rev, "detail": self.detail}


def _ticket_set_flag(resp, address, command, proto):
    """A 0x7C/0x7D response -> True (ACK flag 01) / False (NACK flag 00) /
    None for silence, a foreign address, a bad CRC or a malformed flag —
    the core classify rule: corruption is silence, never consent."""
    if not resp or len(resp) < 4:
        return None
    packet = proto.parse_packet(resp)
    if packet is None or packet.address != address \
            or packet.command != command:
        return None
    try:
        return parse_ticket_data_flag(packet.data)
    except ValueError:
        return None


def apply_ticket_header(transport, address, target, protocol=None,
                        pace=SAS_POLL_FLOOR, sleep=time.sleep,
                        host_id=DEFAULT_SYSTEM_ID, report=None):
    """Push one hub ticket header to the machine. Returns (ok, detail).

    Wire plan (adjudicated 2026-07-09 from the on-disk SAS 6.02 text —
    the full citation lives at the builders in core/sas_tito_host.py):

      1. 0x7C Set Extended Ticket Data (§15.3) — the PRIMARY write:
         code 00 Location = propName, 01 Address 1 = line1, 02 Address 2
         = line2. Extended-validation hosts use 7C, its data takes
         precedence over 7D, and it has no positional side effects.
      1b. On a 7C ACK: 0x7D in its text-less form (host ID + the hub's
         expireDays byte, 00 = never) — 7C has no expiration slot, so
         this is the only host write for the printed-ticket expiration.
         Advisory: its verdict rides the detail but never fails a header
         that 7C already applied.
      2. 0x7D Set Ticket Data (§15.4) — the fallback, ONLY on 7C silence
         (an old/standard-validation machine that never learned 7C). Its
         positional layout forces a host ID (our system id) and the
         expiration byte alongside the same three text lines.

    A 7C NACK (flag 00) means the machine UNDERSTOOD and refused — no 7D
    escalation, honest failure verdict instead. titleCash has NO SAS
    mapping (6.02 offers only the restricted/debit titles, codes 10/20 —
    printing a cash title there would brand the WRONG tickets), so it is
    reported as skipped, never guessed onto the wire.

    ⭐ A BLANK line1/line2 IS SENT AS A SINGLE SPACE (changed 2026-07-26).
    Blanks used to be OMITTED under a "never push empty over existing machine
    config" rule (C1), and that was backwards for what operators actually
    hit: a field left blank in Options is not "leave the machine alone", it
    is "print nothing there". Omitting it leaves the EGM's FACTORY text
    standing, so a blank address line printed as "YOUR CITY, STATE ZIP" on
    real tickets (AJ, 2026-07-26).

    ⚠️ THE VALUE MATTERS, AND "" IS THE WRONG ONE. Per §15.3/§15.4 a
    ZERO-LENGTH element means "revert to default" on 7C and "do not change"
    on 7D — so pushing "" would have re-armed the very placeholder we are
    trying to kill, on the poll that takes precedence. `_ticket_ascii`
    refuses "" outright for exactly this reason. A single SPACE is the
    documented way to print an empty line, so that is what a cleared field
    becomes here. None still means "leave untouched" and is now unreachable
    from a configured header.

    propName is guarded non-empty upstream (parse_ticket_data_reply rejects
    a blank one), so this can never blank the whole header.
    Poll-thread only; one sleep(pace) separates consecutive polls."""
    proto = protocol or SASProtocol()
    loc = target["propName"]
    # "" -> " ": print an empty line. NEVER "" — that is 7C's revert-to-
    # default sentinel and would restore the factory placeholder.
    a1 = target["line1"] or " "
    a2 = target["line2"] or " "
    days = int(target.get("expireDays") or 0)
    note = (" · titleCash skipped: no SAS field for the cash ticket title "
            "(6.02 §15.3 has only restricted/debit titles)"
            if target.get("titleCash") else "")
    # "(blank)" is not cosmetic: a deliberately-cleared line and a line we
    # never sent look identical in a verdict that only lists names, and that
    # ambiguity is exactly what hid the YOUR-CITY-STATE-ZIP bug.
    sent = [f if (v or "").strip() else f"{f}(blank)"
            for f, v in (("propName", loc), ("line1", a1), ("line2", a2))
            if v is not None]
    fields = "+".join(sent)

    resp = transport.transact(build_set_extended_ticket_data(
        address, location=loc, address1=a1, address2=a2))
    flag = _ticket_set_flag(resp, address, CMD_SET_EXTENDED_TICKET_DATA,
                            proto)
    if flag is True:
        # 0x7C carried the text but has NO expiration slot — 0x7D's
        # host-id+expiration-only form (allow_no_text) is the one way to
        # set it, and §15.4 precedence means this 7D cannot disturb the
        # 7C text. Sent even for 0 (never expires): the hub value must WIN
        # over whatever a previous host once burned into the machine. Its
        # verdict rides the detail but never fails the header apply — an
        # old machine that NACKs/ignores a text-less 7D keeps its header.
        sleep(pace)
        resp = transport.transact(build_set_ticket_data(
            address, host_id=host_id, expiration_days=days,
            allow_no_text=True))
        eflag = _ticket_set_flag(resp, address, CMD_SET_TICKET_DATA, proto)
        edetail = {True: f" · expiration {days}d via 0x7D (ACK)",
                   False: f" · expiration {days}d 0x7D NACK — machine "
                          "refused (expiration unchanged)",
                   None: f" · expiration {days}d 0x7D silent — machine "
                         "may not honor host expiration"}[eflag]
        # ...and with long poll 7B, the poll SAS 6.02 §15.2 gives for it:
        # "Values set using long poll 7B take precedence over the
        # expiration field in long poll 7D" (audit item 39; the comment
        # above predates that text). Both are sent: 7D is what machines here
        # are known to take, 7B is what the document says wins. The answer
        # carries the expiry the machine will actually print, which is kept
        # as the baseline for TicketHeaderState.on_expiry_report.
        sleep(pace)
        ev = read_extended_validation_status(
            transport, address, proto,
            cashable_days=9999 if days == 0 else days,
            restricted_days=9999 if days == 0 else days)
        if ev is not None and ev.cashable_expiration_days is not None:
            edetail += (f" and 0x7B (machine reports "
                        f"{ev.cashable_expiration_days}d)")
            if report is not None:
                report["expiry"] = ev.cashable_expiration_days
        return True, f"applied {fields} via 0x7C (ACK){edetail}{note}"
    if flag is False:
        return False, ("0x7C NACK — the machine flagged the ticket data "
                       "invalid; no 0x7D fallback (it understood and "
                       f"refused){note}")

    sleep(pace)
    resp = transport.transact(build_set_ticket_data(
        address, host_id=host_id, expiration_days=days,
        location=loc, address1=a1, address2=a2))
    flag = _ticket_set_flag(resp, address, CMD_SET_TICKET_DATA, proto)
    if flag is True:
        return True, (f"applied {fields} + expiration {days}d via 0x7D "
                      f"fallback (0x7C unsupported/silent){note}")
    if flag is False:
        return False, ("0x7D NACK — the machine flagged the ticket data "
                       f"invalid (0x7C was silent){note}")
    return False, ("silence on both 0x7C and 0x7D — ticket header not "
                   f"applied yet (the satellite keeps trying){note}")


class HubIdentityGate:
    """Shared verified-flag for an AUTO-DERIVED (unproven) hub URL, so that
    EVERY satellite->hub POST — not just HubReporter's periodic snapshot,
    but HubTicketAuthority's /api/tito/* ticket traffic too — waits on the
    SAME identity probe before it ever leaves this process (lite-mode
    safety net; deploy/LITE_DEPLOY.md).

    HubReporter's probe (_looks_like_cabinet_hub, run on its own thread
    before its first report) is the only thing that ever sets `verified`;
    once True it stays True for the life of the process — no re-probing.
    allow() is what gets handed to HubTicketAuthority as allow_network.

    Constructed only in main() when hub_auto_derived is True; an explicit
    --hub is trusted outright and never gets a gate (both HubReporter and
    HubTicketAuthority receive None, which means "always allowed")."""

    def __init__(self):
        self.verified = False

    def allow(self):
        return self.verified


class HubReporter:
    """POSTs machine-state snapshots to the hub's /api/sas/report every
    REPORT_SEC (the protocol-agnostic floor: the hub's ONE Home UI shows
    G2S and SAS machines side by side). Runs as a daemon thread; failures
    are edge-logged (first failure + recovery), never per-cycle spam — a
    hub that's down must not flood the SMIB's journal (GR-01/02). The
    hub's reply carries a 'commands' list: the report cycle doubles as
    the hub->satellite command channel (legacy_bonus, handpay_reset).
    Since C2 it also carries the hub's switch state — "sasEnabled" (park/
    resume the poll loop) and "sysvalFallback" (answer 0x57 or not) —
    applied via on_settings; old hubs simply omit both keys.

    Threading contract: the SAS transport is NOT thread-safe, so this
    thread NEVER touches it. Commands land in pending_commands (deque —
    same lock-free two-thread pattern as recent_events) and the POLL
    thread drains + executes them between polls (stop_or_heartbeat);
    results ride back to the hub in the next snapshot()."""

    #: hub->SMIB queue bound. The hub delivers each command EXACTLY ONCE
    #: (its queue pops on reply, never re-sends), so a drop is a permanent
    #: loss — _take_commands refuses NEWEST-past-the-bound and logs each
    #: drop loudly rather than silently pushing out the oldest. Sized well
    #: above any real floor's burst (a tournament sequence is a handful).
    MAX_PENDING = 32
    #: SMIB->hub verdict ring bound. INVARIANT: >= MAX_PENDING. The hub's
    #: exactly-once delivery cuts BOTH ways — a verdict evicted before a
    #: report POST carries it is gone forever — and drain_hub_commands
    #: executes the ENTIRE pending queue in one pass, so an instant-result
    #: drain (parked refusals, malformed batch) can mint a whole queue's
    #: verdicts in microseconds, before the report thread wakes. A ring
    #: smaller than the queue silently evicts the oldest (the downstream
    #: half of the 8->32 pending bump). Headroom past MAX_PENDING covers
    #: satellite-originated records (aft_cashout) sharing this ring,
    #: including a hub-outage backlog.
    RESULTS_RING = MAX_PENDING + 16

    def __init__(self, hub_url, smib_id, port_path, address, poller, stats,
                 recent_events, store, sas_enabled=None, handpay_latch=None,
                 on_settings=None, ticket_header=None, verify_identity=False,
                 identity_gate=None):
        self.hub_base = hub_url.rstrip("/")
        self.url = self.hub_base + "/api/sas/report"
        # One persistent keep-alive connection to the hub (this report
        # thread is its sole caller) — urlopen re-dialed TCP for every
        # 1-4 Hz report.
        self._http = KeepAliveHTTPClient(self.url, timeout=4)
        self.smib_id = smib_id
        # This board's silicon serial tail, resolved ONCE (it cannot change
        # while we run) and reported as piTail. It is the hub's ONLY join key
        # between this leg and the RFID reader on the same Pi — smibId can't
        # serve (see _pi_serial_tail). None off a Pi, and then the key is
        # simply ABSENT from every report: an unidentified board, never a
        # guessed one.
        self.pi_tail = _pi_serial_tail()
        self.port_path = port_path
        self.address = address
        self.poller = poller
        self.stats = stats
        self.recent_events = recent_events
        self.store = store
        # Identity gate (lite-mode safety net — deploy/LITE_DEPLOY.md): when
        # True, self.url was AUTO-derived from the default gateway and is
        # NOT yet proven to be a real CabiNet hub. An explicit --hub URL
        # never sets this (the operator's word is trusted outright). Once
        # verified the flag flips permanently — no re-probing every cycle.
        self.verify_identity = verify_identity
        self._identity_verified = not verify_identity
        # Optional HubIdentityGate this reporter's probe also drives — when
        # given, a successful probe flips it too, unblocking any other
        # satellite traffic (namely HubTicketAuthority) gated on the SAME
        # identity check. None (bare/test constructions) = this reporter's
        # own verified flag is the only thing that changes.
        self.identity_gate = identity_gate
        # C2/C3 wiring (all optional so bare constructions keep today's
        # behavior): sas_enabled is main()'s park Event (set = polling),
        # handpay_latch the HandpayLatch, on_settings the applier for the
        # reply's sasEnabled/sysvalFallback keys (called with RAW values;
        # it alone decides what counts as a real bool), ticket_header the
        # TicketHeaderState (RAW reply "ticketData" in via on_reply,
        # {appliedRev, detail} out via snapshot).
        self.sas_enabled = sas_enabled
        self.handpay_latch = handpay_latch
        self.on_settings = on_settings
        self.ticket_header = ticket_header
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.failing = False
        self.stop = False
        self.pending_commands = collections.deque(maxlen=self.MAX_PENDING)
        self.command_results = collections.deque(maxlen=self.RESULTS_RING)
        # Event-driven verdict return (2026-07-22): the POLL thread sets this
        # when it deposits a fresh command result, so the report thread fires
        # the verdict the INSTANT it exists instead of waiting out the flat
        # REPORT_SEC. Shaves up to ~1s off every command round-trip and every
        # tournament stage handoff. Safe by the threading contract above —
        # the report thread is HTTP-only and never touches the SAS transport,
        # so no single-writer/tcdrain/never-flush-mid-frame rule is in play.
        self.result_ready = threading.Event()
        # monotonic stamp of the last command-channel activity (a command
        # received or a result produced) — drives the adaptive cadence. 0 =
        # long ago = idle = slow REPORT_SEC.
        self._last_activity = 0.0
        # Dedupe: the hub delivers each command exactly ONCE (its queue pops
        # on reply — it does NOT re-send until a result is echoed), so this
        # only guards a DUPLICATE delivery (e.g. a hub restart replaying an
        # already-seen id). Never size anything off a re-send assumption —
        # a lost command/verdict is lost for good (see MAX_PENDING /
        # RESULTS_RING above).
        self._seen_cmd_ids = collections.deque(maxlen=64)
        # Ticket-summary cache: recounting ~500 tickets under the store
        # lock every report is waste — rebuild only when the store's
        # revision moved. -1 never matches a real revision (they start at
        # 0), so the first snapshot always builds; a store without a
        # revision counter recounts every time, same as before.
        self._tickets_rev = -1
        self._tickets_summary = {"total": 0}

    def record_result(self, result):
        """Deposit a command result (poll thread) and wake the report thread
        so the verdict rides the NEXT snapshot immediately, not at the next
        flat 1s tick. The single seam every result path uses — add new ones
        here, never a bare command_results.appendleft."""
        self.command_results.appendleft(result)
        self._last_activity = time.monotonic()   # keep the cadence fast
        self.result_ready.set()

    def snapshot(self):
        st = self.poller.state
        now = time.monotonic()
        # C3: effective SAS state. While the hub has this machine disabled
        # the poll loop is parked, so st.online is a frozen pre-park value —
        # report offline (honest: we are not talking to the machine).
        enabled = (self.sas_enabled.is_set()
                   if self.sas_enabled is not None else True)
        with self.store.lock:
            rev = getattr(self.store, "revision", None)
            if rev is None or rev != self._tickets_rev:
                tickets = self.store.state.get("tickets", {})
                by_state = collections.Counter(
                    t.get("state") for t in tickets.values())
                self._tickets_summary = {"total": len(tickets),
                                         **dict(by_state)}
                self._tickets_rev = -1 if rev is None else rev
        snap = {
            "protocol": "SAS",
            "smibId": self.smib_id,
            "address": str(self.address),
            "port": self.port_path,
            "online": bool(st.online) and enabled,
            "lastSeenAgoSec": round(now - st.last_seen, 1)
                              if st.last_seen else None,
            # The machine is on and SAS is enabled, but it is not hearing
            # us: it is sending its loop-break chirp (see SASPoller._is_chirp).
            # Needs a few in a row, recently — one can collide with the first
            # poll after we have been quiet ourselves (a restart, a park).
            "chirping": bool(enabled and not st.online
                             and getattr(st, "chirp_run", 0) >= CHIRP_MIN_RUN
                             and now - st.last_chirp < CHIRP_FRESH_SEC),
            "polls": self.stats.get("polls", 0),
            "events": self.stats.get("events", 0),
            "meterChanges": self.stats.get("meter_changes", 0),
            # Keys per the REPORT KEY CONTRACT at POLLED_METERS: hex for
            # scalar polls, short labels for the flattened 0x0F composite.
            "meters": {meter_report_key(code): val for (a, code), val
                       in list(self.stats["last_meters"].items())[:64]
                       if a == self.address},
            "recentEvents": list(self.recent_events),
            "tickets": dict(self._tickets_summary),
            # AFT registration truth, cached by the poll thread (single
            # writer) and read here (single reader) — lock-free like meters.
            # None until the first cache read; the hub clamps + ingests it.
            "aft": self.stats.get("aft"),
            # machine-info + games census (denom code + identity + A0/51/56),
            # cached by the poll thread: armed at bringup, re-armed by an
            # offline drop / LP09 / 0x3C / 0x8C / read_machine_info — the
            # VALUE rides every report, the CONTENT refreshes on those
            # triggers (readAt/censusAt stamp actual parses). None until
            # read. denomCode is the machine's accounting denomination
            # code from long poll 1F; denomCodeCents is its value in Table C-4
            # (None for the sub-cent codes). The hub OFFERS it, the
            # operator confirms it.
            "machineInfo": self.stats.get("machineInfo"),
            "commandResults": list(self.command_results),
            # C3: both keys are ALWAYS present (pendingHandpay rides as
            # null when clear) so the payload shape is stable for the hub.
            "sasEnabled": enabled,
            "pendingHandpay": (self.handpay_latch.pending
                               if self.handpay_latch is not None else None),
            # v0.3.28: the handpay that ended last (how it ended, and the
            # machine's record of it), null until one has. Its `seq`
            # counts from this process's start; the hub books on
            # (since, amount), which a restart does not change.
            "lastHandpay": (self.handpay_latch.last
                            if self.handpay_latch is not None else None),
            # C2 ticket header: {"appliedRev": int|null, "detail": str}
            # in every state once wired (null on bare constructions).
            "ticketData": (self.ticket_header.snapshot()
                           if self.ticket_header is not None else None),
            # WHO WE RUN AS. deploy/update.py (on the hub) rsyncs the SAS tree
            # here during an update and needs an SSH login — hardcoding one was
            # wrong and assuming the hub's own is only a guess: an operator may
            # well have renamed the account before deploying. So report it and
            # let the hub use the truth. Old hubs simply ignore the extra key.
            "sshUser": getpass.getuser(),
            "startedAt": self.started_at,
        }
        # WHICH PHYSICAL BOARD THIS LEG RUNS ON. Off a Pi the key is omitted
        # entirely rather than sent null: an absent tail is the honest "we
        # cannot identify this board", and the hub then stores nothing instead
        # of a guess. Old hubs ignore the extra key.
        if self.pi_tail:
            snap["piTail"] = self.pi_tail
        return snap

    def _take_commands(self, reply_body: bytes) -> None:
        """Parse the hub's report reply and queue fresh commands for the
        poll thread. Malformed replies are ignored (a hub that answers
        200-with-garbage must not flip the edge-logged failure state)."""
        try:
            data = json.loads(reply_body or b"{}")
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        # C2: the hub's switch state rides the same reply as the command
        # channel. Values pass through RAW — the applier (main()'s
        # apply_hub_settings) honors EXACT bools only, so junk ("false",
        # 0, null) or an old hub omitting the keys changes nothing. Guarded
        # like the rest of ingest: a raising applier must not flip the
        # edge-logged failure state.
        if self.on_settings is not None:
            try:
                self.on_settings(data.get("sasEnabled"),
                                 data.get("sysvalFallback"))
            except Exception:                       # noqa: BLE001
                pass
        # C2: the ticket-header target rides the same reply (present ONLY
        # when the hub has a propName set). RAW value in — the state's
        # exact-shape guard (parse_ticket_data_reply) decides what counts;
        # junk or an absent key changes nothing, and a raising ingest must
        # not flip the edge-logged failure state.
        if self.ticket_header is not None:
            try:
                self.ticket_header.on_reply(data.get("ticketData"))
            except Exception:                       # noqa: BLE001
                pass
        commands = data.get("commands", [])
        if not isinstance(commands, list):
            return
        # The hub delivers each command exactly ONCE (its queue pops on
        # reply), so anything this side declines to hold is LOST — and a
        # deque push-out or a silent [:MAX_PENDING] slice loses them with
        # no record (live-hit by the 11-command test batch 2026-07-22:
        # two commands vanished traceless). No silent caps: take only
        # what fits and SHOUT about the rest; MAX_PENDING is sized so a
        # real floor never gets near it.
        dropped = 0
        for cmd in commands:
            if not isinstance(cmd, dict):
                continue
            cmd_id = cmd.get("id")
            if not isinstance(cmd_id, str) or not cmd_id:
                continue
            if cmd_id in self._seen_cmd_ids:
                continue          # duplicate delivery (hub restart) — done
            if len(self.pending_commands) >= self.MAX_PENDING:
                dropped += 1
                logger.error("⚠️ command DROPPED (pending full at {}): "
                             "id={} type={} — the hub will never re-send "
                             "it", self.MAX_PENDING, cmd_id,
                             cmd.get("type"))
                continue
            self._seen_cmd_ids.append(cmd_id)
            self.pending_commands.append(cmd)
            # a real queued command opens the fast-cadence window: more are
            # likely coming (a tournament sequence) and the verdict wants a
            # prompt next report to ride back on
            self._last_activity = time.monotonic()

    def run(self):
        while not self.stop:
            # Identity gate (lite-mode safety net): an auto-derived hub URL
            # is unproven until it answers /api/status like a real CabiNet
            # host. Probed once on the reporter thread, before its first
            # POST — never touches the SAS transport. A URL that never
            # verifies never reports (fail closed): silently posting machine
            # state to whatever happens to be at the router's IP is worse
            # than not reporting at all.
            if self.verify_identity and not self._identity_verified:
                if _looks_like_cabinet_hub(self.hub_base):
                    self._identity_verified = True
                    self.failing = False
                    if self.identity_gate is not None:
                        self.identity_gate.verified = True
                    logger.info("hub identity CONFIRMED — {} answers like a "
                                "CabiNet host, reporting begins",
                                self.hub_base)
                else:
                    if not self.failing:
                        self.failing = True
                        logger.warning(
                            "auto-derived hub {} does not look like a "
                            "CabiNet host — NOT reporting (lite deployment? "
                            "pass --hub http://<host-ip>:8081 in the unit / "
                            "setup script); retrying quietly every {}s",
                            self.hub_base, REPORT_SEC)
                    time.sleep(REPORT_SEC)
                    continue
            # Clear BEFORE the snapshot: a result already in command_results
            # rides THIS report and its stale set is cleared; a result the
            # poll thread deposits during/after the POST re-sets the event and
            # cuts the wait short — so no verdict is ever missed or double-
            # waited. Idle cycles still time out at REPORT_SEC (normal cadence,
            # dormancy law holds — nothing fires without real pending work).
            self.result_ready.clear()
            try:
                body = json.dumps(self.snapshot()).encode()
                status, reply = self._http.post_json(body)
                if not 200 <= status < 300:
                    # urlopen raised on error statuses; keep that edge
                    raise OSError(f"HTTP {status}")
                self._take_commands(reply)
                if self.failing:
                    self.failing = False
                    logger.info("hub reporting RECOVERED ({})", self.url)
            except Exception as e:
                if not self.failing:
                    self.failing = True
                    logger.warning("hub report failed ({}: {}) — will keep "
                                   "retrying quietly every {}s",
                                   self.url, e, REPORT_SEC)
            self.result_ready.wait(self._report_wait())

    def _report_wait(self):
        """The cadence for the next report: fast while a command sequence is
        in flight (recent activity), slow when idle. A DOWN hub always waits
        the full slow cadence — never burst-retry a dead endpoint (GR-01/02
        quiet-journal). The event still cuts any wait short for a verdict."""
        if self.failing:
            return REPORT_SEC
        if time.monotonic() - self._last_activity < FAST_WINDOW_SEC:
            return FAST_REPORT_SEC
        return REPORT_SEC


def open_port(path, mock, address, protocol):
    """Open the transport, retrying forever on failure. A backup channel
    whose HAT isn't installed yet must wait, not crash-loop the unit."""
    if mock:
        from tools.sas_bench_poll import make_mock_machine
        from transport.serial.sas_serial import MockSASSerialPort
        logger.info("mock machine on address {} (self-test, no hardware)",
                    address)
        return MockSASSerialPort(make_mock_machine(protocol, address))
    from transport.serial.sas_serial import SASSerialPort
    while True:
        try:
            port = SASSerialPort(path)
            logger.info("{} open @ 19200 8-mark/space-1, low-latency {}",
                        path, "ON" if port.low_latency else "N/A")
            return port
        except Exception as e:
            logger.warning("cannot open {} ({}) — retrying in {}s "
                           "(HAT not installed yet is fine)",
                           path, e, OPEN_RETRY_SEC)
            time.sleep(OPEN_RETRY_SEC)


# --- per-denomination write safety -----------------------------------------
# Table C-4 player-denomination codes, ascending, 0x00 excluded (00 is the
# preamble's "default response" selector, never a real denomination).
DENOM_SWEEP_CODES = tuple(sorted(c for c in DENOM_CODE_CENTS if c))


def read_enabled_player_denoms(transport, address, protocol,
                               sleep=time.sleep, pace=SAS_POLL_FLOOR):
    """LP B2 (§16.4, Table 16.4) — the machine's OWN list of enabled player
    denominations, as Table C-4 codes. Returns (codes, detail):
    codes is None when the machine did not answer a parseable B2 frame.

    Silence here is NOT "unsupported" — §4.4, ENGLISH 6.02
    verbatim: "If a gaming machine receives a long poll it does not support, it
    must ignore the long poll and not NACK it. It is the responsibility of the
    host to determine which long polls are supported by the gaming machine."
    The host cannot distinguish "ignored" from "not implemented". Report it as
    UNANSWERED."""
    sleep(pace)
    reply = transport.transact(build_meter_poll(address, 0xB2))
    if not reply:
        return None, "B2 unanswered (silence)"
    if len(reply) == 2 and reply[1] == 0x00:
        return None, "B2 answered BUSY (§4.1 [addr][00])"
    pkt = protocol.parse_packet(reply)
    if pkt is None or pkt.address != address or pkt.command != 0xB2:
        return None, f"B2 reply not a B2 frame: {reply.hex(' ')}"
    try:
        return parse_enabled_player_denoms(pkt.data), \
            f"B2 answered: {reply.hex(' ')}"
    except ValueError as e:
        return None, f"B2 parse failed ({e}): {reply.hex(' ')}"


def denom_disable_guard(transport, address, protocol, game, denom,
                        sleep=time.sleep, pace=SAS_POLL_FLOOR):
    """⛔ THE STRANDING GUARD. Answers ONE question before any per-denom
    DISABLE reaches the wire: would this write leave the cabinet with no
    denomination a player can play?

    WHY IT EXISTS — and why it is not a spec rule. Two independent exhaustive
    walks of the SAS 6.02 text found NO requirement that a denomination or a
    game stay enabled; the spec says the opposite direction is legal — §16,
    ENGLISH 6.02 verbatim: "A multi-denom gaming machine
    can be configured such that only one player denomination is enabled." The
    rule is the OWNER'S machine/jurisdictional knowledge: at
    least one denomination must remain active, the machine itself will refuse a
    change that strands it, and "there are other ways to disable the machine".
    So this guard is a HOST-side courtesy — it must never be described as a SAS
    requirement, and it is NOT the explanation for any refusal the machine
    issues on its own (notably it does not explain the 2026-07-25 error 04,
    which also came back for 5c while seven other denominations stayed active).

    Evidence order — computed LIVE every time, never from a cached census:
      1. LP B2 (§16.4): the machine's own enabled-denomination list. Refuse iff
         the target is the ONLY entry.
      2. If B2 is unanswered: a B0+56 sweep for a SECOND denomination at which
         `game` is enabled, short-circuiting on the first hit (on a cabinet
         with several live denominations this costs one or two polls, not 31).
      3. If neither produced evidence: REFUSE. We cannot prove the write is
         safe, and an unprovable write against the owner's hard rule is not a
         write we get to make.

    Returns a dict: {allow, basis, detail, enabledDenoms, otherDenom}."""
    codes, b2_detail = read_enabled_player_denoms(
        transport, address, protocol, sleep=sleep, pace=pace)
    if codes is not None:
        if denom not in codes:
            return {"allow": True, "basis": "B2", "enabledDenoms": codes,
                    "otherDenom": None,
                    "detail": (f"{b2_detail} -> denom 0x{denom:02X} is not in "
                               "the machine's enabled player-denomination "
                               "list, so this write cannot strand it")}
        if len(codes) <= 1:
            return {"allow": False, "basis": "B2", "enabledDenoms": codes,
                    "otherDenom": None,
                    "detail": (f"{b2_detail} -> denom 0x{denom:02X} is the "
                               "machine's ONLY enabled player denomination; "
                               "disabling the game there would leave the "
                               "machine with no active denomination")}
        others = [c for c in codes if c != denom]
        return {"allow": True, "basis": "B2", "enabledDenoms": codes,
                "otherDenom": others[0],
                "detail": (f"{b2_detail} -> {len(codes)} enabled player "
                           f"denominations; 0x{others[0]:02X} survives")}
    # --- fallback: prove a SECOND live denomination with B0+56 --------------
    observed = 0
    for code in DENOM_SWEEP_CODES:
        if code == denom:
            continue
        sleep(pace)
        try:
            frame = protocol.build_multidenom_poll(address, code, 0x56)
        except ValueError:
            continue
        dec = protocol.parse_multidenom_response(
            address, transport.transact(frame), expect_denom=code)
        if dec["outcome"] != "data" or dec["baseCommand"] != 0x56:
            continue
        try:
            games = [g for g in parse_enabled_game_numbers(dec["data"]) if g]
        except ValueError:
            continue
        observed += 1
        # game 0000 addresses THE GAMING MACHINE (§2.2.2.3), not a game, so
        # "does this denomination survive?" becomes "does the player still
        # have ANY game here?". For a real game number it is that game.
        survives = bool(games) if game == 0 else game in games
        if survives:
            what = ("play" if game == 0 else f"game {game}")
            return {"allow": True, "basis": "B0+56", "enabledDenoms": None,
                    "otherDenom": code,
                    "detail": (f"{b2_detail}; B0+56 sweep found {what} still "
                               f"available at denom 0x{code:02X}, which "
                               "survives this write")}
    if observed:
        what = ("any enabled game" if game == 0 else f"game {game}")
        return {"allow": False, "basis": "B0+56", "enabledDenoms": None,
                "otherDenom": None,
                "detail": (f"{b2_detail}; a B0+56 sweep of {observed} "
                           f"denomination(s) found {what} at NO "
                           f"denomination other than 0x{denom:02X} — "
                           "disabling it there would leave the machine with "
                           "no active denomination")}
    return {"allow": False, "basis": "none", "enabledDenoms": None,
            "otherDenom": None,
            "detail": (f"{b2_detail}; the B0+56 fallback sweep produced no "
                       "usable answer either. REFUSING: with no evidence "
                       "about the machine's other denominations this write "
                       "cannot be shown safe. Enables are unaffected.")}


def _gateway_hub_url(port=8081, fallback="http://192.168.50.2:8081"):
    """Derive the hub URL from the IPv4 default gateway (/proc/net/route).

    Two-mode story: in FULL deployment the hub owns the isolated slot VLAN
    and IS both the DHCP server and the default gateway, so a SAS SMIB can
    find it with no hardcoded IP — the assumption this function encodes. In
    LITE deployment (deploy/LITE_DEPLOY.md — the host is a plain server on
    someone's existing LAN) the default gateway is just their router, and
    this function would happily hand back the router's URL. That is why a
    URL derived here is never trusted blindly: see _looks_like_cabinet_hub
    and HubReporter's verify_identity gate, which probe it before the first
    report and skip reporting (loudly, in the journal) if it doesn't answer
    like a CabiNet host. Used only when --hub is the literal 'auto' (omitting
    --hub still means NO reporting, the dev/smoke default). Falls back to the
    known hub IP with no default route; HubReporter is late-bound + retry-
    forgiving, so a late gateway just starts working."""
    # Dual-homed satellites have TWO default routes (wired + Wi-Fi) — pick the
    # LOWEST-METRIC one (the kernel's preferred egress = wired), never the first
    # line seen, or a Zero could report over the flaky Wi-Fi leg.
    best_ip = None
    best_metric = None
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            for line in f.readlines()[1:]:
                fields = line.split()
                if len(fields) < 7:
                    continue
                dest, gw, flags, metric = (fields[1], fields[2],
                                           int(fields[3], 16), int(fields[6]))
                if dest == "00000000" and (flags & 0x2):   # default + gateway
                    if best_metric is None or metric < best_metric:
                        best_metric = metric
                        best_ip = socket.inet_ntoa(
                            struct.pack('<L', int(gw, 16)))
    except (OSError, ValueError):
        pass
    return f"http://{best_ip}:{port}" if best_ip else fallback


def _pi_serial_tail():
    """The last 6 hex of the Pi's hardware serial (/proc/cpuinfo 'Serial'), or
    None off a Pi. Byte-for-byte Companion._pi_serial_tail: the SAS leg and the
    RFID reader running on the SAME board MUST derive the same string, because
    that string is the only thing the hub can join them on.

    Split out of _default_smib_id (which keeps calling it) so the tail can ride
    the report as `piTail`. The smibId cannot stand in for it: it bakes a
    `smib-` prefix in AND falls back to the hostname, so a hand-named leg like
    smib-bb2 carries no recoverable tail."""
    try:
        with open("/proc/cpuinfo", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("Serial"):
                    val = line.split(":", 1)[1].strip().lower()
                    val = val.lstrip("0") or "0"
                    return val[-6:]
    except OSError:
        pass
    return None


# Memory-protection cap on the probe's response body. Deliberately generous
# — NOT the few-KB cap a naive gate would reach for: /api/status is the
# FULL floor snapshot (associations, meters, recent events) and can
# legitimately run into the hundreds of KB on a live floor. A small cap
# would TRUNCATE a real hub's valid JSON and make the gate falsely REJECT
# it — silently refusing to report is worse than the memory this guards
# against. 4MB is "this obviously isn't a real /api/status reply" territory,
# not "the floor is busy today" territory.
_PROBE_MAX_BYTES = 4 * 1024 * 1024


def _looks_like_cabinet_hub(base_url, timeout=2.0):
    """Identity gate for an AUTO-DERIVED hub URL (see _gateway_hub_url):
    GET base_url + '/api/status?slim=1' (the slim variant: ~70 KB
    against ~3 MB for the full floor snapshot, which would cross
    _PROBE_MAX_BYTES on a busy floor and falsely reject a REAL hub — live
    hub measured 2026-09-19) and require HTTP 200 with a JSON body that
    carries a top-level '_engine' key — only a real CabiNet host answers
    that shape. In full-mode deployment the gateway genuinely IS the hub, so
    this always passes; on a home/office LAN (lite mode — the gateway is
    the user's own router) it correctly fails instead of quietly reporting
    machine state into the void. stdlib-only (urllib.request); never
    raises — any failure (refused, timeout, non-200, bad JSON, missing key,
    oversized body — see _PROBE_MAX_BYTES) returns False."""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/api/status?slim=1")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            body = resp.read(_PROBE_MAX_BYTES + 1)
            if len(body) > _PROBE_MAX_BYTES:
                return False
            data = json.loads(body)
        return isinstance(data, dict) and "_engine" in data
    except Exception:                                    # noqa: BLE001
        return False


def _default_smib_id():
    """smib-<pi-serial-tail> on a Pi, else the hostname — the SAS half of the
    ONE-identical-image story (mirrors Companion.default_companion_id). Two
    identical SAS cards share a hostname, so a hostname-based smibId would
    collide their floor legs on the hub; the silicon serial is unique per
    board and needs no operator input.

    ⚠️ MIGRATION: this CHANGED the default from socket.gethostname(). A SMIB
    whose leg identity came from its hostname (e.g. smib-bb2, whose hostname is
    literally "smib-bb2" — NOT a pinned --smib-id) will RENAME its floor leg
    (smib-bb2/1 -> smib-<serial>/1) if this code is deployed there and the
    service restarts, orphaning its sasLink / nickname / AFT registration /
    reader co-location. Such a board must be PINNED with an explicit
    `--smib-id <its-current-name>` in its unit BEFORE any redeploy (an explicit
    --smib-id always wins). New flagless golden-image cards are unaffected."""
    tail = _pi_serial_tail()
    return f"smib-{tail}" if tail else socket.gethostname()


def main():
    ap = argparse.ArgumentParser(
        description="SAS backup-channel host (validated poller + TITO)")
    ap.add_argument("port", nargs="?",
                    help="serial device, e.g. /dev/ttyAMA0 (Pi 5 header UART)")
    ap.add_argument("--address", type=int, default=1,
                    help="machine SAS address (1-127, operator-menu setting)")
    ap.add_argument("--interval", type=float, default=0.2,
                    help="general-poll cadence (default 200ms = the SAS "
                         "floor; never below 0.2 for unknown firmware)")
    ap.add_argument("--mock", action="store_true",
                    help="in-memory machine self-test (no hardware)")
    ap.add_argument("--max-polls", type=int, default=None,
                    help="stop after N polls (smoke tests); default: forever")
    ap.add_argument("--hub", default=None,
                    help="hub base URL to report state to (the G2S host, "
                         "e.g. http://192.168.50.2:8081 from a Zero SMIB or "
                         "http://127.0.0.1:8081 co-located). Pass 'auto' for "
                         "zero-config (derive http://<default-gateway>:8081 — "
                         "the hub is the gateway). Omitted = no reporting")
    ap.add_argument("--smib-id", default=_default_smib_id(),
                    help="identity in the hub's floor registry (default: "
                         "smib-<pi-serial-tail> so one identical SAS image "
                         "self-names per board; override to pin a name)")
    ap.add_argument("--aft-key", default=None,
                    help="AFT registration key as 40 hex chars (20 bytes); "
                         "default: the built-in rig key. A RAM-cleared "
                         "machine is keyless, so the host always supplies it.")
    ap.add_argument("--aft-pos", type=int, default=1,
                    help="AFT POS id (host constant, 4-byte wire field; "
                         "default 1 = the BB2 live-proven value)")
    args = ap.parse_args()

    # Zero-config hub discovery: 'auto' derives the gateway (= the hub). A
    # real URL passes through; omitting --hub still means no reporting.
    # hub_auto_derived is provenance for HubReporter's identity gate — an
    # EXPLICIT --hub URL is trusted outright (the operator typed it), an
    # auto-derived one is only ever the default-gateway GUESS and must be
    # probed before the first report (see _looks_like_cabinet_hub).
    hub_auto_derived = args.hub == "auto"
    if hub_auto_derived:
        args.hub = _gateway_hub_url()
        logger.info("--hub auto -> {}", args.hub)
    # Shared identity gate (lite-mode safety net): when the URL is a GUESS,
    # both satellite->hub channels — HubReporter's periodic state POSTs
    # AND HubTicketAuthority's /api/tito/* ticket POSTs — hold everything
    # until HubReporter's probe (run once, on its own thread) confirms the
    # URL. An explicit --hub is trusted outright: no gate, no probing.
    hub_gate = HubIdentityGate() if hub_auto_derived else None

    if args.aft_key:
        try:
            aft_key = bytes.fromhex(args.aft_key)
        except ValueError:
            ap.error("--aft-key must be hex (40 chars = 20 bytes)")
        if len(aft_key) != 20:
            ap.error(f"--aft-key must be exactly 20 bytes, got {len(aft_key)}")
    else:
        aft_key = DEFAULT_AFT_KEY
    if not 0 <= args.aft_pos < 2 ** 32:
        ap.error("--aft-pos must be 0..4294967295")
    aft_pos = int(args.aft_pos).to_bytes(4, "little")

    if not (1 <= args.address <= 127):
        ap.error(f"--address must be 1..127 (got {args.address})")
    if not args.mock and not args.port:
        ap.error("either a serial port or --mock is required")
    if args.interval < 0.2 and not args.mock:
        logger.warning("--interval {}s is below the 200ms SAS floor; a real "
                       "machine may ignore polls this fast", args.interval)

    protocol = SASProtocol()
    # Every poll this host sends goes through the link-rules guard (see
    # core/sas_implied_ack.py): an answered poll is ACKed before the same
    # poll is sent again (SAS 6.02 §3.1-3.2; an A560 goes silent on the
    # third un-ACKed 0x73), a sync poll leads after a silence (§3.3), and
    # polls to the machine are held to the polling rate (§2.3.3). The rate
    # starts at 200 ms; the games census lowers it to 40 ms when the
    # machine's A0 answer says it may be.
    port = ImpliedAckTransport(
        open_port(args.port, args.mock, args.address, protocol),
        poll_gap=SAS_POLL_FLOOR)

    # ---- state-edge callbacks: log transitions, never per-poll noise ------
    stats = {"events": 0, "meter_changes": 0, "last_meters": {}}
    recent_events = collections.deque(maxlen=20)   # newest-first, for the hub

    # C3 switch state — owned HERE (sas_host), not by the poller core. The
    # Event is the park flag the poll thread checks in stop_or_heartbeat
    # (see the park loop there for why SASPoller needed no change); set =
    # polling. Boots ENABLED until the hub's report reply says otherwise.
    sas_enabled = threading.Event()
    sas_enabled.set()
    hp_latch = HandpayLatch(           # the HANDPAY banner state (C3)
        denom_cents=lambda: (stats.get("machineInfo") or {})
        .get("denomCodeCents"))
    ticket_header = TicketHeaderState()  # the C2 ticket-header push state

    # Machine-info + games-census scheduler (poll-thread only: the event
    # callback below and the census block in stop_or_heartbeat both run on
    # the poll thread — no lock needed). "at" is the next-attempt time
    # (monotonic): 0.0 = due now (bringup / re-armed), None = the last read
    # succeeded — IDLE until something says the data changed. Re-armers:
    # an offline drop (machine swap / reconnect), an LP09 game toggle, a
    # 0x3C/0x8C machine event (on_typed_event), and the hub's
    # read_machine_info command. Never a free-running refresh timer, so
    # the dormancy law holds.
    machine_info_read = {"at": 0.0}

    def on_online(addr):
        logger.info("🎰 SAS machine ONLINE at address {}", addr)
        # C2: a rejoin re-arms ONE ticket-header attempt for a rev that
        # failed in the previous online session (poll-thread callback).
        ticket_header.on_online()

    def on_offline(addr):
        logger.warning("SAS machine OFFLINE at address {} (5+ silent polls)",
                       addr)

    def on_typed_event(addr, info):
        stats["events"] += 1
        hp_latch.on_exception(info.code)   # C3 latch: 0x51 sets, 0x52 clears
        # 0x3C "operator changed configuration" / 0x8C "game selected" is
        # the machine ANNOUNCING that the games/denom census data just
        # changed — re-arm the paced census re-read. (The old code logged
        # these and kept serving a stale census until an offline drop or a
        # restart: AJ flips a game at the operator menu, the hub tile and
        # Games modal lie for days.) Scheduled MACHINE_INFO_SETTLE_SEC out
        # so an event burst coalesces into one re-read after the last one.
        if getattr(info, "event", "") in ("config_changed", "game_selected"):
            machine_info_read["at"] = (time.monotonic()
                                       + MACHINE_INFO_SETTLE_SEC)
        # The machine saying its own setup changed is also the moment to
        # send the ticket header again: a RAM-cleared machine raises exactly
        # these while it is being set up, and it may not answer the
        # ticket-data polls before (see TicketHeaderState). Not
        # "game_selected": a player raises that every time they pick a game.
        if getattr(info, "event", "") in TICKET_HEADER_LOST_EVENTS:
            ticket_header.on_machine_event(lost=True)
        name = getattr(info, "name", "") or ""
        logger.info("🔔 addr {} exception 0x{:02X} {}", addr, info.code, name)
        recent_events.appendleft({
            "code": f"0x{info.code:02X}", "label": name,
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")})

    # Meter ingest: on_meter deliveries (scalars + the 0x0F composite dict)
    # flatten into stats["last_meters"] via ingest_meter_reading — see the
    # REPORT KEY CONTRACT at POLLED_METERS.
    on_meter = feed_handpay_latch(make_on_meter(stats), hp_latch)

    def on_handpay_reset(addr, result):
        logger.info("🔑 addr {} handpay reset: {}", addr, result)

    def on_handpay_info(addr, info):
        # The poll loop collected a queued handpay record (LP 0x1B) in response
        # to exception 0x51 — this is what drains the machine's handpay queue
        # and stops the endless 0x51 stream (§7.8.1). Layout is unadjudicated;
        # log the RAW record for bench capture and surface it on the tape.
        logger.info("🧾 addr {} handpay info collected (0x1B): {} "
                    "[{} record bytes]", addr, info.raw.hex(), len(info.data))
        hp_latch.on_info(parse_handpay_record(info.data))
        recent_events.appendleft({
            "code": "0x1B", "label": "handpay info collected (queue drained)",
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")})

    poller = SASPoller(port, address=args.address, protocol=protocol,
                       meters=list(POLLED_METERS),
                       on_online=on_online, on_offline=on_offline,
                       on_typed_event=on_typed_event, on_meter=on_meter,
                       on_handpay_reset=on_handpay_reset,
                       on_handpay_info=on_handpay_info)


    def on_system_validation(addr, result):
        # Edge-triggered (once per 0x57 serviced/rejected/timeout), not per
        # poll — the responder runs inline on the poll thread's typed-event
        # path, so this only fires when a cash-out is actually validated.
        logger.info("🎟️ addr {} system-validation {}: {}",
                    addr, result.outcome.value, result.detail)
        recent_events.appendleft({
            "code": "0x57", "label": f"system-validation {result.outcome.value}",
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")})

    def on_validation_seeded(addr, result):
        # Edge-triggered: the EGM raised 0x3F "validation ID not configured"
        # (enhanced validation, e.g. after a RAM clear) and we auto-sent the
        # one-time 0x4C seed. ACCEPTED = tilt cleared; the EGM now self-mints
        # its own validation numbers with no per-cashout host round-trip.
        ok = getattr(result, "ok", False)
        logger.info("🎟️ addr {} enhanced validation-ID {}: {}", addr,
                    "SEEDED" if ok else "seed ignored",
                    getattr(result, "detail", result))
        # A machine that had no validation ID holds no ticket text of ours
        # (SAS 6.02 §15: it went back to its defaults when its validation
        # configuration was cancelled). Send ours now that it has been
        # given one. Seeds are 5 s apart at the least (seed cooldown).
        ticket_header.on_machine_event(lost=True)
        recent_events.appendleft({
            "code": "0x4C",
            "label": f"validation-id {'seeded' if ok else 'ignored'}",
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")})

    # hub.db phase 2: with a hub, the HUB is the ticket authority — mints,
    # adjudications and closes go to /api/tito/* so a ticket printed here
    # redeems on any machine on the floor (and an AVP voucher redeems HERE).
    # The local JSON store stays underneath as the forensic copy + the safe
    # fallback (sid-02 mints, journaled closes) when the hub is unreachable.
    # Without --hub (bench/mock runs) the plain local store is the authority,
    # exactly as before.
    if args.hub:
        store = HubTicketAuthority(
            args.hub, args.smib_id, TicketStore(),
            allow_network=(hub_gate.allow if hub_gate is not None else None))
        logger.info("ticket authority: HUB {} (local store is fallback/"
                    "journal)", args.hub)
    else:
        store = TicketStore()   # SAS/data/sas_ticket_state.json (auto-created)
    tito_host = SASTITOHost(
        poller, store,
        on_ticket_issued=lambda a, r: note_ticket_capture(
            a, r, recent_events),
        on_redemption=lambda a, r: logger.info(
            "🎫 addr {} ticket redemption: {}", a, r),
        on_system_validation=on_system_validation,
        on_validation_seeded=on_validation_seeded,
        machine_id=validation_machine_id(args.smib_id, args.address))
    if hasattr(store, "while_waiting"):
        # The hub is the ticket authority: while a ticket call to it is
        # out, keep polling the machine (SAS 6.02 §4.3;
        # HubTicketAuthority._ask). The plain local store answers at once
        # and has no such hook.
        store.while_waiting = tito_host.keep_polling

    # AFT host-cashout (EGM_TO_HOST) arm state — the machine->wallet RETURN
    # leg (the peer of the host->EGM fund push). Every field is touched ONLY
    # on the poll thread (the arm command drains there, on_cashout_request
    # fires there off the general-poll FIFO, and the between-polls handler
    # runs there), so no lock is needed — the same single-writer discipline
    # as stats["aft"]/stats["last_meters"]. "armed" gates whether a machine's
    # 0x6A cash-out request is answered (an UNARMED 0x6A is left to the
    # machine's own default — a ticket — never silently pulled); "accountId"
    # is echoed to the hub so the confirmed completion credits the right
    # wallet; "pending" hands a raised 0x6A to handle_cashout_if_pending()
    # between polls (never a re-entrant transact inside the exception cb).
    cashout_state = {"armed": False, "pending": False, "accountId": None,
                     "code": CASHOUT_REQUEST}
    # The cash-out pull waiting to be tried again (see PullRetry). Poll
    # thread only, like cashout_state.
    pull_retry = PullRetry()

    def on_cashout_request(addr, code):
        # Machine raised an AFT host-cashout request off the general poll:
        # 0x6A, the cash-out button, or 0x6B, a win to be cashed out. EVERY
        # one is answered (answer_cashout_request): taken when armed,
        # declined when not, so the machine never waits out its eight
        # seconds. Setting a flag is the whole job here (the transport is
        # mid-exchange in the exception callback — never transact from
        # inside it); the machine repeats the exception every 800 ms, so
        # only the first of a burst is logged.
        if not cashout_state["pending"]:
            logger.info("🏦 addr {} host-cashout request 0x{:02X} — {}, "
                        "answering between polls", addr, code,
                        "armed" if cashout_state["armed"] else "not armed")
        cashout_state["pending"] = True
        cashout_state["code"] = code

    # AFT auto-registration host (the 🎫 register path). Built with NO asset —
    # auto_register() READS the operator-set asset off the machine and
    # registers the fixed rig key against it; the response key is then adopted
    # for any later transfer. Constructed AFTER SASTITOHost so both chain
    # poller.on_typed_event (each forwards prev) and TITO events still fire.
    # on_cashout_request wires the machine-initiated host-cashout (0x6A) path.
    # The transfer in flight is written down before it is sent and kept
    # until the machine has given its final status (open_transfer.py). A
    # mock run keeps it in memory, so tests and bench runs leave no file.
    aft_journal = OpenTransferJournal(
        None if args.mock else
        str(Path(__file__).resolve().parent / "data"
            / "aft_open_transfer.json"))
    if aft_journal.corrupt:
        logger.warning("🏦 AFT: the open-transfer file could not be read "
                       "({}) and was set aside — check the machine's meters "
                       "against the hub for a transfer with no result",
                       aft_journal.corrupt)
    if aft_journal.current:
        logger.warning("🏦 AFT: transfer {} ({}c, started {}) had no final "
                       "status when this satellite last stopped — asking the "
                       "machine", aft_journal.current["txnId"],
                       aft_journal.current["cents"],
                       aft_journal.current["startedAt"])
    # Whether this machine has refused a registration key of all zeros
    # (AFTHost.transfer). Remembered across restarts so it is not sent
    # them, and does not refuse them, again each time; in memory on a mock
    # run.
    aft_key_mode = KeyModeStore(
        None if args.mock else
        str(Path(__file__).resolve().parent / "data" / "aft_key_mode.json"))
    aft_host = AFTHost(poller, asset_number=None, registration_key=aft_key,
                       pos_id=aft_pos, sleep=time.sleep,
                       on_cashout_request=on_cashout_request,
                       journal=aft_journal, key_mode=aft_key_mode)
    logger.info("AFT register ready: rig key fp {} · POS {}",
                aft_key.hex()[:12], args.aft_pos)
    if aft_key_mode.mode == KEY_MODE_MACHINE:
        logger.info("🏦 AFT: this machine refused a registration key of all "
                    "zeros (status {}, {}); its transfers carry its own key",
                    aft_key_mode.status or "?", aft_key_mode.since or "?")
    else:
        logger.info("🏦 AFT: transfers carry a registration key of all "
                    "zeros (SAS 6.02 8.1)")

    def apply_hub_settings(enabled, sysval):
        """Apply the C2 report-reply keys. Runs on the REPORTER thread;
        both targets are single atomic writes the poll thread reads (the
        Event and a bool attribute), so no lock is needed. Only an EXACT
        bool applies — absent keys or junk ("false", 0, null) from an old
        or confused hub change NOTHING. Each real flip logs ONCE; the
        steady-state reply echo every REPORT_SEC is silent."""
        if isinstance(enabled, bool) and enabled != sas_enabled.is_set():
            if enabled:
                sas_enabled.set()
                logger.info("🔌 SAS ENABLED by hub — resuming the poll loop")
            else:
                sas_enabled.clear()
                logger.info("🔌 SAS DISABLED by hub — parking the poll loop "
                            "(port stays open, no wire traffic until "
                            "re-enabled in Settings)")
        if isinstance(sysval, bool) and sysval != tito_host.auto_service:
            # SASTITOHost checks auto_service at 0x57 dispatch time, so a
            # runtime attribute flip is the whole sysval-fallback wiring —
            # no core change. False = a legacy system-validation cash-out
            # (0x57) goes unanswered and falls to the machine's own
            # handpay path; the manual service_validation entry point (and
            # every other TITO flow) stays available either way.
            tito_host.auto_service = sysval
            logger.info("🎫 system-validation fallback {} by hub",
                        "ENABLED" if sysval else "DISABLED")

    reporter = None
    if args.hub:
        reporter = HubReporter(args.hub, args.smib_id,
                               args.port or "(mock)", args.address,
                               poller, stats, recent_events, store,
                               sas_enabled=sas_enabled,
                               handpay_latch=hp_latch,
                               on_settings=apply_hub_settings,
                               ticket_header=ticket_header,
                               verify_identity=hub_auto_derived,
                               identity_gate=hub_gate)
        threading.Thread(target=reporter.run, daemon=True,
                         name="hub-reporter").start()
        logger.info("reporting to hub {} every {}s as smibId={}",
                    args.hub, REPORT_SEC, args.smib_id)

    stop = {"flag": False}

    def on_signal(signum, frame):
        logger.info("signal {} — stopping cleanly", signum)
        stop["flag"] = True
        if reporter is not None:
            reporter.stop = True   # let the reporter thread exit its loop

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    logger.info("SAS host polling addr {} every {}s (offline is normal "
                "until the machine is wired + SAS enabled)",
                args.address, args.interval)

    # Heartbeat wrapper: proof-of-life in the journal every HEARTBEAT_SEC
    # without logging each of the ~5 polls/second.
    hb = {"last": time.monotonic()}
    aft_next = {"at": 0.0}       # next due time for the AFT status cache read
    clock_next = {"at": 0.0}     # next due time for the machine clock check
    stats["polls"] = 0

    def run_hub_command(cmd):
        """Execute one hub command on the POLL thread (the only thread
        allowed to touch the transport). Every outcome — including a
        malformed command — produces a result record so the hub/UI can
        tell the truth; nothing here may raise (an exception would kill
        the poll loop via the bare stop() call in SASPoller.run)."""
        cmd_id = cmd.get("id", "?")
        result = {"id": cmd_id, "type": cmd.get("type"),
                  "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if not sas_enabled.is_set():
            # C3: parked. EVERY current command type touches the machine
            # (wire polls), and the park promise is a silent port — refuse
            # with an honest typed record instead of queueing surprise wire
            # traffic. One record per command id (_seen_cmd_ids dedupe), so
            # a duplicate delivery can't double-log; the operator
            # re-enables in Settings.
            result["ok"] = False
            result["outcome"] = "sas_disabled"
            result["detail"] = "SAS is disabled for this machine (Settings)"
            result["result"] = "rejected: sas disabled"
            logger.info("⛔ hub command {} ({}): refused — SAS disabled",
                        cmd_id, cmd.get("type"))
            return result
        down = link_down_reason(poller.state)
        if down:
            # Every command is a poll to the machine, and several take a
            # lone address byte back as "done". A machine that cannot hear
            # the Pi sends exactly that byte, unasked, every 200 ms (the
            # loop-break chirp, SAS 6.02 §4.2), and the receive side cannot
            # see the ninth bit that marks it. So with the link down a
            # bonus or a lock could be reported as done on a machine that
            # never heard it (audit item 10). Nothing is sent.
            result["ok"] = False
            result["outcome"] = "machine_offline"
            result["detail"] = down
            result["result"] = "rejected: machine not answering"
            logger.info("⛔ hub command {} ({}): refused — {}",
                        cmd_id, cmd.get("type"), down)
            return result
        try:
            if cmd.get("type") == "handpay_reset":
                # Two-step reset (core/sas_handpay_reset.py: 0xA8
                # method-select -> 0x94 reset -> 0x52 confirm; a standard
                # reset, paid by hand, when the machine does not offer
                # the credit meter for this handpay) via
                # the poller's bridge entry point — same transport, same
                # poll thread; the ~1.4 s worst-case block (paced at the
                # SAS floor) is fine here. No parameters to validate —
                # if the machine is not locked up, the MACHINE says so
                # (typed no_handpay), so the button can fire blind.
                hp_latch.begin_reset()
                try:
                    res = poller.reset_handpay_to_credits()
                finally:
                    hp_latch.end_reset()
                if res.ok:
                    # C3: a machine-acked reset ends the handpay. Where
                    # it went decides whether the hub books it: the
                    # credit meter (nothing to book) or paid by hand.
                    hp_latch.on_reset_ok(res.to_credit_meter)
                elif res.outcome.value == "no_handpay":
                    hp_latch.on_no_handpay()
                else:
                    hp_latch.on_reset_failed()
                result["ok"] = res.ok
                result["toCreditMeter"] = bool(res.ok and
                                               res.to_credit_meter)
                result["outcome"] = res.outcome.value
                result["detail"] = res.detail
                # "ack" stays the channel's one success verdict (the UI
                # keys on it, same as the bonus); failures carry the
                # typed outcome as the verdict string — honest, not "ack".
                result["result"] = "ack" if res.ok else res.outcome.value
                logger.info("🔑 hub command {}: handpay reset -> {} ({})",
                            cmd_id, res.outcome.value, res.detail)
                return result
            if cmd.get("type") == "aft_register":
                # Read-current-then-register (modules/aft AFTHost.auto_register):
                # 73/FF status -> already registered? no-op. Else READ the
                # operator asset (0x7B/0x74/73-echo) and register the rig key
                # against it. Idempotent, never assigns an asset, never invents
                # one. Same op as the hub auto-trigger. No parameters to
                # validate — the machine's own asset is the only input.
                ok, reg, detail = aft_host.auto_register()
                if ok:
                    outcome = "registered"
                elif "no asset number" in detail:
                    outcome = "asset_unknown"
                elif reg is not None:
                    outcome = "refused"
                else:
                    outcome = "error"
                result["ok"] = ok
                result["outcome"] = outcome
                result["detail"] = detail
                # SAME field vocabulary as the /api/sas/report aft block
                # (registered/statusCode/asset/posId/keyFp) — one vocabulary,
                # zero drift. The full 20-byte key NEVER rides the wire; only
                # keyFp (its 12-hex-char fingerprint).
                result["registered"] = bool(reg and reg.registered)
                result["statusCode"] = reg.status if reg else None
                result["asset"] = (int.from_bytes(reg.asset_number, "little")
                                   if reg and reg.asset_number
                                   and any(reg.asset_number) else None)
                result["posId"] = (int.from_bytes(reg.pos_id, "little")
                                   if reg and reg.pos_id
                                   and any(reg.pos_id) else None)
                result["keyFp"] = (reg.registration_key.hex()[:12]
                                   if reg and reg.registration_key
                                   and any(reg.registration_key) else None)
                result["result"] = "ack" if ok else outcome
                logger.info("🎫 hub command {}: aft register -> {} ({})",
                            cmd_id, outcome, detail)
                return result
            if cmd.get("type") == "aft_transfer":
                # House->EGM cashable AFT credit push (0x72) — the SAS peer of
                # the G2S WAT addCredits push. LOCK-FIRST by default (74/00
                # cond=bit0 -> LOCKED -> 72; AJ's field practice, and the BB2
                # in fact refuses otherwise); cmd {"lock": false} forces the
                # spec-legal lockless path (6.02 flags bit6=0) for firmware
                # that allows it. Amount in CENTS. The HUB debits the echoed
                # funding account (House by default) on this record's
                # confirmed success — we only move the credits and report
                # the CONFIRMED amount + txnId back.
                # R1 funding parity: echo the hub's funding accountId into
                # EVERY aft_transfer result record — success, refusal
                # (bad_amount / asset_unknown / not_registered), and the
                # exception path (fields set on `result` before a raise
                # survive into the catch-all's record at the bottom of
                # run_hub_command). The satellite never touches accounts —
                # echo only; the hub settles the debit against it.
                acct = cmd.get("accountId")
                if isinstance(acct, str) and acct:
                    result["accountId"] = acct[:64]
                cents = cmd.get("cents")
                if (not isinstance(cents, int) or isinstance(cents, bool)
                        or not 1 <= cents <= MAX_AFT_CENTS):
                    result["ok"] = False
                    result["outcome"] = "bad_amount"
                    result["detail"] = (f"cents must be an integer "
                                        f"1..{MAX_AFT_CENTS}")
                    result["result"] = "rejected: bad cents"
                    logger.warning("💵 hub command {}: aft push rejected "
                                   "(bad cents {})", cmd_id, cents)
                    return result
                result["cents"] = cents
                # The machine's asset number first: one 73/FF, and the
                # transfer then carries a registration key of all zeros
                # (SAS 6.02 §8.1; AFTHost.prepare_transfer). A machine that
                # has refused the zeros is prepared the old way instead:
                # registered if it is not, and sent its own key. Only a
                # machine with no asset number is refused here.
                ok_reg, reg, reg_detail = aft_host.prepare_transfer()
                if not ok_reg:
                    result["ok"] = False
                    result["outcome"] = ("asset_unknown"
                                         if "no asset" in reg_detail
                                         else "not_registered")
                    result["detail"] = f"cannot push — {reg_detail}"
                    result["result"] = result["outcome"]
                    logger.warning("💵 hub command {}: aft push blocked — {}",
                                   cmd_id, reg_detail)
                    return result
                # Lock-first by default: the WMS BB2 refuses a LOCKLESS host->EGM
                # push (status 0x82; 0x74/FF shows availXfers without bit0 while
                # unlocked — bench-proven 2026-07-09). Send lock:false to force
                # the spec-legal lockless path on firmware that supports it.
                require_lock = bool(cmd.get("lock", True))
                # Cash, or RESTRICTED PROMOTIONAL credit (2026-11-16): the
                # same in-house transfer with the amount in the restricted
                # field (SAS 6.02 Table 8.3d: type 00 takes cashable,
                # restricted and nonrestricted). The machine plays it down
                # first, never pays it out as cash, and at cash-out prints a
                # restricted promotional ticket for what is left. Pool 0000
                # and expiration 00000000 (the machine's default for
                # restricted tickets, which the header apply sets with 7B),
                # the same pool a redeemed restricted ticket lands in.
                restricted = cmd.get("creditType") == "restricted"
                result["creditType"] = "restricted" if restricted \
                    else "cashable"
                logger.info("💵 hub command {}: AFT ready ({}) — pushing {}c "
                            "{}host->EGM ({})", cmd_id, reg_detail, cents,
                            "RESTRICTED PROMOTIONAL " if restricted else "",
                            "lock-first" if require_lock else "lockless")
                req = AFTTransferRequest(
                    transaction_id=make_transaction_id(),
                    transfer_type=TRANSFER_TYPE_HOST_TO_EGM,
                    cashable_cents=0 if restricted else cents,
                    restricted_cents=cents if restricted else 0,
                    transfer_code=TRANSFER_CODE_FULL_ONLY,
                    transfer_flags=TRANSFER_FLAGS_NONE)
                # raw 0x72 req/resp tap — keep the bytes in the journal so any
                # future refusal decodes against Table 8.3e without a re-run.
                res = aft_host.transfer(
                    req, require_lock=require_lock,
                    kind="aft_transfer",
                    account_id=result.get("accountId"), cmd_id=cmd_id,
                    on_wire=lambda lbl, rq, rp: logger.info(
                        "💵 {} REQ {} | RESP {}", lbl, rq.hex(),
                        rp.hex() if rp else "(silence)"))
                if res.lock is not None:
                    logger.info("💵 lock 0x74: lockStatus=0x{:02X} "
                                "availXfers=0x{:02X} ({}) aftStatus=0x{:02X} "
                                "({})", res.lock.lock_status,
                                res.lock.available_transfers,
                                describe_available_transfers(
                                    res.lock.available_transfers),
                                res.lock.aft_status,
                                describe_aft_status(res.lock.aft_status))
                detail_extra = ""
                if not res.ok:
                    # self-diagnose: a 0x74/FF interrogate (read-only, no lock,
                    # no money) says WHETHER host->EGM is even permitted right
                    # now, decoded via the real Table 8.2b bitmaps. The one
                    # known machine-side trap (live 2026-07-09): a RAM clear
                    # resets the BB2's cashless config, turning OFF in-house
                    # transfers while leaving registration intact — every 0x72
                    # then draws 0x82 and every lock request draws 0xFF.
                    try:
                        ls = res.lock or aft_host.read_lock_status()
                        if ls is not None:
                            logger.info(
                                "💵 diag 0x74/FF: lockStatus=0x{:02X} "
                                "availXfers=0x{:02X} ({}) aftStatus=0x{:02X} "
                                "({}) cashable={}c limit={}c", ls.lock_status,
                                ls.available_transfers,
                                describe_available_transfers(
                                    ls.available_transfers),
                                ls.aft_status,
                                describe_aft_status(ls.aft_status),
                                ls.current_cashable_cents,
                                ls.transfer_limit_cents)
                            result["availXfers"] = ls.available_transfers
                            result["aftStatus"] = ls.aft_status
                            if not ls.aft_status & AFT_ST_IN_HOUSE_ENABLED:
                                detail_extra = (
                                    " — machine config: in-house AFT transfers"
                                    " are DISABLED on the game (a RAM clear"
                                    " resets this); re-enable AFT/cashless in"
                                    " the operator menu")
                        else:
                            logger.info("💵 diag 0x74/FF: silence/corrupt")
                    except Exception as de:       # noqa: BLE001
                        logger.warning("💵 diag lock read failed: {}", de)
                # Authoritative moved amount = what the MACHINE confirmed (full
                # == requested; partial < requested). 0 unless it actually
                # landed — the hub debits House by exactly this.
                moved = None if res.final is None else (
                    res.final.restricted_cents if restricted
                    else res.final.cashable_cents)
                confirmed = moved if moved is not None else cents
                result["ok"] = res.ok
                result["outcome"] = res.outcome.value
                result["detail"] = res.detail + detail_extra
                # res.request, not req: a machine that refused the key of
                # all zeros was sent the push again under a new id, and
                # that id is the one the hub must book it under.
                result["txnId"] = res.request.transaction_id
                result["keySent"] = aft_host.key_sent
                result["amountCents"] = confirmed if res.ok else 0
                result["result"] = "ack" if res.ok else res.outcome.value
                logger.info("💵 hub command {}: aft push {}c -> {} ({})",
                            cmd_id, cents, res.outcome.value,
                            result["detail"])
                return result
            if cmd.get("type") == "aft_cashout_pull":
                # HOST-INITIATED cash-out to wallet ("host control"): the panel
                # button triggers this and the hub pulls the machine's cashable
                # credits machine->host->wallet NOW — no physical CASH-OUT press.
                # It is the funding push in reverse: read the machine's full
                # cashable (0x74/FF), then a LOCK-FIRST EGM_TO_HOST 0x72 (WE
                # initiate, so the machine has NOT self-locked — aft_transfer
                # locks for the FROM_EGM condition). Emits an "aft_cashout"
                # record (the SAME shape as the 0x6A button path) so the hub
                # credits the PINNED wallet on the CONFIRMED amount. accountId
                # is echoed but ADVISORY only — the hub credits its own arm-pin,
                # never the wire. Mirrors handle_cashout_if_pending exactly, but
                # lock-first + host-triggered. (A parked machine already refused
                # at the top of run_hub_command.)
                result["type"] = "aft_cashout"      # the hub settle keys on this
                acct = cmd.get("accountId")
                if isinstance(acct, str) and acct:
                    result["accountId"] = acct[:64]
                ok_reg, reg, reg_detail = aft_host.prepare_transfer()
                if not ok_reg:
                    result["ok"] = False
                    result["outcome"] = ("asset_unknown" if "no asset"
                                         in reg_detail else "not_registered")
                    result["amountCents"] = 0
                    result["detail"] = f"cannot cash out — {reg_detail}"
                    result["result"] = "rejected"
                    logger.warning("🏦 hub command {}: host-pull blocked — {}",
                                   cmd_id, reg_detail)
                    return result
                ls = aft_host.read_lock_status()
                if ls is None:
                    # No answer is not "no credits" (which is what this
                    # said until v0.3.28: one lost frame told the player
                    # the machine was empty). Nothing was sent.
                    result["ok"] = False
                    result["outcome"] = "timeout"
                    result["amountCents"] = 0
                    result["detail"] = ("no answer from the machine to the "
                                        "status read (0x74); nothing sent")
                    result["result"] = "timeout"
                    logger.info("🏦 hub command {}: host-pull — no answer "
                                "to the status read", cmd_id)
                    return result
                cashable = (ls.current_cashable_cents
                            if ls and ls.current_cashable_cents else 0)
                # restricted promotional credit comes back too, as
                # restricted: the hub credits it to the wallet's restricted
                # balance, never to cash (2026-11-16)
                restricted_now = (ls.current_restricted_cents
                                  if ls and ls.current_restricted_cents
                                  else 0)
                if ls is not None:
                    result["availXfers"] = ls.available_transfers
                if cashable + restricted_now <= 0:
                    result["ok"] = False
                    result["outcome"] = "no_credits"
                    result["amountCents"] = 0
                    result["detail"] = "machine reports no cashable credits"
                    result["result"] = "rejected"
                    logger.info("🏦 hub command {}: host-pull — no cashable "
                                "credits", cmd_id)
                    return result
                if cashable + restricted_now > MAX_AFT_CENTS:
                    result["ok"] = False
                    result["outcome"] = "over_ceiling"
                    result["amountCents"] = 0
                    result["detail"] = (f"cashable {cashable}c over the "
                                        f"{MAX_AFT_CENTS}c ceiling — cash out "
                                        "at the machine")
                    result["result"] = "rejected"
                    logger.warning("🏦 hub command {}: host-pull over ceiling "
                                   "({}c)", cmd_id, cashable)
                    return result
                req = AFTTransferRequest(
                    transaction_id=make_transaction_id(),
                    transfer_type=TRANSFER_TYPE_EGM_TO_HOST,
                    cashable_cents=cashable,
                    restricted_cents=restricted_now,
                    transfer_code=TRANSFER_CODE_FULL_ONLY,
                    transfer_flags=TRANSFER_FLAGS_NONE)
                logger.info("🏦 hub command {}: HOST-PULL {}c EGM->host "
                            "(lock-first, acct {})", cmd_id, cashable,
                            result.get("accountId") or "-")
                res = aft_host.transfer(
                    req, require_lock=True,
                    kind="aft_cashout",
                    account_id=result.get("accountId"), cmd_id=cmd_id,
                    on_wire=lambda lbl, rq, rp: logger.info(
                        "🏦 {} REQ {} | RESP {}", lbl, rq.hex(),
                        rp.hex() if rp else "(silence)"))
                # Credit ONLY the machine-confirmed amount (never `cashable`) —
                # an unconfirmed completion credits NOTHING (verify meters).
                confirmed = (res.final.cashable_cents
                             if res.final is not None
                             and res.final.cashable_cents is not None
                             else None)
                credited = (confirmed if res.ok and confirmed is not None
                            else 0)
                rcredited = _restricted_moved(res)
                result["ok"] = res.ok
                result["outcome"] = res.outcome.value
                if res.final is not None and res.final.status is not None:
                    # the machine's own answer to the 0x72 (Table 8.3e)
                    result["transferStatus"] = int(res.final.status)
                result["txnId"] = res.request.transaction_id   # see the push
                result["keySent"] = aft_host.key_sent
                result["amountCents"] = credited
                result["restrictedCents"] = rcredited
                result["detail"] = (res.detail
                                    if credited or rcredited or not res.ok
                                    else res.detail + " — amount UNCONFIRMED, "
                                    "NOT credited (verify meters)")
                result["result"] = "ack" if res.ok else res.outcome.value
                logger.info("🏦 hub command {}: host-pull {}c -> {} ({})",
                            cmd_id, cashable, res.outcome.value, res.detail)
                return result
            if cmd.get("type") == "aft_set_host_cashout":
                # Arm/disarm AFT host-cashout so the machine's own CASH-OUT
                # BUTTON routes machine->host->wallet (EGM_TO_HOST) instead of
                # a ticket. The arm is PURELY THIS HUB-SIDE FLAG — no wire
                # write to the machine (the CONFIRMED 2026-07-12 model: the
                # machine is menu-set to "soft cash-out to host, fail to
                # ticket" and raises exception 0x6A on the button press). While
                # armed, handle_cashout_if_pending() answers the 0x6A between
                # polls with the EGM_TO_HOST transfer; unarmed, the 0x6A goes
                # unanswered and the machine tickets. set_host_cashout(enable)
                # is now READ-ONLY: on arm it does a 0x74/FF interrogate so the
                # reply can carry the machine's from-EGM readiness (the hub
                # gates on it); on disarm it touches no wire. accountId is
                # echoed back so the completion credits the right wallet (R1
                # parity with the fund push); disarm clears the armed state AND
                # any pending 0x6A so a stale press can't fire.
                enable = bool(cmd.get("enable", True))
                acct = cmd.get("accountId")
                if isinstance(acct, str) and acct:
                    result["accountId"] = acct[:64]
                if not enable and cmd.get("dropPull") is True:
                    # The player who asked is gone (carded out, or their
                    # account is). A pull still waiting for its next try
                    # must not land after that: by then the credits on the
                    # machine can be the next player's. (A player who only
                    # switches the CASH OUT button's routing off sends no
                    # dropPull, and keeps their pull.)
                    dropped = pull_retry.drop(
                        "the player left before the machine could send "
                        "its credits")
                    if dropped is not None:
                        logger.info("🏦 hub command {}: cash-out pull {} "
                                    "dropped after {} tries — {}", cmd_id,
                                    dropped.get("id"), dropped.get("tries"),
                                    dropped.get("detail"))
                        if reporter is not None:
                            reporter.record_result(dropped)
                ls = None
                try:
                    # the 0x72 that switches host cashout on or off needs
                    # the machine's asset and a key (idempotent)
                    aft_host.prepare_transfer()
                    ls = aft_host.set_host_cashout(enable)
                except Exception as ce:            # noqa: BLE001 — best-effort
                    logger.warning("🏦 hub command {}: host-cashout arm wire "
                                   "error: {}", cmd_id, ce)
                hc = ls.host_cashout_status if ls is not None else None
                # Armed only when the machine WILL raise 6A on its button:
                # its host cashout is on (it was, or we just switched it
                # on). An arm on a machine where it is off and not ours to
                # set would say "cash-out goes to the wallet" and print a
                # ticket (SAS 6.02 audit, item 6).
                armed = bool(enable and hc is not None
                             and hc & HOST_CASHOUT_ENABLED)
                cashout_state["armed"] = armed
                cashout_state["accountId"] = (result.get("accountId")
                                              if armed else None)
                if ls is not None:
                    result["availXfers"] = ls.available_transfers
                    result["hostCashoutStatus"] = hc
                    result["fromEgmOk"] = bool(
                        ls.available_transfers & AVAIL_XFER_FROM_EGM)
                result["armed"] = armed
                if enable and not armed:
                    result["ok"] = False
                    result["outcome"] = ("no_answer" if hc is None
                                         else "host_cashout_off")
                    result["detail"] = (
                        "the machine did not answer the status read"
                        if hc is None else
                        "cashout to host is off on this machine ("
                        + describe_host_cashout(hc) + "); its CASH OUT "
                        "button will keep printing a ticket until that "
                        "option is set to host controlled in the operator "
                        "menu")
                    result["result"] = "rejected"
                else:
                    result["ok"] = True
                    result["outcome"] = "armed" if enable else "disarmed"
                    result["result"] = "ack"
                logger.info("🏦 hub command {}: AFT host-cashout {} (acct {};"
                            " machine: {})", cmd_id,
                            "ARMED" if armed else
                            ("NOT armed" if enable else "disarmed"),
                            result.get("accountId") or "-",
                            describe_host_cashout(hc) if hc is not None
                            else "no answer")
                return result
            if cmd.get("type") in ("sas_disable", "sas_enable"):
                # Machine lock/unlock = SAS shutdown 0x01 / startup 0x02
                # (SAS 6.02 §7.4, Table B-1: type S, answered "ACK or NACK").
                # The answer decides the result. ACK is the bare address;
                # NACK is address|0x80; a busy machine answers [addr][00]
                # (§4.1) and is asked again; silence is asked again too. Only
                # an ACK records the lock.
                #
                # Until v0.3.15 anything that came back read "ack" and
                # nothing read "sent", and the lock was recorded either way:
                # a shutdown the machine refused, put off, or never heard was
                # shown as locked on the hub (audit item 7).
                #
                # What a shutdown does is the MACHINE's choice (§7.4.1): it
                # "can either automatically cash out any accumulated credits
                # or allow the user to cash them out", cash out stays
                # available either way, and a machine in a game finishes the
                # game first. So the credit meter is read before and after a
                # lock and both figures go in the result (item 11).
                lock = cmd.get("type") == "sas_disable"
                builder = SASCommandBuilder(poller.protocol)
                frame = (builder.shutdown(args.address) if lock
                         else builder.startup(args.address))

                def read_credits():
                    try:
                        r = poller.transport.transact(
                            build_meter_poll(args.address, 0x1A))
                        pk = poller.protocol.parse_packet(r) if r else None
                        if pk and pk.address == args.address \
                                and pk.command == 0x1A:
                            return parse_single_meter(pk.data)
                    except Exception:                     # noqa: BLE001
                        pass
                    return None

                before = read_credits() if lock else None
                outcome, reply, tries = "silent", b"", 0
                for tries in range(1, LOCK_TRIES + 1):
                    reply = poller.transport.transact(frame)
                    outcome = classify_type_s(reply, args.address)
                    if outcome == "ack":
                        break
                    if tries < LOCK_TRIES:
                        time.sleep(LOCK_RETRY_SEC if outcome == "busy"
                                   else SAS_POLL_FLOOR)
                ok = outcome == "ack"
                result["ok"] = ok
                result["outcome"] = outcome
                result["tries"] = tries
                result["sent"] = frame.hex(" ")
                result["raw"] = reply.hex(" ") if reply else ""
                # the UI keys on "ack" as the one success verdict
                result["result"] = "ack" if ok else outcome
                if ok:
                    result["locked"] = lock      # absent = no state change
                else:
                    result["detail"] = {
                        "nack": "the machine refused the command (NACK)",
                        "busy": "the machine answered busy each time; it "
                                "has not been "
                                + ("locked" if lock else "enabled"),
                        "silent": "the machine did not answer; it has not "
                                  "been recorded as "
                                  + ("locked" if lock else "enabled"),
                    }[outcome]
                if ok and lock:
                    time.sleep(SAS_POLL_FLOOR)
                    after = read_credits()
                    if before is not None:
                        result["creditsBefore"] = before
                    if after is not None:
                        result["creditsAfter"] = after
                    if before and after is not None and after < before:
                        result["detail"] = (
                            f"the machine cashed out {before - after} "
                            "credits when it was locked (a machine may do "
                            "that on shutdown, SAS 6.02 §7.4.1)")
                        logger.warning("🔒 the machine cashed out {} credits "
                                       "when it was locked ({} -> {})",
                                       before - after, before, after)
                logger.info("{} hub command {}: SAS {} -> {} (raw {}, {} "
                            "{})", "🔒" if lock else "🔓", cmd_id,
                            "disable" if lock else "enable", outcome,
                            result["raw"] or "nothing", tries,
                            "try" if tries == 1 else "tries")
                return result
            if cmd.get("type") == "sas_game_state":
                # Per-game enable/disable = LP09 (Table 7.6.1, type M):
                # [addr][09][game# 2-BCD 0001-9999][00=off|01=on][CRC].
                # ACK = bare address byte, NACK = address|0x80, SILENCE =
                # unsupported long poll OR invalid game number (§4.4 makes
                # those indistinguishable) — so the verdict is the 0x56
                # READ-BACK, not the ack: applied iff the game's membership
                # in the enabled list now matches the ask.
                #
                # WHICH DENOMINATIONS. A bare 09 has no denomination in it,
                # and SAS 6.02 Table 16.1d gives the default for poll 09 as
                # "Enable/disable game for all player denominations". The
                # read-back, a bare 0x56, lists the games at the CURRENTLY
                # SELECTED player denomination only (same table). So a bare
                # disable can take a game away at every denomination while
                # the read-back shows one of them. An earlier comment here
                # said the bare poll "acts at the machine's CURRENT denom";
                # the document does not say that (audit item 33). Nothing is
                # refused on that account, but when the read-back shows no
                # game left enabled the result says so. PER-DENOM game
                # control is the B0-preamble sibling below
                # (sas_denom_game_state), which has a guard against leaving
                # a denomination with no game.
                #
                # Game range is Table 7.6.1's LITERAL 0001-9999 here and stays
                # that way: nothing in §7.6.1 sanctions a BARE LP09 at game
                # 0000, and §2.2.2.3 says a gaming machine IGNORES a type-M
                # poll whose game number is out of range. Widening this one
                # would buy an un-analyzable silence. (Its B0 sibling allows
                # 0000 as a labelled experiment.)
                game = cmd.get("game")
                enable = bool(cmd.get("enable"))
                if isinstance(game, bool) or not isinstance(game, int) \
                        or not 1 <= game <= 9999:
                    result["ok"] = False
                    result["result"] = "rejected: game must be 1..9999"
                    return result
                frame = poller.protocol.build_packet(
                    args.address, 0x09,
                    poller.protocol._int_to_bcd(game, 2)
                    + (b"\x01" if enable else b"\x00"))
                reply = poller.transport.transact(frame)
                # Classify the 1-byte reply. NOTE the BUSY frame is the
                # 2-byte [addr][0x00] (SAS 6.02 §4.1) — its FIRST byte equals the
                # bare address, so a naive reply[:1]==addr check would call
                # a machine that DECLINED the command an "ack". Rule out
                # busy (len 2, second byte 0x00) before the ack test.
                if reply and len(reply) == 2 and reply[1] == 0x00:
                    outcome = "busy"
                elif reply and reply[:1] == bytes([args.address | 0x80]):
                    outcome = "nack"
                elif reply and reply[:1] == bytes([args.address]):
                    outcome = "ack"
                else:
                    outcome = "silent"
                result["outcome"] = outcome
                result["game"] = game
                result["enable"] = enable
                # RAW BYTES, always — this path is where "the BB2 does not
                # support LP09" was concluded from silence on 2026-07-22, and
                # because only an English verdict sentence was logged those two
                # attempts are permanently unauditable: nobody can now tell
                # whether the machine was silent, busy, or answering something
                # we misread. That note then became the documented reason not
                # to retry and cost days. Cheapest possible insurance; keep it.
                result["sent"] = frame.hex(" ")
                result["raw"] = reply.hex(" ") if reply else ""
                applied = None
                try:
                    time.sleep(SAS_POLL_FLOOR)         # 200ms floor: an
                    # unpaced read-back on a busy machine reads silence and
                    # would stamp a false "unsupported" verdict.
                    r2 = poller.transport.transact(
                        build_meter_poll(args.address, 0x56))
                    p2 = poller.protocol.parse_packet(r2) if r2 else None
                    if p2 and p2.address == args.address \
                            and p2.command == 0x56:
                        games = [g for g in
                                 parse_enabled_game_numbers(p2.data) if g]
                        # copy-then-swap (never mutate the published dict —
                        # the report thread may be serializing it), and a
                        # parsed 0x56 is fresh census truth: stamp it so
                        # staleness stays visible hub-side.
                        mi2 = dict(stats.get("machineInfo") or {})
                        mi2["enabledGames"] = games
                        mi2["censusAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        stats["machineInfo"] = mi2
                        applied = (game in games) == enable
                        result["enabledAfter"] = games
                except Exception as ve:               # noqa: BLE001
                    logger.warning("0x56 read-back failed (ignored): {}", ve)
                if applied is True:
                    result["ok"] = True
                    result["result"] = "verified via 0x56"
                    if not enable and not result["enabledAfter"]:
                        result["detail"] = (
                            "no game is enabled at the selected "
                            "denomination now; a bare disable applies to "
                            "every player denomination (SAS 6.02 Table "
                            "16.1d)")
                        logger.warning("🎲 game {} disabled: no game is left "
                                       "enabled at the selected denomination",
                                       game)
                elif applied is False:
                    result["ok"] = False
                    # OUR ATTEMPT FAILED — never "the machine does not support
                    # LP09". The EGM is the certified reference implementation
                    # and we are the suspect; this project is already 0-for-2
                    # on machine-limitation claims (this exact sentence, and
                    # "APX011 = the EGM refuses denom changes" which was our
                    # own 30 s timeout). The raw bytes ride in result["raw"].
                    result["result"] = (
                        f"OUR ATTEMPT FAILED — sent {frame.hex(' ')}, got "
                        f"{reply.hex(' ') if reply else '(silence)'} "
                        f"({outcome}); the 0x56 read-back shows the game "
                        "unchanged; mechanism unknown")
                else:
                    # read-back inconclusive: ONLY a clean ack counts as ok;
                    # busy/nack/silent are never a silent success.
                    result["ok"] = outcome == "ack"
                    result["result"] = f"{outcome} (0x56 read-back silent)"
                # a game-set change can shift the machine's minimum denom,
                # and multi-denom accounting RIDES the minimum — force the
                # full census re-read rather than trust the cached code
                machine_info_read["at"] = 0.0
                logger.info("🎲 hub command {}: game {} {} | sent={} raw={} "
                            "-> {}", cmd_id, game,
                            "enable" if enable else "disable",
                            frame.hex(" "),
                            reply.hex(" ") if reply else "(silence)",
                            result["result"])
                return result
            if cmd.get("type") == "sas_denom_game_state":
                # PER-DENOM game enable/disable — SAS 6.02 §16.1: LP 09 wrapped
                # in the B0 preamble so it acts on ONE player denomination
                # (Table 16.1d: denom 00 = ALL player denominations).
                #
                #   [addr][B0][len][C-4 denom][09][game BCD][enable][CRC]
                #
                # Unlike a BARE LP09 — which answers with silence we cannot
                # distinguish from "unsupported" — the wrapped form gives an
                # EXPLICIT verdict: base-command byte 09 with the data field
                # carrying the address (ack) or address|0x80 (nack), or base
                # byte 00 plus a Table 16.1c error code. The verdict is still
                # confirmed by a 0x56 read-back at the SAME denom, because an
                # ack means "accepted", not "applied".
                #
                # ═══ WIRE RECORD, WMS BB2 (smib-bb2), 2026-07-25 ═══
                # The preamble itself WORKS on this cabinet — first attempt,
                # read probe, LP 0x56 at denom 00:
                #     sent: 01 b0 02 00 56 d3 e8
                #     got : 01 b0 06 01 56 03 01 00 12 09 35
                #   = addr 01 | b0 | len 06 | denom 01 (the machine RESOLVED
                #     our 00 default to its actual selected denom, 1c) | base
                #     56 echoed (not 00 => no error) | payload 03 01 00 12
                #     (inner len 03, one game, 0012 BCD) | CRC.
                # But every B0-wrapped LP09 was REFUSED with Table 16.1c error
                # 04 ("long poll not supported in that format for a specific
                # denomination"), at all three denominations tried:
                #     denom 00 (all) -> 01 b0 03 00 00 04
                #     denom 01 (1c)  -> 01 b0 03 01 00 04
                #     denom 02 (5c)  -> 01 b0 03 02 00 04
                # §16.1 atomicity held every time — the machine changed
                # NOTHING. Note 5c is one of eight active player denominations
                # on this cabinet, so error 04 is NOT a last-denomination
                # guard. Every one of those frames carried game 0012.
                #
                # ⚠️ WHAT WE DO NOT KNOW. Error 04 is defined with a
                # per-GAME example — Table 16.1c, ENGLISH 6.02
                # verbatim: "Long poll not supported in
                # that format for specific denomination (for example,
                # requesting meter for specific game)" — and §16.2
                # verbatim: "the host may not combine a
                # request for specific denominations with a request for
                # specific games, i.e., when using the multi-denom preamble
                # with long poll 2F, the game number must be 0000". Read
                # onto the refusals that is a HYPOTHESIS, not a finding: the
                # sentence names 2F, a meter poll, and both the example and
                # the rule are about meter requests (see the validator below
                # for what the document says of 09 itself). It is why `game`
                # accepts 0000 here, labelled an experiment, while its bare
                # sibling stays at Table 7.6.1's stated 0001-9999.
                #
                # OUR ATTEMPT FAILED — sent the frames above, got error 04,
                # mechanism unknown. NOT "the machine does not support
                # per-denom control": this project is 0-for-2 on such claims
                # and both became the documented reason not to retry.
                game = cmd.get("game")
                enable = bool(cmd.get("enable"))
                denom = cmd.get("denom", 0x00)
                # game 0000 is ALLOWED here and only here, AS AN EXPERIMENT,
                # and a result for it says so (result["experiment"]).
                #
                # What the document says (SAS 6.02 audit, item 32): §16.2's
                # rule that "the game number must be 0000" is written for
                # long poll 2F, a METER request ("when using the multi-denom
                # preamble with long poll 2F"). It is not a rule for 09. For
                # 09 the document's own form is a REAL game number with a
                # denomination: §7.6.1 says 09 is multi-denom aware so that
                # games can be enabled or disabled for a specific
                # denomination, Table 7.6.1 gives its game field as
                # 0001-9999, and §2.2.2.3 says a machine IGNORES a type M
                # poll whose game number is out of range. So game 0000 behind
                # the preamble is outside the documented range: a machine
                # that follows the document ignores it or answers a preamble
                # error, and a lenient one may give it a meaning of its own.
                #
                # It stays allowed because every documented-form frame
                # (game 0012) was refused with error 04 on the BB2 and this
                # is the one variation left to try; it has no wire record.
                # An earlier version of this comment called it "the most
                # spec-indicated per-denom frame" and said §16.2 requires it.
                # It does not.
                if isinstance(game, bool) or not isinstance(game, int) \
                        or not 0 <= game <= 9999:
                    result["ok"] = False
                    result["result"] = ("rejected: game must be 0..9999 "
                                        "(0000 is an experiment, outside "
                                        "Table 7.6.1's 0001-9999)")
                    return result
                if game == 0:
                    result["experiment"] = (
                        "game 0000 is outside the range the document gives "
                        "for long poll 09 (0001-9999); whatever the machine "
                        "does with it is its own")
                if isinstance(denom, bool) or not isinstance(denom, int) \
                        or not 0x00 <= denom <= 0x3F:
                    result["ok"] = False
                    result["result"] = ("rejected: denom must be a Table C-4 "
                                        "code 0x00-0x3F (00 = all denoms)")
                    return result
                # A0 census gate. Reads the PUBLISHED census (stats), not
                # machine_info_read — that dict only ever holds the scheduler's
                # "at" key, so the old `machine_info_read.get("data")` lookup
                # was always {} and this gate never fired. Still positive-
                # knowledge-only: unknown (None) proceeds, an explicit False
                # stops, exactly as before.
                mi = stats.get("machineInfo") or {}
                if mi.get("multiDenom") is False:
                    result["ok"] = False
                    result["result"] = ("rejected: machine does not advertise "
                                        "multi-denom extensions (A0 census) — "
                                        "it would ignore a B0 poll; use "
                                        "sas_game_state instead")
                    return result
                if not enable and denom == 0x00:
                    # Table 16.1d, LP09 row: denom 00's default response is
                    # "Habilitar/deshabilitar el juego para todas las
                    # denominaciones de jugadores" — ALL of them. A disable
                    # there is the single most dangerous frame in this feature
                    # and is exactly the write the owner's rule forbids.
                    # Enables at denom 00 stay allowed.
                    result["ok"] = False
                    result["result"] = (
                        "rejected: denom 00 means ALL player denominations "
                        "(Table 16.1d) — a DISABLE there would strand the "
                        "machine with no active denomination. Name a specific "
                        "C-4 denomination code to disable.")
                    return result
                if not enable:
                    guard = denom_disable_guard(
                        poller.transport, args.address, poller.protocol,
                        game, denom)
                    result["denomGuard"] = guard
                    if not guard["allow"]:
                        result["ok"] = False
                        result["result"] = (
                            "refused by the host stranding guard — "
                            + guard["detail"])
                        logger.warning("⛔ hub command {}: per-denom disable "
                                       "REFUSED (game {} @ denom 0x{:02X}): "
                                       "{}", cmd_id, game, denom,
                                       guard["detail"])
                        return result
                frame = poller.protocol.build_multidenom_poll(
                    args.address, denom, 0x09,
                    poller.protocol._int_to_bcd(game, 2)
                    + (b"\x01" if enable else b"\x00"))
                reply = poller.transport.transact(frame)
                dec = poller.protocol.parse_multidenom_response(
                    args.address, reply, expect_denom=denom)
                # read back the enabled list AT THE SAME DENOM — the ack is
                # acceptance, the read-back is truth.
                applied = None
                enabled_after = None
                try:
                    time.sleep(SAS_POLL_FLOOR)
                    rb = poller.transport.transact(
                        poller.protocol.build_multidenom_poll(
                            args.address, denom, 0x56))
                    rbd = poller.protocol.parse_multidenom_response(
                        args.address, rb, expect_denom=denom)
                    if rbd["ok"] and rbd["baseCommand"] == 0x56 and rbd["data"]:
                        # same parser the bare-LP09 path uses; the preamble
                        # hands back exactly the payload LP 0x56 would have
                        # answered with (§16.1), so it decodes unchanged. Since
                        # the 2026-07-25 ACK/NACK-scoping fix a ZERO-game
                        # answer finally lands here as outcome "data" with an
                        # empty list instead of being swallowed as "ack".
                        games = [g for g in
                                 parse_enabled_game_numbers(rbd["data"]) if g]
                        enabled_after = games
                        # game 0000 = the gaming machine (§2.2.2.3), not a
                        # member of the enabled-games list — judge it by
                        # whether the denomination still offers ANY game.
                        present = bool(games) if game == 0 else game in games
                        applied = present == enable
                except Exception as e:  # noqa - read-back must never mask the write
                    logger.warning("B0 0x56 read-back failed: {}", e)
                result["multidenom"] = {
                    "sent": frame.hex(" "),
                    "denomCode": f"0x{denom:02X}",
                    "denomCents": denom_code_cents(denom),
                    "game": game, "enable": enable,
                    "outcome": dec["outcome"],
                    # BOTH the numeric Table 16.1c code and the machine's own
                    # error text — the operator sees WHAT the machine said, not
                    # a generic "command failed" that hides the taxonomy.
                    "errorCode": (f"0x{dec['error']:02X}"
                                  if dec["error"] is not None else None),
                    "error": dec["errorText"],
                    "echoedDenom": dec["denom"],
                    "raw": dec["raw"].hex(" ") if dec["raw"] else "",
                    "enabledAfter": enabled_after,
                }
                if dec["outcome"] == "error":
                    # An EXPLICIT machine error is the verdict, full stop. The
                    # read-back can agree by coincidence — asking to ENABLE a
                    # game that is already enabled makes (game in games)==enable
                    # true even though the machine refused — and reporting that
                    # as success is exactly the false-positive that wasted a day
                    # elsewhere in this project. Never let a read-back overrule
                    # an error code.
                    #
                    # The wording is the project's reporting contract: what WE
                    # sent, what the machine answered in ITS OWN Table 16.1c
                    # words, and "mechanism unknown". Never "the machine does
                    # not support per-denom control" — that sentence, written
                    # once before about LP09, became the documented reason not
                    # to retry and blocked the fix for days.
                    result["ok"] = False
                    result["result"] = (
                        f"OUR ATTEMPT FAILED — sent {frame.hex(' ')}, got "
                        f"error 0x{dec['error']:02X} "
                        f"({dec['errorText']}); §16.1 atomicity held, nothing "
                        "changed; mechanism unknown")
                elif applied is True:
                    result["ok"] = True
                    result["result"] = f"{dec['outcome']} + 0x56 read-back CONFIRMS"
                elif applied is False:
                    result["ok"] = False
                    result["result"] = (
                        f"OUR ATTEMPT FAILED — sent {frame.hex(' ')}, got "
                        f"{dec['raw'].hex(' ') if dec['raw'] else '(silence)'} "
                        f"({dec['outcome']}); the B0+0x56 read-back at denom "
                        f"0x{denom:02X} shows it unchanged "
                        f"(enabled={enabled_after}); mechanism unknown")
                else:
                    result["ok"] = dec["outcome"] == "ack"
                    result["result"] = (
                        f"{dec['outcome']}"
                        + (f" — {dec['errorText']}" if dec["errorText"] else "")
                        + " (0x56 read-back inconclusive)")
                machine_info_read["at"] = 0.0   # force a fresh census
                logger.info("🎰 hub command {}: B0 LP09 game {} {} @ denom "
                            "0x{:02X} -> {} | raw={}", cmd_id, game,
                            "enable" if enable else "disable", denom,
                            result["result"],
                            dec["raw"].hex(" ") if dec["raw"] else "(silent)")
                return result
            if cmd.get("type") == "multidenom_probe":
                # READ-ONLY bench probe for the SAS 6.02 §16.1 B0 preamble.
                # Wraps a multi-denom-AWARE read (default LP 0x56, enabled
                # game numbers) so we can prove the frame, the CRC and the
                # response decode against a real machine BEFORE ever sending
                # a B0-wrapped WRITE. Changes nothing on the cabinet.
                #
                # It also settles an old question honestly: "the BB2 does not
                # support LP09" was concluded from SILENCE on a bare LP09, and
                # §16.1 says a wrapped poll answers EXPLICITLY — base-command
                # byte 00 plus a Table 16.1c code, or (for ACK/NACK polls) the
                # address / address|0x80 in the data field. Silence here means
                # something quite different from silence there.
                #
                # 2026-07-25: the probe now CARRIES the base poll's own data
                # field ("data", hex). Without it 5 of Table 16.1d's 12 polls
                # (2F, 6F, FA, B5, and 09) could not be sent correctly at all —
                # and our data-less B5 attempt drew a Table 16.1c error 04 that
                # was OUR malformed frame, not the machine's verdict, yet was
                # nearly recorded as evidence about the machine. The
                # MULTIDENOM_BASE_MIN_DATA guard in build_multidenom_poll now
                # refuses to emit such a frame; this is the honest path to
                # sending the spec's OWN worked example, Table 16.2c
                #: 01 B0 06 04 2F 03 0000 00 + CRC.
                base = cmd.get("baseCommand", 0x56)
                denom = cmd.get("denom", 0x00)
                data_hex = cmd.get("data")
                if isinstance(base, bool) or not isinstance(base, int) \
                        or base not in MULTIDENOM_AWARE_POLLS:
                    result["ok"] = False
                    result["result"] = (
                        f"rejected: base command {base!r} is not multi-denom "
                        "aware (Table 16.1d) — the machine would answer "
                        "error 03")
                    return result
                if isinstance(denom, bool) or not isinstance(denom, int) \
                        or not 0x00 <= denom <= 0x3F:
                    result["ok"] = False
                    result["result"] = ("rejected: denom must be a Table C-4 "
                                        "code 0x00-0x3F (00 = default)")
                    return result
                probe_data = b""
                if data_hex is not None:
                    if not isinstance(data_hex, str) or len(data_hex) > 128:
                        result["ok"] = False
                        result["result"] = ("rejected: data must be a hex "
                                            "string of at most 32 bytes")
                        return result
                    try:
                        probe_data = bytes.fromhex(data_hex.replace(" ", ""))
                    except ValueError:
                        result["ok"] = False
                        result["result"] = (f"rejected: data {data_hex!r} is "
                                            "not valid hex")
                        return result
                    if len(probe_data) > 32:
                        result["ok"] = False
                        result["result"] = ("rejected: data exceeds 32 bytes")
                        return result
                need = MULTIDENOM_BASE_MIN_DATA.get(base, 0)
                if len(probe_data) < need:
                    # REFUSE rather than emit a frame whose refusal we could
                    # not interpret. This is the 2026-07-25 B5 lesson encoded.
                    result["ok"] = False
                    result["result"] = (
                        f"rejected: base 0x{base:02X} needs at least {need} "
                        f"data byte(s) behind the preamble, got "
                        f"{len(probe_data)} — sending it short would be a "
                        "MALFORMED frame and any error the machine returned "
                        "would be OUR bug, not its verdict")
                    return result
                mi = stats.get("machineInfo") or {}
                supported = mi.get("multiDenom")
                frame = poller.protocol.build_multidenom_poll(
                    args.address, denom, base, probe_data)
                reply = poller.transport.transact(frame)
                dec = poller.protocol.parse_multidenom_response(
                    args.address, reply, expect_denom=denom)
                result["ok"] = dec["outcome"] in ("ack", "data")
                result["multidenom"] = {
                    "sent": frame.hex(" "),
                    "baseCommand": f"0x{base:02X}",
                    "denomCode": f"0x{denom:02X}",
                    "denomCents": denom_code_cents(denom),
                    "advertised": supported,
                    "outcome": dec["outcome"],
                    "errorCode": (f"0x{dec['error']:02X}"
                                  if dec["error"] is not None else None),
                    "error": dec["errorText"],
                    "echoedDenom": dec["denom"],
                    "echoedBase": (f"0x{dec['baseCommand']:02X}"
                                   if dec["baseCommand"] is not None else None),
                    "data": dec["data"].hex(" ") if dec["data"] else "",
                    "raw": dec["raw"].hex(" ") if dec["raw"] else "",
                }
                result["result"] = (
                    f"{dec['outcome']}"
                    + (f" — {dec['errorText']}" if dec["errorText"] else "")
                    + (" (machine does NOT advertise multi-denom extensions "
                       "in its A0 census — a silent ignore is spec-correct)"
                       if supported is False else ""))
                logger.info("🎰 hub command {}: B0 probe base=0x{:02X} "
                            "denom=0x{:02X} data={} | sent={} -> {} | raw={}",
                            cmd_id, base, denom,
                            probe_data.hex(" ") or "(none)", frame.hex(" "),
                            dec["outcome"],
                            dec["raw"].hex(" ") if dec["raw"] else "(silent)")
                return result
            if cmd.get("type") == "sas_read_player_denoms":
                # READ-ONLY. LP B1 (§16.3, Table 16.3) = the denomination the
                # PLAYER currently has selected; LP B2 (§16.4, Table 16.4) =
                # the set currently available to the player. Both are bare
                # type-R polls (Appendix B Table B-1: "B1 R 16-6", "B2 R 16-6").
                #
                # ⚠️ NEITHER IS THE 0x1F DENOMINATION. 0x1F byte 8 is the
                # ACCOUNTING denomination — the unit every credit meter is
                # reported in, fixed at RAM clear, unmoved by enabling or
                # disabling play denominations (§16). On
                # the BB2 both currently read code 01 (1c), which is precisely
                # how a conflation stays invisible. They are published under
                # separate keys and must stay that way.
                #
                # This replaces a 31-poll B0+56 inference with the machine's
                # own one-poll answer, and it is the evidence the per-denom
                # DISABLE guard prefers. NEVER been on a wire as of 2026-07-25:
                # zero B1/B2 frames have ever left this host, so an unanswered
                # poll is a REAL finding — report it as "unanswered", never as
                # "unsupported" (§4.4 makes those indistinguishable).
                b1_frame = build_meter_poll(args.address, 0xB1)
                time.sleep(SAS_POLL_FLOOR)
                r1 = poller.transport.transact(b1_frame)
                out = {"b1Sent": b1_frame.hex(" "),
                       "b1Raw": r1.hex(" ") if r1 else ""}
                current = None
                if r1:
                    p1 = poller.protocol.parse_packet(r1)
                    if p1 and p1.address == args.address and p1.command == 0xB1:
                        try:
                            current = parse_current_player_denom(p1.data)
                        except ValueError as e:
                            out["b1Detail"] = f"parse failed: {e}"
                    else:
                        out["b1Detail"] = "reply is not a B1 frame"
                else:
                    out["b1Detail"] = "unanswered (silence)"
                codes, b2_detail = read_enabled_player_denoms(
                    poller.transport, args.address, poller.protocol)
                out["b2Detail"] = b2_detail
                out["currentPlayerDenom"] = current
                out["currentPlayerDenomCents"] = denom_code_cents(current)
                out["playerDenoms"] = codes
                out["playerDenomsCents"] = ([denom_code_cents(c)
                                             for c in codes]
                                            if codes is not None else None)
                if current is not None or codes is not None:
                    # copy-then-swap: the report thread may be serializing the
                    # published dict (same law as the 0x56 read-back path).
                    mi2 = dict(stats.get("machineInfo") or {})
                    if current is not None:
                        mi2["currentPlayerDenom"] = current
                    if codes is not None:
                        mi2["playerDenoms"] = codes
                    mi2["denomsAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    stats["machineInfo"] = mi2
                result["ok"] = current is not None or codes is not None
                result["playerDenoms"] = out
                result["result"] = (
                    f"B1 -> {'0x%02X' % current if current is not None else 'unanswered'}"
                    f"; B2 -> "
                    + (", ".join(f"0x{c:02X}" for c in codes) if codes
                       else ("none enabled" if codes == [] else "unanswered")))
                logger.info("🎰 hub command {}: player denoms | B1={} B2={} "
                            "({})", cmd_id, out["b1Raw"] or "(silent)",
                            codes, b2_detail)
                return result
            if cmd.get("type") == "sas_read_game_info":
                # READ-ONLY. Bare LP B5 (§7.23, Tables 7.23a/b) — the ONLY
                # human-readable game name and paytable name anywhere in SAS,
                # plus a 2-byte-BCD max bet (larger values than 1F/53 can
                # carry), the SAS progressive group and a 32-bit enabled-level
                # bitmap.
                #
                # game 0000 = the gaming machine, and uniquely it CONSIDERS
                # DISABLED GAMES too — the one poll that
                # can tell us what the BB2's 12 "implemented" games (LP51) are
                # when LP56 only ever names game 12. If they turn out to be
                # paytable/denomination configurations of one title (§7.6.3,
                #, requires multi-game extensions for a
                # machine with several operator paytables "incluso si solo un
                # juego puede estar disponible para el jugador a la vez"), then
                # per-denom control may be a BARE LP09 to a different game
                # number and the whole B0 error-04 line is a detour.
                # NEVER SENT as of 2026-07-25 — bare or wrapped.
                game = cmd.get("game", 0)
                if isinstance(game, bool) or not isinstance(game, int) \
                        or not 0 <= game <= 9999:
                    result["ok"] = False
                    result["result"] = ("rejected: game must be 0..9999 "
                                        "(0 = the gaming machine)")
                    return result
                time.sleep(SAS_POLL_FLOOR)
                frame = build_extended_game_info_poll(args.address, game)
                reply = poller.transport.transact(frame)
                info = {"sent": frame.hex(" "), "game": game,
                        "raw": reply.hex(" ") if reply else ""}
                pkt = poller.protocol.parse_packet(reply) if reply else None
                if reply and len(reply) == 2 and reply[1] == 0x00:
                    result["ok"] = False
                    result["result"] = "busy (§4.1 [addr][00]) — retry"
                elif pkt and pkt.address == args.address \
                        and pkt.command == 0xB5:
                    try:
                        gi = parse_extended_game_info(pkt.data)
                        info.update(
                            gameNumber=gi.game_number, maxBet=gi.max_bet,
                            progressiveGroup=gi.progressive_group,
                            progressiveLevels=gi.progressive_levels,
                            progressiveLevelsRaw=(
                                gi.progressive_levels_raw.hex(" ")),
                            gameName=gi.game_name,
                            paytableName=gi.paytable_name,
                            wagerCategories=gi.wager_categories)
                        result["ok"] = True
                        result["result"] = (
                            f"B5 game {gi.game_number}: "
                            f"name={gi.game_name!r} "
                            f"paytable={gi.paytable_name!r} "
                            f"maxBet={gi.max_bet} "
                            f"wagerCategories={gi.wager_categories}")
                    except ValueError as e:
                        result["ok"] = False
                        result["result"] = f"B5 parse failed: {e}"
                else:
                    # §4.4: an unsupported long poll is IGNORED, never NACKed,
                    # so silence cannot be distinguished from "not
                    # implemented". Say UNANSWERED and nothing more.
                    result["ok"] = False
                    result["result"] = (
                        f"OUR ATTEMPT FAILED — sent {frame.hex(' ')}, got "
                        f"{reply.hex(' ') if reply else '(silence)'}; "
                        "unanswered, mechanism unknown")
                result["gameInfo"] = info
                logger.info("🎰 hub command {}: bare B5 game {} | sent={} "
                            "raw={} -> {}", cmd_id, game, frame.hex(" "),
                            reply.hex(" ") if reply else "(silent)",
                            result["result"])
                return result
            if cmd.get("type") == "set_validation_id":
                # Manual counterpart to the auto-seed off exception 0x3F: force
                # the enhanced-validation ID seed (0x4C) so a tilted (unseeded)
                # EGM can self-mint. Optional "system_id" (1..99) overrides the
                # barcode namespace. Operator-gated because on a mid-life EGM it
                # would reset the starting sequence (fine right after a RAM
                # clear; never fired automatically except off the unseeded-only
                # 0x3F). ACCEPTED = tilt cleared.
                sid = cmd.get("system_id")
                if (isinstance(sid, int) and not isinstance(sid, bool)
                        and 1 <= sid <= 99):
                    tito_host.system_id = sid
                res = tito_host.seed_validation_id(force=True)
                result["ok"] = bool(res and res.ok)
                result["outcome"] = res.outcome.value if res else "error"
                result["detail"] = res.detail if res else "no result"
                result["vgmId"] = (res.vgm_id.hex()
                                   if res and res.vgm_id else None)
                result["seq"] = (res.sequence.hex()
                                 if res and res.sequence else None)
                result["result"] = ("ack" if res and res.ok
                                    else result["outcome"])
                logger.info("🎟️ hub command {}: set validation id (sid={}) "
                            "-> {}", cmd_id, tito_host.system_id,
                            result["result"])
                return result
            if cmd.get("type") == "read_machine_info":
                # Hub/operator-invoked machine-info + games-census re-read
                # (the GR-30 refresh-button class — a button, never a
                # timer; also enqueued hub-side after an accepted G2S
                # denom write on a linked cabinet, where SAS is the denom
                # authority and must not stay stale while the G2S leg
                # changes the menu). NO wire traffic here: just re-arm the
                # paced census in stop_or_heartbeat, which does the
                # SAS_POLL_FLOOR-paced work in this same between-polls
                # window; the refreshed machineInfo rides later reports.
                machine_info_read["at"] = 0.0
                result["ok"] = True
                result["outcome"] = "rearmed"
                result["detail"] = ("machine-info + games census re-read "
                                    "armed; refreshed data rides the next "
                                    "reports")
                result["result"] = "ack"
                logger.info("📖 hub command {}: machine-info/census re-read "
                            "armed", cmd_id)
                return result
            if cmd.get("type") != "legacy_bonus":
                result["result"] = "rejected: unknown type"
                return result
            credits = cmd.get("credits")
            if (not isinstance(credits, int) or isinstance(credits, bool)
                    or not 1 <= credits <= MAX_BONUS_CREDITS):
                result["result"] = "rejected: bad credits"
                return result
            result["credits"] = credits
            frame = build_legacy_bonus_poll(args.address, credits)
            reply = poller.transport.transact(frame)
            verdict = classify_bonus_reply(reply, args.address)
            result["result"] = verdict
            logger.info("🎁 hub command {}: legacy bonus {} credits -> {}",
                        cmd_id, credits, verdict)
        except Exception as e:                      # noqa: BLE001
            result["result"] = f"error: {type(e).__name__}"
            if result.get("type") == "handpay_reset":
                # reset contract: the record ALWAYS carries ok/outcome/
                # detail — an exception is an honest ok:false, and the
                # poll thread lives on (nothing here may raise).
                result["ok"] = False
                result["outcome"] = "error"
                result["detail"] = f"{type(e).__name__}: {e}"
            elif result.get("type") in ("aft_register", "aft_transfer",
                                        "aft_set_host_cashout"):
                # same contract as handpay_reset — the AFT records ALWAYS
                # carry ok/outcome/detail even on an exception. For a push,
                # amountCents stays absent/0 so the hub NEVER debits House on
                # an errored transfer (debit-on-CONFIRM only).
                result["ok"] = False
                result["outcome"] = "error"
                result["detail"] = f"{type(e).__name__}: {e}"
                if result.get("type") == "aft_transfer":
                    result["amountCents"] = 0
            logger.warning("hub command {} failed: {}", cmd_id, e)
        return result

    def drain_hub_commands():
        """Drain + execute queued hub commands on THIS (poll) thread. Runs
        both live and parked — a parked satellite still answers commands
        (with the C3 sas_disabled refusal) so the hub/UI is never left
        hanging on a verdict."""
        if reporter is None:
            return
        while reporter.pending_commands:             # popleft is atomic
            try:
                cmd = reporter.pending_commands.popleft()
            except IndexError:
                break
            res = (run_pull(cmd) if cmd.get("type") == "aft_cashout_pull"
                   else run_hub_command(cmd))
            if res is not None:         # None: a pull kept to try again
                reporter.record_result(res)

    def run_pull(cmd):
        """One try of a cash-out pull. Returns its result, or None when
        the machine could not make it just now and the command asked to be
        kept trying (PullRetry); the result is then reported by a later
        try."""
        replaced = pull_retry.start(cmd)
        if replaced is not None:
            logger.info("🏦 cash-out pull {} gave way to {} — {}",
                        replaced.get("id"), cmd.get("id"),
                        replaced.get("detail"))
            if reporter is not None:
                reporter.record_result(replaced)
        tried = run_hub_command(cmd)
        result = pull_retry.finish(cmd, tried)
        if result is None:
            logger.info("🏦 hub command {}: the machine cannot send its "
                        "credits just now ({}) — trying again in {:.0f} s, "
                        "for up to {:.0f} s from the first try",
                        cmd.get("id"), tried.get("outcome"), pull_retry.gap,
                        pull_retry.window(cmd))
        return result

    def retry_pull_if_due():
        """Poll thread, BETWEEN polls: the next try of a waiting pull.
        Never raises (run_hub_command does not)."""
        cmd = pull_retry.due()
        if cmd is None:
            return
        res = run_pull(cmd)
        if res is not None and reporter is not None:
            reporter.record_result(res)

    def handle_cashout_if_pending():
        """Answer a machine-initiated host-cashout request (exception 0x6A
        or 0x6B) on THIS (poll) thread, BETWEEN polls — the transport
        single-writer rule (never a re-entrant transact inside the
        exception callback, never a second serial writer). The answer
        itself is answer_cashout_request: armed, the credits (or the win)
        go to the host and the hub credits the pinned wallet on the
        confirmed completion; not armed, the request is declined so the
        machine cashes out its own way at once. Never raises — an
        exception here would kill the poll loop via SASPoller.run's bare
        stop()."""
        if not cashout_state["pending"]:
            return
        if not sas_enabled.is_set():
            cashout_state["pending"] = False
            return                                 # parked — no wire traffic
        rec = None
        try:
            rec = answer_cashout_request(
                aft_host, cashout_state["code"], cashout_state["armed"],
                cashout_state["accountId"],
                on_wire=lambda lbl, rq, rp: logger.info(
                    "🏦 {} REQ {} | RESP {}", lbl, rq.hex(),
                    rp.hex() if rp else "(silence)"))
        except Exception as e:                     # noqa: BLE001 — never fatal
            logger.warning("🏦 host-cashout failed: {}", e)
            if cashout_state["armed"]:
                rec = {"id": f"cashout-{int(time.time() * 1000)}",
                       "type": "aft_cashout",
                       "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
                       "accountId": cashout_state["accountId"],
                       "ok": False, "outcome": "error", "amountCents": 0,
                       "detail": f"{type(e).__name__}: {e}",
                       "result": "error"}
        # The machine repeated its request while this one was being
        # answered; those repeats are the same request, already dealt with.
        cashout_state["pending"] = False
        if rec is not None and reporter is not None:
            reporter.record_result(rec)

    def heartbeat_if_due(now):
        if now - hb["last"] >= HEARTBEAT_SEC:
            hb["last"] = now
            st = poller.state
            logger.info("heartbeat: polls={} online={} events={} "
                        "meterChanges={} lastSeen={:.0f}s ago{}",
                        stats["polls"], st.online, stats["events"],
                        stats["meter_changes"],
                        (now - st.last_seen) if st.last_seen else -1,
                        "" if sas_enabled.is_set() else " [SAS PARKED]")

    def stop_or_heartbeat():
        stats["polls"] += 1
        drain_hub_commands()
        # C3 PARK POINT — why here and not inside SASPoller: run() only
        # calls poll_once() after this stop callback returns, so HOLDING
        # the poll thread here parks the loop with zero core changes — no
        # polls, no wire bytes, port and thread stay alive. wait(0.2)
        # bounds the resume latency at 200 ms with no busy spin; commands
        # arriving while parked still drain (refused with honest records)
        # and the heartbeat stays alive in the journal. The one poll_once
        # already in flight when the flip lands is unavoidable — the park
        # takes effect within a single poll cycle. When enabled, wait()
        # returns True immediately, so the live path pays nothing.
        parked = False
        while not stop["flag"] and not sas_enabled.wait(0.2):
            parked = True
            drain_hub_commands()
            retry_pull_if_due()         # ends it: "SAS is disabled"
            heartbeat_if_due(time.monotonic())
        if stop["flag"]:
            return True
        now = time.monotonic()
        # Coming back from a park we have sent nothing for as long as it
        # lasted, and a machine that hears no address byte for 5 s will not
        # answer its own address again until it sees the sync poll (SAS 6.02
        # §3.3) — so send one NOW. Until v0.3.13 this only asked the poller
        # to lead its next poll with one, and the rest of this pass (the
        # AFT status read, a pending cash-out) polled the machine first:
        # every poll read silence and the hub was told "not registered"
        # for the next thirty seconds (audit item 27).
        if parked:
            poller.sync_now()
        # Machine-initiated host-cashout (0x6A) answered here, between polls
        # (poll thread, same window as the AFT cache — never races a wire
        # exchange). No-op unless a 0x6A was flagged while armed. Gated ONLINE
        # (a 0x6A only fires on a live, armed machine).
        if poller.state.online:
            handle_cashout_if_pending()
            # A transfer whose final status was not read in time is followed
            # up here until the machine gives one (SAS 6.02 §8.3: "It is the
            # responsibility of the host to read the completion status").
            try:
                for ended in aft_host.service_open():
                    note_transfer_end(ended, reporter)
            except Exception as e:                        # noqa: BLE001
                logger.warning("🏦 AFT follow-up failed (ignored): {}", e)
            # Same for a ticket redemption the machine accepted and has
            # not reported the end of (§15.12, exception 68).
            try:
                tito_host.service_open_redemption()
            except Exception as e:                        # noqa: BLE001
                logger.warning("🎫 redemption follow-up failed (ignored): "
                               "{}", e)
        elif cashout_state["pending"]:
            # STALE-0x6A guard: a host-cashout request raised while the link
            # was up but not yet answered when the machine dropped OFFLINE is
            # dead — the button press that raised it is long gone. Clear it so
            # an offline->online bounce can't fire a surprise EGM->host against
            # a fresh (or nobody's) session. handle_cashout_if_pending is
            # online-gated, so this is the only place an unanswered pending
            # flag is retired (the machine's own default already ticketed it).
            cashout_state["pending"] = False
            logger.info("🏦 dropped a stale host-cashout request (machine went "
                        "offline before it could be answered)")
        # A cash-out pull the machine could not make a second ago: its next
        # try. After the machine's own cash-out request above, so a press
        # of its CASH OUT button is answered first. Not gated on the link:
        # with the machine not answering, the try ends the wait by saying
        # so.
        retry_pull_if_due()
        # AFT status cache (poll thread = the only transport toucher). The
        # reporter thread only READS stats["aft"] (single-writer/single-reader,
        # lock-free, like stats["last_meters"]). Throttled to AFT_STATUS_SEC
        # and gated ONLINE so a dark link stays quiet. Only reachable while
        # ENABLED (the park loop above holds first), so a parked port stays
        # wire-silent here too. Feeds the hub's report aft block -> the
        # hub-side auto-register trigger. Never raises.
        if reporter is not None and poller.state.online \
                and now - aft_next["at"] >= AFT_STATUS_SEC:
            aft_next["at"] = now
            try:
                reg = aft_host.registration_status()          # 73/FF
                asset_raw = aft_host.read_asset(reg=reg)       # echo/7B/74
                # 74/FF interrogate (read-only, never changes lock state):
                # availXfers/aftStatus feed the hub's transfer-eligibility
                # truth — a RAM clear turns the in-house class OFF while
                # registration survives (the live 07-09 refusal), and the
                # Wallet should know BEFORE a push, not from a refusal.
                ls = aft_host.read_lock_status()
                # The ticket expiry the machine reports now, against what
                # it reported when the header went on (TicketHeaderState.
                # on_expiry_report). Only while a header is on.
                if ticket_header.expiry_baseline is not None:
                    was = ticket_header.expiry_baseline
                    ev = read_extended_validation_status(
                        poller.transport, args.address, poller.protocol)
                    if ev is not None and ticket_header.on_expiry_report(
                            ev.cashable_expiration_days):
                        logger.warning(
                            "🎟️ the machine now reports ticket expiry {}d; "
                            "it reported {}d when the header went on — its "
                            "ticket settings changed, sending the header "
                            "again", ev.cashable_expiration_days, was)
                stats["aft"] = {
                    "registered": bool(reg and reg.registered),
                    "statusCode": reg.status if reg else None,
                    "asset": int.from_bytes(asset_raw, "little")
                             if asset_raw else None,
                    "posId": int.from_bytes(reg.pos_id, "little")
                             if reg and reg.pos_id and any(reg.pos_id)
                             else None,
                    "keyFp": reg.registration_key.hex()[:12]
                             if reg and reg.registration_key
                             and any(reg.registration_key) else None,
                    "availXfers": ls.available_transfers if ls else None,
                    "aftStatus": ls.aft_status if ls else None,
                    # The host cashout status byte (SAS 6.02 Table 8.2b):
                    # bit 0 the host may change the enable, bit 1 cashout
                    # to host is enabled now, bit 2 hard mode. THIS is
                    # what says whether the machine's CASH OUT button will
                    # raise 6A; availXfers bit 1 is not.
                    "hostCashoutStatus": ls.host_cashout_status
                                         if ls else None,
                    # "zero": transfers carry a registration key of all
                    # zeros and need no registration. "machine": this
                    # machine refused those and is sent its own key.
                    "keyMode": aft_host.key_mode.mode,
                    # tri-state on purpose: None = unknown (silent read /
                    # old firmware) — the hub/UI may only act on a REAL
                    # False (never exclude a machine on missing data)
                    "inHouseEnabled": bool(ls.aft_status
                                           & AFT_ST_IN_HOUSE_ENABLED)
                                      if ls else None,
                }
            except Exception as e:                            # noqa: BLE001
                logger.warning("AFT status read failed (ignored): {}", e)
        if not poller.state.online:
            machine_info_read["at"] = 0.0       # re-read after a reconnect
            clock_next["at"] = 0.0              # and look at its clock again
        # The machine's clock: looked at when the machine comes up and once
        # a day, set when it is off (sync_machine_clock). Poll thread, and
        # only reachable ENABLED, like everything else here.
        if poller.state.online and now >= clock_next["at"]:
            clock_next["at"] = now + CLOCK_RETRY_SEC
            try:
                time.sleep(SAS_POLL_FLOOR)
                ck = sync_machine_clock(poller.transport, args.address,
                                        poller.protocol)
                clock_next["at"] = now + (
                    CLOCK_CHECK_SEC if ck["state"] in ("in_step", "set")
                    else CLOCK_RETRY_SEC if ck["state"] in ("busy", "silent")
                    else CLOCK_LEAVE_SEC)
                stats["clock"] = dict(
                    ck, checkedAt=time.strftime("%Y-%m-%dT%H:%M:%S"))
                (logger.info if ck["state"] in ("in_step", "set", "unread")
                 else logger.warning)("🕒 {} ({})", ck["detail"],
                                      ck["state"])
            except Exception as e:                    # noqa: BLE001
                logger.warning("machine clock check failed (ignored): {}", e)
        # Machine-info + games-census read (identity 0x1F + A0/51/56 census).
        # A SAS machine reports its ACCOUNTING DENOMINATION on the 0x1F frame.
        # The code and its Table C-4 value both go to the hub; neither is
        # used to scale a meter here, and the hub only offers the value for
        # the operator to confirm. Gated ONLINE and only reachable ENABLED (the park
        # loop holds first), so a dark/parked machine stays wire-silent.
        # LIFECYCLE ("at" = next-attempt time, None = idle): armed at bringup;
        # re-armed by an offline drop (above), an LP09 toggle, a 0x3C/0x8C
        # machine event (on_typed_event, settle-delayed), or the hub's
        # read_machine_info command — event/operator-driven, never a
        # free-running refresh timer (dormancy law). A FAILED attempt retries
        # on MACHINE_INFO_RETRY_SEC (busy frame: MACHINE_INFO_BUSY_SEC)
        # instead of latching — the old one-shot latched done BEFORE the try,
        # so a single boot-busy/short/CRC-failed 0x1F meant a whole online
        # session with no machineInfo, no Games button, and no census at all.
        if reporter is not None and poller.state.online \
                and machine_info_read["at"] is not None \
                and now >= machine_info_read["at"]:
            # the retry is pre-set BEFORE the wire try: no outcome (data,
            # silence, malformed, transport error) may hot-loop the wire
            machine_info_read["at"] = now + MACHINE_INFO_RETRY_SEC
            try:
                # Carry PREVIOUS values forward: a silent single on a re-read
                # must NOT wipe a known field (that would yank the UI's 🎲
                # Games button right after a successful toggle). Copy, then
                # overwrite only fields with fresh data, publish once at the
                # end (never mutate the published dict — the report thread
                # may be serializing it).
                mi = dict(stats.get("machineInfo") or {})
                fresh = set()
                # Frame 1 of the census (1F, then A0/51/56 and — on a
                # multi-denom machine — B1/B2) — paced like the other
                # three: SAS forbids polling one machine faster than 200ms,
                # and this fires milliseconds after a general poll. An
                # over-polled machine answers silence, which here reads as
                # "unsupported" (the LP09 read-back's lesson).
                time.sleep(SAS_POLL_FLOOR)
                resp = port.transact(build_meter_poll(args.address, 0x1F))
                if resp and len(resp) == 2 and resp[1] == 0x00:
                    # busy frame (SAS 6.02 §4.1): awake but can't service the read yet
                    # (the boot-busy chirp window rides the first online
                    # flip — "online" precedes readiness). NOT a consumed
                    # attempt: retry soon, and skip the census singles too
                    # (a busy machine reads all-silent — 600ms of pacing to
                    # learn nothing).
                    machine_info_read["at"] = now + MACHINE_INFO_BUSY_SEC
                else:
                    pkt = protocol.parse_packet(resp) if resp else None
                    if pkt and pkt.address == args.address \
                            and pkt.command == 0x1F:
                        gc = parse_machine_id(pkt.data)
                        _dc = denom_code_cents(gc.denomination_code)
                        mi.update(
                            denomCode=gc.denomination_code,
                            # its value in SAS 6.02 Table C-4, whole cents
                            # only (the hub's setting is whole cents). Named
                            # apart from the hub's own "denomCents", which is
                            # what the OPERATOR set.
                            denomCodeCents=_dc if isinstance(_dc, int)
                            else None,
                            gameId=gc.game_id or None,
                            paytableId=gc.paytable_id or None,
                            rtpRaw=gc.rtp_raw or None,
                            maxBet=gc.max_bet,
                            # identity staleness stamp — only a PARSED 0x1F
                            # earns one, so carried-forward data can never
                            # render as present-tense truth
                            readAt=time.strftime("%Y-%m-%dT%H:%M:%S"))
                        fresh.add("identity")
                        machine_info_read["at"] = None  # idle until re-armed
                        logger.info("📖 machine-info: denomCode={} ({}) "
                                    "game={} paytable={} rtp={} maxBet={}",
                                    gc.denomination_code,
                                    f"{_dc} cents" if _dc is not None
                                    else "no Table C-4 value",
                                    gc.game_id, gc.paytable_id, gc.rtp_raw,
                                    gc.max_bet)
                    # Games census — three more paced best-effort singles,
                    # run UNCONDITIONALLY: their machine support is
                    # independent of 0x1F, so a silent/short/CRC-failed
                    # identity read must not suppress the census (the old
                    # nesting did exactly that — one bad 0x1F = no Games
                    # button and no denomSuggest all session). §4.4: an
                    # unsupported poll is IGNORED, never NACKed, so silence
                    # just leaves the prior value in place.
                    #   0xA0 game-0000 = enabled features; Features2 bit 7
                    #     is the multi-denom-extensions gate the FUTURE
                    #     per-denom control (B0 preamble, bytes off-disk)
                    #     will be gated on. NOT a bare type-R — Table 7.14a
                    #     wants [addr][A0][game# BCD][CRC].
                    #   0x51 = total games implemented (2-BCD count).
                    #   0x56 = game numbers enabled AT THE CURRENT DENOM
                    #     (the LP09 write's read-back).
                    def _census(cmd_b, frame, fold):
                        # THE PARK PROMISE outranks the census: zero frames
                        # leave the port while parked. The park loop can only
                        # hold BEFORE stop_or_heartbeat's body, so a census
                        # already in flight when the operator parks would
                        # otherwise keep polling for the rest of its paced
                        # sequence — and the sequence grew from four frames to
                        # six when B1/B2 joined it (2026-07-25). Re-check the
                        # flag between frames; an aborted census just leaves
                        # "at" on its retry and carries prior values forward.
                        if not sas_enabled.is_set():
                            return
                        try:
                            time.sleep(SAS_POLL_FLOOR)
                            r = port.transact(frame)
                            p = protocol.parse_packet(r) if r else None
                            if p and p.address == args.address \
                                    and p.command == cmd_b:
                                fold(p.data)
                                fresh.add("census")
                        except Exception as ce:       # noqa: BLE001
                            logger.debug("census {:02X} skipped: {}",
                                         cmd_b, ce)
                    def _features(d):
                        f = parse_enabled_features(d)
                        mi["multiDenom"] = f.multi_denom_extensions
                        # §2.3.3: 40 ms between polls where the machine
                        # supports it, 200 ms otherwise. Only ever lowered
                        # on the machine's own word.
                        fast = f.supports_fast_polling
                        # (min: a test run shrinks SAS_POLL_FLOOR to keep
                        # the wall clock short, and 40 ms must not then
                        # be the slower of the two)
                        gap = min(SAS_FAST_POLL, SAS_POLL_FLOOR) if fast \
                            else SAS_POLL_FLOOR
                        mi["pollRateMs"] = int(round(
                            (SAS_FAST_POLL if fast else 0.2) * 1000))
                        if port.poll_gap != gap:
                            port.poll_gap = gap
                            logger.info(
                                "⏱️ polling rate: {} ms between polls to "
                                "this machine ({})",
                                mi["pollRateMs"],
                                "its A0 answer sets the 40 ms bit"
                                if f.polling_40ms else
                                f"{f.validation_style} validation requires "
                                "40 ms support" if fast else
                                "it does not say it supports 40 ms")
                    _census(0xA0, build_enabled_features_poll(args.address),
                            _features)
                    _census(0x51, build_meter_poll(args.address, 0x51),
                            lambda d: mi.__setitem__(
                                "totalGames", parse_total_games(d)))
                    _census(0x56, build_meter_poll(args.address, 0x56),
                            lambda d: mi.__setitem__(
                                "enabledGames",
                                [g for g in parse_enabled_game_numbers(d)
                                 if g]))
                    #   0xB1/0xB2 = the PLAYER denominations (§16.3 / §16.4) —
                    #     current selection and the enabled set. Kept in keys
                    #     of their own: denomCode above is the ACCOUNTING
                    #     denomination from 0x1F and the two must never be
                    #     conflated (on the BB2 they coincidentally both read
                    #     01 today, which is exactly how that hides). Skipped
                    #     only on a machine that positively says it has no
                    #     multi-denom extensions — such a machine IGNORES both
                    #     polls (§16.3/§16.4), so asking would burn 400 ms of
                    #     pacing to learn nothing. Exception 0x3C names B2 among
                    #     the polls an operator config change invalidates
                    #, and 0x3C already re-arms this
                    #     whole census — so B1/B2 refresh with it for free.
                    if mi.get("multiDenom") is not False:
                        _census(0xB1, build_meter_poll(args.address, 0xB1),
                                lambda d: mi.__setitem__(
                                    "currentPlayerDenom",
                                    parse_current_player_denom(d)))
                        _census(0xB2, build_meter_poll(args.address, 0xB2),
                                lambda d: mi.__setitem__(
                                    "playerDenoms",
                                    parse_enabled_player_denoms(d)))
                    if "census" in fresh:
                        # separate stamp from readAt on purpose: the singles
                        # carry prev forward on silence, so only a parsed
                        # frame proves the GAMES data is current
                        mi["censusAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    if fresh:
                        stats["machineInfo"] = mi         # publish once
                        logger.info("📖 games census: multiDenom={} total={} "
                                    "enabled={} playerDenoms={} "
                                    "currentPlayerDenom={} (accounting denom "
                                    "is denomCode={}, a DIFFERENT thing)",
                                    mi.get("multiDenom"),
                                    mi.get("totalGames"),
                                    mi.get("enabledGames"),
                                    mi.get("playerDenoms"),
                                    mi.get("currentPlayerDenom"),
                                    mi.get("denomCode"))
            except Exception as e:                      # noqa: BLE001
                logger.warning("machine-info read failed (ignored): {}", e)
        # C2 ticket-header push (poll thread — the only transport toucher).
        # Gated machine-ONLINE, and only reachable while ENABLED (the park
        # loop above holds first), so a parked or dark machine defers with
        # zero wire traffic. mark_attempted runs BEFORE the wire try. A
        # failed attempt is tried again after a growing wait, and at once
        # when the machine says its setup changed (TicketHeaderState); the
        # verdict rides every snapshot via ticketData.detail. Only the
        # first failure of a run and a changed reason are logged, so a
        # machine that never takes a header does not fill the journal.
        if poller.state.online:
            due = ticket_header.due()
            if due is not None:
                ticket_header.mark_attempted(due["rev"])
                seen = {}
                try:
                    ok, detail = apply_ticket_header(
                        poller.transport, args.address, due,
                        protocol=poller.protocol, report=seen)
                except Exception as e:                        # noqa: BLE001
                    ok, detail = False, (f"apply error: "
                                         f"{type(e).__name__}: {e}")
                tries = ticket_header.tries
                first = ticket_header.failures == 0
                changed = detail != ticket_header.detail
                ticket_header.record_result(due["rev"], ok, detail)
                if ok:
                    ticket_header.expiry_baseline = seen.get("expiry")
                    logger.info("🎟️ ticket header rev {} APPLIED{}: {}",
                                due["rev"],
                                f" on try {tries}" if tries > 1 else "",
                                detail)
                elif first or changed:
                    logger.warning(
                        "🎟️ ticket header rev {} NOT applied (try {}, next "
                        "in {:.0f}s): {}", due["rev"], tries,
                        ticket_header.retry_in() or 0.0, detail)
        heartbeat_if_due(now)
        return stop["flag"]

    poller.run(interval=args.interval, max_polls=args.max_polls,
               stop=stop_or_heartbeat)
    st = poller.state
    logger.info("stopped: online={} events={} meterChanges={}",
                st.online, stats["events"], stats["meter_changes"])


if __name__ == "__main__":
    main()
