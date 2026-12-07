"""Тесты чистой логики монитора (парсер статуса и MQTT Discovery).

Запуск из корня репозитория:  python3 -m unittest discover -s tests -v
Зависимости websockets и paho-mqtt для тестов не нужны — они подменяются заглушками.
"""
import importlib.util
import json
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(ROOT, "fluidnc_monitor", "fluidnc_monitor.py")


def load_monitor():
    """Загружает fluidnc_monitor.py, подставляя заглушки для внешних библиотек."""
    paho = types.ModuleType("paho")
    paho_mqtt = types.ModuleType("paho.mqtt")
    paho_client = types.ModuleType("paho.mqtt.client")
    paho_client.Client = type("Client", (), {})
    paho.mqtt = paho_mqtt
    paho_mqtt.client = paho_client
    sys.modules.setdefault("paho", paho)
    sys.modules.setdefault("paho.mqtt", paho_mqtt)
    sys.modules.setdefault("paho.mqtt.client", paho_client)
    sys.modules.setdefault("websockets", types.ModuleType("websockets"))

    spec = importlib.util.spec_from_file_location("fluidnc_monitor", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load_monitor()


class ParserTests(unittest.TestCase):
    def test_mpos_and_fs(self):
        s = m.parse_grbl_status("<Run|MPos:10.500,20.250,-1.000|FS:1800,255|Pn:XY>")
        self.assertEqual(s["state"], "Run")
        self.assertTrue(s["job_running"])
        self.assertTrue(s["laser_on"])
        self.assertEqual(s["feed"], 1800)
        self.assertEqual(s["spindle"], 255)
        self.assertEqual((s["pos_x"], s["pos_y"], s["pos_z"]), (10.5, 20.25, -1.0))
        self.assertEqual(s["pos_type"], "MPos")
        self.assertEqual(s["pins"], "XY")

    def test_wpos_only_with_f(self):
        s = m.parse_grbl_status("<Idle|WPos:1.000,2.000,3.000|F:500>")
        self.assertEqual(s["state"], "Idle")
        self.assertFalse(s["job_running"])
        self.assertFalse(s["laser_on"])
        self.assertEqual(s["feed"], 500)
        self.assertEqual((s["pos_x"], s["pos_y"], s["pos_z"]), (1.0, 2.0, 3.0))
        self.assertEqual(s["pos_type"], "WPos")

    def test_mpos_preferred_over_wpos(self):
        s = m.parse_grbl_status("<Idle|MPos:5,6,7|WPos:1,2,3|FS:0,0>")
        self.assertEqual((s["pos_x"], s["pos_y"], s["pos_z"]), (5.0, 6.0, 7.0))
        self.assertEqual(s["pos_type"], "MPos")

    def test_zero_spindle_means_beam_off(self):
        s = m.parse_grbl_status("<Run|MPos:0,0,0|FS:1800,0>")
        self.assertFalse(s["laser_on"])

    def test_not_a_status_line(self):
        self.assertIsNone(m.parse_grbl_status("ok"))
        self.assertIsNone(m.parse_grbl_status("[MSG:Info]"))
        self.assertIsNone(m.parse_grbl_status(""))

    def test_garbage_numbers_do_not_crash(self):
        s = m.parse_grbl_status("<Run|MPos:a,b,c|FS:x,y>")
        self.assertEqual(s["feed"], 0)
        self.assertEqual(s["pos_x"], 0.0)


class DiscoveryTests(unittest.TestCase):
    LASER = {"name": "laser", "host": "192.168.1.105", "protocol": "websocket", "port": 81}

    def msgs(self, laser=None, prefix="fluidnc", dprefix="homeassistant"):
        return m.build_discovery(laser or self.LASER, prefix, dprefix)

    def by_key(self, messages):
        return {t.split("/")[-2]: (t, p) for t, p in messages}

    def test_all_entities_present(self):
        keys = set(self.by_key(self.msgs()))
        self.assertEqual(
            keys,
            {"state", "beam", "running", "feed", "power", "pos_x", "pos_y", "pos_z", "pins"},
        )

    def test_topics_and_entity_ids(self):
        d = self.by_key(self.msgs())
        topic, p = d["state"]
        self.assertEqual(topic, "homeassistant/sensor/fluidnc_laser/state/config")
        self.assertEqual(p["default_entity_id"], "sensor.laser_status")
        self.assertEqual(p["state_topic"], "fluidnc/laser/state")
        self.assertEqual(
            p["availability"],
            [{"topic": "fluidnc/laser/available"}, {"topic": "fluidnc/monitor/status"}],
        )
        self.assertEqual(p["availability_mode"], "all")
        self.assertNotIn("availability_topic", p)
        topic, p = d["running"]
        self.assertEqual(topic, "homeassistant/binary_sensor/fluidnc_laser/running/config")
        self.assertEqual(p["default_entity_id"], "binary_sensor.laser_running")
        self.assertEqual(p["payload_on"], "ON")
        self.assertEqual(p["device_class"], "running")
        self.assertEqual(d["beam"][1]["default_entity_id"], "binary_sensor.laser_beam")
        self.assertEqual(d["feed"][1]["default_entity_id"], "sensor.laser_feed_rate")
        self.assertEqual(d["pos_x"][1]["default_entity_id"], "sensor.laser_position_x")
        self.assertEqual(d["power"][1]["default_entity_id"], "sensor.laser_power")

    def test_units_and_state_class(self):
        d = self.by_key(self.msgs())
        self.assertEqual(d["feed"][1]["unit_of_measurement"], "mm/min")
        self.assertEqual(d["pos_y"][1]["unit_of_measurement"], "mm")
        self.assertEqual(d["pos_y"][1]["state_class"], "measurement")
        self.assertNotIn("unit_of_measurement", d["state"][1])
        self.assertNotIn("state_class", d["state"][1])

    def test_device_block(self):
        p = self.by_key(self.msgs())["state"][1]
        dev = p["device"]
        self.assertEqual(dev["name"], "Laser")
        self.assertEqual(dev["identifiers"], ["fluidnc_laser"])
        self.assertEqual(dev["configuration_url"], "http://192.168.1.105")

    def test_second_laser_and_names(self):
        laser = {"name": "laser_mini", "host": "192.168.1.107", "protocol": "telnet", "port": 23}
        d = self.by_key(self.msgs(laser))
        self.assertEqual(d["state"][1]["device"]["name"], "Laser Mini")
        self.assertEqual(d["state"][1]["default_entity_id"], "sensor.laser_mini_status")
        self.assertEqual(d["pos_z"][1]["default_entity_id"], "sensor.laser_mini_position_z")
        self.assertEqual(d["state"][0], "homeassistant/sensor/fluidnc_laser_mini/state/config")

    def test_friendly_name_override(self):
        laser = dict(self.LASER, friendly_name="CO2 Laser 60W")
        p = self.by_key(self.msgs(laser))["state"][1]
        self.assertEqual(p["device"]["name"], "CO2 Laser 60W")
        # entity_id зависит от name, а не от friendly_name
        self.assertEqual(p["default_entity_id"], "sensor.laser_status")

    def test_pins_is_hidden_diagnostic(self):
        p = self.by_key(self.msgs())["pins"][1]
        self.assertEqual(p["entity_category"], "diagnostic")
        self.assertFalse(p["enabled_by_default"])

    def test_custom_prefixes(self):
        d = self.by_key(self.msgs(prefix="cnc", dprefix="ha"))
        topic, p = d["state"]
        self.assertEqual(topic, "ha/sensor/cnc_laser/state/config")
        self.assertEqual(p["state_topic"], "cnc/laser/state")
        self.assertEqual(p["unique_id"], "cnc_laser_state")

    def test_unique_ids_are_unique_across_lasers(self):
        lasers = [
            {"name": "laser", "host": "a"},
            {"name": "laser_mini", "host": "b"},
            {"name": "plotter-2", "host": "c"},
        ]
        ids = [p["unique_id"] for l in lasers for _, p in self.msgs(l)]
        self.assertEqual(len(ids), len(set(ids)))

    def test_payloads_are_json_serializable(self):
        for _, payload in self.msgs():
            json.loads(json.dumps(payload, ensure_ascii=False))

    def test_slugify(self):
        self.assertEqual(m.slugify("My Laser-1!"), "my_laser_1")
        self.assertEqual(m.slugify("laser_mini"), "laser_mini")
        self.assertEqual(m.slugify("!!!"), "laser")

    def test_name_with_spaces_gives_valid_ids(self):
        laser = {"name": "My Laser", "host": "x"}
        for topic, p in self.msgs(laser):
            self.assertNotIn(" ", topic.split("/")[2])
            self.assertRegex(p["default_entity_id"], r"^(sensor|binary_sensor)\.[a-z0-9_]+$")


class LoadLasersTests(unittest.TestCase):
    ONE = {"name": "laser", "host": "1.2.3.4", "protocol": "websocket", "port": 81}

    def test_array_of_objects(self):
        raw = json.dumps([self.ONE, dict(self.ONE, name="laser_mini")])
        lasers = m.load_lasers(raw)
        self.assertEqual([l["name"] for l in lasers], ["laser", "laser_mini"])

    def test_single_object(self):
        self.assertEqual(m.load_lasers(json.dumps(self.ONE)), [self.ONE])

    def test_one_object_per_line(self):
        raw = json.dumps(self.ONE) + "\n" + json.dumps(dict(self.ONE, name="b"))
        self.assertEqual([l["name"] for l in m.load_lasers(raw)], ["laser", "b"])

    def test_empty_gives_defaults(self):
        self.assertEqual(len(m.load_lasers("")), 2)

    def test_list_of_strings_is_rejected_with_clear_message(self):
        # именно так выглядела поломка в 1.7.0
        with self.assertRaisesRegex(ValueError, r"lasers\[0\] должен быть объектом"):
            m.load_lasers('["name", "host", "protocol", "port"]')

    def test_missing_fields_and_duplicates(self):
        with self.assertRaisesRegex(ValueError, "host"):
            m.load_lasers(json.dumps([{"name": "x"}]))
        with self.assertRaisesRegex(ValueError, "уникальными"):
            m.load_lasers(json.dumps([self.ONE, self.ONE]))

    def test_garbage(self):
        with self.assertRaises(ValueError):
            m.load_lasers("not json")
        with self.assertRaises(ValueError):
            m.load_lasers("[]")


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload=None, retain=False, **kw):
        self.sent.append((topic, payload, retain))


LASERS3 = [
    {"name": "laser", "host": "a"},
    {"name": "laser_mini", "host": "b"},
    {"name": "laser_3", "host": "c", "friendly_name": "Plotter"},
]


class RunTrackerTests(unittest.TestCase):
    def setUp(self):
        self.t = m.RunTracker(LASERS3)

    def test_initial_state_off(self):
        state, attrs = self.t.snapshot()
        self.assertEqual(state, "OFF")
        self.assertEqual(attrs["running_lasers"], [])
        self.assertEqual(attrs["total_lasers"], 3)
        self.assertIsNone(attrs["last_started"])

    def test_start_and_finish_tracking(self):
        self.assertTrue(self.t.update("laser_mini", True))
        state, attrs = self.t.snapshot()
        self.assertEqual(state, "ON")
        self.assertEqual(attrs["running_lasers"], ["Laser Mini"])
        self.assertEqual(attrs["last_started"], "Laser Mini")
        self.assertTrue(self.t.update("laser_mini", False))
        state, attrs = self.t.snapshot()
        self.assertEqual(state, "OFF")
        self.assertEqual(attrs["last_finished"], "Laser Mini")

    def test_any_semantics_with_three_lasers(self):
        self.t.update("laser", True)
        self.t.update("laser_3", True)
        self.assertEqual(self.t.snapshot()[1]["running_lasers"], ["Laser", "Plotter"])
        self.t.update("laser", False)
        state, attrs = self.t.snapshot()
        self.assertEqual(state, "ON")  # третий ещё работает
        self.assertEqual(attrs["last_finished"], "Laser")
        self.t.update("laser_3", False)
        state, attrs = self.t.snapshot()
        self.assertEqual(state, "OFF")
        self.assertEqual(attrs["last_finished"], "Plotter")

    def test_no_change_returns_false(self):
        self.assertFalse(self.t.update("laser", False))
        self.t.update("laser", True)
        self.assertFalse(self.t.update("laser", True))

    def test_unknown_laser_ignored(self):
        self.assertFalse(self.t.update("nope", True))
        self.assertEqual(self.t.snapshot()[0], "OFF")


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self._old = m.TRACKER
        m.TRACKER = m.RunTracker(LASERS3)

    def tearDown(self):
        m.TRACKER = self._old

    def test_publish_only_on_change(self):
        c = FakeClient()
        m.publish_aggregate(c, force=True)
        n = len(c.sent)
        self.assertEqual(n, 2)
        m.publish_aggregate(c)  # без изменений
        self.assertEqual(len(c.sent), n)
        m.TRACKER.update("laser", True)
        m.publish_aggregate(c)
        self.assertEqual(len(c.sent), n + 2)

    def test_attributes_published_before_state(self):
        c = FakeClient()
        m.TRACKER.update("laser", True)
        m.publish_aggregate(c, force=True)
        self.assertEqual(c.sent[0][0], "fluidnc/any_running/attributes")
        self.assertEqual(c.sent[1], ("fluidnc/any_running", "ON", True))
        attrs = json.loads(c.sent[0][1])
        self.assertEqual(attrs["running_lasers"], ["Laser"])

    def test_offline_laser_counts_as_stopped(self):
        c = FakeClient()
        m.TRACKER.update("laser_mini", True)
        m.publish_aggregate(c, force=True)
        c.sent.clear()
        m.publish_availability(c, "laser_mini", False)
        topics = [t for t, _, _ in c.sent]
        self.assertIn("fluidnc/laser_mini/available", topics)
        self.assertIn(("fluidnc/any_running", "OFF", True), c.sent)

    def test_publish_status_updates_aggregate(self):
        c = FakeClient()
        status = m.parse_grbl_status("<Run|MPos:0,0,0|FS:1000,100>")
        m.publish_status(c, "laser_3", status)
        self.assertIn(("fluidnc/any_running", "ON", True), c.sent)
        attrs = json.loads(dict((t, p) for t, p, _ in c.sent)["fluidnc/any_running/attributes"])
        self.assertEqual(attrs["running_lasers"], ["Plotter"])

    def test_aggregate_discovery(self):
        topic, p = m.build_discovery_aggregate("fluidnc", "homeassistant")
        self.assertEqual(topic, "homeassistant/binary_sensor/fluidnc_monitor/any_running/config")
        self.assertEqual(p["default_entity_id"], "binary_sensor.fluidnc_any_running")
        self.assertEqual(p["state_topic"], "fluidnc/any_running")
        self.assertEqual(p["json_attributes_topic"], "fluidnc/any_running/attributes")
        self.assertEqual(p["availability"], [{"topic": "fluidnc/monitor/status"}])
        self.assertEqual(p["device"]["name"], "FluidNC Monitor")
        json.dumps(p)

    def test_aggregate_discovery_custom_prefix(self):
        topic, p = m.build_discovery_aggregate("cnc", "ha")
        self.assertEqual(topic, "ha/binary_sensor/cnc_monitor/any_running/config")
        self.assertEqual(p["default_entity_id"], "binary_sensor.cnc_any_running")


if __name__ == "__main__":
    unittest.main()
