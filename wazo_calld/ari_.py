# Copyright 2015-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import threading
import time
import urllib.parse

import ari
import ari.client
import swaggerpy.http_client
from requests.adapters import HTTPAdapter
from xivo.pubsub import Pubsub
from xivo.status import Status

from .exceptions import AsteriskARINotInitialized

logger = logging.getLogger(__name__)

DEFAULT_APPLICATION_NAME = 'callcontrol'
ALL_STASIS_EVENTS = [
    "ApplicationReplaced",
    "BridgeAttendedTransfer",
    "BridgeBlindTransfer",
    "BridgeCreated",
    "BridgeDestroyed",
    "BridgeMerged",
    "ChannelCallerId",
    "ChannelConnectedLine",
    "ChannelCreated",
    "ChannelDestroyed",
    "ChannelDialplan",
    "ChannelDtmfReceived",
    "ChannelEnteredBridge",
    "ChannelHangupRequest",
    "ChannelHold",
    "ChannelLeftBridge",
    "ChannelMohStart",
    "ChannelMohStop",
    "ChannelStateChange",
    "ChannelTalkingFinished",
    "ChannelTalkingStarted",
    "ChannelUnhold",
    "ChannelUserevent",
    "ChannelVarset",
    "ContactStatusChange",
    "DeviceStateChanged",
    "Dial",
    "EndpointStateChange",
    "PeerStatusChange",
    "PlaybackFinished",
    "PlaybackStarted",
    "RecordingFailed",
    "RecordingFinished",
    "RecordingStarted",
    "StasisEnd",
    "StasisStart",
    "TextMessageReceived",
]


def not_found(error):
    return error.response is not None and error.response.status_code == 404


def service_unavailable(error):
    return error.response is not None and error.response.status_code == 503


def asterisk_is_loading(error):
    return not_found(error) or service_unavailable(error)


class CachingRepository:
    cached_variables = {
        'CALLERID(number)',
        'CHANNEL(channeltype)',
        'CHANNEL(language)',
        'CHANNEL(linkedid)',
        'CHANNEL(pjsip,call-id)',
        'CONNECTEDLINE(all)',
        'WAZO_CHANNEL_DIRECTION',
        'WAZO_DEREFERENCED_USERUUID',
        'WAZO_ENTRY_EXTEN',
        'WAZO_LINE_ID',
        'WAZO_RECORDING_START_SOUND',
        'WAZO_RECORDING_STOP_SOUND',
        'WAZO_SIP_CALL_ID',
        'WAZO_SWITCHBOARD_FALLBACK_NOANSWER_ACTION',
        'WAZO_SWITCHBOARD_TIMEOUT',
        'WAZO_TENANT_UUID',
        'WAZO_USER_OUTGOING_CALL',
        'XIVO_ORIGINAL_CALLER_ID',
        'WAZO_USERUUID',
    }
    CHANNEL_CACHE_EXPIRATION = 60 * 60

    def __init__(self, repository):
        self._repository = repository
        self._variable_cache: dict[str, dict[str, dict]] = {}
        self._variable_cache_lock = threading.Lock()
        self._fetch_locks: dict[tuple[str, str], threading.Lock] = {}
        self._last_cache_cleanup = time.time()

    def getChannelVar(self, channelId, variable, no_cache=False):
        fn = getattr(self._repository, 'getChannelVar')
        if no_cache or variable not in self.cached_variables:
            return fn(channelId=channelId, variable=variable)
        else:
            return self._get_or_fetch_cached_variable(fn, channelId, variable)

    def __getattr__(self, *args, **kwargs):
        return self._repository.__getattr__(*args, **kwargs)

    def on_hang_up(self, channel, event):
        self._remove_cached_channel(channel.id)
        self._remove_old_calls_from_cache()

    def _remove_old_calls_from_cache(self):
        # To avoid leaking channel variables if an event ever gets missed
        # we are going to clean the cache every once in a while
        now = time.time()
        threshold = now - self.CHANNEL_CACHE_EXPIRATION
        if self._last_cache_cleanup > threshold:
            return

        with self._variable_cache_lock:
            call_ids = set(self._variable_cache)
        to_remove = {call_id for call_id in call_ids if float(call_id) < threshold}

        logger.debug('Removing %s calls from the cache', len(to_remove))
        for call_id in to_remove:
            self._remove_cached_channel(call_id)

        self._last_cache_cleanup = now

    def _remove_cached_channel(self, channel_id):
        logger.debug('removing channel %s variable cache', channel_id)
        with self._variable_cache_lock:
            self._variable_cache.pop(channel_id, None)
            # in-flight reads of this channel must not cache their result
            for key in [key for key in self._fetch_locks if key[0] == channel_id]:
                del self._fetch_locks[key]

    def _get_or_fetch_cached_variable(self, fn, channel_id, variable):
        value = self._get_cached_variable(channel_id, variable)
        if value is not None:
            logger.debug('channel variable cache hit on %s %s', channel_id, variable)
            return value

        key = (channel_id, variable)
        with self._variable_cache_lock:
            lock = self._fetch_locks.setdefault(key, threading.Lock())

        with lock:
            value = self._get_cached_variable(channel_id, variable)
            if value is not None:
                logger.debug(
                    'channel variable cache hit on %s %s', channel_id, variable
                )
                return value
            logger.debug('channel variable cache miss on %s %s', channel_id, variable)
            try:
                value = fn(channelId=channel_id, variable=variable)
            except Exception:
                self._release_fetch_lock(key, lock)
                raise
            with self._variable_cache_lock:
                if self._fetch_locks.get(key) is lock:
                    self._variable_cache.setdefault(channel_id, {})[variable] = value
                    del self._fetch_locks[key]
            return value

    def _release_fetch_lock(self, key, lock):
        with self._variable_cache_lock:
            if self._fetch_locks.get(key) is lock:
                del self._fetch_locks[key]

    def _get_cached_variable(self, channel_id, variable):
        channel_cache = self._variable_cache.get(channel_id) or {}
        return channel_cache.get(variable, None)


def _build_ari_http_client(
    base_url: str, username: str, password: str, pool_size: int
) -> swaggerpy.http_client.SynchronousHttpClient:
    split = urllib.parse.urlsplit(base_url)
    http_client = swaggerpy.http_client.SynchronousHttpClient()
    http_client.set_basic_auth(split.hostname, username, password)
    # All ARI REST calls share this one session; size its connection pool so a
    # burst of concurrent calls does not exceed pool_maxsize and get discarded
    # (urllib3 "Connection pool is full, discarding connection: ari").
    adapter = HTTPAdapter(pool_maxsize=pool_size)
    http_client.session.mount('http://', adapter)
    http_client.session.mount('https://', adapter)
    return http_client


class ARIClientProxy(ari.client.Client):
    def __init__(self, base_url, username, password, pool_size):
        self._base_url = base_url
        self._username = username
        self._password = password
        self._pool_size = pool_size
        self._initialized = False
        self._registered_app = set()

    def init(self):
        if not self._initialized:
            logger.info(
                'Initializing ARI client with connection pool size %s',
                self._pool_size,
            )
            http_client = _build_ari_http_client(
                self._base_url, self._username, self._password, self._pool_size
            )
            super().__init__(self._base_url, http_client)
            self._initialized = True

        channel_repository = self.repositories['channels']
        self.repositories['channels'] = CachingRepository(channel_repository)
        self.on_channel_event(
            'ChannelDestroyed', self.repositories['channels'].on_hang_up
        )

        return self._initialized

    def close(self):
        if not self._initialized:
            return

        return super().close()

    def __getattr__(self, *args, **kwargs):
        if not self._initialized:
            raise AsteriskARINotInitialized()

        return super().__getattr__(*args, **kwargs)

    def on_application_registered(self, application_name, fn, *args, **kwargs):
        super().on_application_registered(application_name, fn, *args, **kwargs)
        if application_name in self._registered_app:
            # The app is already registered, execute the callback now
            try:
                fn(*args, **kwargs)
            except Exception as e:
                self.exception_handler(e)

    def execute_app_registered_callbacks(self, apps):
        for app in apps:
            self._registered_app.add(app)
        return self._execute_app_registered_callbacks(','.join(apps))

    def execute_app_deregistered_callbacks(self, apps):
        for app in apps:
            self._registered_app.discard(app)
        return self._execute_app_deregistered_callbacks(','.join(apps))


class CoreARI:
    def __init__(self, config, bus_consumer):
        self._apps = []
        self.config = config
        self._is_running = False
        self._should_delay_reconnect = True
        self._should_stop = False
        self._pubsub = Pubsub()
        self._bus_consumer = bus_consumer
        self.client = ARIClientProxy(**config['connection'])
        self._initialization_thread = threading.Thread(target=self.run)

    def init_client(self):
        self._subscribe_to_bus_events()
        self._initialization_thread.start()
        return True

    def _subscribe_to_bus_events(self):
        for event_name in ALL_STASIS_EVENTS:
            self._bus_consumer.subscribe(
                event_name,
                self._log_incoming_stasis_event,
                headers={'category': 'stasis'},
            )
            self._bus_consumer.subscribe(
                event_name,
                self.client.on_stasis_event,
                headers={'category': 'stasis'},
            )
        self._bus_consumer.subscribe('FullyBooted', self.reregister_applications)

    def _log_incoming_stasis_event(self, event):
        logger.debug('Received Stasis event: %s', event)

    def client_initialized_subscribe(self, callback):
        self._pubsub.subscribe('client_initialized', callback)

    def run(self):
        while not self._should_stop:
            try:
                initialized = self.client.init()
            except Exception:
                initialized = False

            if initialized:
                self._pubsub.publish('client_initialized', message=None)
                break

            connection_delay = self.config['startup_connection_delay']
            logger.warning(
                'ARI not initialized, retrying in %s seconds...', connection_delay
            )
            time.sleep(connection_delay)
        self._should_delay_reconnect = False

    def reregister_applications(self, _event):
        logger.info('Asterisk started, registering all stasis applications')
        self.client.execute_app_deregistered_callbacks(self._apps)
        for app in self._apps:
            self.client.amqp.stasisSubscribe(applicationName=app)
        self.client.execute_app_registered_callbacks(self._apps)

    def register_application(self, app):
        if app in self._apps:
            return

        self._apps.append(app)
        self.client.amqp.stasisSubscribe(applicationName=app)
        self.client.execute_app_registered_callbacks([app])

    def deregister_application(self, app):
        if app in self._apps:
            self._apps.remove(app)
            self.client.execute_app_deregistered_callbacks([app])
            self.client.amqp.stasisUnsubscribe(applicationName=app)

    def provide_status(self, status):
        expected_apps = ['adhoc_conference', 'callcontrol', 'dial_mobile']
        ok = self.client._initialized and set(expected_apps).issubset(set(self._apps))
        status['ari']['status'] = Status.ok if ok else Status.fail

    def stop(self):
        self._should_stop = True
        self._initialization_thread.join()
