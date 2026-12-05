import fnmatch
import json
import threading
from datetime import datetime, timedelta, timezone as dt_tz
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse

from . import config as cfg
from .views import build_history, build_state, energy_since


def _s(entity_id, state, **attrs):
    return {"entity_id": entity_id, "state": str(state), "attributes": attrs}


def make_states(**overrides):
    """A plausible HA snapshot: heating, HP1 running, main floor calling."""
    hp1, hp2 = cfg.HEAT_PUMPS
    items = [
        _s(cfg.OUTDOOR, "-7.5"),
        _s(cfg.AWAY_MODE, "off"),
        _s(cfg.AECO["tank"], "38.61111"),
        _s(cfg.AECO["tank_target"], "40.0"),
        _s(cfg.AECO["heat_demand"], "on"),
        _s(cfg.AECO["cool_demand"], "off"),
        _s(cfg.AECO["stage1"], "on"),
        _s(cfg.AECO["stage2"], "off"),
        _s(cfg.AECO["backup"], "off"),
        _s(cfg.THERMUX["radiant_supply"], "37.9"),
        _s(cfg.THERMUX["hp_return"], "33.0"),
        _s(cfg.THERMUX["backup_supply"], "22.0"),
        _s(hp1["operation"], "heating"), _s(hp1["power"], "2350"), _s(hp1["thermal"], "7900"),
        _s(hp1["cop"], "unknown"), _s(hp1["connected"], "on"), _s(hp1["frequency"], "62"),
        _s(hp1["fault"], "ok"), _s(hp1["supply"], "43.1"), _s(hp1["delta_t"], "8.3"),
        _s(hp1["inlet"], "33.2"), _s(hp1["outlet"], "41.0"),
        _s(hp2["operation"], "idle"), _s(hp2["power"], "0"), _s(hp2["thermal"], "0"),
        _s(hp2["supply"], "22.8"), _s(hp2["delta_t"], "unknown"),
        _s(hp2["inlet"], "-6.0"), _s(hp2["outlet"], "-5.5"),
        _s(hp2["connected"], "off"), _s(hp2["fault"], "ok"),
        # HP tank sensors are deliberately present but must never be used.
        _s("sensor.mechanical_room_macon_heat_pump_controller_fcec_hp_1_tank_temperature", "99"),
    ]
    for z in cfg.ZONES:
        items.append(_s(z["climate"], "heat", current_temperature=19.0, temperature=20.0,
                        hvac_action="idle", min_temp=10, max_temp=32))
        items.append(_s(z["return"], "25.0"))
    states = {i["entity_id"]: i for i in items}
    states["climate.main_floor"]["attributes"]["hvac_action"] = "heating"
    states.update(overrides)
    return states


class BuildStateTests(TestCase):
    def test_tank_comes_from_aeco(self):
        data = build_state(make_states())
        self.assertEqual(data["tank"], 38.61)
        self.assertEqual(data["tankTarget"], 40.0)

    def test_season_and_stages(self):
        data = build_state(make_states())
        self.assertEqual(data["season"], "heat")
        self.assertTrue(data["stage1"])
        self.assertFalse(data["backup"])
        cool = build_state(make_states(**{
            cfg.AECO["heat_demand"]: _s(cfg.AECO["heat_demand"], "off"),
            cfg.AECO["cool_demand"]: _s(cfg.AECO["cool_demand"], "on"),
        }))
        self.assertEqual(cool["season"], "cool")

    def test_heat_pumps(self):
        hp1, hp2 = build_state(make_states())["hp"]
        self.assertTrue(hp1["running"])
        self.assertEqual(hp1["cop"], round(7900 / 2350, 2))  # derived when sensor unknown
        self.assertFalse(hp2["running"])
        self.assertEqual(hp2["op"], "offline")

    def test_inlet_outlet_hidden_when_idle(self):
        hp1, hp2 = build_state(make_states())["hp"]
        self.assertEqual((hp1["inlet"], hp1["outlet"]), (33.2, 41.0))
        self.assertEqual((hp2["inlet"], hp2["outlet"]), (None, None))

    def test_supply_and_delta_t_from_controller(self):
        hp1, hp2 = build_state(make_states())["hp"]
        self.assertEqual((hp1["sup"], hp1["dT"]), (43.1, 8.3))
        self.assertEqual(hp2["sup"], 22.8)  # supply still shown while idle
        self.assertIsNone(hp2["dT"])  # controller sends no ΔT with the pump off

    def test_zones(self):
        zones = build_state(make_states())["zones"]
        self.assertEqual(list(zones), [z["id"] for z in cfg.ZONES])
        self.assertEqual(zones["main_floor"]["act"], "heating")
        self.assertEqual(zones["ski_room"]["act"], "idle")
        self.assertEqual(zones["ski_room"]["ret"], 25.0)
        self.assertEqual(zones["ski_room"]["floor"], "main")

    def test_unavailable_values_are_none(self):
        data = build_state(make_states(**{
            cfg.AECO["tank"]: _s(cfg.AECO["tank"], "unavailable"),
            "climate.ski_room": _s("climate.ski_room", "unavailable"),
        }))
        self.assertIsNone(data["tank"])
        self.assertEqual(data["zones"]["ski_room"]["act"], "unavailable")


class HistoryTests(TestCase):
    def test_energy_since_handles_reset(self):
        since = datetime(2026, 1, 1, 8, tzinfo=dt_tz.utc)
        series = [
            ("2026-01-01T07:00:00+00:00", "10.0"),   # before since -> baseline
            ("2026-01-01T09:00:00+00:00", "11.5"),   # +1.5
            ("2026-01-01T10:00:00+00:00", "unknown"),
            ("2026-01-01T11:00:00+00:00", "0.4"),    # reset -> +0.4
            ("2026-01-01T12:00:00+00:00", "1.0"),    # +0.6
        ]
        self.assertEqual(energy_since(series, since), 2.5)

    def test_build_history_resamples(self):
        now = datetime(2026, 1, 2, 20, tzinfo=dt_tz.utc)
        start = now - timedelta(hours=24)
        hp1 = cfg.HEAT_PUMPS[0]
        hist = {
            cfg.AECO["tank"]: [(start.isoformat(), "30"), ((now - timedelta(hours=1)).isoformat(), "40")],
            hp1["operation"]: [(start.isoformat(), "idle"),
                               ((now - timedelta(minutes=20)).isoformat(), "heating")],
            cfg.ZONES[0]["return"]: [(start.isoformat(), "20")],
            cfg.ZONES[1]["return"]: [(start.isoformat(), "24")],
        }
        h = build_history(hist, now)
        self.assertEqual(len(h["tank"]), cfg.HISTORY_BUCKETS)
        self.assertEqual(h["tank"][0], 30.0)
        self.assertEqual(h["tank"][-1], 40.0)
        self.assertEqual(h["avgReturn"][-1], 22.0)
        self.assertEqual(h["hpRunning"][-1], True)
        self.assertEqual(h["hpRunning"][0], False)
        self.assertIsNone(h["supply"][0])


class ViewTests(TestCase):
    def test_page_renders(self):
        resp = self.client.get(reverse("radiant"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Mechanical room")
        self.assertContains(resp, 'data-debounce-ms="10000"')

    def test_landing_page_links_to_radiant(self):
        resp = self.client.get(reverse("landing_page"))
        self.assertContains(resp, reverse("radiant"))

    @patch("radiant.views.get_entity_states", return_value={})
    def test_states_ha_down(self, _):
        resp = self.client.get(reverse("radiant_states"))
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(resp.json()["ok"])

    @patch("radiant.views.get_entity_states")
    def test_states_ok(self, mock_states):
        mock_states.return_value = make_states()
        resp = self.client.get(reverse("radiant_states"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["tank"], 38.61)


class SetpointTests(TestCase):
    url = reverse("radiant_setpoint")

    def post(self, body):
        return self.client.post(self.url, json.dumps(body), content_type="application/json")

    @patch("radiant.views.call_service", return_value=(True, None))
    def test_sets_temperature_rounded_to_step(self, mock_call):
        resp = self.post({"entity_id": "climate.main_floor", "temperature": 20.6})
        self.assertEqual(resp.status_code, 200)
        mock_call.assert_called_once_with(
            "climate", "set_temperature", "climate.main_floor", {"temperature": 20.5})

    @patch("radiant.views.call_service")
    def test_rejects_unknown_entity(self, mock_call):
        resp = self.post({"entity_id": "climate.garage_thermostat_thermostat", "temperature": 20})
        self.assertEqual(resp.status_code, 403)
        mock_call.assert_not_called()

    @patch("radiant.views.call_service")
    def test_rejects_bad_temperature(self, mock_call):
        for bad in ("20", None, True, 5, 40):
            resp = self.post({"entity_id": "climate.main_floor", "temperature": bad})
            self.assertEqual(resp.status_code, 400, bad)
        mock_call.assert_not_called()

    @patch("radiant.views.call_service", return_value=(False, "HA returned 500"))
    def test_ha_failure(self, _):
        resp = self.post({"entity_id": "climate.main_floor", "temperature": 20})
        self.assertEqual(resp.status_code, 502)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)


class RadiantDebounceSettingTests(TestCase):
    def test_debounce_from_env(self):
        with patch.dict("os.environ", {"BDH_RADIANT_SETPOINT_DEBOUNCE_S": "2.5"}):
            resp = self.client.get(reverse("radiant"))
        self.assertEqual(resp.context["debounce_ms"], 2500)


class ManifestTests(SimpleTestCase):
    def test_hub_api_2_manifest(self):
        from .plugin import spec
        m = spec.manifest()
        self.assertEqual(m["api_version"], 2)
        self.assertEqual((m["network"], m["lifecycle"], m["memory_mb"], m["wake_every"]),
                         ("none", "on_demand", 96, 300))
        self.assertEqual([p for p in m["permissions"] if p.startswith("ha.call:")],
                         ["ha.call:climate.set_temperature"])

    def test_read_grants_cover_every_entity(self):
        from .plugin import spec
        globs = [p[len("ha.read:"):] for p in spec.permissions if p.startswith("ha.read:")]
        for eid in set(cfg.all_entity_ids()) | set(cfg.history_entity_ids()):
            self.assertTrue(any(fnmatch.fnmatchcase(eid, g) for g in globs), eid)


class BrokerTests(TestCase):
    """In its container the app reads HA, setpoints and settings through the broker."""

    def setUp(self):
        from bdh_sdk import rpc, settings as sdk_settings
        from bdh_sdk.testing import FakeBroker

        store = sdk_settings._store
        self.addCleanup(sdk_settings.set_store, store)
        self.broker = FakeBroker(grants=("settings.get", "ha.*"), install=True, app_id="radiant")
        self.broker.start()
        self.addCleanup(self.broker.stop)
        self.flush = lambda: rpc.flush(5)
        self.broker.on("ha.get_entity_states", lambda p: {
            eid: s for eid, s in make_states().items() if eid in p["entity_ids"]})
        self.broker.on("ha.call_service", lambda p: [True, None])

    def test_states_via_broker(self):
        resp = self.client.get(reverse("radiant_states"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["tank"], 38.61)
        (call,) = self.broker.ops("ha.get_entity_states")
        self.assertIn(cfg.AECO["tank"], call["entity_ids"])

    def test_setpoint_via_broker(self):
        resp = self.client.post(reverse("radiant_setpoint"),
                                json.dumps({"entity_id": "climate.main_floor", "temperature": 21}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        (call,) = self.broker.ops("ha.call_service")
        self.assertEqual((call["domain"], call["service"], call["entity_id"], call["extra_data"]),
                         ("climate", "set_temperature", "climate.main_floor", {"temperature": 21}))

    def test_debounce_from_hub_setting(self):
        self.broker.settings[("radiant", "setpoint_debounce_s")] = 3
        resp = self.client.get(reverse("radiant"))
        self.assertEqual(resp.context["debounce_ms"], 3000)

_LIVE_SERVER_LOCK = threading.Lock()


def _one_request_at_a_time(handler_class):
    """Wrap a live-server handler so requests run, and finish, one at a time."""
    def make(app):
        inner = handler_class(app)

        def serve(environ, start_response):
            with _LIVE_SERVER_LOCK:
                response = inner(environ, start_response)
                try:
                    return list(response)
                finally:
                    close = getattr(response, "close", None)
                    if close:
                        close()
        return serve
    return make


@tag('selenium')
@override_settings(RADIANT_SETPOINT_DEBOUNCE_S=1.5)
class RadiantBrowserTests(StaticLiveServerTestCase):
    """Fits the 1920x1080 hub screen and debounces Nest setpoint changes."""

    # The test settings use an in-memory SQLite database, and Django's live
    # server then shares ONE connection between its request threads. The page
    # fires several requests at once (states, history, display load and
    # heartbeat), and the hub keeps the CSRF secret in the session
    # (CSRF_USE_SESSIONS), so every request reads and writes the session row.
    # Interleaved on one connection, one request's transaction can commit or
    # roll back another's session write: the page then holds a CSRF token for
    # a session that no longer exists and the setpoint POST gets a 403
    # (nothing sent). Serving one request at a time makes the connection safe.
    static_handler = staticmethod(_one_request_at_a_time(StaticLiveServerTestCase.static_handler))

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from selenium import webdriver
        from tests.selenium_helpers import get_chrome_options
        cls.browser = webdriver.Chrome(options=get_chrome_options())
        cls.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride', {
            'width': 1920, 'height': 1080, 'deviceScaleFactor': 1, 'mobile': False,
        })

    @classmethod
    def tearDownClass(cls):
        cls.browser.quit()
        super().tearDownClass()

    def setUp(self):
        patches = [
            patch("radiant.views.get_entity_states", return_value=make_states()),
            patch("radiant.views.get_history", return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.call_service = patch("radiant.views.call_service", return_value=(True, None)).start()
        self.addCleanup(patch.stopall)

    def _open(self, layout):
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        self.browser.get(f"{self.live_server_url}{reverse('radiant')}?layout={layout}")
        WebDriverWait(self.browser, 10).until(
            EC.visibility_of_element_located((By.ID, f"rad-view{layout}")))

    def _click(self, zone, d):
        from selenium.webdriver.common.by import By
        self.browser.find_element(
            By.CSS_SELECTOR, f'#rad-viewB [data-bump="{zone}"][data-d="{d}"]').click()

    def test_every_layout_fits_without_scrolling(self):
        for layout in ("A", "B", "C"):
            self._open(layout)
            overflow = self.browser.execute_script(
                "return document.documentElement.scrollHeight - window.innerHeight;")
            self.assertLessEqual(overflow, 0, f"layout {layout} overflows by {overflow}px")

    def test_setpoint_debounced_to_single_call(self):
        import time
        from selenium.webdriver.common.by import By
        self._open("B")
        for _ in range(3):
            self._click("main_floor", 1)
        time.sleep(0.7)
        self._click("main_floor", 1)   # restarts the debounce window
        time.sleep(1.0)
        self.call_service.assert_not_called()
        deadline = time.time() + 5
        while not self.call_service.called and time.time() < deadline:
            time.sleep(0.1)
        # A rejected POST shows on the page's status line, not in call_service.
        self.assertTrue(self.call_service.called,
                        self.browser.find_element(By.ID, "rad-status").text)
        self.call_service.assert_called_once_with(
            "climate", "set_temperature", "climate.main_floor", {"temperature": 22.0})

    def test_returning_to_current_setpoint_sends_nothing(self):
        import time
        self._open("B")
        self._click("ski_room", 1)
        self._click("ski_room", -1)
        time.sleep(2.5)
        self.call_service.assert_not_called()


class HubFrameLayoutTests(SimpleTestCase):
    """The app renders inside the hub's iframe, already below the hub navbar, so
    its CSS must not reserve space for that navbar (top:62px / 100vh-62px /
    phone 118px) nor scope rules under the hub's `.navbar`, which doesn't
    exist in the iframe."""

    def test_no_hub_navbar_offsets(self):
        import pathlib
        import re
        root = pathlib.Path(__file__).resolve().parent
        self.assertTrue((root / "templates").exists())
        pattern = re.compile(r"top\s*:\s*(6[0-9]|118)px|100vh\s*-\s*(6[0-9]|118)px|\.navbar(?![-\w])")
        hits = []
        for path in list(root.glob("templates/**/*.html")) + list(root.glob("static/**/*.css")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])


class AssistantToolTests(SimpleTestCase):
    """The assistant's thermostat tools against a fake HA snapshot."""

    def setUp(self):
        self.states = make_states()
        self.states["climate.basement_bunk_rooms"]["attributes"].update(current_temperature=17.6, temperature=17.5)
        self.states["climate.basement_master"] = _s("climate.basement_master", "off", current_temperature=15.3,
                                                    temperature=None, min_temp=10, max_temp=32)
        # Heat pumps and other climates sit in HA too; the tools must never touch them.
        for eid in ("climate.arctic_heat_pump_1", "climate.arctic_heat_pump_2", "climate.hot_tub_heater"):
            self.states[eid] = _s(eid, "heat", current_temperature=40, temperature=45)
        self.reads = []
        self.calls = []

        def get(ids):
            self.reads.append(list(ids))
            return {eid: s for eid, s in self.states.items() if eid in ids}

        def call(domain, service, entity_id, data):
            self.calls.append((domain, service, entity_id, data))
            self.states[entity_id]["attributes"]["temperature"] = data["temperature"]
            return True, None

        for target, fn in (("radiant.assistant.get_entity_states", get),
                           ("radiant.assistant.call_service", call),
                           ("radiant.assistant.app_setting", lambda app, key, default, **kw: default)):
            patcher = patch(target, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, tool_id, mode="guest", **args):
        from . import assistant
        return assistant.run_tool(tool_id, args, mode=mode)

    def set(self, mode="guest", **args):
        return self.run_tool("set_thermostat", mode=mode, **args)

    def sent(self):
        return {eid: data["temperature"] for _, _, eid, data in self.calls}

    def test_declarations(self):
        from bdh_sdk import ALL_MODES
        from . import assistant
        tools = {t.id: t for t in assistant.tools(mode="guest")}
        self.assertEqual(set(tools), {"thermostat_status", "set_thermostat"})
        self.assertTrue(tools["thermostat_status"].readonly)
        self.assertFalse(tools["set_thermostat"].readonly or tools["set_thermostat"].confirm)
        self.assertTrue(all(t.modes == ALL_MODES for t in tools.values()))
        self.assertIn("18-24", tools["set_thermostat"].description)
        self.assertIn("10-32", {t.id: t for t in assistant.tools(mode="admin")}["set_thermostat"].description)
        from .plugin import spec
        self.assertEqual((spec.tools, spec.run_tool), ("radiant.assistant.tools", "radiant.assistant.run_tool"))

    def test_matching(self):
        from bdh_sdk.tools import ToolError
        from .assistant import resolve
        ids = lambda text: [z["id"] for z in resolve(text)]  # noqa: E731
        self.assertEqual(ids("the master bedroom"), ["master_bedroom"])
        self.assertEqual(ids("bunk room"), ["basement_bunk_rooms"])
        self.assertEqual(ids("Basement + Bunks"), ["basement_bunk_rooms"])
        self.assertEqual(ids("kitchen"), ["main_floor"])
        self.assertEqual(ids("living room"), ["main_floor"])
        self.assertEqual(ids("downstairs master"), ["basement_master"])
        self.assertEqual(ids("bunk rum"), ["basement_bunk_rooms"])
        self.assertEqual(ids("downstairs"), ["basement_master", "basement_bunk_rooms"])
        self.assertEqual(ids("ski room and master bedroom"), ["master_bedroom", "ski_room"])
        self.assertEqual(len(ids("the whole house")), 5)
        self.assertEqual(len(ids("all")), 5)
        with self.assertRaisesMessage(ToolError, "could mean Master Bedroom and Basement Master"):
            resolve("master")
        with self.assertRaisesMessage(ToolError, "no thermostat zone called 'garage'"):
            resolve("garage")

    def test_status_compact(self):
        text = self.run_tool("thermostat_status")
        self.assertEqual(text, "Master Bedroom 19°, set 20°. Main Floor 19°, set 20°, heating. "
                               "Ski Room 19°, set 20°. Basement Master 15.5°, heat off. "
                               "Basement + Bunks 17.5°, set 17.5°.")
        self.assertEqual(self.run_tool("thermostat_status", zones="bunk room"),
                         "Basement + Bunks 17.5°, set 17.5°, floor loop 25°.")
        read = {eid for ids in self.reads for eid in ids}
        self.assertFalse({e for e in read if e.startswith("climate.")} - cfg.ZONE_CLIMATES)

    def test_status_away_and_ha_down(self):
        from bdh_sdk.tools import ToolError
        self.states[cfg.AWAY_MODE] = _s(cfg.AWAY_MODE, "on")
        self.assertTrue(self.run_tool("thermostat_status", zones="ski room").endswith("Away mode is on."))
        self.states.clear()
        with self.assertRaisesMessage(ToolError, "isn't answering"):
            self.run_tool("thermostat_status")

    def test_absolute_and_relative(self):
        self.assertEqual(self.set(zones="living room", temperature=22), "Main Floor set to 22°.")
        self.assertEqual(self.set(zones="kitchen", change=-2), "Main Floor set to 20°.")
        self.assertEqual(self.set(zones="bunk room", change=1), "Basement + Bunks set to 18.5°.")
        self.assertEqual(self.set(zones="ski room", temperature=70), "Ski Room set to 21°.")  # °F
        self.assertEqual(self.set(zones="ski room", temperature=21), "Ski Room is already at 21°.")
        self.assertEqual([c[:2] for c in self.calls], [("climate", "set_temperature")] * 4)

    def test_guest_clamps(self):
        self.assertEqual(self.set(zones="master bedroom", temperature=30),
                         "Master Bedroom set to 23°, the most I can change it at once.")
        self.assertEqual(self.set(zones="master bedroom", temperature=30),
                         "Master Bedroom set to 24°, the most I can do.")
        self.assertEqual(self.set(zones="master bedroom", change=2),
                         "Master Bedroom is already at 24°, the most I can do.")
        self.assertEqual(self.set(zones="ski room", temperature=12),
                         "Ski Room set to 18°, the lowest I can go.")
        # Already below the guest range: never pulled up by "cooler", may warm.
        self.assertEqual(self.set(zones="bunk room", change=-1),
                         "Basement + Bunks is already at 17.5°, the lowest I can go.")
        self.assertEqual(self.sent(), {"climate.master_bedroom": 24, "climate.ski_room": 18})

    def test_guest_limits_from_settings(self):
        values = {"guest_min_c": 16, "guest_max_c": 21, "guest_max_change_c": 5}
        with patch("radiant.assistant.app_setting",
                   side_effect=lambda app, key, default, **kw: values.get(key, default)):
            self.assertEqual(self.set(zones="ski room", temperature=25), "Ski Room set to 21°, the most I can do.")
            self.assertEqual(self.set(zones="bunk room", temperature=15),
                             "Basement + Bunks set to 16°, the lowest I can go.")

    def test_whole_house_clamps_each_zone(self):
        text = self.set(zones="whole house", change=10)
        self.assertEqual(self.sent(), {"climate.master_bedroom": 23, "climate.main_floor": 23,
                                       "climate.ski_room": 23, "climate.basement_bunk_rooms": 20.5})
        self.assertIn("Basement Master heat is turned off", text)
        self.assertNotIn("climate.basement_master", self.sent())

    def test_admin_full_range(self):
        self.assertEqual(self.set(zones="ski room", temperature=30, mode="admin"), "Ski Room set to 30°.")
        self.assertEqual(self.set(zones="ski room", temperature=40, mode="admin"),
                         "Ski Room set to 32°, the most I can do.")
        self.assertEqual(self.set(zones="ski room", temperature=5, mode="admin"),
                         "Ski Room set to 10°, the lowest I can go.")

    def test_bad_requests(self):
        from bdh_sdk.tools import ToolError
        with self.assertRaisesMessage(ToolError, "Say either"):
            self.set(zones="ski room")
        with self.assertRaisesMessage(ToolError, "Say either"):
            self.set(zones="ski room", temperature=20, change=1)
        with self.assertRaisesMessage(ToolError, "no thermostat zone"):
            self.set(zones="heat pump", temperature=20)
        with self.assertRaisesMessage(ToolError, "could mean"):
            self.set(zones="master", change=1)
        self.assertEqual(self.calls, [])

    def test_failed_call(self):
        with patch("radiant.assistant.call_service", return_value=(False, "HA 500")):
            self.assertEqual(self.set(zones="ski room", change=1), "Ski Room didn't respond.")


class AssistantGatewayTests(TestCase):
    """The tools run through the hub's session gateway (FakeBroker) in guest mode."""

    def setUp(self):
        from bdh_sdk import Stay, settings as sdk_settings
        from bdh_sdk.testing import FakeBroker

        store = sdk_settings._store
        self.addCleanup(sdk_settings.set_store, store)
        self.broker = FakeBroker(grants=("tools.*", "settings.get", "ha.*"), install=True, app_id="radiant")
        self.broker.start()
        self.addCleanup(self.broker.stop)
        self.broker.stay = Stay(guest="Smith")
        self.broker.settings[("radiant", "guest_max_c")] = 21
        self.broker.on("ha.get_entity_states", lambda p: {
            eid: s for eid, s in make_states().items() if eid in p["entity_ids"]})
        self.calls = []
        self.broker.on("ha.call_service", lambda p: self.calls.append(p) or [True, None])

    def call(self, name, args=None):
        from bdh_sdk import tools as sdk_tools
        from . import assistant
        for tool in assistant.tools(mode="guest"):
            self.broker.add_tool(tool, lambda a, t=tool.id: assistant.run_tool(t, a, mode="guest"))
        return sdk_tools.call_tool(sdk_tools.open_session(), name, args)

    def test_status_and_set(self):
        out = self.call("thermostat_status", {"zones": "ski room"})
        self.assertEqual(out, {"ok": True, "result": "Ski Room 19°, set 20°, floor loop 25°."})
        out = self.call("set_thermostat", {"zones": "ski room", "temperature": 23})
        self.assertEqual(out, {"ok": True, "result": "Ski Room set to 21°, the most I can do."})
        (call,) = self.calls
        self.assertEqual((call["entity_id"], call["extra_data"]), ("climate.ski_room", {"temperature": 21}))
