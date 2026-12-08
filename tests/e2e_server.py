"""Test-only launcher: one server process (one database, one scheduler) listening twice: plain HTTP on loopback for the
browser, and verified TLS (test CA) for the real agent. A production server is a single listener behind a reverse proxy."""
import asyncio
import os

import uvicorn

from benchlab.app import app


async def main():
    ui = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["E2E_PORT"]), log_level="warning"))
    agents = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["E2E_TLS_PORT"]), log_level="warning",
                                           ssl_keyfile=os.environ["E2E_KEY"], ssl_certfile=os.environ["E2E_CERT"], lifespan="off"))
    await asyncio.gather(ui.serve(), agents.serve())


if __name__ == "__main__":
    asyncio.run(main())
