#有建议可以ywyhass@126.com交流
import voluptuous as vol
import homeassistant.helpers.config_validation as cv
from homeassistant.const import (CONF_HOST,ATTR_NAME,EVENT_HOMEASSISTANT_START,EVENT_HOMEASSISTANT_STOP)
from custom_components.ga014.ga014 import *
#from homeassistant.core import (ServiceRegistry)
from homeassistant.helpers.discovery import load_platform
from homeassistant.helpers import entity_registry as er

import logging
_LOGGER = logging.getLogger(__name__)

CONF_SUBNET = 'subnet'
CONF_TEMPERATURE_OFFSET = 'temperature_offset'
CONF_TEMPERATURE_OFFSETS = 'temperature_offsets'

# 配置文件的样式
# host 可选：仅作为首次启动的线索，插件会自动发现并记住网关地址。
# subnet 可选：网关离线时要扫描的网段（如 192.168.31.0/24），
#              默认从 host / 上次成功地址推导出 /24。
# temperature_offset 可选：所有内机室温统一加的修正值（℃），默认 0；
# temperature_offsets 可选：按内机 id 单独设置修正值，覆盖统一值。
CONFIG_SCHEMA = vol.Schema(
    {
        "ga014": vol.Schema({
            vol.Optional(CONF_HOST): cv.string,
            vol.Optional(CONF_SUBNET): cv.string,
            vol.Optional(CONF_TEMPERATURE_OFFSET, default=0.0): vol.Coerce(float),
            vol.Optional(CONF_TEMPERATURE_OFFSETS): vol.Schema({
                vol.Coerce(int): vol.Coerce(float)
            }),
        })
    },extra=vol.ALLOW_EXTRA)

def setup(hass, config):
    conf = config['ga014']
    old = hass.data.get('ga014')
    if old is not None:
        try:
            old.stop_keep_alive()
        except Exception:
            _LOGGER.exception('GA014: failed to stop previous poller')
    hass.data['ga014']=GA014(
        hass,
        conf.get(CONF_HOST),
        conf.get(CONF_SUBNET),
        temperature_offset=conf.get(CONF_TEMPERATURE_OFFSET, 0.0),
        temperature_offsets=conf.get(CONF_TEMPERATURE_OFFSETS),
    )
    def start_zinguo_update_keep_alive(event):
        hass.data['ga014'].start_keep_alive()
    def stop_zinguo_update_keep_alive(event):
        hass.data['ga014'].stop_keep_alive()
    if hass.is_running:
        # Reload of the core config: EVENT_HOMEASSISTANT_START has already
        # fired, so start polling immediately.
        start_zinguo_update_keep_alive(None)
    else:
        hass.bus.listen_once(EVENT_HOMEASSISTANT_START, start_zinguo_update_keep_alive)
    hass.bus.listen_once(EVENT_HOMEASSISTANT_STOP, stop_zinguo_update_keep_alive)

    status=hass.data['ga014']._status
    registry=er.async_get(hass)

    # Publish every indoor unit already known to the registry, not just the
    # ones the gateway reported during this startup.  If the gateway happens
    # to be offline while HA boots, the keep-alive thread can still reach it
    # later; without this fallback the platforms would never load until the
    # next restart.
    units={}
    for entry in registry.entities.values():
        if entry.platform != 'ga014' or entry.domain != 'climate':
            continue
        try:
            key=int(entry.unique_id)
        except (TypeError, ValueError):
            continue
        units[key]=((entry.name or entry.original_name or '')).strip()
    for key, ac in status.items():
        name=(ac.get('name') or '').strip()
        if name:
            units[key]=name
        elif key not in units:
            units[key]=''

    for key, name in units.items():
        if not name:
            name='内机%s' % key
        discovery_info = {'id': key, 'name': name}
        load_platform(hass, 'climate', 'ga014', discovery_info, config)
        load_platform(hass, 'sensor', 'ga014', discovery_info, config)
    return True        