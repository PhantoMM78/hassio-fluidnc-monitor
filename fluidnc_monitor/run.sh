#!/usr/bin/with-contenv bashio
bashio::log.info "FluidNC Monitor starting..."

# Значения из опций аддона (ручная настройка)
export MQTT_HOST="$(bashio::config 'mqtt_host')"
export MQTT_PORT="$(bashio::config 'mqtt_port')"
export MQTT_USER="$(bashio::config 'mqtt_user')"
export MQTT_PASSWORD="$(bashio::config 'mqtt_password')"

# Если пароль в опциях не задан — берём учётные данные брокера у Supervisor
# (как это делает Zigbee2MQTT). Нужен `services: mqtt:want` в config.yaml.
if [ -z "${MQTT_PASSWORD}" ]; then
    if bashio::services.available "mqtt"; then
        export MQTT_HOST="$(bashio::services mqtt "host")"
        export MQTT_PORT="$(bashio::services mqtt "port")"
        export MQTT_USER="$(bashio::services mqtt "username")"
        export MQTT_PASSWORD="$(bashio::services mqtt "password")"
        bashio::log.info "MQTT: учётные данные получены от Supervisor (пользователь ${MQTT_USER})"
    else
        bashio::log.warning "MQTT: пароль не задан и сервис mqtt недоступен — подключение без пароля"
    fi
fi

export MQTT_PREFIX="$(bashio::config 'mqtt_prefix')"
export DISCOVERY="$(bashio::config 'discovery')"
export DISCOVERY_PREFIX="$(bashio::config 'discovery_prefix')"
export POLL_INTERVAL="$(bashio::config 'poll_interval')"
# Список лазеров берём напрямую через jq: bashio::config разворачивает массив
# объектов по-своему, и Python получал не список словарей, а строки.
export LASERS_JSON="$(jq -c '.lasers' /data/options.json)"

exec python3 /fluidnc_monitor.py
