from pathlib import Path

import pytest

from downloadanything.aria2.service import Aria2Service
from downloadanything.config import AppConfig
from downloadanything.download.manager import TaskManager
from downloadanything.extract.cache import ProbeCache
from downloadanything.extract.meta import MediaProber
from downloadanything.net import CookieJarStore
from downloadanything.schema.wire import AppSettings, Category, EngineKind
from downloadanything.server.runtime import AppRuntime
from downloadanything.store import Store
from downloadanything.streaming.inventory import StreamService


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    data = tmp_path / "data"
    downloads = tmp_path / "downloads"
    data.mkdir()
    downloads.mkdir()
    return AppConfig(data_dir=data, downloads_dir=downloads)


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


@pytest.fixture
def settings(out_dir: Path) -> AppSettings:
    return AppSettings(
        api_token="test-token",
        categories=[Category(name="Test", path=str(out_dir))],
        downloader_engine=EngineKind.YTDLP,
        cookies_file="",
        cookies_browser="off",
    )


@pytest.fixture
def store(config: AppConfig) -> Store:
    s = Store(config.db_path)
    yield s
    s.close()


@pytest.fixture
def cookies() -> CookieJarStore:
    return CookieJarStore()


@pytest.fixture
def cache(config: AppConfig) -> ProbeCache:
    return ProbeCache(config)


@pytest.fixture
def prober(cookies: CookieJarStore) -> MediaProber:
    return MediaProber(cookies)


@pytest.fixture
def aria2(config: AppConfig) -> Aria2Service:
    return Aria2Service(config)


@pytest.fixture
def streams(config: AppConfig, cookies: CookieJarStore, prober: MediaProber) -> StreamService:
    return StreamService(config, cookies, prober)


@pytest.fixture
def tasks(
    config: AppConfig,
    store: Store,
    cookies: CookieJarStore,
    cache: ProbeCache,
    streams: StreamService,
    aria2: Aria2Service,
    settings: AppSettings,
) -> TaskManager:
    return TaskManager(config, store, cookies, cache, streams, aria2, settings)


@pytest.fixture
def runtime(config: AppConfig, settings: AppSettings) -> AppRuntime:
    rt = AppRuntime(config)
    rt.set_settings(settings)
    yield rt
    rt.db.close()
