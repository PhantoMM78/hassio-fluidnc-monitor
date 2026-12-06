# FluidNC Monitor — Home Assistant Addon

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Home Assistant аддон для мониторинга лазерных станков (и любых станков с ЧПУ) на прошивке **FluidNC** и **Grbl_ESP32**. Публикует статус в MQTT и **сам создаёт устройства и сенсоры в Home Assistant** (MQTT Discovery) — вручную писать YAML не нужно.

## Установка

1. Перейдите в **Настройки → Аддоны → Магазин аддонов**
2. Нажмите ⋮ → **Репозитории**
3. Добавьте: `https://github.com/PhantoMM78/hassio-fluidnc-monitor`
4. Найдите **FluidNC Monitor** и нажмите **Установить**
5. На вкладке **Конфигурация** укажите IP ваших станков
6. Нажмите **Запустить** и включите **Автозапуск**

Для работы нужны установленные аддон **Mosquitto broker** и интеграция **MQTT**.

## Возможности

- **MQTT Discovery**: для каждого станка создаётся устройство с сенсорами (статус, луч, работа, подача, мощность, позиция X/Y/Z)
- **Общий датчик «любой лазер работает»**: один `binary_sensor` на все станки, с названиями работающих и последнего запущенного/завершившего. Автоматизации (например, вытяжка) привязываются к нему и не требуют правок при добавлении станков
- **MQTT-учётные данные автоматически**: если пароль в настройках пуст, аддон берёт данные брокера у Supervisor (как Zigbee2MQTT), вручную заводить пользователя не нужно
- Подключение к **FluidNC v3+** через WebSocket
- Подключение к **Grbl_ESP32** (старые прошивки) через Telnet
- Любое количество станков одновременно
- Работает и со станками, которые отдают позицию как `MPos`, и как `WPos`
- Автоматическое переподключение, watchdog на 60 секунд без данных
- Discovery переотправляется при перезапуске Home Assistant

## Конфигурация

```yaml
mqtt_host: core-mosquitto    # хост MQTT брокера
mqtt_port: 1883              # порт MQTT
mqtt_user: ""                # логин (оставьте пустым вместе с паролем — возьмётся у Supervisor)
mqtt_password: ""            # пароль
mqtt_prefix: fluidnc         # префикс MQTT топиков
discovery: true              # создавать устройства в HA автоматически
discovery_prefix: homeassistant   # префикс discovery (по умолчанию в HA — homeassistant)
poll_interval: 2.0           # интервал опроса, секунд

lasers:
  - name: laser              # уникальное имя: латиница, цифры, _ (топики и entity_id)
    friendly_name: Laser     # необязательно: отображаемое имя устройства
    host: 192.168.1.105      # IP адрес станка
    protocol: websocket      # websocket (FluidNC v3+) или telnet (Grbl_ESP32)
    port: 81                 # порт: у FluidNC WebSocket обычно 81 (у некоторых — 80), Telnet — 23

  - name: laser_mini
    host: 192.168.1.107
    protocol: websocket
    port: 81
```

> Порт WebSocket зависит от версии прошивки и настроек. Если в логе `Errno 113` или соединение сразу закрывается — проверьте порт и протокол в веб-интерфейсе станка.

### Авторизация MQTT

- **Пароль не задан** → аддон получает адрес, логин и пароль брокера от Supervisor. Это рекомендуемый вариант.
- **Пароль задан** → используются значения из настроек. Логины `homeassistant` и `addons` в аддоне Mosquitto зарезервированы, создайте отдельного пользователя.

## Что создаётся в Home Assistant

Для станка с именем `laser` (имя устройства «Laser») создаются сущности:

| Сущность | Описание |
|----------|----------|
| `sensor.laser_status` | Состояние станка: Idle, Run, Hold, Alarm… |
| `binary_sensor.laser_running` | Выполняется задание (состояние `Run`) |
| `binary_sensor.laser_beam` | Лазер включён (мощность S > 0) |
| `sensor.laser_feed_rate` | Подача, мм/мин |
| `sensor.laser_power` | Мощность (значение S) |
| `sensor.laser_position_x/y/z` | Позиция, мм |
| `sensor.laser_pins` | Состояние входов (диагностика, по умолчанию выключен) |

Идентификаторы строятся как `<домен>.<name>_<суффикс>`, где `name` — поле из настроек. Для `laser_mini` получится `sensor.laser_mini_status` и т. д.

Доступность привязана к каждому станку и к самому аддону: если станок выключен или аддон остановлен, сущности показываются как `unavailable`.

### Общий датчик

Устройство **FluidNC Monitor** содержит один датчик `binary_sensor.fluidnc_any_running` («Any Laser Running»): `on`, если работает хотя бы один станок. Добавили станок в `lasers`, и он автоматически учитывается. Если вы изменили `mqtt_prefix`, `entity_id` будет `binary_sensor.<prefix>_any_running`.

Атрибуты датчика:

| Атрибут | Значение |
|---------|----------|
| `running_lasers` | список названий станков, которые работают сейчас |
| `running_count` / `total_lasers` | сколько работает / сколько всего |
| `last_started` | станок, запущенный последним |
| `last_finished` | станок, завершивший работу последним |

Пример для шаблона в уведомлении: `{{ state_attr('binary_sensor.fluidnc_any_running', 'last_finished') }}`. Если станок пропадает из сети во время задания, он считается остановленным.

### Переход со старых вручную описанных сенсоров

Если раньше вы описывали MQTT-сенсоры в `configuration.yaml`:

1. Удалите эти сенсоры из YAML и перезагрузите конфигурацию (или перезапустите HA).
2. Перезапустите аддон — устройства создадутся заново.
3. Если `entity_id` совпал со старым, он сохранится. Если у старой сущности остался след в реестре, новая получит суффикс `_2`: удалите старую в **Настройки → Устройства и службы → Сущности**.

Если вы хотите оставить ручную настройку, поставьте `discovery: false`, топики описаны ниже.

### Удаление устройства

Удалите станок из `lasers`, затем удалите устройство в HA (**Настройки → Устройства → ⋮ → Удалить**). Retained-конфиги можно очистить вручную:

```
mosquitto_pub -r -n -t "homeassistant/sensor/fluidnc_laser/state/config"
```

## MQTT топики

Для каждого станка публикуются следующие топики:

| Топик | Описание | Значения |
|-------|----------|----------|
| `fluidnc/{name}/state` | Статус станка | Idle, Run, Hold, Alarm |
| `fluidnc/{name}/job_running` | Выполняется задание | ON / OFF |
| `fluidnc/{name}/laser_on` | Лазерный луч активен | ON / OFF |
| `fluidnc/{name}/spindle` | Мощность лазера | число |
| `fluidnc/{name}/feed` | Скорость подачи | мм/мин |
| `fluidnc/{name}/pos_x`, `pos_y`, `pos_z` | Позиция (MPos, а если станок отдаёт только WPos — WPos) | мм |
| `fluidnc/{name}/mpos_x`…`mpos_a` | Машинная позиция | мм |
| `fluidnc/{name}/available` | Доступность станка | online / offline |
| `fluidnc/{name}/json` | Полный статус | JSON |
| `fluidnc/any_running` | Хотя бы один станок работает | ON / OFF |
| `fluidnc/any_running/attributes` | Атрибуты общего датчика | JSON |
| `fluidnc/monitor/status` | Доступность самого аддона | online / offline |

## Пример автоматизации вытяжки

Автоматизации привязаны к общему датчику, поэтому при добавлении станков их менять не нужно.

```yaml
- alias: "Лазер — Вытяжка ВКЛ"
  mode: single
  max_exceeded: silent
  trigger:
    - platform: state
      entity_id: binary_sensor.fluidnc_any_running
      to: "on"
      for: "00:00:05"
  condition:
    - condition: state
      entity_id: switch.vytiazhka
      state: "off"
  action:
    - action: switch.turn_on
      target:
        entity_id: switch.vytiazhka

- alias: "Лазер — Вытяжка ВЫКЛ через 2 минуты"
  mode: restart
  trigger:
    - platform: state
      entity_id: binary_sensor.fluidnc_any_running
      from: "on"
      to: "off"
      for: "00:00:30"
  condition:
    - condition: state
      entity_id: switch.vytiazhka
      state: "on"
  action:
    - delay: "00:02:00"
    - condition: state
      entity_id: binary_sensor.fluidnc_any_running
      state: "off"
    - action: switch.turn_off
      target:
        entity_id: switch.vytiazhka
```

## Устранение неполадок

| Симптом | Причина |
|---------|---------|
| Сенсоры `unavailable`, в логе Mosquitto `not authorised` | Не задан или неверен пароль MQTT. Очистите логин и пароль в настройках аддона — данные возьмутся у Supervisor |
| В логе `Errno 113 Connect call failed` | Станок выключен, неверный IP/порт или станок получил другой IP |
| Telnet: `Подключено!` и сразу `closed` | Порт принадлежит веб-серверу, а не Telnet. Для FluidNC используйте `websocket` |
| Устройства не появились | Проверьте, что в интеграции MQTT включено обнаружение и совпадает `discovery_prefix` |

## Совместимость

| Прошивка | Протокол | Версия |
|----------|----------|--------|
| FluidNC | WebSocket | v3.x+ |
| Grbl_ESP32 | Telnet | 1.3a+ |
| GRBL | Telnet | любая с Telnet |

## Лицензия

MIT
