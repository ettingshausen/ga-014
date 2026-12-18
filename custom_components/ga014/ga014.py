#有建议可以ywyhass@126.com交流
"""Client for the Midea GA014 central-AC gateway with automatic IP rediscovery.

The gateway gets its address over DHCP, so the IP configured in YAML can go
stale whenever the lease changes.  This client remembers the last working
address (in ``.ga014_host`` inside the config dir) and, when the gateway stops
answering, scans the local /24 for the device's HTTP signature and switches to
the new address without touching the configuration.
"""
import ipaddress
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

_LOGGER = logging.getLogger(__name__)

STATUS_PATH = '/protocol.csp?fname=485&opt=getaclist&function=get&haddr=0&taddr=9'
NAME_PATH = '/protocol.csp?fname=485&opt=getroomlist&function=get'
# A real gateway answers with {"opt": "getaclist", "fname": "485", ...}.
# (The "aclist" inside "arg" is JSON-escaped, so match the unquoted option.)
_SIGNATURE = '"getaclist"'
_STORE_NAME = '.ga014_host'

POLL_TIMEOUT = 2
SET_TIMEOUT = 5
SCAN_WORKERS = 64
SCAN_TIMEOUT = 0.8
FAILURES_BEFORE_SCAN = 5
SCAN_BACKOFF_MIN = 60
SCAN_BACKOFF_MAX = 600


class GA014(threading.Thread):
    def __init__(self, hass, host=None, subnet=None,
                 temperature_offset=0.0, temperature_offsets=None):
        threading.Thread.__init__(self, name='ga014')
        self._hass = hass
        self._host = (host or '').strip() or None
        self._subnets = self._parse_subnets(subnet)
        self._persisted_host = self._read_store()
        self._last_good_host = self._persisted_host
        self._names = []
        self._status = {}
        self._last_success = 0.0
        self._last_name_attempt = 0.0
        self._fail_count = 0
        self._next_scan = 0.0
        self._scan_backoff = SCAN_BACKOFF_MIN
        self._temperature_offset = float(temperature_offset or 0.0)
        self._temperature_offsets = {}
        for key, value in (temperature_offsets or {}).items():
            try:
                self._temperature_offsets[int(key)] = float(value)
            except (TypeError, ValueError):
                _LOGGER.warning('GA014: invalid temperature offset %r: %r', key, value)

        # Try the configured address first (explicit user intent), then the
        # address that last worked, and finally scan the subnet.
        for seed in self._seed_hosts():
            self._host = seed
            if self.get_status():
                break
            if not self._names:
                self.get_name()
        if not self._status:
            self._discover()

        self._run = False
        self._lock = threading.Lock()

    @property
    def available(self):
        """Return True when the gateway answered recently."""
        return (time.time() - self._last_success) < 120

    # ------------------------------------------------------------------ hosts
    def _seed_hosts(self):
        """Return candidate addresses to try at startup, best first."""
        seeds = []
        for host in (self._host, self._persisted_host):
            host = (host or '').strip()
            if host and host not in seeds:
                seeds.append(host)
        return seeds

    def _store_path(self):
        try:
            return self._hass.config.path(_STORE_NAME)
        except AttributeError:
            return None

    def _read_store(self):
        path = self._store_path()
        if not path:
            return None
        try:
            with open(path, encoding='utf-8') as handle:
                value = handle.read().strip()
            return value or None
        except OSError:
            return None

    def _write_store(self, host):
        path = self._store_path()
        if not path:
            return
        try:
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(host + '\n')
            self._persisted_host = host
        except OSError as err:
            _LOGGER.debug('GA014: cannot persist host: %s', err)

    # --------------------------------------------------------------- discovery
    @staticmethod
    def _parse_subnets(subnet):
        nets = []
        for part in str(subnet or '').replace(',', ' ').split():
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                _LOGGER.error('GA014: invalid subnet %s', part)
        return nets

    def _candidate_subnets(self):
        nets = list(self._subnets)
        for host in (self._host, self._last_good_host):
            try:
                addr = ipaddress.ip_address((host or '').strip())
            except ValueError:
                continue
            if addr.version == 4:
                nets.append(ipaddress.ip_network('%s/24' % addr, strict=False))
        result = []
        for net in nets:
            if net.version == 4 and net not in result:
                result.append(net)
        return result

    def _probe(self, ip):
        """Return *ip* when it looks like the GA014 gateway."""
        try:
            response = requests.get('http://%s%s' % (ip, STATUS_PATH),
                                    timeout=SCAN_TIMEOUT)
            if response.status_code == 200 and _SIGNATURE in response.text:
                return ip
        except Exception:
            pass
        return None

    def _discover(self):
        """Scan the LAN for the gateway and switch to it when found."""
        now = time.time()
        if now < self._next_scan:
            return False
        self._next_scan = now + self._scan_backoff
        self._scan_backoff = min(self._scan_backoff * 2, SCAN_BACKOFF_MAX)

        targets = []
        nets = self._candidate_subnets()
        for net in nets:
            for addr in net.hosts():
                ip = str(addr)
                if ip != self._host:
                    targets.append(ip)
        if not targets:
            _LOGGER.warning(
                'GA014: gateway offline and no subnet is known to scan; '
                'set "subnet:" in configuration.yaml')
            return False

        _LOGGER.warning('GA014: %s unreachable, scanning %s',
                        self._host, ', '.join(str(net) for net in nets))
        found = None
        with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as executor:
            for ip in executor.map(self._probe, targets):
                if ip:
                    found = ip
                    break
        if not found:
            _LOGGER.warning('GA014: no gateway found on the scanned subnet')
            return False

        _LOGGER.warning('GA014: gateway moved from %s to %s', self._host, found)
        self._host = found
        self._last_good_host = found
        self._names = []
        self.get_name()
        self.get_status()
        return bool(self._status)

    # ------------------------------------------------------------- gateway I/O
    def _note_success(self):
        self._last_success = time.time()
        self._fail_count = 0
        self._scan_backoff = SCAN_BACKOFF_MIN
        self._next_scan = 0.0
        if self._host:
            self._last_good_host = self._host
            if self._persisted_host != self._host:
                self._write_store(self._host)

    def _note_failure(self, err):
        self._fail_count += 1
        # The keep-alive loop polls every second, so only log occasionally.
        if self._fail_count == 1 or self._fail_count % 60 == 0:
            _LOGGER.error('GA014:%s', str(err))

    def get_name(self):
        if not self._host:
            return False
        self._last_name_attempt = time.time()
        url = 'http://%s%s' % (self._host, NAME_PATH)
        try:
            response = requests.get(url, timeout=POLL_TIMEOUT)
            roomlist = response.json()['arg']['roomlist']
            self._names = json.loads(roomlist)['aclist']
        except Exception as err:
            self._note_failure(err)
            return False
        self._note_success()
        return True

    def get_status(self):
        if not self._host:
            return False
        url = 'http://%s%s' % (self._host, STATUS_PATH)
        try:
            response = requests.get(url, timeout=POLL_TIMEOUT)
            data = response.json()
        except Exception as err:
            self._note_failure(err)
            return False
        if not isinstance(data, dict):
            self._note_failure('unexpected status response: %s' % type(data).__name__)
            return False
        if not data.get('arg'):
            self._note_failure('empty status response')
            return False
        try:
            aclist = json.loads(data['arg'])['aclist']
        except (KeyError, TypeError, ValueError) as err:
            self._note_failure(err)
            return False

        # The room-name request can fail independently; retry it at most
        # once a minute so names do not stay empty forever.
        if not self._names and time.time() - self._last_name_attempt > 60:
            self.get_name()
        for ac in aclist:
            addr = int(ac['addr'])
            offset = self._temperature_offsets.get(addr, self._temperature_offset)
            if offset:
                try:
                    ac['room_temp'] = '%.1f' % (float(ac['room_temp']) + offset)
                except (KeyError, TypeError, ValueError):
                    pass
            name = ''
            if addr < len(self._names):
                name = (self._names[addr].get('name') or '').strip()
            if not name:
                name = (ac.get('name') or '').strip()
            if not name:
                name = ((self._status.get(addr) or {}).get('name') or '').strip()
            if not name:
                name = '内机%s' % addr
            ac['name'] = name
            self._status[addr] = ac
        self._note_success()
        return True

    def set_status(self, id, hvac, fan, temp, aux, swing):
        if not self._host:
            return False
        extflag = 0
        if aux:
            extflag = extflag + 2
        if swing > 0:
            extflag = extflag + 4
        url2 = 'http://%s/protocol.csp?fname=485&opt=setac&function=set&addr=%s&run_mode=%s&fan_speed=%s&cooling_temp=%s&heating_temp=%s&extflag=%s'
        try:
            requests.get(url2 % (self._host, id, hvac, fan, temp, temp, extflag),
                         timeout=SET_TIMEOUT)
        except Exception as err:
            _LOGGER.error('GA014:%s', str(err))
            return False
        return True

    def run(self):
        while self._run:
            try:
                if not self.get_status() and self._fail_count >= FAILURES_BEFORE_SCAN:
                    self._discover()
            except Exception:
                # A single malformed response must not kill the poller;
                # otherwise the entities stay unavailable until HA restarts.
                _LOGGER.exception('GA014: unexpected error in keep-alive loop')
            time.sleep(1)

    def start_keep_alive(self):
        with self._lock:
            self._run = True
            if not self.is_alive():
                threading.Thread.start(self)

    def stop_keep_alive(self):
        with self._lock:
            self._run = False
        if self.is_alive():
            self.join()
