"""
Client Panasonic Bluray Device

:copyright: (c) 2026 by Albaintor inc
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

# coding: utf-8
import asyncio
import logging
from asyncio import CancelledError, Lock
from datetime import timedelta
from enum import StrEnum
from functools import wraps
from typing import Any, Awaitable, Callable, Concatenate, Coroutine, ParamSpec, TypeVar

import aiohttp
import ucapi.media_player
from aiohttp import ClientError, ClientSession
from pyee.asyncio import AsyncIOEventEmitter
from ucapi.media_player import Attributes

from config import DeviceInstance
from const import KEYS, USER_AGENT, PlayerVariant, States

_LOGGER = logging.getLogger(__name__)


class Events(StrEnum):
    """Internal driver events."""

    CONNECTED = "CONNECTED"
    ERROR = "ERROR"
    UPDATE = "UPDATE"
    IP_ADDRESS_CHANGED = "IP_ADDRESS_CHANGED"
    DISCONNECTED = "DISCONNECTED"


_PanasonicDeviceT = TypeVar("_PanasonicDeviceT", bound="PanasonicBlurayDevice")
_P = ParamSpec("_P")

CONNECTION_RETRIES = 10
DEFAULT_MEDIA_DURATION = 18000
COMMAND_QUEUE_SIZE = 100
COMMAND_REFRESH_DELAY = 0.75
POWER_TRANSITION_SECONDS = 15
POWER_POLL_INTERVAL = 1.0

# Some players report this same pair both in standby and at the home screen.
IDLE_PST = ["0", "0", "0", "00000000", "", "0"]
IDLE_STATUS = ["0"] * 9 + ["00000000"]
POLL_STATES = {
    "assumed_on": States.ON,
    "error": States.UNAVAILABLE,
    "off": States.OFF,
    "standby": States.OFF,
    "paused": States.PAUSED,
    "stopped": States.STOPPED,
    "playing": States.PLAYING,
}
REVIEW_STATES = {
    "00": "stopped",
    "01": "stopped",  # Tray open
    "02": "playing",
    "05": "playing",
    "06": "playing",
    "07": "standby",
    "08": "playing",
    "09": "paused",
    "86": "playing",
}


def has_error(response: Any) -> bool:
    """Returns true if response has an error."""
    if response and isinstance(response, list) and len(response) > 0 and response[0] == "error":
        return True
    return False


def cmd_wrapper(
    func: Callable[Concatenate[_PanasonicDeviceT, _P], Awaitable[ucapi.StatusCodes | list]],
) -> Callable[Concatenate[_PanasonicDeviceT, _P], Coroutine[Any, Any, ucapi.StatusCodes | list]]:
    """Catch command exceptions."""

    @wraps(func)
    async def wrapper(obj: _PanasonicDeviceT, *args: _P.args, **kwargs: _P.kwargs) -> ucapi.StatusCodes:
        """Wrap all command methods."""
        try:
            res = await func(obj, *args, **kwargs)
            await obj.start_polling()
            if has_error(res):
                return ucapi.StatusCodes.BAD_REQUEST
            return ucapi.StatusCodes.OK
        except ClientError as exc:
            # If device is off, we expect calls to fail.
            if obj.state == States.OFF:
                log_function = _LOGGER.debug
            else:
                log_function = _LOGGER.error
            log_function(
                "Error calling %s on entity %s: %r trying to reconnect and send the command next",
                func.__name__,
                obj.id,
                exc,
            )
            # Device not connected, launch a connect task but
            # don't wait more than 5 seconds, then process the command if connected
            # else returns error
            # pylint: disable=W0212
            connect_task = obj._event_loop.create_task(obj.connect())
            await asyncio.sleep(0)
            try:
                async with asyncio.timeout(5):
                    await connect_task
            except asyncio.TimeoutError:
                log_function("Timeout for reconnect, command won't be sent")
            else:
                try:
                    await func(obj, *args, **kwargs)
                    return ucapi.StatusCodes.OK
                except ClientError as exc2:
                    log_function(
                        "Error calling %s on entity %s: %r trying to reconnect",
                        func.__name__,
                        obj.id,
                        exc2,
                    )
            return ucapi.StatusCodes.BAD_REQUEST
        except Exception as ex:  # pylint: disable=W0718
            _LOGGER.error("Unknown error %s : %s", func.__name__, ex)
            return ucapi.StatusCodes.BAD_REQUEST

    return wrapper


class PanasonicBlurayDevice:
    """Panasonic Client"""

    def __init__(self, device_config: DeviceInstance, timeout=3, refresh_frequency=60):

        self._id = device_config.id
        self._name = device_config.name
        self._hostname = device_config.address
        self._device_config = device_config
        self._timeout = timeout
        self.refresh_frequency = timedelta(seconds=refresh_frequency)
        self._state = States.UNKNOWN
        self._power_target: States | None = None
        self._power_deadline = 0.0
        self._acknowledged_on = False
        self._power_matches = 0
        self._event_loop = asyncio.get_event_loop() or asyncio.get_running_loop()
        self.events = AsyncIOEventEmitter(self._event_loop)
        self._session: ClientSession | None = None
        self._variant = PlayerVariant.AUTO
        self._media_position = 0
        self._media_duration = 0
        self._update_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._command_worker_task: asyncio.Task | None = None
        self._command_queue: asyncio.Queue[tuple[str, asyncio.Future | None]] = asyncio.Queue(
            maxsize=COMMAND_QUEUE_SIZE
        )
        self._command_active = False
        self._pending_update_position = False
        self._update_lock = Lock()
        self._io_lock = Lock()
        self._reconnect_retry = 0
        self._media_position_reset = True

    @property
    def _commands_pending(self) -> bool:
        """Return whether a user command is queued or currently being sent."""
        return self._command_active or not self._command_queue.empty()

    @property
    def _refresh_pending(self) -> bool:
        """Return whether a debounced refresh is pending."""
        return self._refresh_task is not None and not self._refresh_task.done()

    async def connect(self):
        """Connect."""
        if self._session:
            await self._session.close()
            self._session = None
        session_timeout = aiohttp.ClientTimeout(total=None, sock_connect=self._timeout, sock_read=self._timeout)
        self._session = aiohttp.ClientSession(
            headers={"User-Agent": USER_AGENT},
            timeout=session_timeout,
            raise_for_status=True,
        )
        self.events.emit(Events.CONNECTED, self.id)
        await self.start_polling()

    async def disconnect(self):
        """Disconnect."""
        tasks = []
        for task in (self._update_task, self._refresh_task, self._command_worker_task):
            if task and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._update_task = None
        self._refresh_task = None
        self._command_worker_task = None

        if self._session:
            await self._session.close()
            self._session = None

    async def start_polling(self):
        """Start polling task."""
        if self._update_task is not None:
            return
        _LOGGER.debug("Start polling task for device %s", self.id)
        self._update_task = self._event_loop.create_task(self._background_update_task())

    async def stop_polling(self):
        """Stop polling task."""
        if self._update_task:
            try:
                self._update_task.cancel()
            except CancelledError:
                pass
            self._update_task = None

    async def _background_update_task(self):
        self._reconnect_retry = 0
        while True:
            if not self._device_config.always_on:
                if self.state == States.OFF:
                    self._reconnect_retry += 1
                    if self._reconnect_retry > CONNECTION_RETRIES:
                        _LOGGER.debug("Stopping update task as the device %s is off", self.id)
                        break
                    _LOGGER.debug("Device %s is off, retry %s", self.id, self._reconnect_retry)
                elif self._reconnect_retry > 0:
                    self._reconnect_retry = 0
                    _LOGGER.debug("Device %s is on again", self.id)

            # Commands always have priority over status polling. A command also
            # schedules its own debounced refresh once the user stops pressing keys.
            if not self._commands_pending and not self._refresh_pending:
                await self.update()
            await asyncio.sleep(self._device_config.refresh_interval)

        self._update_task = None

    async def update(self, update_position=False):
        """Update data from device."""
        if self._commands_pending or self._update_lock.locked():
            return

        async with self._update_lock:
            # Serialize device I/O, but re-check the command queue after waiting
            # for the lock so a newly queued key can skip this lower-priority poll.
            async with self._io_lock:
                if self._commands_pending:
                    return
                if self._session is None:
                    await self.connect()
                update_data = {}
                status = await self.get_play_status()

            current_state = POLL_STATES.get(status[0], States.UNKNOWN)
            if status[0] == "assumed_on":
                # Stop fast polling without counting an estimate as a confirmation.
                self._power_target = None

            _LOGGER.debug("[%s] Panasonic poll: %s", self.id, status)
            if self._awaiting_power_change(current_state):
                return

            if current_state == States.OFF:
                self._acknowledged_on = False

            # Update our current media position + length
            if status[1] >= 0:
                media_position = status[1]
            else:
                media_position = 0

            if status[2] >= 0:
                media_duration = status[2]
            else:
                media_duration = 0
            if media_duration == 0:
                media_duration = DEFAULT_MEDIA_DURATION

            if current_state != self.state:
                self._state = current_state
                # Each UC entity maps the native state independently.
                update_data[Attributes.STATE] = current_state

            # New media
            if media_position != self.media_position and media_position == 0:
                self._media_position_reset = True

            if media_position != self.media_position or update_position or self._media_position_reset:
                self._media_position = media_position
                update_data[Attributes.MEDIA_POSITION] = self.media_position

            if media_duration != self.media_duration or update_position or self._media_position_reset:
                self._media_duration = media_duration
                update_data[Attributes.MEDIA_DURATION] = self.media_duration

            if self._media_position_reset:
                self._media_position_reset = False

            if update_data:
                self.events.emit(Events.UPDATE, self.id, update_data)

    async def send_cmd(self, url, data, fast_response=False):
        """Send command to the device."""
        try:
            if self._session is None:
                await self.connect()

            async with self._session.post(url, data=data) as response:
                # Some Panasonic players acknowledge remote-control commands in
                # the response headers. In that case there is no need to wait for
                # and parse the response body.
                if fast_response:
                    result_header = response.headers.get("X-MEI-RESULT")
                    if result_header is not None:
                        if result_header.strip().upper() == "OK":
                            return ["ok", []]
                        return ["error", None]

                result = (await response.read()).split(b"\r\n")
        except (ClientError, asyncio.TimeoutError) as exc:
            _LOGGER.debug("[%s] %s failed: %r", self.id, data.split(b".")[0], exc)
            # If we can't reach the device, assume it's off.
            return ["off", None]

        # First line is '00, "", 1' on success.
        # Error response starts with FE, then some binary data.
        if not result or result[0].split(b",")[0] != b"00":
            return ["error", None]

        payload = []
        if len(result) > 1 and result[1]:
            payload = result[1].decode().split(",")
        return ["ok", payload]

    async def _send_key_now(self, key):
        """Send a keypress to the device immediately."""
        # Sanity check it's a valid key.
        if key not in KEYS:
            _LOGGER.info("Key not known, let it go anyway %s", key)

        # Check the player supports it.
        if self._variant == PlayerVariant.UB:
            return ["error", None]

        url = f"http://{self._hostname}/WAN/dvdr/dvdr_ctrl.cgi"
        data = f"cCMD_RC_{key}.x=100&cCMD_RC_{key}.y=100".encode()

        async with self._io_lock:
            resp = await self.send_cmd(url, data, fast_response=True)

        # If we're auto-detecting player type then assume we're a newer UB
        # variant if we got an error, and an older BD if it worked. Do not
        # decide the variant when the device is simply unreachable/off.
        if self._variant == PlayerVariant.AUTO:
            if resp[0] == "error":
                self._variant = PlayerVariant.UB
                return ["error", None]
            if resp[0] == "ok":
                self._variant = PlayerVariant.BD
        return resp

    def _power_result(self, key, result):
        """Publish acknowledged power commands before the next status poll."""
        _LOGGER.debug("[%s] %s acknowledgement: %s", self.id, key, result[0])
        if result[0] != "ok":
            return ["error", None]
        self._reconnect_retry = 0
        if key == "POWER" and self.state in (States.UNKNOWN, States.UNAVAILABLE):
            return result
        target = States.OFF if key == "POWEROFF" or (key == "POWER" and self.is_on) else States.ON
        self._acknowledged_on = target == States.ON
        if target == States.ON and self.is_on and self._power_target is None:
            return result
        self._power_matches = 0
        self._power_target = target
        _LOGGER.debug("[%s] %s: expecting %s", self.id, key, target.name)
        self._power_deadline = self._event_loop.time() + POWER_TRANSITION_SECONDS
        self._set_optimistic_state(target)
        return result

    def _awaiting_power_change(self, observed: States) -> bool:
        """Ignore stale status during startup/shutdown, bounded by a monotonic deadline."""
        if self._power_target is None:
            return False
        powered = observed in (States.ON, States.STOPPED, States.PLAYING, States.PAUSED)
        confirmed = powered if self._power_target == States.ON else observed == States.OFF
        # After OFF -> ON the first ON can still belong to the previous cycle.
        # Publish matching playback immediately, but keep guarding against a late standby.
        self._power_matches = self._power_matches + 1 if confirmed else 0
        if self._power_matches < 2 and self._event_loop.time() < self._power_deadline:
            _LOGGER.debug("[%s] Waiting for %s, observed %s", self.id, self._power_target.name, observed.name)
            return not confirmed
        if not confirmed:
            _LOGGER.warning("[%s] Power %s unconfirmed, observed %s", self.id, self._power_target.name, observed.name)
        self._power_target = None
        return False

    def _ensure_command_worker(self):
        """Start the FIFO command worker if needed."""
        if self._command_worker_task is None or self._command_worker_task.done():
            self._command_worker_task = self._event_loop.create_task(self._command_worker())

    async def _command_worker(self):
        """Send queued commands to the player sequentially."""
        while True:
            key, result_future = await self._command_queue.get()
            self._command_active = True
            try:
                result = await self._send_key_now(key)
                if key in ("POWER", "POWERON", "POWEROFF"):
                    result = self._power_result(key, result)
                if result[0] != "ok":
                    log_function = _LOGGER.debug if result[0] == "off" else _LOGGER.warning
                    log_function("Panasonic command %s returned %s", key, result[0])
                if result_future is not None and not result_future.done():
                    result_future.set_result(result)
            except asyncio.CancelledError:
                if result_future is not None and not result_future.done():
                    result_future.cancel()
                raise
            except Exception as ex:  # pylint: disable=W0718
                _LOGGER.error("Error sending queued Panasonic command %s: %s", key, ex)
                if result_future is not None and not result_future.done():
                    result_future.set_exception(ex)
            finally:
                self._command_active = False
                self._command_queue.task_done()
                if self._command_queue.empty():
                    self._schedule_refresh()

    async def _queue_key(self, key, *, wait_for_result=False, update_position=False):
        """Queue a keypress, optionally waiting for the player acknowledgement."""
        if self._variant == PlayerVariant.UB:
            return ["error", None]

        result_future = self._event_loop.create_future() if wait_for_result else None
        try:
            self._command_queue.put_nowait((key, result_future))
        except asyncio.QueueFull:
            _LOGGER.warning("Panasonic command queue is full, dropping %s", key)
            return ["error", None]

        self._ensure_command_worker()
        self._schedule_refresh(update_position=update_position)

        if result_future is not None:
            return await result_future
        return ["ok", None]

    def _schedule_refresh(self, update_position=False):
        """Debounce status refreshes until command activity has stopped."""
        self._pending_update_position = self._pending_update_position or update_position
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = self._event_loop.create_task(self._delayed_refresh())

    async def _delayed_refresh(self):
        """Refresh player state after the command queue has been idle briefly."""
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(COMMAND_REFRESH_DELAY)
            while self._commands_pending:
                await asyncio.sleep(0.05)
            update_position = self._pending_update_position
            self._pending_update_position = False
            await self.update(update_position=update_position)
            # A newer command cancels this refresh and starts its own confirmation cycle.
            while self._power_target is not None:
                await asyncio.sleep(POWER_POLL_INTERVAL)
                await self.update()
        except asyncio.CancelledError:
            return
        finally:
            if self._refresh_task is current_task:
                self._refresh_task = None

    def _set_optimistic_state(self, state: States):
        """Immediately expose a predictable command state to the UI."""
        if self._state == state:
            return
        self._state = state
        self.events.emit(
            Events.UPDATE,
            self.id,
            {Attributes.STATE: state},
        )

    async def get_status(self):
        """Retrieve the status of the device."""
        # Check the player supports it, return a dummy response if not
        if self._variant == PlayerVariant.UB:
            return ["1", "0", "0", "00000000", "0"]

        url = f"http://{self._hostname}/WAN/dvdr/dvdr_ctrl.cgi"
        data = b"cCMD_GET_STATUS.x=100&cCMD_GET_STATUS.y=100"

        resp = await self.send_cmd(url, data)
        if resp[0] == "error":
            # If we got an error and we're auto-detecting player type assume
            # it's a more modern UB
            if self._variant == PlayerVariant.AUTO:
                self._variant = PlayerVariant.UB
                return ["1", "0", "0", "00000000", "0"]
            return ["error"]

        if resp[0] == "off":
            return ["off"]

        # If we get here and we're still auto-detecting player type we can
        # assume an older BD variant.
        if self._variant == PlayerVariant.AUTO:
            self._variant = PlayerVariant.BD

        # Response is of the form:
        #  2,0,0,248,0,1,8,2,0,00000000
        #
        # 0: 0 == standby, playing or paused / 2 == stopped or menu
        # 3: Playing time
        # 4: Total time

        return resp[1]

    async def _resolve_idle_power(self, url: str) -> str:
        """Resolve identical idle and standby reports using Panasonic REVIEW."""
        result, fields = await self.send_cmd(url, b"cCMD_REVIEW.x=100&cCMD_REVIEW.y=100")
        # Field 5 in the comma-split full response; send_cmd strips the
        # first line (two commas), leaving field 3 in the payload.
        code = fields[3].strip() if result == "ok" and fields and len(fields) >= 4 else None
        state = REVIEW_STATES.get(code)
        _LOGGER.debug("[%s] REVIEW result=%s code=%s state=%s", self.id, result, code, state)
        if state is not None:
            return state
        # Only the exact ambiguous pair reaches here. A power command is
        # evidence of intent, not proof that the hardware changed state.
        if self._acknowledged_on:
            _LOGGER.debug("[%s] Ambiguous idle status, assuming ON from acknowledged command", self.id)
            return "assumed_on"
        return "standby"

    async def get_play_status(self):
        """Retrieve the status of the device."""
        url = f"http://{self._hostname}/WAN/dvdr/dvdr_ctrl.cgi"
        data = b"cCMD_PST.x=100&cCMD_PST.y=100"

        resp = await self.send_cmd(url, data)
        # PST can time out while the independent power query still works.
        # Never infer power from the synthetic status used for unsupported UB commands.
        if resp[0] != "ok" and self._variant != PlayerVariant.BD:
            return [resp[0], 0, 0]
        status = await self.get_status()
        _LOGGER.debug("[%s] PST=%s GET_STATUS=%s", self.id, resp, status)
        play_status = resp[1] or []
        if play_status == IDLE_PST and status == IDLE_STATUS:
            return [await self._resolve_idle_power(url), 0, 0]
        return self._parse_play_status(resp[0], play_status, status)

    def _parse_play_status(self, result, play_status, status):
        """Decode ordinary PST and GET_STATUS replies."""
        if len(play_status) < 2:
            if self._variant != PlayerVariant.UB and status and status[0] == "2":
                return ["stopped", 0, 0]
            return ["off" if result == "off" else "error", 0, 0]
        if len(status) < 5 and play_status[0] not in ("1", "2"):
            return ["off" if status == ["off"] else "error", 0, 0]

        # State response is of the form
        #  ['0', '0', '0', '00000000']
        #   0: State (0 == stopped / 1 == playing / 2 == paused)
        #   1: Playing time (-2 for no disc?)
        # 2/3: Unknown

        if play_status[0] == "0":
            # Stopped is reported when in standby mode as well, so we have
            # to use the additional status query to work out which state we are
            # in.
            if status[0] == "0":
                state = "standby"
            else:
                state = "stopped"
        elif play_status[0] == "1":
            state = "playing"
        elif play_status[0] == "2":
            state = "paused"
        else:
            state = "unknown"

        try:
            return [state, int(play_status[1]), int(status[4]) if len(status) >= 5 else 0]
        except ValueError:
            _LOGGER.warning("[%s] Invalid Panasonic position or duration", self.id)
            return [state, 0, 0]

    @property
    def id(self):
        """Device identifier."""
        return self._id

    @property
    def state(self) -> States:
        """Device state."""
        return self._state

    @property
    def name(self):
        """Device name."""
        return self._name

    @property
    def media_duration(self):
        """Media duration."""
        return self._media_duration

    @property
    def media_position(self):
        """Media position."""
        return self._media_position

    @property
    def is_on(self):
        """True if device is on."""
        return self.state in [States.PAUSED, States.STOPPED, States.PLAYING, States.ON]

    @cmd_wrapper
    async def send_key(self, key):
        """Queue a key and acknowledge it immediately to keep the remote responsive."""
        return await self._queue_key(key)

    @cmd_wrapper
    async def toggle(self):
        """Toggle the device."""
        return await self._queue_key("POWER", wait_for_result=True)

    @cmd_wrapper
    async def turn_on(self):
        """Turn on the device."""
        return await self._queue_key("POWERON", wait_for_result=True)

    @cmd_wrapper
    async def turn_off(self):
        """Turn off the device."""
        return await self._queue_key("POWEROFF", wait_for_result=True)

    @cmd_wrapper
    async def channel_up(self):
        """Jump to next chapter."""
        return await self._queue_key("SKIPFWD", update_position=True)

    @cmd_wrapper
    async def channel_down(self):
        """Jump to previous chapter."""
        return await self._queue_key("SKIPREV", update_position=True)

    @cmd_wrapper
    async def play_pause(self):
        """Play/pause the device."""
        if self.state == States.PLAYING:
            new_state = States.PAUSED
            key = "PAUSE"
        else:
            new_state = States.PLAYING
            key = "PLAYBACK"
        res = await self._queue_key(key, update_position=True)
        if not has_error(res):
            self._set_optimistic_state(new_state)
        return res

    @cmd_wrapper
    async def play(self):
        """Play the device."""
        res = await self._queue_key("PLAYBACK", update_position=True)
        if not has_error(res):
            self._set_optimistic_state(States.PLAYING)
        return res

    @cmd_wrapper
    async def pause(self):
        """Pause the device."""
        res = await self._queue_key("PAUSE", update_position=True)
        if not has_error(res):
            self._set_optimistic_state(States.PAUSED)
        return res

    @cmd_wrapper
    async def stop(self):
        """Stop the device."""
        res = await self._queue_key("STOP", update_position=True)
        if not has_error(res):
            self._set_optimistic_state(States.STOPPED)
        return res

    @cmd_wrapper
    async def eject(self):
        """Eject the disc."""
        res = await self._queue_key("OP_CL", update_position=True)
        if not has_error(res):
            self._set_optimistic_state(States.STOPPED)
        return res

    @cmd_wrapper
    async def fast_forward(self):
        """Fast forward the device."""
        return await self._queue_key("CUE", update_position=True)

    @cmd_wrapper
    async def rewind(self):
        """Rewind the device."""
        return await self._queue_key("REV", update_position=True)
