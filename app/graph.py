from neo4j import AsyncDriver, AsyncGraphDatabase

from app.config import get_settings

_driver: AsyncDriver | None = None


def get_driver() -> AsyncDriver:
    global _driver
    if _driver is None:
        s = get_settings()
        _driver = AsyncGraphDatabase.driver(s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_password),
                                            connection_timeout=3, max_connection_lifetime=600)
    return _driver


async def ping() -> None:
    await get_driver().verify_connectivity()


async def close() -> None:
    global _driver
    if _driver is not None:
        await _driver.close()
        _driver = None
