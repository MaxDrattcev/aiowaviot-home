# aiowaviot-home

Asynchronous Python client for the WAVIoT HOME cloud API (`api.waviot-home.ru`).
It is the communication library behind the Home Assistant `waviot_home` integration.

```python
import aiohttp
from aiowaviot_home import WaviotAccount, WaviotClient

async with aiohttp.ClientSession() as session:
    client = WaviotClient(session)
    tokens = await client.authorize("login", "password")
    account = WaviotAccount(client, "login", "password", tokens)
    devices = await account.async_get_devices()
    statuses = await account.async_get_statuses(devices)
```

`WaviotAccount` refreshes tokens (once, under a lock, even for concurrent requests), falls
back to a full re-login with the stored credentials and reports new tokens through the
`on_tokens_updated` callback.

Supported devices: TEX-1 / TEX-3 (Phobos) electricity meters, wbox EV chargers,
SmartHub SH-211, LA-25 leak sensors, plus Aqua-2, Betar and Gefest meters.

## Development

```bash
uv venv && uv pip install -e '.[test]'
pytest && mypy && ruff check
```

MIT licensed.
