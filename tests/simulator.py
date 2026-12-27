#!/usr/bin/env python3
"""Simulated Huawei SCharger with the OCPP quirks seen in the field.

For testing only. Manual start: python3 tests/simulator.py ws://localhost:8890/test --plug
"""
import argparse
import asyncio
import json
import uuid

from aiohttp import ClientSession, WSMsgType

TS = "2026-12-22T12:00:00Z"


class Charger:
    def __init__(self, url, scale=1.0, **quirks):
        self.url, self.scale = url, scale
        self.q = dict(reject_below=0, reject_profiles=False, reject_starts=0, reject_stops=0,
                      no_composite=False, stuck_starts=0, autostart=False, lose_stop=False,
                      energy_garbage=False, boot_limit=0.0, stay_unavailable=False, schedule=False,
                      reject_unavailable=0,
                      remote_locks=False, zero_suspends=False)
        self.q.update(quirks)
        self.limit = self.q["boot_limit"]  # 0 W profile left behind by evcc
        self.status, self.txn, self.stuck, self.ending = "Available", None, False, False
        self.energy = 519000.0
        self.calls, self.pending, self.bg = [], {}, []
        self.ws = None

    def count(self, action):
        return sum(1 for a, _ in self.calls if a == action)

    def limits(self):
        return [p["csChargingProfiles"]["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"]
                for a, p in self.calls if a == "SetChargingProfile"]

    async def pause(self, s):
        await asyncio.sleep(s * self.scale)

    def later(self, coro):
        self.bg.append(asyncio.ensure_future(coro))

    async def call(self, action, payload):
        uid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.pending[uid] = fut
        await self.ws.send_str(json.dumps([2, uid, action, payload]))
        return await asyncio.wait_for(fut, 5)

    async def notify(self, status):
        self.status = status
        await self.call("StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": status})

    async def station(self, status):
        await self.call("StatusNotification", {"connectorId": 0, "errorCode": "NoError", "status": status})

    async def drift(self):
        await self.pause(5)
        if self.txn is None and self.status == "Preparing":
            await self.notify("Unavailable")

    @property
    def watts(self):
        return min(self.limit, 11040) if self.txn and self.status == "Charging" and not self.stuck else 0

    async def meter(self):
        amps, idle = self.watts / 690, self.txn is None
        reg = 0 if idle else self.energy  # Huawei reports 0 while idle
        if self.q["energy_garbage"] and not idle:
            reg = 9999999
            self.q["energy_garbage"] = False
        values = [{"value": f"{reg / 1000:.2f}", "unit": "kWh", "measurand": "Energy.Active.Import.Register"},
                  {"value": f"{self.watts / 1000:.3f}", "unit": "kW", "measurand": "Power.Active.Import"}]
        values += [{"value": f"{amps:.2f}", "unit": "A", "measurand": "Current.Import", "phase": f"L{i}"}
                   for i in (1, 2, 3)]
        body = {"connectorId": 1, "meterValue": [{"timestamp": TS, "sampledValue": values}]}
        if self.txn:
            body["transactionId"] = self.txn
        await self.call("MeterValues", body)

    async def plug(self):
        if self.q["schedule"]:  # scheduled charging active, sequence taken from a real trace
            await self.notify("Unavailable")
            await self.pause(2)
            await self.begin()
            return
        await self.notify("Preparing")
        if self.q["autostart"]:
            await self.begin()

    async def unplug(self):
        if self.txn:
            await self.end("EVDisconnected", False)
        await self.notify("Available")

    async def begin(self):
        r = await self.call("StartTransaction", {"connectorId": 1, "idTag": "x", "timestamp": TS,
                                                  "meterStart": int(self.energy)})
        self.txn = r["transactionId"]
        if self.limit <= 0:  # quirk: dies at once
            await self.end("Other", False)
            return
        self.stuck = self.q["stuck_starts"] > 0
        self.q["stuck_starts"] -= self.stuck
        txn = self.txn
        await self.pause(1)
        if self.txn != txn or self.ending:
            return
        await self.notify("Charging")
        await self.meter()

    async def end(self, reason, early=True):
        txn, self.ending = self.txn, True
        if early:  # quirk: Preparing arrives before StopTransaction
            await self.notify("Preparing")
            await self.pause(3)
        self.txn, self.ending = None, False
        if not self.q["lose_stop"]:
            await self.call("StopTransaction", {"transactionId": txn, "timestamp": TS, "reason": reason,
                                                "meterStop": int(self.energy)})
        if self.q["schedule"] and reason in ("Remote", "Local" if not self.q["remote_locks"] else "Remote"):
            self.later(self.drift())

    def answer(self, action, p):
        if action == "GetConfiguration":
            return {"configurationKey": [
                {"key": "MaxChargingProfilesInstalled", "readonly": True, "value": "1"},
                {"key": "ChargeProfileMaxStackLevel", "readonly": True, "value": "0"}]}
        if action == "SetChargingProfile":
            limit = p["csChargingProfiles"]["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"]
            if self.q["reject_profiles"] or limit < self.q["reject_below"]:
                return {"status": "Rejected"}
            self.limit = limit
            if limit <= 0 and self.txn:  # quirk: 0 W ends the transaction instead of pausing
                self.later(self.notify("SuspendedEVSE") if self.q["zero_suspends"] else self.end("Local"))
            elif limit > 0 and self.status == "SuspendedEVSE":
                self.later(self.notify("Charging"))
            return {"status": "Accepted"}
        if action == "GetCompositeSchedule":
            if self.q["no_composite"]:
                return None
            return {"status": "Accepted", "connectorId": 1, "scheduleStart": TS, "chargingSchedule": {
                "chargingRateUnit": "W", "chargingSchedulePeriod": [{"startPeriod": 0, "limit": self.limit}]}}
        if action == "RemoteStartTransaction":
            if self.status == "Unavailable" and self.q["remote_locks"]:
                return {"status": "Rejected"}
            if self.status == "Unavailable" and self.q["reject_unavailable"] > 0:
                self.q["reject_unavailable"] -= 1
                return {"status": "Rejected"}
            if self.q["reject_starts"] > 0 or self.txn or self.status not in ("Preparing", "Unavailable"):
                self.q["reject_starts"] -= 1
                return {"status": "Rejected"}
            self.later(self.begin())
            return {"status": "Accepted"}
        if action == "RemoteStopTransaction":
            if self.q["reject_stops"] > 0 or p["transactionId"] != self.txn:
                self.q["reject_stops"] -= 1
                return {"status": "Rejected"}
            self.later(self.end("Remote"))
            return {"status": "Accepted"}
        if action == "ChangeAvailability":
            if p["type"] == "Operative" and self.status == "Unavailable" and not self.q["stay_unavailable"]:
                self.later(self.station("Available"))
                self.later(self.notify("Available"))
        if action == "TriggerMessage":
            if p["requestedMessage"] == "StatusNotification":
                self.later(self.notify(self.status))
                if not self.q["stay_unavailable"]:
                    self.later(self.station("Available"))
            elif p["requestedMessage"] == "MeterValues":
                self.later(self.meter())
            elif p["requestedMessage"] == "Heartbeat":
                self.later(self.call("Heartbeat", {}))
        return {"status": "Accepted"}

    async def ticker(self):
        while True:
            await self.pause(10)
            self.energy += self.watts * 10 / 3600
            await self.meter()

    async def run(self):
        async with ClientSession() as session:
            async with session.ws_connect(self.url, protocols=("ocpp1.6",)) as ws:
                self.ws = ws
                self.later(self.call("BootNotification", {
                    "chargePointVendor": "Huawei", "chargePointModel": "SCharger-22KT-S0",
                    "firmwareVersion": "V100R023C10SPC220"}))
                self.later(self.ticker())
                try:
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT:
                            break
                        f = json.loads(msg.data)
                        if f[0] == 2:
                            self.calls.append((f[2], f[3]))
                            reply = self.answer(f[2], f[3])
                            await ws.send_str(json.dumps(
                                [4, f[1], "NotSupported", "", {}] if reply is None else [3, f[1], reply]))
                        elif f[0] == 3 and f[1] in self.pending:
                            self.pending.pop(f[1]).set_result(f[2])
                finally:
                    for t in self.bg:
                        t.cancel()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--plug", action="store_true")
    args = ap.parse_args()
    box = Charger(args.url)
    task = asyncio.ensure_future(box.run())
    await asyncio.sleep(3)
    if args.plug:
        await box.plug()
    await task


if __name__ == "__main__":
    asyncio.run(main())
