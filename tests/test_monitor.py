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
        self.assertEqual(p["availability_topic"], "fluidnc/laser/available")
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


if __name__ == "__main__":
    unittest.main()
