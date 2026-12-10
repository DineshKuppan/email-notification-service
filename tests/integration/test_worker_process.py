"""The standalone worker as a real OS process, next to an API that does not send."""

from __future__ import annotations

import asyncio
import os
import signal
import sys

import httpx
import pytest

from email_service.config import Settings
from email_service.main import create_app
from tests.helpers import create_campaign, get_campaign, import_list


async def wait_for_log(proc: asyncio.subprocess.Process, needle: str, limit: float) -> str:
    assert proc.stderr is not None
    seen = ""

    async def read() -> str:
        nonlocal seen
        assert proc.stderr is not None
        while needle not in seen:
            line = await proc.stderr.readline()
            if not line:
                break
            seen += line.decode()
        return seen

    return await asyncio.wait_for(read(), limit)


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX signals")
async def test_standalone_worker_sends_and_stops_on_sigterm(
    settings: Settings, database_url: str
) -> None:
    # API side: no in-process worker. It migrates the database and accepts campaigns.
    settings.worker_enabled = False
    app = create_app(settings)

    env = {
        **os.environ,
        "APP_ENV": "test",
        "DATABASE_URL": database_url,
        "EMAIL_PROVIDER": "console",
        "WORKER_POLL_INTERVAL_SECONDS": "0.05",
        "SHUTDOWN_GRACE_SECONDS": "5",
        "LOG_LEVEL": "INFO",
    }
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "email_service.worker",
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                await wait_for_log(proc, "standalone worker", limit=20)
                emails = [f"w{i}@example.com" for i in range(5)]
                cid = (await create_campaign(client, await import_list(client, emails)))["id"]

                for _ in range(200):
                    if (await get_campaign(client, cid))["status"] == "COMPLETED":
                        break
                    await asyncio.sleep(0.05)
                else:
                    pytest.fail("the standalone worker did not complete the campaign")
                assert (await get_campaign(client, cid))["counts"]["delivered"] == 5

                proc.send_signal(signal.SIGTERM)
                log = await wait_for_log(proc, "stopped", limit=20)
                assert await asyncio.wait_for(proc.wait(), timeout=20) == 0
                assert "shutdown signal received" in log
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
