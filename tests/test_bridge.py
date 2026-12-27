#!/usr/bin/env python3
"""Tests the bridge against the simulator in fast motion. Run: python3 tests/test_bridge.py [-v]"""
import asyncio
import logging
import os
import sys
import tempfile
import time

from aiohttp import ClientSession

sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import evcc_huawei_scharger_ocpp_bridge as sb  # noqa: E402
from simulator import Charger  # noqa: E402

FAST = dict(tick="0.02", call_timeout="1", settle="0.1", profile_interval="0.05", profile_retry="0.2",
            start_backoff="0.3,0.3,0.4,0.5,0.5", restart_pause="0.3", stop_retry="0.2", stop_grace="0.5",
            txn_lost="0.5", stuck_after="0.6", idle_probe="5",
            operative_after="0.2", operative_retry="0.5",
            unavailable_wait="0.2", unavailable_retry="0.2", autostart_grace="0.4")


class Env:
    def __init__(self, port, conf=None, **quirks):
        self.port, self.conf, self.quirks = port, conf or {}, quirks
        self.dir = tempfile.mkdtemp()

    async def __aenter__(self):
        self.http = ClientSession()
        await self.start_bridge()
        await self.connect()
        return self

    async def start_bridge(self):
        cfg = sb.load_config()
        cfg.read_dict({"advanced": dict(FAST, state_file=os.path.join(self.dir, "s.json")),
                       "ocpp": {"host": "127.0.0.1", "port": str(self.port)},
                       "api": {"port": str(self.port + 1)}})
        cfg.read_dict(self.conf)
        self.bridge, self.cleanup = await sb.serve(cfg)

    async def connect(self, box=None):
        self.box = box or Charger(f"http://127.0.0.1:{self.port}/test", scale=0.03, **self.quirks)
        self.task = asyncio.ensure_future(self.box.run())
        await self.until(lambda: self.bridge.online, "charger online")

    async def __aexit__(self, *_):
        self.task.cancel()
        await self.cleanup()
        await self.http.close()
        if not self.bridge.zero_pause:
            assert all(x > 0 for x in self.box.limits()), "sent a 0 W profile!"

    async def get(self, path):
        async with self.http.get(f"http://127.0.0.1:{self.port + 1}{path}") as r:
            return r.status, await r.text()

    async def post(self, path, body):
        async with self.http.post(f"http://127.0.0.1:{self.port + 1}{path}", data=body) as r:
            return r.status

    async def until(self, cond, what, timeout=6):
        end = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < end, "timeout: " + what
            await asyncio.sleep(0.01)

    async def charging(self):
        await self.until(lambda: self.box.watts > 0 and self.bridge.power > 0, "charging")
        assert (await self.get("/status")) == (200, "C")

    async def paused(self):
        await self.until(lambda: self.box.txn is None and self.bridge.txn is None
                         and self.bridge.status == "Preparing", "paused")
        assert (await self.get("/status")) == (200, "B")


async def t_basic_flow(p):
    async with Env(p) as e:
        assert (await e.get("/status")) == (200, "A")
        assert (await e.get("/enabled")) == (200, "false")
        await e.box.plug()
        await asyncio.sleep(0.5)
        assert e.box.count("RemoteStartTransaction") == 0, "must not start while disabled"
        assert await e.post("/maxcurrent", "10") == 200
        assert await e.post("/enable", "true") == 200
        await e.charging()
        assert e.box.limit == 6900
        await e.post("/maxcurrent", "12.5")
        await e.until(lambda: e.box.limit == 8625, "new power")
        assert e.box.count("RemoteStartTransaction") == 1
        assert float((await e.get("/energy"))[1]) >= 519
        await e.until(lambda: e.bridge.currents[2] > 12, "current")
        assert (await e.get("/current/3")) == (200, "12.50")


async def t_pause_and_resume_five_times(p):
    async with Env(p) as e:
        await e.box.plug()
        for _ in range(5):
            await e.post("/enable", "true")
            await e.charging()
            await e.post("/enable", "false")
            await e.paused()
            assert (await e.get("/power")) == (200, "0")
        assert e.box.count("RemoteStartTransaction") == 5


async def t_plug_in_while_enabled_with_leftover_0w_profile(p):
    async with Env(p) as e:
        await e.post("/enable", "true")
        await e.until(lambda: e.box.limit > 0, "0 W profile replaced")
        await e.box.plug()
        await e.charging()


async def t_three_phase_minimum(p):
    async with Env(p, reject_below=4200) as e:
        await e.box.plug()
        await e.post("/maxcurrent", "6")
        await e.post("/enable", "true")
        await e.charging()
        assert e.box.limit == 4200


async def t_rejected_profile_never_starts_unlimited(p):
    async with Env(p, reject_profiles=True) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await asyncio.sleep(1)
        assert e.box.count("RemoteStartTransaction") == 0
        assert "Power limit" in (await e.get("/"))[1]


async def t_rejected_profile_on_off_only(p):
    async with Env(p, {"wallbox": {"require_profile": "false"}}, reject_profiles=True,
                   boot_limit=11000.0) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()


async def t_start_rejected_then_accepted(p):
    async with Env(p, reject_starts=2, no_composite=True) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        assert e.box.count("RemoteStartTransaction") == 3


async def t_start_always_rejected_gives_up(p):
    async with Env(p, reject_starts=99) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.until(lambda: "does not start" in e.bridge.problem, "problem reported")
        await asyncio.sleep(1)
        assert e.box.count("RemoteStartTransaction") == 5
        e.box.q["reject_starts"] = 0
        await e.box.unplug()
        await e.box.plug()
        await e.charging()


async def t_stop_rejected_at_first(p):
    async with Env(p, reject_stops=3) as e:
        await e.box.plug()
        await e.post("/maxcurrent", "16")
        await e.post("/enable", "true")
        await e.charging()
        await e.post("/enable", "false")
        await e.until(lambda: e.box.limit == 4200, "reduced to minimum")
        await e.until(lambda: e.box.txn is None, "stopped")
        await e.paused()


async def t_failed_stop_is_reported_to_evcc(p):
    async with Env(p, reject_stops=9999) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        await e.post("/enable", "false")
        assert (await e.get("/enabled")) == (200, "false")
        await asyncio.sleep(0.7)
        assert (await e.get("/enabled")) == (200, "true")


async def t_stuck_at_0w(p):
    async with Env(p, stuck_starts=1) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.until(lambda: e.box.watts > 0, "restart after being stuck")
        assert e.box.count("RemoteStopTransaction") == 1


async def t_lost_stop_transaction(p):
    async with Env(p, lose_stop=True) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        await e.post("/enable", "false")
        await e.paused()
        await e.post("/enable", "true")
        await e.charging()


async def t_self_start_is_stopped_after_grace(p):
    async with Env(p, autostart=True) as e:
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        await e.until(lambda: e.box.count("RemoteStopTransaction") == 1, "stop")
        await e.paused()


async def t_meter_outlier(p):
    async with Env(p, energy_garbage=True) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        await asyncio.sleep(1)
        assert 519 <= float((await e.get("/energy"))[1]) < 521


async def t_offline_and_reconnect(p):
    async with Env(p) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        starts, old = e.box.count("RemoteStartTransaction"), e.box
        await old.ws.close()
        await e.until(lambda: not e.bridge.online, "offline")
        assert (await e.get("/status"))[0] == 503
        assert await e.post("/enable", "false") == 503
        old.bg = []
        await e.connect(old)
        await e.charging()
        assert e.box.count("RemoteStartTransaction") == starts


async def t_bridge_restart_while_charging(p):
    async with Env(p) as e:
        await e.box.plug()
        await e.post("/maxcurrent", "13")
        await e.post("/enable", "true")
        await e.charging()
        txn = e.box.txn
        await e.cleanup()
        await asyncio.sleep(0.1)
        await e.start_bridge()
        e.box.bg = []
        await e.connect(e.box)
        assert (await e.get("/enabled")) == (200, "true")
        await e.charging()
        assert e.bridge.txn == txn and e.bridge.current == 13
        await e.post("/enable", "false")
        await e.paused()


async def t_schedule_sequence_from_trace(p):
    async with Env(p, schedule=True) as e:
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()  # starts by itself, evcc disabled charging
        await e.until(lambda: e.bridge.status == "Unavailable" and e.bridge.txn is None, "stopped")
        assert (await e.get("/status")) == (200, "B"), "car is connected"
        await asyncio.sleep(0.5)
        assert e.box.count("RemoteStartTransaction") == 0
        for _ in range(3):
            await e.post("/enable", "true")
            await e.charging()
            await e.post("/enable", "false")
            await e.until(lambda: e.box.txn is None and e.bridge.status == "Unavailable", "paused")
        assert e.box.count("ChangeAvailability") == 0
        await e.box.unplug()
        assert (await e.get("/status")) == (200, "A")


async def t_schedule_self_start_while_enabled(p):
    async with Env(p, schedule=True) as e:
        await e.post("/enable", "true")
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        await e.charging()
        assert e.box.count("RemoteStartTransaction") == 0


async def t_schedule_start_rejected_at_first(p):
    async with Env(p, schedule=True, reject_unavailable=8) as e:
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        await e.until(lambda: e.bridge.status == "Unavailable" and e.bridge.txn is None, "stopped")
        await e.post("/enable", "true")
        await e.charging()


ZERO = {"wallbox": {"pause_mode": "zero"}}


async def t_stop_locks_until_replug(p):
    async with Env(p, schedule=True, remote_locks=True) as e:
        await e.post("/enable", "true")
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        await e.charging()
        await e.post("/enable", "false")
        await e.until(lambda: e.bridge.status == "Unavailable", "locked")
        await e.post("/enable", "true")
        await e.until(lambda: "rejects the start" in e.bridge.problem, "problem reported")
        await e.box.unplug()
        await e.box.plug()
        await e.charging()
        assert (await e.get("/"))[1].find('"problem": ""') > 0


async def t_enabled_shortly_after_self_start(p):
    """Seen in a trace: evcc enables charging only seconds after plugging in."""
    async with Env(p, schedule=True, remote_locks=True) as e:
        await e.post("/maxcurrent", "16")
        await e.post("/enable", "true")
        await e.until(lambda: e.box.limit == 11000, "profile")
        await e.post("/enable", "false")
        await e.until(lambda: e.box.limit == 4200, "minimum while disabled")
        await e.box.plug()
        await asyncio.sleep(0.2)
        await e.post("/enable", "true")
        await e.charging()
        await e.until(lambda: e.box.limit == 11000, "full power")
        assert e.box.count("RemoteStopTransaction") == 0


async def t_self_start_while_disabled_stops_at_once(p):
    """Seen in a trace: evcc is off and the car gets plugged in."""
    assert sb.load_config()["advanced"]["autostart_grace"] == "0"
    async with Env(p, {"advanced": {"autostart_grace": "0"}}, autostart=True) as e:
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        begun = time.monotonic()
        await e.until(lambda: e.box.count("RemoteStopTransaction") == 1, "stop")
        assert time.monotonic() - begun < 0.35
        await e.paused()
        await asyncio.sleep(0.5)
        assert e.box.txn is None and e.box.count("RemoteStartTransaction") == 0
        await e.post("/enable", "true")
        await e.charging()


async def t_access_control_no_self_start(p):
    async with Env(p, {"advanced": {"autostart_grace": "0"}}) as e:
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        await asyncio.sleep(0.5)
        assert e.box.txn is None and e.box.count("RemoteStopTransaction") == 0
        assert (await e.get("/status")) == (200, "B")
        await e.post("/enable", "true")
        await e.charging()


async def t_pause_with_0w(p):
    async with Env(p, ZERO, schedule=True, remote_locks=True) as e:
        await e.post("/enable", "true")
        await e.until(lambda: e.box.limit > 0, "profile")
        await e.box.plug()
        for _ in range(4):
            await e.charging()
            await e.post("/enable", "false")
            await e.paused()
            await e.post("/enable", "true")
        await e.charging()
        assert e.box.count("RemoteStopTransaction") == 0
        await e.post("/enable", "false")
        await e.paused()
        await e.box.unplug()
        await e.until(lambda: e.box.limit > 0, "normal limit stored again")


async def t_pause_with_0w_keeps_transaction(p):
    async with Env(p, ZERO, zero_suspends=True) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        await e.post("/enable", "false")
        await e.until(lambda: e.bridge.status == "SuspendedEVSE", "suspended")
        await asyncio.sleep(1)
        assert (await e.get("/status")) == (200, "B")
        assert e.box.count("RemoteStopTransaction") == 0
        await e.post("/enable", "true")
        await e.charging()
        assert e.box.count("RemoteStartTransaction") == 1


async def t_pause_with_0w_stuck(p):
    async with Env(p, ZERO, stuck_starts=1) as e:
        await e.box.plug()
        await e.post("/enable", "true")
        await e.until(lambda: e.box.watts > 0, "restart after being stuck")


async def t_out_of_service_is_reactivated(p):
    async with Env(p) as e:
        await e.box.station("Unavailable")
        await e.box.notify("Unavailable")
        assert (await e.get("/status")) == (200, "A")
        await e.until(lambda: e.bridge.status == "Available", "available again")
        await e.until(lambda: not e.bridge.problem, "problem cleared")
        await e.box.plug()
        await e.post("/enable", "true")
        await e.charging()
        assert e.box.count("ChangeAvailability") == 1


async def t_out_of_service_permanently(p):
    async with Env(p, stay_unavailable=True) as e:
        await e.box.station("Unavailable")
        await e.box.notify("Unavailable")
        assert (await e.get("/status")) == (200, "A")
        await e.until(lambda: "out of service" in e.bridge.problem, "problem reported")
        await asyncio.sleep(1.2)
        assert 2 <= e.box.count("ChangeAvailability") <= 4


async def t_invalid_input(p):
    async with Env(p) as e:
        for body in ("nan", "inf", "-5", "0", "99", "abc", ""):
            assert await e.post("/maxcurrent", body) == 400, body
        assert await e.post("/enable", "maybe") == 400
        await e.box.ws.send_str("not json")
        await e.box.ws.send_str('[2,"x","Unknown",{}]')
        await e.box.ws.send_str('[2,"y","StatusNotification",{}]')
        await asyncio.sleep(0.1)
        assert (await e.get("/status")) == (200, "A")


async def main():
    if "-v" in sys.argv:
        logging.basicConfig(level=logging.DEBUG)
    else:
        logging.disable(logging.CRITICAL)
    failed = 0
    for i, (name, fn) in enumerate((n, f) for n, f in list(globals().items()) if n.startswith("t_")):
        try:
            await asyncio.wait_for(fn(18900 + 2 * i), 30)
            print("ok     ", name[2:])
        except Exception as e:
            failed += 1
            print("FAILED ", name[2:], repr(e))
    print("all tests passed" if not failed else f"{failed} tests failed")
    return failed


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
