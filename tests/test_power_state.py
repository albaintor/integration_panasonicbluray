"""Power state propagation from Panasonic polling to UC entities."""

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
        for status, expected in [("standby", RemoteState.OFF), ("stopped", RemoteState.ON),
                                 ("playing", RemoteState.ON), ("paused", RemoteState.ON),
                                 ("off", RemoteState.OFF), ("error", RemoteState.UNAVAILABLE),
                                 ("unknown", RemoteState.UNKNOWN)]:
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
