"""Power state propagation from Panasonic polling to UC entities."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import ucapi
from ucapi.media_player import States as MediaState
from ucapi.remote import States as RemoteState

import driver
from client import Events, PanasonicBlurayDevice
from config import DeviceInstance
from const import States
from media_player import PanasonicMediaPlayer
from remote import PanasonicRemote


class PowerStateTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = DeviceInstance("player", "Panasonic", "localhost")
        self.device = PanasonicBlurayDevice(config)
        self.device._session = Mock()
        self.device.get_play_status = AsyncMock()
        self.updates = []
        self.device.events.on(Events.UPDATE, lambda _, update: self.updates.append(update))
        self.remote = PanasonicRemote(config, self.device)
        self.media = PanasonicMediaPlayer(config, self.device)
        api = ucapi.IntegrationAPI(self.device._event_loop)
        self.enterContext(patch.object(driver, "api", api))
        self.enterContext(patch.dict(driver._configured_devices, {"player": self.device}))
        self.entities = api.configured_entities
        self.entities.add(self.remote)

    async def poll(self, status):
        self.device.get_play_status.return_value = [status, 0, 0]
        await self.device.update()
        await driver.on_avr_update("player", self.updates.pop())

    async def test_remote_only(self):
        for status, expected in [
            ("standby", RemoteState.OFF),
            ("stopped", RemoteState.ON),
            ("playing", RemoteState.ON),
            ("paused", RemoteState.ON),
            ("off", RemoteState.OFF),
            ("error", RemoteState.UNAVAILABLE),
            ("unknown", RemoteState.UNKNOWN),
        ]:
            await self.poll(status)
            self.assertEqual(self.remote.attributes["state"], expected, status)

    async def test_both_entities(self):
        self.entities.add(self.media)
        await self.poll("standby")
        await self.poll("stopped")
        self.assertEqual(self.remote.attributes["state"], RemoteState.ON)
        self.assertEqual(self.media.attributes["state"], MediaState.ON)
        self.device._set_optimistic_state(States.PLAYING)
        await driver.on_avr_update("player", self.updates.pop())
        self.assertEqual(self.media.attributes["state"], MediaState.PLAYING)
        await self.poll("paused")
        self.assertEqual(self.media.attributes["state"], MediaState.PAUSED)
        self.assertEqual(self.remote.attributes["state"], RemoteState.ON)
        await driver.on_avr_update("player", None)
        self.assertEqual(self.media.attributes["state"], MediaState.PAUSED)
        await self.poll("standby")
        self.assertEqual(self.remote.attributes["state"], RemoteState.OFF)
        self.assertEqual(self.media.attributes["state"], MediaState.OFF)

    async def prepare_power(self):
        self.entities.add(self.media)
        await self.poll("standby")
        self.device._session.close = AsyncMock()
        self.device.start_polling = AsyncMock()
        self.device.send_cmd = AsyncMock(return_value=["ok", []])
        self.addAsyncCleanup(self.device.disconnect)

    async def command(self, name, expected):
        self.assertEqual(await self.media.command(name, None, websocket=None), ucapi.StatusCodes.OK)
        await driver.on_avr_update("player", self.updates.pop())
        self.assertEqual(self.media.attributes["state"], expected)

    async def test_on_and_two_toggles_with_stale_polls(self):
        await self.prepare_power()
        await self.command("on", MediaState.ON)
        self.device.get_play_status.return_value = ["standby", 0, 0]
        await self.device.update()
        self.assertEqual(self.device.state, States.ON)
        await self.poll("stopped")
        await self.command("toggle", MediaState.OFF)
        await self.device.update()
        self.assertEqual(self.device.state, States.OFF)
        await self.command("toggle", MediaState.ON)
        await self.poll("playing")
        self.assertEqual(self.media.attributes["state"], MediaState.PLAYING)

    async def test_unconfirmed_start_expires(self):
        await self.prepare_power()
        await self.command("on", MediaState.ON)
        self.device._power_deadline = 0
        with self.assertLogs("client", level="WARNING"):
            await self.poll("standby")
        self.assertEqual(self.media.attributes["state"], MediaState.OFF)

    async def test_unreachable_player_does_not_acknowledge_power(self):
        await self.prepare_power()
        self.device.send_cmd.return_value = ["off", None]
        with self.assertLogs("client", level="WARNING"):
            self.assertEqual(await self.device.turn_on(), ucapi.StatusCodes.BAD_REQUEST)
        self.assertEqual(self.device.state, States.OFF)

    async def test_status_queries_can_fail_independently(self):
        await self.prepare_power()
        del self.device.get_play_status
        await self.command("on", MediaState.ON)
        self.device.send_cmd.side_effect = [
            ["off", None],
            ["ok", ["2", "0", "0", "0", "0"]],
            ["ok", ["1", "42"]],
            ["off", None],
            ["ok", ["0", "0"]],
            ["ok", ["0", "0", "0", "0", "0"]],
        ]
        for expected in [States.STOPPED, States.PLAYING, States.OFF]:
            await self.device.update()
            self.assertEqual(self.device.state, expected)

    async def test_old_on_then_delayed_standby_after_double_toggle(self):
        await self.prepare_power()
        await self.command("on", MediaState.ON)
        await self.poll("stopped")
        await self.command("toggle", MediaState.OFF)
        await self.command("toggle", MediaState.ON)
        # A reading from before shutdown can look like a successful restart.
        await self.poll("stopped")
        self.device.get_play_status.return_value = ["standby", 0, 0]
        await self.device.update()
        self.assertTrue(self.device.is_on)
        await self.poll("playing")
        await self.device.update()
        self.assertIsNone(self.device._power_target)
        await self.poll("standby")
        self.assertEqual(self.media.attributes["state"], MediaState.OFF)

    async def test_activity_resubscription_keeps_power_events(self):
        await self.prepare_power()
        self.device.events.on(Events.UPDATE, driver.on_avr_update)
        ids = [self.media.id, self.remote.id]
        await driver.on_unsubscribe_entities(ids)
        await driver.on_subscribe_entities(ids)
        for command, expected in [("on", MediaState.ON), ("toggle", MediaState.OFF), ("toggle", MediaState.ON)]:
            await self.media.command(command, None, websocket=None)
            await self.device.events.wait_for_complete()
            self.assertEqual(self.media.attributes["state"], expected)

    async def test_confirmation_loop_stops_and_never_resends_power(self):
        await self.prepare_power()
        self.device.get_play_status.side_effect = [
            ["stopped", 0, 0],
            ["standby", 0, 0],
            ["stopped", 0, 0],
            ["stopped", 0, 0],
        ]
        with patch("client.COMMAND_REFRESH_DELAY", 0.01), patch("client.POWER_POLL_INTERVAL", 0.01):
            await self.command("on", MediaState.ON)
            await self.command("toggle", MediaState.OFF)
            await self.command("toggle", MediaState.ON)
            await asyncio.wait_for(self.device._refresh_task, 1)
        self.assertIsNone(self.device._power_target)
        self.assertTrue(self.device.is_on)
        self.assertEqual(self.device.send_cmd.await_count, 3)
        self.assertTrue(all(update.get("state") != States.OFF for update in self.updates))
