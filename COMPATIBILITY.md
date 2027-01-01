# CabiNet Slot Machine Compatibility Matrix

Which slot machines can talk **direct G2S over IP** to CabiNet, and which need the **SMIB hardware bridge** running SAS over RS-232. The machines we haven't seen are the whole point of sharing this — use this file to figure out what YOUR machine speaks, then follow `deploy/DEPLOY.md` § "Slot machines" for the exact settings (some fields are one-shot until a RAM clear — read that section before touching the operator menu).

> **The two golden rules, wherever your machine came from:**
> 1. **G2S machine, any brand (IGT included):** set the host URL on the machine to `http://192.168.50.2:8081/G2S` — a one-time per-machine step (IGT AVP screens in `deploy/AVP_SETUP.md`) — and if the machine offers a G2S **flavor/dialect selector, pick IGT**. *(Automatic host delivery over DHCP is a work in progress; for now every brand takes the host URL by hand.)*
> 2. **SAS machine:** validation = **Secure Enhanced** if offered, otherwise **System** — both tie into the hub. Enable AFT and legacy bonusing if the menu has them.

> **Status: PRELIMINARY**. Cutoffs below are compiled from vendor docs, GSA listings, and NLG / Slottech community knowledge. Bench results from real machines take precedence over any claim here — that's where your machines come in. When in doubt: **test, then open an issue with a support bundle + your row for the bench log**.

> Confidence labels: **[V]** verified by cited source · **[T]** training-data knowledge, not freshly cited · **[U]** uncertain, see Uncertainties section.

---

## How to read this

- **Direct G2S** — EGM speaks G2S over Ethernet natively; CabiNet host connects to the machine without a SMIB.
- **SAS only** — serial SAS over RS-232; CabiNet needs the SMIB hardware bridge.
- **Depends** — same cabinet shipped with multiple CPU boards / OS families; G2S only on the newer ones.

---

## IGT

| Model / Family | G2S Status | Notes |
|---|---|---|
| S-Series, S+, S2000, S3000 | SAS only [T] | 1980s–early 2000s reel/video; no Ethernet stack. SMIB required. |
| Game King (I-Game) | SAS only [V] | Confirmed on NLG / Slottech via SAS RS-232. |
| Vision Series, Reel Touch | SAS only [T] | Pre-AVP. |
| AVP 1.x (early G20/G23) | SAS only [T] | Original AVP launch (~2005–2007), predates IGT's G2S production rollout. |
| AVP 2.0 / 2.5 | Depends — likely SAS in field [U] | Platform supports Ethernet; G2S stack enabled depends on game-package SKU and jurisdiction approval. Most field machines are SAS. |
| **AVP 3.0 (Family 14, OS 014-00305+)** | **Direct G2S** [V/T] | Family 14 quick-reference and IGT sbX training material confirm G2S in this OS family. AVP 3.0 / Crystal Curve / CrystalView ship with this. |
| AVP 4.x / Axxis / CrystalDual | Direct G2S [T] | Modern IGT cabinets, factory G2S. |

**Cutoff for IGT AVP:** look for OS **Family 014** (`AVP014-00xxx`). Family 12/13 = SAS-era; Family 14 = G2S-capable.

---

## WMS / Scientific Games / Light & Wonder

| Model / Family | G2S Status | Notes |
|---|---|---|
| **Bluebird 1 (BB1, CPU-NXT1)** | **SAS only** [V/T] | NLG and Slottech BB1 threads only discuss SAS. NXT1 has no native Ethernet G2S stack. SMIB required. |
| Bluebird 2 (BB2, CPU-NXT2) | Depends — usually SAS [V/U] | BB2 cabinets shipped with CPU-NXT2 (SAS-era). G2S only after CPU-NXT3.2 retrofit. |
| **BB2 / BB2E with CPU-NXT3 / NXT3.2 retrofit** | **Direct G2S** [V] | Part `A-026352-xx` (GETT CPU131) fits BB2/BB2E and BB3. Look for "G2S Diagnostics Menu" in the OS. |
| Bluebird xD (BBxD) | Direct G2S [T] | ~2010, NXT-series CPUs. |
| Helios / Bluebird 3 (BB3) | Direct G2S [V] | Ships with CPU-NXT3.2 by default. |
| Gamefield xD, Twinstar, Kascada | Direct G2S [T] | Modern L&W cabinets, factory G2S. |

**Cutoff for WMS BB2/BB2E:** open the CPU cage. Stamped **`A-017999-xx`** = NXT2, SAS only, SMIB required. Stamped **`A-026352-xx`** = NXT3.2, G2S possible. Confirm in operator menu by looking for the **G2S Diagnostics Menu** entry — its presence means G2S stack is live in that OS.

> "Sentinel" in WMS context = the iVIEW-style player tracking display, **not** a protocol. Don't confuse it.

---

## Bally / Scientific Games

| Model / Family | G2S Status | Notes |
|---|---|---|
| S6000 / S9000 / Game Maker (mechanical & early video) | SAS only [T] | iView SMIB attaches externally; no native G2S. |
| Alpha 1 | SAS only [T] | First-gen Alpha (~2003); pre-G2S. |
| Alpha 2 (Pro Series V22, V32) | Depends — newer CMS-Phase-2 firmware adds G2S [V] | Phase 2 doc enables "web-based communications including G2S" on Alpha and S6000. Most field Alpha 2s are still SAS via iView. |
| Alpha 2 Pro V32 / Pro Wave / Pro Curve | Direct G2S in supported builds — **Pro Curve bench-proven** (see Bench-test log) | Modern Alpha 2 deployments with current OS. Bench 2026-09: joins direct-G2S; TITO ticket-out and ticket-in work; WAT (AFT) transfer **out** of the machine works; WAT transfer **in** is refused by the cabinet without a physical card reader. |
| **Alpha Elite (V32 Elite, Pro Slant Elite)** | **Direct G2S** [T] | 2014+ generation, factory G2S. |

---

## Aristocrat

| Model / Family | G2S Status | Notes |
|---|---|---|
| MK5 | SAS only [T] | Late-1990s; serial only. |
| MK6 (XCite, Hyperlink) | SAS only [V/T] | Slottech Jan 2020 thread confirms G2S adoption was minimal. |
| MK7 / Viridian (incl. Viridian WS) | SAS only by default; G2S possible in later OS [V/U] | Same hardware family as MK6 with separate GPU. G2S not standard on MK7. |
| **Helix / Helix+ (MK8 lineage)** | **Direct G2S** [V] | Service manual references "G2S host" for ID Reader, downloads, operator authorization. |
| Helix XT | Direct G2S [V] | 2018+ manual is explicitly G2S-aware. |
| Edge X, ARC Single/Double, MarsX, Neptune | Direct G2S [T] | Modern Aristocrat cabinets. |
| Vertex progressive controller | G2S [V] | Aristocrat used G2S here before main cabinets did. |

---

## Konami

| Model / Family | G2S Status | Notes |
|---|---|---|
| Advantage Series (pre-Podium) | SAS only [T] | |
| Podium KP3 | SAS only at launch; G2S "future" [V] | Konami's KP3 page stated G2S compatibility was a future release. Field KP3s deployed pre-2015 are SAS. |
| **Concerto / Concerto Crescent (KP3+)** | **Direct G2S** [V] | KP3+ is the G2S-era generation, debuted G2E 2015. |
| Concerto Stack / Coda / Opus | Direct G2S [T] | KP3+ derivatives. |
| Dimension 27 / 49 (Dimension XL) | Direct G2S [T] | Modern. |

---

## Other vendors

| Vendor / Family | G2S Status | Notes |
|---|---|---|
| Ainsworth / A560 | SAS only [V] | Pre-G2S era. |
| Atronic Cashline / E-motion | SAS only [V] | Pre-G2S era. |
| Spielo (post-Atronic) INTELLIGEN / G3 cabinet | Direct G2S [V] | INTELLIGEN was first G2S-compatible system on government VLTs (2010). |
| AGS (Orion, ICON, Curve, Starwall) | SAS standard; G2S on newer Orion variants [V/U] | |
| Everi / Multimedia Games (Empire, Player Station) | Mixed — G2S on tournament/newer builds [V] | Slottech reports G2S can be enabled for tournament setups. |

---

## Uncertainties (verify on bench before publishing)

1. **Earliest AVP Family 014 OS rev with production G2S stack.** The `00305` lower bound is from the OS quick-reference; the very earliest builds may have G2S disabled or jurisdiction-locked.
2. **BB2 NXT2 → NXT3.2 upgrade reality.** Strong evidence points to a **board swap** (different part numbers) being required, not a re-flash. If your BB2/BB2E came with NXT3.2 from the factory, that's a useful data point — report it.
3. **Bally Alpha 2 G2S firmware revision.** "Phase 2 CMS" is from a 2010 Bally G2E announcement; the specific Alpha 2 OS build that exposes G2S is not nailed down in public docs.
4. **Aristocrat MK7/Viridian G2S.** The 2020 Slottech consensus is "G2S barely used"; whether the MK7 OS even has a G2S stack to enable is unclear.
5. **Konami KP3 retrofit path.** Whether KP3 cabinets ever got a field-upgradable G2S package, or whether you must move to KP3+ hardware, is unclear.

---

## SAS validation modes — CabiNet host support

> Live-proven on the WMS BB2 (SAS 6.02) via the Zero 2W SMIB. Host-side code: `SAS/core/sas_tito_host.py`; ticket ledger: the hub TitoAuthority (`/api/tito`, backed by `G2S/hub_store.py`).

| Mode | Host support | Bench status |
|---|---|---|
| **Secure enhanced** — EGM self-mints 16-digit validation numbers, no per-cashout host gate | **Current primary.** A one-time 0x4C validation-ID seed answers the EGM's 0x3F "validation ID not configured" tilt (auto-seed in `sas_tito_host.py`, cooldown-gated, only fires while unseeded); the host captures each printed ticket via 0x4D and records it to the hub ledger (`record_issued` → `/api/tito/issued`), the same ledger behind cross-machine redemption. | Auto-seed + self-mint live-proven 2026-07-09 (post-RAM-clear pivot); cross-machine TITO loop through the hub live-proven 2026-07-08 (WMS BB2 ticket → IGT AVP and AVP voucher → BB2, on paper) |
| **System** — host mints the validation number in real time (exception 0x57 → 0x58 reply) | **Kept dormant as the compatibility fallback — toggleable.** hub.db `host_settings.sysval_fallback` (absent = on), Settings-tab toggle in the web UI; each satellite flips `SASTITOHost.auto_service` from the hub's report reply. Toggled off, a 0x57 goes unanswered and the cash-out falls to the machine's own handpay path. | Live-proven 2026-07-08 (0x57 → 0x58 → 0x3D → 0x4D handshake on the WMS BB2) |
| **Standard** — machine-only validation | Read-path fallback only: the 0x3D cash-out-ticket read (its validation field is all zeros when the machine is configured enhanced/system). | Guide-cited (Montana §4.6.3); the all-zeros-when-enhanced behavior observed live in the 0x57 handshake chain |

**RAM-clear gotchas (live, 2026-07-09, WMS BB2):** a RAM clear resets the machine's validation setup — the EGM tilts with exception 0x3F until the host re-seeds the validation ID (the auto-seed handles this; re-check the validation-mode selection in the operator menu) — **and silently disables in-house AFT transfers** while leaving AFT registration intact (every 0x72 then answers 0x82 "not a valid transfer function", lock requests draw 0xFF, and the 0x74 status advertises printer-only). Re-enable AFT/cashless in the operator menu after any RAM clear.

---

## SAS money-scale & multidrop portability (untested machines)

> The bench floor is a **penny** WMS BB2 at **SAS address 1**. Two behaviors were calibrated to that machine; both now degrade honestly for a differently-configured SAS cabinet, but a non-penny box needs one operator step.

- **Set the denomination for any non-penny machine.** A linked SAS leg reports its credits as a **raw 0x1A credit count**; the hub converts to money with `credits × denomination × 1000` millicents. The machine *does* carry its own denomination in the 0x1F frame, but the SAS **denomination-code → cents table lives in the full SAS spec, not the on-disk Montana guide**, so CabiNet does **not** decode it — guessing another vendor's code table would swap a visible assumption for a silent misread. When the denomination is unset the hub falls back to **1¢/credit**: correct for a penny machine, but a `$1` / nickel / quarter cabinet then reads its CREDITS value **and tournament score** low by the denom factor (100× on a `$1` box, 5× on a nickel). This is now surfaced, not silent — the floor tile shows **"denom unset · 1¢/credit assumed"** and the tournament seat carries a `denomAssumed` flag — but **you must set the real denomination** in the machine's ⚙ Options (tap its name → *Denomination*, whole cents `1..10000`) before its money and race score are correct. Set a penny machine to `1` to clear the note. Money **transfers** (AFT fund / cash-out) are cents-based and stay correct regardless; only the displayed value and the leaderboard scale off the denomination.
- **Exceptions at address 6/12 on a larger multidrop loop.** A SAS machine answers a general poll with `address | 0x80` as a busy/NACK chirp (live-seen on the addr-1 BB2 as `0x81`). That value collides with two documented general-poll exceptions — **`0x86` "game out of service" (address 6)** and **`0x8C` "game selected" (address 12)**. The poller now **dispatches** the byte as a real exception when it matches a documented code and only folds it as a busy chirp otherwise, so a spec-compliant machine at those addresses reports its status correctly. Addr-1 machines (the common home case) are unaffected: their chirp `0x81` has no documented exception entry and still folds.

---

## Bench-test log (real iron)

> Empirical findings from running CabiNet against actual hardware — the dev bench AND community machines. **This section overrides anything above.** Format: machine + OS rev → result + any quirks/timeouts/workarounds. Running it on a machine not listed here? A row for this table (plus a support bundle if anything fought back) is the single most valuable thing you can send.

| Date | Machine | OS / CPU rev | Result | Notes |
|---|---|---|---|---|
| 2026-07-13 | IGT AVP (`IGT_001122334455`) | Family 14, direct-G2S (cert-less; host URL set manually) | **RFID Companion LIVE**: Pi Zero 2W + PN532 (`companion-avp`, G2S-only, no SAS leg) → tap fob `6CB16F06` → hub `setIdValidation` → **carded player menu on the AVP's own glass, functional**. | ⚡ **The Companion Zero powers off the AVP's BUILT-IN USB HUB with NO issues — no separate PSU.** `vcgencmd get_throttled`=**0x0** (zero undervoltage/throttle since boot), core 1.256 V, 36 °C, and the Realtek RTL8152 USB-Ethernet HAT enumerates clean on that same hub — so the cabinet powers both the Zero and its wired-net HAT. Universal i2c-gpio wiring (GPIO23/24 → `/dev/i2c-11`, `delay_us=2`). Bring-up gotcha: an intermittent SDA dupont read as GPIO23 hard-low (a forced pull-up couldn't lift it) — **reseat fixed it**; `pinctrl get 23,24` (both must idle HIGH) is the fast check. The AVP's own built-in `idReader` device returns `APX016 Device Disabled` and is unused — the card is injected host-side via `setIdValidation`. |
| 2026-07-08 | WMS BB2 (bench) | game ID `WM`/`000`, paytable `42B19D`, base 95.99%, SAS **6.02**, serial 1000, 1¢ denom | **SAS FULLY PROVEN via Zero 2W SMIB**: general+long polls, legacy bonus 0x8A credited $0.10 (visually confirmed), AFT 0x73 registration completed (asset 1000, POS 1, key echoed back) | **ROOT-CAUSE LANDMINE**: `tcdrain()`/`flush()` between the wakeup byte and frame body sleeps ~20 ms on Pi kernels → violates spec §2.3.2 (5 ms inter-byte max) → machine silently discards EVERY multi-byte poll while answering 1-byte general polls. Fixed in `sas_serial.send_frame` (busy-wait ~0.86 ms, never drain mid-frame). Other live-proven facts: exception `0x1F` = "no activity, waiting for player" (spec §12.6), streams in attract, flips to `0x00` when credits present; 0x73 response layout `[len][status][asset 4][key 20][POS 4]` confirmed; reg status `0x80`=unregistered `0x01`=registered; Type-R polls bare (no CRC) confirmed; machine ACKs Type-S with bare address byte; wedged-UART recovery = reboot the SMIB (power cycle). |
| 2026-07-16 | WMS BB2E (bench, dual-protocol) | NXT3.2, SAS 6.02 + G2S | **Dual-protocol LIVE**: the same bench BB2E joined G2S with the **flavor/dialect selector = IGT** and host URL `http://192.168.50.2:8081/G2S`, while SAS stays connected via the SMIB — the hub links both legs into **one tile, with every command going over SAS** (the lock, transfers, cash-out, handpay reset, bonus, ticket text and expiry, the clock). G2S on a linked machine is for reading: meters, events, status, the handpay record. Only what SAS cannot do is left on G2S, and only when someone asks: per-title game control, an option change, a reboot. | The G2S comms fields only open at the **post-RAM-clear boot** config window — have the values ready before you clear. Enter the full URL: the BB2E's URL parser mishandles a bare scheme/port-0 entry. This OS's G2S has no transfer class: `wat` is not among its devices or its supported events and every wat request is refused as "Class Not Supported" (checked 2026-11-18). It has the standard bonus class and a vendor class, `WMS_abw`, with no public document. That is why its money rides the SAS leg. |
| 2026-09-14..17 | Bally Alpha 2 Pro Curve (`BAL_000000000109`, Bally "Alpha-II") | direct G2S, host URL set in the operator menu; watProfile interfaceMode=hostControl, cashOutMode=anyDevice | **Direct G2S LIVE**: joins and stays up (the bench unit's clock ran 70 s ahead of the hub and read every host request as expired until the hub started stretching timeToLive by the measured lead — v0.3.2); voucher class live — **ticket-OUT issued and ticket-IN redeemed** through the hub (VCE103/VCE108); WAT class live — **transfer OUT (fromEgm) commits** (€29,737.70 cashed out to a player wallet, WTE107 committed) | **WAT transfer IN (toEgm) is refused by the cabinet**: every host-initiated transfer runs requestPending → initiateTransfer → commitTransfer and ends `egmException=99` (transfer aborted, reason unknown), on both the house and a player account, with the machine's own AFT-to-game option enabled. The cabinet expects a physical player card in its reader for money going onto the machine; without one the transfer-in path is unavailable. Fund the machine with a ticket instead. Also seen: `wat/2` answers APX003 (Invalid Device Identifier) — only device 1 exists — and a host-initiated request on the wrong device draws APX012 (Command Restricted To Owner and Guests). |
| 2026-11-16..18 | WMS BB2E (dual-protocol, SAS 6.02 + G2S) | NXT3.2 | **SAS side gone through against SAS 6.02 (44 differences settled, v0.3.8–v0.3.17).** Handpays: the machine's own record (long poll 1B) gives the amount, level and whether it can go on the credit meter; six handpays cleared three ways (hub reset to the credit meter, CLEAR on the companion screen, the handpay key) all landed where they should: the two cleared with the attendant key each landed once in the wallet of the player carded in (with no player carded in, a handpay cleared that way goes to the House). Cash-out pulls (AFT, lock first): every one so far taken on the first try. Admin menus on the companion touchscreen (v0.3.30): SERVICE on a tap-over, NEW PLAYER on the on-screen keyboard, SET PIN, adds, and **ADD FOB by tapping a new fob on the machine's reader** all worked; a fob that belonged to another player was refused. | **Its G2S side has no transfer class**: every `wat` request answers "Class Not Supported" (a vendor account-wagering class is there instead), so the wallet runs over SAS. Since v0.3.27 every command to a linked machine goes over SAS and G2S is read only. **Which key cleared a handpay is not in SAS**: the machine says it by where it counts the win. A reset to the credit meter is not added to its jackpot meter; a handpay paid by the attendant is. |
| 2026-11-17..18 | IGT AVP (Family 14, direct G2S) | Family 14 | **G2S side gone through against G2S 1.0.3 (70 differences settled, v0.3.18–v0.3.26).** New admin menus (v0.3.30) on the 256×1024 service window, drawn by the cabinet's own 2011 QNX WebKit: the SERVICE screen opens on a tap-over and DONE hands the glass back. | **No card reader is needed on the AVP.** With none fitted, both its `G2S_idReader` devices report egmEnabled=false and egmPhysicallyControls=true, and it refuses the hub's card push (`setIdValidation`) with `G2S_APX016` "Command Not Processed, Device Disabled". The card session, wallet and glass are the hub's own and never needed that push; from v0.3.31 the hub stops sending it after the first refusal. |
| _TBD_ | WMS BB2E #2 | _TBD_ | _TBD_ | _TBD_ |
| 2026-12-31 | WMS BB1 (five mechanical reels; printer not communicating at first, working later the same day) | game ID `WM`, paytable `S699`, base 92.05%, 1¢ accounting denom, max bet 255, SAS address 1 | **SAS LIVE via a Pi 4 SMIB** (MAX3232 on the HOST 1 port): general and long polls at the 40 ms rate the machine asks for, meters, machine info and game census, AFT registration, credits pushed from the hub ($200.00, lock-first, several times), and **hard cash-out to host**: the machine raises exception 6A, and with nobody armed for a wallet the satellite declines and the machine locks up on a cancelled-credits handpay (long poll 1B: level 80, Reset ID 00). The hub resets it and books it as paid (v0.3.34). | In that lockup the BB1 answers long poll A8 with code 02 and is reset by long poll 94 alone. It also raises exception 3E with a validation number for the handpay. The SAS address has to be SAVED in the operator menu: until then the comm board's RECEIVE HOST1 light flashes and TRANSMIT HOST1 stays dark. A win too large for the credit meter locks up the same way (level 00, Reset ID 00); there the BB1 answers A8 with code 01. **Tickets out:** with the printer working the ticket header was accepted at once (7C and 7D acknowledged, 180-day expiry read back with 7B) and a $200.00 cash-out ticket printed (exception 3D) and was recorded on the hub from long poll 4D. While the printer was not communicating those header polls went unanswered. **Player session with no G2S (2027-01-01, v0.3.35):** logged in by PIN on the satellite's own screen (the same Pi 4, an 800x480 DSI touch panel, `cog` 0.16.1 with the gles drawing mode), ADD CREDITS moved $200.00 from the wallet to the machine twice, and CASH OUT TO WALLET brought $191.00 back, each booked once; a ticket printed in that session was recorded too. A card tapped at its PN532 reader opened the same session. **Cash-out to host by the machine's own button (v0.3.36):** set to "attempt host cashout, then ticket", the machine raises exception 6A at each press; with a player carded in it went to their wallet ($200.00, twice), with the new House setting on and nobody carded in it went to the House, and with that setting off it was declined and the machine printed its ticket. Seen on this machine: after a transfer out to the host its VGA screen and its SAS credit meter read 0 at once, but the LED credit counter on the reel glass does not always redraw until the next event (a ticket cash-out redraws it at once). Not tried: redeeming a ticket and bills (no working bill acceptor yet), bonus. |

---

## Buyer's guide — for hobbyists picking up used machines

**Universal rule of thumb:** if the machine is from before ~2012 and hasn't been re-flashed by a casino IT department in the last 5 years, assume **SAS only** and plan for the SMIB. G2S deployment in the wild is dramatically lower than vendor marketing suggests — even casinos largely run SAS in production.

### What to ask the seller

1. "What CPU board / motherboard part number is in it?" — most informative single question.
2. "What OS / software family / boot chip version is loaded?" — IGT Family 12 vs 14; WMS NXT2 vs NXT3.2; Aristocrat MK6 vs Helix.
3. "Does it have an Ethernet jack populated and labeled for G2S/SBG?" — many G2S-capable cabinets shipped with the port unwired.
4. "Was this machine ever connected to a casino G2S/SBG host?" — if yes, it almost certainly has the stack present.

### Stickers / labels to look for

| Vendor | Where to look | What it tells you |
|---|---|---|
| IGT AVP | Software-package sticker on door interior or CPU cage | `AVP014-xxxxx` = Family 14, G2S-era. `AVP012-xxxxx` / `AVP013-xxxxx` = older, SAS-era. |
| WMS BB2/BB2E | CPU cage stamp | `A-017999-xx` = NXT2, SAS only. `A-026352-xx` = NXT3.2, G2S-capable. |
| Bally Alpha | Backplate sticker | "Alpha", "Alpha 2", "Alpha 2 Pro", "Alpha Elite". Elite = G2S-era. |
| Aristocrat | Cabinet badge | MK6 / Viridian (MK7) = SAS. Helix / Helix XT = G2S. |
| Konami | Cabinet badge | KP3 = SAS. KP3+ / Concerto = G2S. |

### Menu screens to confirm G2S is actually live

| Vendor | Path | What to look for |
|---|---|---|
| IGT AVP | Operator Menu → Setup → Communications | "G2S Host" / "Host Configuration" entries (Family 14 only). |
| WMS BB2/BB3 (NXT3.2) | Audit/Diagnostics menu | **G2S Diagnostics Menu** entry (called out by name in NXT3.2 OS service manual). If absent, you're on NXT1/NXT2 — SAS only. |
| Bally Alpha 2/Elite | Operator Menu → Communications | CMS / SBG protocol selection. |
| Aristocrat Helix/XT | Setup → Comms | "G2S Host" entry (per Helix XT service manual). |
| Konami Concerto/KP3+ | Operator menu → Communications | SAS vs G2S/BoB selection. |

If the machine doesn't expose a G2S menu, treat it as SAS-only regardless of what the seller claims, and route through the CabiNet SMIB.

---

## Bottom line — strategic implication

**SMIB is not optional for CabiNet's launch market.** It covers ~80%+ of what hobbyist buyers actually own (BB1, BB2-NXT2, MK6, Alpha 1/2 pre-Elite, Game King, S2000, KP3, Atronic). Direct G2S is a "nice to have" upsell for the minority running Family-14 AVP, NXT3.2 BB2/BB3, Helix-class Aristocrat, or KP3+ Concerto.

The product spec should lead with "CabiNet works on every SAS machine ever made via the SMIB; if you have a modern G2S-capable cabinet, you can skip the SMIB and connect directly." Not the other way around.

---

## Sources

Cited where possible — preserve confidence labels (V/T/U) when copying claims into spec/marketing material.

- [NLG IGT AVP board](https://newlifegames.com/nlg/index.php?board=99.0)
- [Slottech "Anybody using G2S instead of SAS?" thread](http://forums.delphiforums.com/slottech/messages/18287/1) — primary community ground-truth on real-world G2S adoption
- [WMS CPU-NXT/NXT2/NXT3.2 OS service manual (16-020832)](https://www.scribd.com/document/744435273/16-020832-Nxt1-Nxt2-Nxt3-3-2x-Os-Service-Manual)
- [WMS BB2 operator manual 16-022128-03](https://www.scribd.com/document/341301427/OPERATOR-16-022128-03-Manual-BB2-pdf)
- [WMS NXT3.2 CPU A-026352 (GETT CPU131)](https://get-t.net/product/cpu131/)
- [IGT AVP OS Software Family 014 quick reference](https://www.scribd.com/document/516916236/User-Guide-Quick-Reference-AVP-OS-Software-Family-014)
- [IGT University class descriptions — AVP/sbX/G2S integration](https://www.igt.com/products-and-services/support/igt-university/igt-slot-technical-training/class-descriptions)
- [IGT SuperSAS at G2E (origin of SAS→G2S merger)](https://ir.igt.com/news/news-details/2004/IGT-Debuts-SuperSAS-at-G2E/default.aspx)
- [Aristocrat Helix XT service manual](https://www.manualslib.com/manual/3151385/Aristocrat-Technologies-Helix-Xt.html)
- [Konami KP3 product page](https://www.gaming.konami.com/KP3/)
- [Konami Concerto launch / KP3+](https://www.konamigaming.com/home/2016/08/24/konami-s-all-new-concerto-video-slot-lineup-brings-new-depth-and-diversity-to-g2e-2016)
- [Bally G2E 2010 G2S floor-wide bonusing](https://www.yogonet.com/international/news/2010/11/10/5697-bally-spotlights-floorwide-bonusing-applications-at-upcoming-g2e-2010)
- [INTELLIGEN/Spielo first-G2S VLT system](https://www.intralot.com/newsroom/intralots-vlt-system-certified-by-gsa-first-to-receive-gsa-transport-and-security-certification-/)
- [GSA Game-to-System Committee (IGSA)](https://igsa.org/committees/g2s-game-to-system-committee/)
