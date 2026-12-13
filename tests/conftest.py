import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.flavour import FLAVOURS, Driver

_FIXTURES = Path(__file__).parent / "fixtures"
# eth-account imports py_ecc, which raises the interpreter's recursion limit to at least 100000
# for the whole process. At that limit a deeply nested JSON body overflows the C stack instead of
# raising `RecursionError`, so the run puts the limit back to at most the default once every test
# module is imported. Test modules import eth-account at module level only, so nothing raises the
# limit again after this hook.
_RECURSION_LIMIT = min(sys.getrecursionlimit(), 1000)


def pytest_collection_finish(session: pytest.Session) -> None:
    sys.setrecursionlimit(_RECURSION_LIMIT)


def fixture_json(name: str) -> dict[str, Any]:
    """Return the parsed contents of `tests/fixtures/<name>.json`."""
    data: dict[str, Any] = json.loads((_FIXTURES / f"{name}.json").read_text())
    return data


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(params=FLAVOURS, ids=FLAVOURS)
async def flavour(request: pytest.FixtureRequest) -> AsyncIterator[Driver]:
    """A `Driver` of each client flavour, `sync` first; it closes the clients it opened."""
    driver = Driver(request.param)
    yield driver
    await driver.close_all()
