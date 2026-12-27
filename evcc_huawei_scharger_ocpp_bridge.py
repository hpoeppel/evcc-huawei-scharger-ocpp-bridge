#!/usr/bin/env python3
"""OCPP 1.6 bridge between a Huawei SCharger and evcc (type: custom).

The charger connects to the bridge by WebSocket, evcc talks plain HTTP. The
bridge keeps reconciling the target (evcc) with the actual state (charger):

  * Pause  = RemoteStopTransaction (pause_mode = stop) or a 0 W profile (zero).
  * Charge = set the charging profile first, then RemoteStartTransaction.

Needs only Python >= 3.8 and aiohttp (Debian/Ubuntu: python3-aiohttp).

SPDX-License-Identifier: MIT
"""
import argparse
import asyncio
import base64
import configparser
import hmac
import json
import logging
import math
import os
import re
import signal
import time
import uuid
from datetime import datetime, timedelta, timezone

from aiohttp import WSMsgType, web

__version__ = "0.1.0"

log = logging.getLogger("bridge")
wire = logging.getLogger("ocpp")

ACTIVE = {"Charging", "SuspendedEV", "SuspendedEVSE"}
# With a cable plugged in, firmware V100R023C10SPC220 may also report "Unavailable"
# for the connector while the station itself (connector 0) stays "Available".
STARTABLE = {"Preparing", "Finishing", "Unavailable"}
SECRET = re.compile(r'("(?:idTag|parentIdTag|chargePointSerialNumber|chargeBoxSerialNumber|'
                    r'meterSerialNumber|iccid|imsi)"\s*:\s*")[^"]*(")')

DEFAULTS = {
    "ocpp": {"host": "0.0.0.0", "port": "8890", "station_id": "", "username": "",
             "password": "", "id_tag": "evcc", "connector": "1"},
    "api": {"host": "127.0.0.1", "port": "8891"},
    "wallbox": {"phases": "3", "voltage": "230", "min_power": "", "max_power": "11000",
                "require_profile": "true", "pause_mode": "stop"},
    "log": {"ocpp": "false"},
    "advanced": {"state_file": "/opt/evcc-huawei-scharger-ocpp-bridge/data/state.json",
                 "tick": "1", "call_timeout": "20", "settle": "7", "profile_interval": "5",
                 "profile_retry": "30", "start_backoff": "30,60,120,300,300",
                 "restart_pause": "60", "stop_retry": "20", "stop_grace": "60",
                 "txn_lost": "15", "stuck_after": "180", "stuck_restarts": "2",
                 "meter_interval": "10", "idle_probe": "90",
                 "operative_after": "20", "operative_retry": "300",
                 "unavailable_wait": "10", "unavailable_retry": "60",
                 "autostart_grace": "0"},
}


class CallError(Exception):
    """The charger answered a call with CALLERROR."""


class Offline(Exception):
    """No (usable) connection to the charger."""


def now_iso(offset=0):
    t = datetime.now(timezone.utc) + timedelta(seconds=offset)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def number(text):
    val = float(text)
    if not math.isfinite(val):
        raise ValueError("not a finite number")
    return val


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        adv = cfg["advanced"]
        self.t = {k: adv.getfloat(k) for k in (
            "tick", "call_timeout", "settle", "profile_interval", "profile_retry",
            "restart_pause", "stop_retry", "stop_grace", "txn_lost", "stuck_after", "idle_probe",
            "operative_after", "operative_retry",
            "unavailable_wait", "unavailable_retry", "autostart_grace")}
        self.backoff = [float(x) for x in adv["start_backoff"].split(",")]
        self.stuck_restarts = adv.getint("stuck_restarts")
        self.meter_interval = adv.getint("meter_interval")
        self.state_file = adv["state_file"]

        box = cfg["wallbox"]
        self.phases = box.getint("phases")
        if self.phases not in (1, 3):
            raise ValueError("phases must be 1 or 3")
        self.voltage = box.getfloat("voltage")
        self.max_power = box.getfloat("max_power")
        self.min_power = float(box["min_power"] or (4200 if self.phases == 3 else 1400))
        if not 0 < self.min_power <= self.max_power:
            raise ValueError("min_power must be above 0 and not above max_power")
        self.require_profile = box.getboolean("require_profile")
        self.zero_pause = {"stop": False, "zero": True}.get(box["pause_mode"])
        if self.zero_pause is None:
            raise ValueError("pause_mode must be stop or zero")
        self.connector = cfg["ocpp"].getint("connector")
        self.id_tag = cfg["ocpp"]["id_tag"][:20]

        # Target (from evcc), survives restarts
        saved = self.load()
        self.enabled = bool(saved.get("enabled", False))
        self.current = float(saved.get("current", 6))
        self.energy = saved.get("energy")
        self.txn_counter = int(saved.get("txn_counter", 0))
        self.txn_hint = saved.get("txn")
        self.disabled_at = time.monotonic()

        # Connection
        self.ws = None
        self.ready = False
        self.pending = {}
        self.call_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.last_rx = 0.0
        self.timeouts = 0
        self.firmware = None
        self.profile_id = 1
        self.stack_level = 0
        self.composite = True

        # Actual state (from the charger)
        self.status = None
        self.status_at = 0.0
        self.station = None  # connector 0
        self.error = ""
        self.txn = None
        self.txn_at = 0.0
        self.txn_seen_at = 0.0
        self.txn_power_seen = False
        self.last_stopped = None
        self.power = 0.0
        self.currents = [0.0, 0.0, 0.0]
        self.meter_at = 0.0
        self.energy_at = 0.0
        self.energy_suspect = 0

        # Sequencing
        self.applied = None
        self.applied_at = 0.0
        self.profile_next = 0.0
        self.start_count = 0
        self.start_next = 0.0
        self.stop_count = 0
        self.stop_next = 0.0
        self.grace_until = 0.0
        self.recycle = False
        self.recycles = 0
        self.probe_next = 0.0
        self.operative_next = 0.0
        self.problem = ""

    # ------------------------------------------------------------------ State

    def load(self):
        try:
            with open(self.state_file) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("cannot read state, starting disabled: %s", e)
            return {}

    def save(self):
        data = {"enabled": self.enabled, "current": self.current, "energy": self.energy,
                "txn": self.txn, "txn_counter": self.txn_counter}
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self.state_file)
        except OSError as e:
            log.warning("cannot save state: %s", e)

    def set_problem(self, text):
        if text and text != self.problem:
            log.error(text)
        self.problem = text

    @property
    def online(self):
        return self.ws is not None and self.ready and self.status is not None

    @property
    def out_of_service(self):
        return self.station == "Unavailable"

    def target(self):
        watts = self.current * self.voltage * self.phases
        return float(int(min(max(watts, self.min_power), self.max_power)))

    # ------------------------------------------------------- OCPP transport

    async def handle_ws(self, request):
        station = request.path.strip("/").split("/")[-1]
        want = self.cfg["ocpp"]["station_id"]
        if want and station != want:
            log.warning("rejected unknown station id %r", station)
            return web.Response(status=404)
        user, password = self.cfg["ocpp"]["username"], self.cfg["ocpp"]["password"]
        if user or password:
            good = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
            if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), good.encode()):
                log.warning("rejected charger login (username/password)")
                return web.Response(status=401)
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return web.Response(text="evcc-huawei-scharger-ocpp-bridge: this is where the charger connects.\n")

        ws = web.WebSocketResponse(protocols=("ocpp1.6",))
        await ws.prepare(request)
        old = self.ws
        self.ws, self.ready = ws, False
        self.applied = None
        self.last_rx = time.monotonic()
        self.timeouts = 0
        self.fail_pending()
        if old is not None:
            await old.close()
        log.info("charger connected: %s (station %r)", request.remote, station)
        setup = asyncio.ensure_future(self.setup(ws))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    if ws is not self.ws:
                        break
                    self.last_rx = time.monotonic()
                    try:
                        await self.receive(ws, msg.data)
                    except (ValueError, KeyError, TypeError, AttributeError) as e:
                        log.warning("ignored malformed message: %r", e)
        finally:
            setup.cancel()
            if ws is self.ws:
                self.ws, self.ready = None, False
                self.fail_pending()
                log.warning("charger disconnected")
        return ws

    def fail_pending(self):
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(Offline("connection closed"))
        self.pending.clear()

    async def send(self, ws, frame):
        text = json.dumps(frame, separators=(",", ":"))
        wire.debug("-> %s", SECRET.sub(r"\1***\2", text))
        await ws.send_str(text)

    async def receive(self, ws, text):
        wire.debug("<- %s", SECRET.sub(r"\1***\2", text))
        frame = json.loads(text)
        kind, uid = frame[0], frame[1]
        if kind == 2:
            handler = getattr(self, "on_" + str(frame[2]), None)
            if handler is None:
                await self.send(ws, [4, uid, "NotImplemented", "", {}])
                return
            try:
                reply = handler(frame[3])
            except (ValueError, KeyError, TypeError) as e:
                log.warning("cannot process %s: %r", frame[2], e)
                await self.send(ws, [4, uid, "FormationViolation", "", {}])
                return
            await self.send(ws, [3, uid, reply])
            self.wake.set()
        else:
            fut = self.pending.pop(uid, None)
            if fut is not None and not fut.done():
                if kind == 3:
                    fut.set_result(frame[2])
                else:
                    fut.set_exception(CallError(" ".join(str(x) for x in frame[2:4])))

    async def call(self, action, payload):
        """Call the charger; OCPP allows only one call at a time."""
        async with self.call_lock:
            ws = self.ws
            if ws is None:
                raise Offline("not connected")
            uid = uuid.uuid4().hex
            fut = asyncio.get_running_loop().create_future()
            self.pending[uid] = fut
            try:
                await self.send(ws, [2, uid, action, payload])
                reply = await asyncio.wait_for(fut, self.t["call_timeout"])
                self.timeouts = 0
                return reply
            except asyncio.TimeoutError:
                self.timeouts += 1
                log.warning("%s: no answer from the charger", action)
                if self.timeouts >= 3:
                    log.warning("charger stopped answering, closing the connection")
                    asyncio.ensure_future(ws.close())
                raise Offline(action + ": timeout")
            except ConnectionError as e:
                raise Offline(str(e))
            finally:
                self.pending.pop(uid, None)

    async def attempt(self, action, payload):
        """Like call(), but returns None instead of raising an OCPP error."""
        try:
            return await self.call(action, payload)
        except CallError as e:
            log.info("%s not supported: %s", action, e)
            return None

    async def setup(self, ws):
        try:
            conf = await self.attempt("GetConfiguration", {}) or {}
            for item in conf.get("configurationKey", []):
                key, value = item.get("key"), item.get("value")
                log.debug("configuration %s = %s", key, value)
                # same ids as evcc uses, so that a leftover 0 W profile gets replaced
                if key == "MaxChargingProfilesInstalled" and str(value).isdigit():
                    self.profile_id = int(value)
                if key == "ChargeProfileMaxStackLevel" and str(value).isdigit():
                    self.stack_level = int(value)
            for key, value in (
                    ("MeterValuesSampledData", "Power.Active.Import,Energy.Active.Import.Register,"
                                               "Current.Import,Voltage"),
                    ("MeterValueSampleInterval", str(self.meter_interval)),
                    ("WebSocketPingInterval", "30")):
                reply = await self.attempt("ChangeConfiguration", {"key": key, "value": value})
                if reply and reply.get("status") != "Accepted":
                    log.info("configuration %s: %s", key, reply.get("status"))
            for name in ("BootNotification", "StatusNotification", "MeterValues"):
                body = {"requestedMessage": name}
                if name != "BootNotification":
                    body["connectorId"] = self.connector
                await self.attempt("TriggerMessage", body)
            if ws is self.ws:
                self.ready = True
                self.wake.set()
                log.info("charger set up")
        except Offline as e:
            log.warning("setup aborted: %s", e)
            await ws.close()  # the charger will reconnect

    # ------------------------------------------------- Messages from the charger

    def on_BootNotification(self, p):
        self.firmware = p.get("firmwareVersion")
        log.info("charger %s %s, firmware %s", p.get("chargePointVendor"),
                 p.get("chargePointModel"), self.firmware)
        self.applied = None  # a reboot may lose the profile
        return {"status": "Accepted", "currentTime": now_iso(), "interval": 60}

    def on_Heartbeat(self, _):
        return {"currentTime": now_iso()}

    def on_Authorize(self, _):
        return {"idTagInfo": {"status": "Accepted"}}

    def on_DataTransfer(self, _):
        return {"status": "UnknownVendorId"}

    def on_DiagnosticsStatusNotification(self, _):
        return {}

    def on_FirmwareStatusNotification(self, _):
        return {}

    def on_SecurityEventNotification(self, _):
        return {}

    def on_StatusNotification(self, p):
        status = p["status"]
        if int(p["connectorId"]) != self.connector:
            if int(p["connectorId"]) == 0:
                if status != self.station:
                    log.info("station %s -> %s", self.station, status)
                self.station = status
            return {}
        if status != self.status:
            log.info("status %s -> %s (%s)", self.status, status, p.get("errorCode"))
            self.status_at = time.monotonic()
        self.status, self.error = status, p.get("errorCode", "")
        if status == "Available":
            self.end_txn("cable unplugged")
            self.start_count = self.recycles = 0
            self.start_next = 0.0
            self.txn_hint = None
            if self.applied == 0:
                self.applied = None  # pause is over, store a normal limit again
            self.set_problem("")
        elif status in ACTIVE and self.txn is None and self.txn_hint:
            log.info("resuming known transaction %s", self.txn_hint)
            self.begin_txn(self.txn_hint)
        elif status == "Preparing":
            self.txn_hint = None
        return {}

    def on_StartTransaction(self, p):
        self.txn_counter = max(self.txn_counter + 1, int(time.time()))
        self.begin_txn(self.txn_counter)
        if not self.enabled:
            # The charger started by itself while disabled: stop at once. This locks the
            # connector only if a charging schedule is active; autostart_grace > 0 helps then.
            self.grace_until = time.monotonic() + self.t["autostart_grace"]
            log.info("charger started by itself while disabled, stopping after %.0f s", self.t["autostart_grace"])
        self.meter_total(float(p.get("meterStart", 0)) / 1000)
        log.info("transaction %s started", self.txn)
        return {"transactionId": self.txn, "idTagInfo": {"status": "Accepted"}}

    def on_StopTransaction(self, p):
        txn = p.get("transactionId")
        self.meter_total(float(p.get("meterStop", 0)) / 1000)
        log.info("transaction %s stopped (%s)", txn, p.get("reason", "Local"))
        if self.txn is None or txn == self.txn:
            self.last_stopped = txn
            self.end_txn("StopTransaction")
        return {"idTagInfo": {"status": "Accepted"}}

    def on_MeterValues(self, p):
        if int(p.get("connectorId", self.connector)) != self.connector:
            return {}
        txn = p.get("transactionId")
        if txn and self.txn is None and self.status in ACTIVE and txn != self.last_stopped:
            log.info("detected running transaction %s", txn)
            self.begin_txn(txn)
        if txn and txn == self.txn:
            self.txn_seen_at = time.monotonic()
        for block in p.get("meterValue", []):
            power, phase_power, seen = None, {}, False
            for s in block.get("sampledValue", []):
                try:
                    value = number(str(s["value"]).strip())
                except (KeyError, ValueError):
                    continue
                if str(s.get("unit", "")).startswith("k"):
                    value *= 1000
                what = s.get("measurand", "Energy.Active.Import.Register")
                phase = s.get("phase", "")
                edge = s.get("context") in ("Transaction.Begin", "Transaction.End")
                if what == "Energy.Active.Import.Register" and not phase:
                    self.meter_total(value / 1000)
                elif edge:
                    continue  # snapshot, not a live value
                elif what == "Power.Active.Import":
                    seen = True
                    if phase:
                        phase_power[phase[:2]] = value
                    else:
                        power = value
                elif what == "Current.Import" and phase[:2] in ("L1", "L2", "L3"):
                    seen = True
                    self.currents[int(phase[1]) - 1] = value
            if power is None and phase_power:
                power = sum(phase_power.values())
            if power is not None:
                self.power = power
            if seen:
                self.meter_at = time.monotonic()
        if self.txn is None and self.status not in ACTIVE:
            self.power, self.currents = 0.0, [0.0, 0.0, 0.0]
        if self.txn is not None and self.power > 200:
            self.txn_power_seen = True
            self.recycles = 0
            self.set_problem("")
            if time.monotonic() - self.txn_at > self.t["restart_pause"]:
                self.start_count = 0
        return {}

    def meter_total(self, kwh):
        """Accept a meter reading; drop zeros, backward steps and implausible jumps."""
        if kwh <= 0:
            return
        t = time.monotonic()
        if self.energy is not None:
            hours = (t - self.energy_at) / 3600 if self.energy_at else 24 * 365
            step = kwh - self.energy
            if step < -0.05 or step > self.max_power / 1000 * hours * 1.2 + 1:
                self.energy_suspect += 1
                if self.energy_suspect < 5:
                    log.info("implausible meter reading %.2f kWh (last %.2f), ignored",
                             kwh, self.energy)
                    return
                log.warning("meter reading %.2f kWh reported repeatedly, accepted", kwh)
            elif step < 0:
                kwh = self.energy  # rounding
        self.energy, self.energy_at, self.energy_suspect = kwh, t, 0

    def begin_txn(self, txn):
        self.txn, self.txn_at = txn, time.monotonic()
        self.txn_hint = None
        self.txn_power_seen = self.recycle = False
        self.stop_count, self.stop_next, self.grace_until = 0, 0.0, 0.0
        self.save()

    def end_txn(self, why):
        self.power, self.currents = 0.0, [0.0, 0.0, 0.0]
        if self.txn is None:
            return
        log.debug("transaction %s closed: %s", self.txn, why)
        if self.enabled and not self.recycle:
            # unexpected end: do not restart right away
            self.start_next = max(self.start_next, time.monotonic() + self.t["restart_pause"])
        self.last_stopped, self.txn, self.recycle = self.txn, None, False
        self.save()

    # ------------------------------------------------------- Reconciliation

    async def run(self):
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), self.t["tick"])
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                await self.step()
            except Offline as e:
                log.debug("reconciliation interrupted: %s", e)
            except CallError as e:
                log.warning("charger reported an error: %s", e)
            except Exception:
                log.exception("unexpected error during reconciliation")
                await asyncio.sleep(5)

    async def step(self):
        if not self.online:
            return
        t = time.monotonic()

        if t - self.last_rx > self.t["idle_probe"] and t >= self.probe_next:
            self.probe_next = t + self.t["idle_probe"] / 3
            await self.attempt("TriggerMessage", {"requestedMessage": "Heartbeat"})
            return

        if self.out_of_service:
            if t - self.status_at > self.t["operative_after"] and t >= self.operative_next:
                await self.make_operative()
        elif self.problem.startswith("Charger out of service"):
            self.set_problem("")

        # Huawei reports Preparing a few seconds BEFORE StopTransaction
        if self.txn is not None and self.status in STARTABLE:
            silent = t - max(self.status_at, self.txn_at, self.txn_seen_at)
            lost = silent > self.t["txn_lost"] * (4 if self.status == "Unavailable" else 1)
        else:
            lost = False
        if lost:
            self.end_txn("no StopTransaction received")

        if self.txn is None and self.status in ACTIVE and t >= self.probe_next:
            self.probe_next = t + 15  # ask for the transaction id
            await self.attempt("TriggerMessage", {"requestedMessage": "MeterValues",
                                                  "connectorId": self.connector})

        # set it even while disabled: replaces a stored 0 W profile and keeps the
        # power low in case the charger starts by itself
        want = self.target() if self.enabled else self.min_power
        idle = self.applied is None or (self.txn is None and self.applied != 0)
        if ((self.enabled or idle) and not self.recycle
                and self.applied != want and t >= self.profile_next):
            await self.send_profile(want)

        if self.txn is not None:
            if self.enabled and not self.recycle:
                self.check_stuck(t)
            if (not self.enabled or self.recycle) and t >= max(self.stop_next, self.grace_until) and not self.suspended:
                await self.stop()
        elif self.enabled and self.status in STARTABLE and not self.out_of_service:
            await self.start(want)

    async def make_operative(self):
        self.operative_next = time.monotonic() + self.t["operative_retry"]
        reply = await self.attempt("ChangeAvailability", {"connectorId": 0, "type": "Operative"})
        result = reply.get("status") if reply else "error"
        log.info("setting charger operative: %s", result)
        self.set_problem("Charger out of service (Unavailable), set operative: %s" % result)
        await self.attempt("TriggerMessage", {"requestedMessage": "StatusNotification",
                                              "connectorId": self.connector})

    @property
    def suspended(self):
        """A 0 W pause is in effect and the charger kept the transaction open."""
        return self.zero_pause and self.applied == 0 and not self.recycle and self.status != "Charging"

    async def send_profile(self, watts):
        assert watts > 0 or self.zero_pause
        self.profile_next = time.monotonic() + self.t["profile_interval"]
        reply = await self.attempt("SetChargingProfile", {
            "connectorId": self.connector,
            "csChargingProfiles": {
                "chargingProfileId": self.profile_id, "stackLevel": self.stack_level,
                "chargingProfilePurpose": "TxDefaultProfile", "chargingProfileKind": "Absolute",
                "chargingSchedule": {
                    "startSchedule": now_iso(-60), "chargingRateUnit": "W",
                    "chargingSchedulePeriod": [{"startPeriod": 0, "limit": watts}]}}})
        if reply and reply.get("status") == "Accepted":
            log.info("power limit %.0f W set", watts)
            self.applied, self.applied_at = watts, time.monotonic()
            if self.problem.startswith("Power limit"):
                self.set_problem("")
            return True
        self.profile_next = time.monotonic() + self.t["profile_retry"]
        self.set_problem("Power limit %.0f W rejected (%s)" % (
            watts, reply.get("status") if reply else "not supported"))
        return False

    async def start(self, want):
        t = time.monotonic()
        # first wait whether the charger starts by itself
        wait = self.t["unavailable_wait"] if self.status == "Unavailable" else min(2, self.t["settle"])
        if t < self.start_next or t - self.status_at < wait:
            return
        if self.start_count >= len(self.backoff):
            self.set_problem("Charging does not start: %d attempts failed. Replug the cable or "
                             "switch charging off and on in evcc." % self.start_count)
            return
        if self.require_profile:
            if self.applied != want and self.applied is None:
                return  # never charge without a confirmed limit
            if t - self.applied_at < self.t["settle"]:
                return
        if self.composite:
            reply = await self.attempt("GetCompositeSchedule", {
                "connectorId": self.connector, "duration": 60, "chargingRateUnit": "W"})
            if reply is None:
                self.composite = False
            else:
                periods = (reply.get("chargingSchedule") or {}).get("chargingSchedulePeriod") or []
                if periods and float(periods[0].get("limit", 1)) <= 0:
                    log.warning("charger still holds a 0 W profile, setting the limit again")
                    self.applied = None
                    return
        # target and state may have changed during the query
        if not self.enabled or self.txn is not None or self.status not in STARTABLE:
            return
        self.start_next = time.monotonic() + self.backoff[self.start_count]
        self.start_count += 1
        reply = await self.attempt("RemoteStartTransaction",
                                   {"connectorId": self.connector, "idTag": self.id_tag})
        log.info("start requested (attempt %d): %s", self.start_count,
                 reply.get("status") if reply else "error")
        if self.status == "Unavailable" and (not reply or reply.get("status") != "Accepted"):
            # car or charger not ready yet: keep trying, this does not switch the contactor
            self.start_count -= 1
            self.start_next = time.monotonic() + self.t["unavailable_retry"]
            self.set_problem("Charger rejects the start while Unavailable. Switch off scheduled charging, then replug the cable.")

    async def stop(self):
        self.stop_next = time.monotonic() + self.t["stop_retry"]
        self.stop_count += 1
        txn = self.txn
        if self.zero_pause and self.stop_count <= 2:
            log.info("pausing with 0 W (attempt %d)", self.stop_count)
            await self.send_profile(0.0)
            return
        reply = await self.attempt("RemoteStopTransaction", {"transactionId": txn})
        log.info("stop requested (attempt %d): %s", self.stop_count,
                 reply.get("status") if reply else "error")
        if self.stop_count >= 3 and self.txn == txn:
            self.set_problem("Charger does not stop. Reducing power to the minimum.")
            if self.applied != self.min_power:
                await self.send_profile(self.min_power)

    def check_stuck(self, t):
        if (self.txn_power_seen or self.status == "SuspendedEV"
                or t - self.txn_at < self.t["stuck_after"] or self.recycles >= self.stuck_restarts):
            return
        self.recycles += 1
        self.recycle = True
        log.warning("transaction delivers no power, restart %d", self.recycles)

    # ------------------------------------------------------------- HTTP API

    def need_online(self):
        if not self.online:
            raise web.HTTPServiceUnavailable(text="charger not connected")

    async def get_status(self, _):
        self.need_online()
        if self.txn is not None and self.power > 200:
            return web.Response(text="C")
        return web.Response(text={
            "Available": "A", "Unavailable": "A" if self.out_of_service else "B",
            "Reserved": "A", "Preparing": "B",
            "SuspendedEV": "B", "SuspendedEVSE": "B", "Finishing": "B", "Charging": "C",
        }.get(self.status, "F"))

    def reported_enabled(self):
        # If the charger does not stop although disabled, tell evcc the truth
        late = time.monotonic() - self.disabled_at > self.t["stop_grace"]
        return self.enabled or (self.status == "Charging" and late)

    async def get_enabled(self, _):
        self.need_online()
        return web.Response(text="true" if self.reported_enabled() else "false")

    def check_meter(self):
        self.need_online()
        limit = max(60, 4 * self.meter_interval)
        t = time.monotonic()
        if self.txn is not None and t - max(self.meter_at, self.txn_at) > limit:
            raise web.HTTPServiceUnavailable(text="meter values are stale")

    async def get_power(self, _):
        self.check_meter()
        return web.Response(text="%.0f" % self.power)

    async def get_current(self, request):
        self.check_meter()
        return web.Response(text="%.2f" % self.currents[int(request.match_info["phase"]) - 1])

    async def get_energy(self, _):
        if self.energy is None:
            raise web.HTTPServiceUnavailable(text="ErrNotAvailable")
        return web.Response(text="%.3f" % self.energy)

    async def post_enable(self, request):
        self.need_online()
        body = (await request.text()).strip().lower()
        if body not in ("true", "false", "1", "0"):
            raise web.HTTPBadRequest(text="expected true or false")
        value = body in ("true", "1")
        if value != self.enabled:
            log.info("evcc: charging %s", "enabled" if value else "disabled")
            self.enabled = value
            self.start_count = self.recycles = 0
            self.stop_count, self.stop_next = 0, 0.0
            if value:
                self.start_next = 0.0
            else:
                self.disabled_at = time.monotonic()
            self.save()
        elif not value:
            self.stop_next = self.grace_until = 0.0
        self.wake.set()
        return web.Response(text="OK")

    async def post_maxcurrent(self, request):
        self.need_online()
        try:
            value = number((await request.text()).strip())
        except ValueError:
            raise web.HTTPBadRequest(text="expected a number")
        if not 0 < value <= 32:
            raise web.HTTPBadRequest(text="current must be above 0 and at most 32 A")
        if value != self.current:
            self.current = value
            self.save()
        self.wake.set()
        return web.Response(text="OK")

    async def get_info(self, _):
        return web.json_response({
            "version": __version__, "connected": self.online, "firmware": self.firmware, "status": self.status,
            "station": self.station,
            "error_code": self.error, "transaction_active": self.txn is not None,
            "enabled": self.enabled, "target_current_a": self.current,
            "target_power_w": self.target(), "confirmed_power_w": self.applied,
            "power_w": self.power, "currents_a": self.currents,
            "energy_kwh": self.energy, "start_attempts": self.start_count,
            "problem": self.problem,
        }, dumps=lambda x: json.dumps(x, indent=2, ensure_ascii=False) + "\n")

    def apps(self):
        ocpp = web.Application()
        ocpp.router.add_get("/{path:.*}", self.handle_ws)
        api = web.Application()
        api.router.add_get("/", self.get_info)
        api.router.add_get("/status", self.get_status)
        api.router.add_get("/enabled", self.get_enabled)
        api.router.add_get("/power", self.get_power)
        api.router.add_get("/energy", self.get_energy)
        api.router.add_get("/current/{phase:[123]}", self.get_current)
        api.router.add_post("/enable", self.post_enable)
        api.router.add_post("/maxcurrent", self.post_maxcurrent)
        return ocpp, api


def load_config(path=None):
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    cfg.read_dict(DEFAULTS)
    if path:
        with open(path) as f:
            cfg.read_file(f)
    return cfg


async def serve(cfg):
    """Start the bridge and both servers; returns (bridge, cleanup function)."""
    bridge = Bridge(cfg)
    runners = []
    for section, app in zip(("ocpp", "api"), bridge.apps()):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        runners.append(runner)
        await web.TCPSite(runner, cfg[section]["host"], cfg[section].getint("port")).start()
        log.info("%s listening on %s:%s", section.upper(), cfg[section]["host"], cfg[section]["port"])
    task = asyncio.ensure_future(bridge.run())

    async def cleanup():
        task.cancel()
        bridge.save()
        if bridge.ws is not None:
            await bridge.ws.close()
        for runner in runners:
            await runner.cleanup()
    return bridge, cleanup


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-c", "--config", default=
                        "/opt/evcc-huawei-scharger-ocpp-bridge/evcc-huawei-scharger-ocpp-bridge.conf")
    parser.add_argument("-s", "--state", help="state file (overrides the configuration)")
    parser.add_argument("--api-host", help="address of the HTTP API (overrides the configuration)")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.state:
        cfg["advanced"]["state_file"] = args.state
    if args.api_host:
        cfg["api"]["host"] = args.api_host
    logging.basicConfig(level=logging.INFO, format="%(name)-6s %(levelname)-7s %(message)s")
    if cfg["log"].getboolean("ocpp"):
        wire.setLevel(logging.DEBUG)
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    _, cleanup = await serve(cfg)
    await done.wait()
    await cleanup()


if __name__ == "__main__":
    asyncio.run(main())
