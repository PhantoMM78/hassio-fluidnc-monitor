#!/usr/bin/env python3
"""
FluidNC/Grbl_ESP32 → MQTT монитор для Home Assistant
Настраивается через опции аддона HA
"""

import asyncio
import websockets
import paho.mqtt.client as mqtt
import json
import logging
import re
import signal
import sys
import os
from typing import Optional

# ─────────────────────────────────────────────
# КОНФИГУРАЦИЯ — читается из переменных окружения (аддон HA)
# или из значений по умолчанию
# ─────────────────────────────────────────────

MQTT_HOST     = os.environ.get("MQTT_HOST",     "core-mosquitto")
MQTT_PORT     = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER     = os.environ.get("MQTT_USER",     "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
MQTT_PREFIX   = os.environ.get("MQTT_PREFIX",   "fluidnc")
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "2.0"))

def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")

# MQTT Discovery: Home Assistant сам создаёт устройства и сенсоры
DISCOVERY        = _env_bool("DISCOVERY", True)
DISCOVERY_PREFIX = os.environ.get("DISCOVERY_PREFIX", "homeassistant") or "homeassistant"

DEFAULT_LASERS = [
    {"name": "laser",      "host": "192.168.1.105", "protocol": "websocket", "port": 81},
    {"name": "laser_mini", "host": "192.168.1.107", "protocol": "telnet",    "port": 23},
]

def load_lasers(raw: str) -> list:
    """Разбирает LASERS_JSON в список словарей с обязательными name и host.

    Принимает массив объектов, одиночный объект или JSON-объекты по одному
    на строку. При неверном формате падает с понятным сообщением вместо
    неочевидной ошибки где-то дальше по коду.
    """
    raw = (raw or "").strip()
    if not raw:
        return [dict(l) for l in DEFAULT_LASERS]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        try:
            data = [json.loads(line) for line in raw.splitlines() if line.strip()]
        except json.JSONDecodeError as e:
            raise ValueError(f"LASERS_JSON не является корректным JSON: {e}") from e
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError(f"lasers должен быть непустым списком, получено: {raw[:200]!r}")
    for i, laser in enumerate(data):
        if not isinstance(laser, dict):
            raise ValueError(
                f"lasers[{i}] должен быть объектом с полями name и host, получено: {laser!r}"
            )
        for key in ("name", "host"):
            if not laser.get(key):
                raise ValueError(f"lasers[{i}]: не задано поле '{key}'")
    names = [slugify(l["name"]) for l in data]
    if len(names) != len(set(names)):
        raise ValueError("lasers: имена станков должны быть уникальными")
    return data


# ─────────────────────────────────────────────
# Логирование
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

# ─────────────────────────────────────────────
# Парсер GRBL-статуса
# ─────────────────────────────────────────────

STATE_MAP = {
    "Idle":  "Ожидание",
    "Run":   "Работает",
    "Hold":  "Пауза",
    "Jog":   "Позиционирование",
    "Alarm": "Авария",
    "Door":  "Дверь открыта",
    "Check": "Проверка",
    "Home":  "Наезд на HOME",
    "Sleep": "Сон",
}

def parse_grbl_status(raw: str) -> Optional[dict]:
    raw = raw.strip()
    if not raw.startswith("<") or not raw.endswith(">"):
        return None
    content = raw[1:-1]
    parts = content.split("|")
    result = {
        "raw": raw,
        "state": parts[0] if parts else "Unknown",
        "state_ru": STATE_MAP.get(parts[0], parts[0]) if parts else "Unknown",
        "mpos_x": 0.0, "mpos_y": 0.0, "mpos_z": 0.0, "mpos_a": 0.0,
        "wpos_x": 0.0, "wpos_y": 0.0, "wpos_z": 0.0, "wpos_a": 0.0,
        "pos_x": 0.0, "pos_y": 0.0, "pos_z": 0.0,
        "pos_type": "",
        "feed": 0, "spindle": 0,
        "laser_on": False,
        "pins": "",
        "job_running": False,
    }
    has_mpos = has_wpos = False
    for part in parts[1:]:
        if part.startswith("MPos:"):
            has_mpos = True
            coords = part[5:].split(",")
            for i, k in enumerate(["mpos_x", "mpos_y", "mpos_z", "mpos_a"]):
                if i < len(coords):
                    try: result[k] = float(coords[i])
                    except ValueError: pass
        elif part.startswith("WPos:"):
            has_wpos = True
            coords = part[5:].split(",")
            for i, k in enumerate(["wpos_x", "wpos_y", "wpos_z", "wpos_a"]):
                if i < len(coords):
                    try: result[k] = float(coords[i])
                    except ValueError: pass
        elif part.startswith("FS:"):
            fs = part[3:].split(",")
            try:
                result["feed"]    = int(float(fs[0])) if fs else 0
                result["spindle"] = int(float(fs[1])) if len(fs) > 1 else 0
            except ValueError: pass
        elif part.startswith("F:"):
            # Подача без шпинделя (формат GRBL при отключённом шпинделе)
            try: result["feed"] = int(float(part[2:].split(",")[0]))
            except ValueError: pass
        elif part.startswith("Pn:"):
            result["pins"] = part[3:]
    result["laser_on"] = result["spindle"] > 0
    # Универсальная позиция: берём MPos, а если станок отдаёт только WPos — его
    # (зависит от настройки $10 в прошивке)
    src = "mpos" if has_mpos or not has_wpos else "wpos"
    result["pos_type"] = "MPos" if src == "mpos" else "WPos"
    for axis in ("x", "y", "z"):
        result[f"pos_{axis}"] = result[f"{src}_{axis}"]
    result["job_running"] = result["state"] == "Run"
    return result

# ─────────────────────────────────────────────
# MQTT хелперы
# ─────────────────────────────────────────────

def build_topics(name: str, prefix: str = None) -> dict:
    base = f"{MQTT_PREFIX if prefix is None else prefix}/{name}"
    return {
        "state":       f"{base}/state",
        "laser_on":    f"{base}/laser_on",
        "job_running": f"{base}/job_running",
        "feed":        f"{base}/feed",
        "spindle":     f"{base}/spindle",
        "mpos_x":      f"{base}/mpos_x",
        "mpos_y":      f"{base}/mpos_y",
        "mpos_z":      f"{base}/mpos_z",
        "mpos_a":      f"{base}/mpos_a",
        "pos_x":       f"{base}/pos_x",
        "pos_y":       f"{base}/pos_y",
        "pos_z":       f"{base}/pos_z",
        "pins":        f"{base}/pins",
        "available":   f"{base}/available",
        "json":        f"{base}/json",
    }

def publish_status(client: mqtt.Client, name: str, data: dict):
    t = build_topics(name)
    p = client.publish
    p(t["state"],       data["state"],                          retain=True)
    p(t["laser_on"],    "ON" if data["laser_on"] else "OFF",    retain=True)
    p(t["job_running"], "ON" if data["job_running"] else "OFF", retain=True)
    p(t["feed"],        str(data["feed"]),                      retain=True)
    p(t["spindle"],     str(data["spindle"]),                   retain=True)
    p(t["mpos_x"],      f"{data['mpos_x']:.3f}",               retain=True)
    p(t["mpos_y"],      f"{data['mpos_y']:.3f}",               retain=True)
    p(t["mpos_z"],      f"{data['mpos_z']:.3f}",               retain=True)
    p(t["mpos_a"],      f"{data['mpos_a']:.3f}",               retain=True)
    p(t["pos_x"],       f"{data['pos_x']:.3f}",                retain=True)
    p(t["pos_y"],       f"{data['pos_y']:.3f}",                retain=True)
    p(t["pos_z"],       f"{data['pos_z']:.3f}",                retain=True)
    p(t["pins"],        data["pins"],                           retain=True)
    p(t["json"],        json.dumps(data, ensure_ascii=False),   retain=True)
    if TRACKER.update(name, bool(data["job_running"])):
        publish_aggregate(client)

def publish_availability(client: mqtt.Client, name: str, online: bool):
    payload = "online" if online else "offline"
    info = client.publish(build_topics(name)["available"], payload, retain=True)
    logging.getLogger(name).info(f"Availability → {payload}")
    if not online and TRACKER.update(name, False):
        # станок пропал из сети — считаем, что он больше не работает
        publish_aggregate(client)
    return info

def monitor_topics(prefix: str = None) -> dict:
    """Топики самого монитора и общего датчика «любой лазер работает»."""
    base = MQTT_PREFIX if prefix is None else prefix
    return {
        "status":      f"{base}/monitor/status",
        "any_running": f"{base}/any_running",
        "any_attrs":   f"{base}/any_running/attributes",
    }

# ─────────────────────────────────────────────
# MQTT Discovery (устройства и сенсоры в Home Assistant создаются сами)
# ─────────────────────────────────────────────

# key       — часть unique_id и discovery-топика
# suffix    — часть entity_id: <domain>.<имя_лазера>_<suffix> (сохраняет привычные id)
# topic     — ключ из build_topics()
ENTITIES = [
    {"component": "sensor",        "key": "state",   "suffix": "status",     "name": "Status",
     "topic": "state",       "icon": "mdi:laser-pointer"},
    {"component": "binary_sensor", "key": "beam",    "suffix": "beam",       "name": "Beam",
     "topic": "laser_on",    "device_class": "running", "icon": "mdi:laser-pointer"},
    {"component": "binary_sensor", "key": "running", "suffix": "running",    "name": "Running",
     "topic": "job_running", "device_class": "running", "icon": "mdi:play-circle"},
    {"component": "sensor",        "key": "feed",    "suffix": "feed_rate",  "name": "Feed Rate",
     "topic": "feed",        "unit": "mm/min", "state_class": "measurement", "icon": "mdi:speedometer"},
    {"component": "sensor",        "key": "power",   "suffix": "power",      "name": "Power",
     "topic": "spindle",     "state_class": "measurement", "icon": "mdi:brightness-7"},
    {"component": "sensor",        "key": "pos_x",   "suffix": "position_x", "name": "Position X",
     "topic": "pos_x",       "unit": "mm", "state_class": "measurement", "icon": "mdi:axis-x-arrow",
     "precision": 2},
    {"component": "sensor",        "key": "pos_y",   "suffix": "position_y", "name": "Position Y",
     "topic": "pos_y",       "unit": "mm", "state_class": "measurement", "icon": "mdi:axis-y-arrow",
     "precision": 2},
    {"component": "sensor",        "key": "pos_z",   "suffix": "position_z", "name": "Position Z",
     "topic": "pos_z",       "unit": "mm", "state_class": "measurement", "icon": "mdi:axis-z-arrow",
     "precision": 2},
    {"component": "sensor",        "key": "pins",    "suffix": "pins",       "name": "Pins",
     "topic": "pins",        "icon": "mdi:electric-switch", "diagnostic": True, "disabled": True},
]

def slugify(value: str) -> str:
    """Безопасный идентификатор: a-z, 0-9, _ (для entity_id и discovery-топиков)."""
    slug = re.sub(r"[^a-z0-9_]+", "_", str(value).lower()).strip("_")
    return slug or "laser"

def device_name(laser: dict) -> str:
    """Имя устройства: friendly_name из опций или name в виде «Laser Mini»."""
    friendly = (laser.get("friendly_name") or "").strip()
    if friendly:
        return friendly
    return str(laser["name"]).replace("_", " ").replace("-", " ").strip().title()

# ─────────────────────────────────────────────
# Общий датчик «любой лазер работает»
# ─────────────────────────────────────────────

class RunTracker:
    """Следит за тем, какие станки сейчас выполняют задание."""

    def __init__(self, lasers: list):
        self.names = {l["name"]: device_name(l) for l in lasers}
        self.running = {name: False for name in self.names}
        self.last_started = None
        self.last_finished = None
        self.published = None

    def update(self, name: str, running: bool) -> bool:
        """Запоминает состояние станка. Возвращает True, если оно изменилось."""
        if name not in self.running or self.running[name] == running:
            return False
        self.running[name] = running
        if running:
            self.last_started = self.names[name]
        else:
            self.last_finished = self.names[name]
        return True

    def snapshot(self):
        """(состояние ON/OFF, словарь атрибутов) для публикации."""
        active = [self.names[n] for n, r in self.running.items() if r]
        attrs = {
            "running_lasers": active,
            "running_count": len(active),
            "total_lasers": len(self.running),
            "last_started": self.last_started,
            "last_finished": self.last_finished,
        }
        return ("ON" if active else "OFF"), attrs

# Лазеры из переменной LASERS_JSON (её задаёт run.sh) или значения по умолчанию
LASERS = load_lasers(os.environ.get("LASERS_JSON", ""))

TRACKER = RunTracker(LASERS)

def publish_aggregate(client: mqtt.Client, force: bool = False):
    """Публикует общий датчик, если он изменился (или force=True)."""
    state, attrs = TRACKER.snapshot()
    attrs_json = json.dumps(attrs, ensure_ascii=False, sort_keys=True)
    if not force and TRACKER.published == (state, attrs_json):
        return
    TRACKER.published = (state, attrs_json)
    t = monitor_topics()
    # сначала атрибуты, затем состояние — чтобы триггер видел актуальные атрибуты
    client.publish(t["any_attrs"], attrs_json, retain=True)
    client.publish(t["any_running"], state, retain=True)
    logging.getLogger("aggregate").info(f"Любой лазер работает: {state} {attrs['running_lasers']}")

def build_discovery_aggregate(prefix: str = None, discovery_prefix: str = None):
    """Discovery-конфиг общего датчика (топик, payload)."""
    prefix = MQTT_PREFIX if prefix is None else prefix
    discovery_prefix = DISCOVERY_PREFIX if discovery_prefix is None else discovery_prefix
    node_id = slugify(f"{prefix}_monitor")
    t = monitor_topics(prefix)
    payload = {
        "name": "Any Laser Running",
        "unique_id": f"{node_id}_any_running",
        "default_entity_id": f"binary_sensor.{slugify(prefix)}_any_running",
        "state_topic": t["any_running"],
        "json_attributes_topic": t["any_attrs"],
        "payload_on": "ON",
        "payload_off": "OFF",
        "device_class": "running",
        "icon": "mdi:laser-pointer",
        "availability": [{"topic": t["status"]}],
        "device": {
            "identifiers": [node_id],
            "name": "FluidNC Monitor",
            "manufacturer": "FluidNC",
            "model": "FluidNC Monitor addon",
        },
    }
    return f"{discovery_prefix}/binary_sensor/{node_id}/any_running/config", payload

def build_discovery(laser: dict, prefix: str = None, discovery_prefix: str = None) -> list:
    """Возвращает список (топик, payload-словарь) discovery-конфигов одного лазера."""
    prefix = MQTT_PREFIX if prefix is None else prefix
    discovery_prefix = DISCOVERY_PREFIX if discovery_prefix is None else discovery_prefix
    name = laser["name"]
    slug = slugify(name)
    node_id = slugify(f"{prefix}_{name}")
    topics = build_topics(name, prefix)
    monitor = monitor_topics(prefix)
    device = {
        "identifiers": [node_id],
        "name": device_name(laser),
        "manufacturer": "FluidNC",
        "model": "FluidNC / Grbl_ESP32 laser",
    }
    if laser.get("host"):
        device["configuration_url"] = f"http://{laser['host']}"

    messages = []
    for e in ENTITIES:
        payload = {
            "name": e["name"],
            "unique_id": f"{node_id}_{e['key']}",
            "default_entity_id": f"{e['component']}.{slug}_{e['suffix']}",
            "state_topic": topics[e["topic"]],
            # доступен, только если онлайн и станок, и сам монитор
            # (у монитора единственная «last will», она покрывает аварийное завершение)
            "availability": [{"topic": topics["available"]}, {"topic": monitor["status"]}],
            "availability_mode": "all",
            "device": device,
        }
        if e["component"] == "binary_sensor":
            payload["payload_on"] = "ON"
            payload["payload_off"] = "OFF"
        if e.get("device_class"):
            payload["device_class"] = e["device_class"]
        if e.get("icon"):
            payload["icon"] = e["icon"]
        if e.get("unit"):
            payload["unit_of_measurement"] = e["unit"]
        if e.get("state_class"):
            payload["state_class"] = e["state_class"]
        if e.get("precision") is not None:
            payload["suggested_display_precision"] = e["precision"]
        if e.get("diagnostic"):
            payload["entity_category"] = "diagnostic"
        if e.get("disabled"):
            payload["enabled_by_default"] = False
        topic = f"{discovery_prefix}/{e['component']}/{node_id}/{e['key']}/config"
        messages.append((topic, payload))
    return messages

def publish_discovery(client: mqtt.Client):
    """Публикует retained discovery-конфиги всех лазеров и общего датчика."""
    log = logging.getLogger("discovery")
    count = 0
    for laser in LASERS:
        for topic, payload in build_discovery(laser):
            client.publish(topic, json.dumps(payload, ensure_ascii=False), retain=True)
            count += 1
    topic, payload = build_discovery_aggregate()
    client.publish(topic, json.dumps(payload, ensure_ascii=False), retain=True)
    count += 1
    log.info(f"Опубликовано {count} discovery-конфигов для {len(LASERS)} лазер(ов) и общего датчика")

# ─────────────────────────────────────────────
# WebSocket воркер (FluidNC v3+)
# ─────────────────────────────────────────────

async def websocket_worker(laser: dict, mqtt_client: mqtt.Client):
    name = laser["name"]
    host = laser["host"]
    port = laser.get("port", 81)
    uri  = f"ws://{host}:{port}"
    log  = logging.getLogger(name)
    WATCHDOG_TIMEOUT = 60.0

    while True:
        try:
            log.info(f"WS: Подключаемся к {uri} ...")
            async with websockets.connect(
                uri, ping_interval=20, ping_timeout=10, open_timeout=10,
            ) as ws:
                log.info("WS: Подключено!")
                publish_availability(mqtt_client, name, True)
                last_data = asyncio.get_event_loop().time()

                async def sender():
                    while True:
                        await ws.send("?")
                        await asyncio.sleep(POLL_INTERVAL)

                async def receiver():
                    nonlocal last_data
                    async for message in ws:
                        text = message.decode("utf-8", errors="replace") if isinstance(message, bytes) else message
                        parsed = parse_grbl_status(text)
                        if parsed:
                            last_data = asyncio.get_event_loop().time()
                            log.info(f"Status: {parsed['state']} | laser={'ON' if parsed['laser_on'] else 'OFF'} | feed={parsed['feed']}")
                            publish_status(mqtt_client, name, parsed)

                async def watchdog():
                    nonlocal last_data
                    while True:
                        await asyncio.sleep(10)
                        if asyncio.get_event_loop().time() - last_data > WATCHDOG_TIMEOUT:
                            log.warning(f"WS: Нет данных {WATCHDOG_TIMEOUT}с — переподключение")
                            await ws.close()
                            return

                await asyncio.gather(sender(), receiver(), watchdog())

        except Exception as e:
            log.warning(f"WS: Ошибка: {e}. Повтор через 10 сек...")
        finally:
            publish_availability(mqtt_client, name, False)
            await asyncio.sleep(10)

# ─────────────────────────────────────────────
# Telnet воркер (Grbl_ESP32 1.3a)
# ─────────────────────────────────────────────

async def telnet_worker(laser: dict, mqtt_client: mqtt.Client):
    name = laser["name"]
    host = laser["host"]
    port = laser.get("port", 23)
    log  = logging.getLogger(name)
    retry_delay = 10
    MAX_RETRY_DELAY = 60

    while True:
        reader = writer = None
        try:
            log.info(f"Telnet: Подключаемся к {host}:{port} ...")
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=10,
            )
            log.info("Telnet: Подключено!")
            retry_delay = 10  # сброс при успехе
            publish_availability(mqtt_client, name, True)
            await asyncio.wait_for(reader.readline(), timeout=5)

            while True:
                writer.write(b"?\n")
                await writer.drain()
                deadline = asyncio.get_event_loop().time() + POLL_INTERVAL
                while asyncio.get_event_loop().time() < deadline:
                    try:
                        line = await asyncio.wait_for(
                            reader.readline(),
                            timeout=max(0.1, deadline - asyncio.get_event_loop().time()),
                        )
                        if not line:
                            raise ConnectionResetError("closed")
                        parsed = parse_grbl_status(line.decode("utf-8", errors="replace").strip())
                        if parsed:
                            log.info(f"Status: {parsed['state']} | laser={'ON' if parsed['laser_on'] else 'OFF'} | feed={parsed['feed']}")
                            publish_status(mqtt_client, name, parsed)
                    except asyncio.TimeoutError:
                        break

        except Exception as e:
            log.warning(f"Telnet: Ошибка: {e}. Повтор через {retry_delay} сек...")
            publish_availability(mqtt_client, name, False)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, MAX_RETRY_DELAY)  # увеличиваем задержку
            if writer:
                try: writer.close(); await writer.wait_closed()
                except: pass
            continue
        finally:
            if writer:
                try: writer.close(); await writer.wait_closed()
                except: pass
            publish_availability(mqtt_client, name, False)

# ─────────────────────────────────────────────
# Диспетчер
# ─────────────────────────────────────────────

async def laser_worker(laser: dict, mqtt_client: mqtt.Client):
    if laser.get("protocol") == "telnet":
        await telnet_worker(laser, mqtt_client)
    else:
        await websocket_worker(laser, mqtt_client)

# ─────────────────────────────────────────────
# Точка входа
# ─────────────────────────────────────────────

async def main():
    log = logging.getLogger("main")

    log.info(f"Конфигурация:")
    log.info(f"  MQTT: {MQTT_HOST}:{MQTT_PORT} user={MQTT_USER or '(нет)'}")
    log.info(f"  Prefix: {MQTT_PREFIX}")
    log.info(f"  Poll interval: {POLL_INTERVAL}s")
    log.info(f"  Discovery: {'вкл' if DISCOVERY else 'выкл'} (префикс {DISCOVERY_PREFIX})")
    for l in LASERS:
        log.info(f"  Лазер: {l['name']} {l['host']}:{l.get('port')} ({l.get('protocol','websocket')})")

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="fluidnc_monitor",
        clean_session=True,
    )
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD or None)

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error(f"MQTT: брокер отклонил подключение: {reason_code}")
        else:
            log.info(f"MQTT подключён к {MQTT_HOST}:{MQTT_PORT}")
            # Монитор онлайн (его «last will» ставит offline при аварийном обрыве)
            c.publish(monitor_topics()["status"], "online", retain=True)
            publish_aggregate(c, force=True)
            if DISCOVERY:
                # Публикуем при каждом (пере)подключении и подписываемся на birth-сообщение HA
                c.subscribe(f"{DISCOVERY_PREFIX}/status")
                publish_discovery(c)

    def on_message(c, userdata, msg):
        # Home Assistant перезапустился — заново отправляем discovery
        if DISCOVERY and msg.topic == f"{DISCOVERY_PREFIX}/status" and msg.payload == b"online":
            publish_discovery(c)

    def on_disconnect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.warning(f"MQTT: соединение потеряно: {reason_code}")

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    # У клиента может быть только одна «last will» — она на статус монитора,
    # а сущности лазеров учитывают его через список availability.
    client.will_set(monitor_topics()["status"], "offline", retain=True)
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(shutdown(client)))

    await asyncio.gather(*[laser_worker(laser, client) for laser in LASERS])

async def shutdown(mqtt_client: mqtt.Client):
    for laser in LASERS:
        publish_availability(mqtt_client, laser["name"], False)
    # при штатной остановке «last will» не срабатывает — сообщаем о выходе сами
    info = mqtt_client.publish(monitor_topics()["status"], "offline", retain=True)
    try:
        info.wait_for_publish(timeout=3)
    except Exception:
        pass
    mqtt_client.loop_stop()
    mqtt_client.disconnect()
    sys.exit(0)

if __name__ == "__main__":
    asyncio.run(main())
