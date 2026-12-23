"""시간대를 여는 자료와 적어 두는 판은 같은 ``tzdata`` 패키지에서 온다(#982)."""

from __future__ import annotations

import shutil
import zoneinfo
from datetime import datetime, timedelta
from importlib import resources

import pytest
import tzdata

from opencrab.versions import coords
from opencrab.versions import timevalue as tv
from opencrab.versions.errors import VersionWriteError

SEOUL = timedelta(hours=9)


@pytest.fixture
def other_system_data(tmp_path):
    """시스템 자료의 Asia/Seoul이 패키지와 다른 장치."""
    (tmp_path / "Asia").mkdir()
    with resources.as_file(resources.files(tzdata) / "zoneinfo" / "UTC") as utc:
        shutil.copy(utc, tmp_path / "Asia" / "Seoul")
        shutil.copy(utc, tmp_path / "localtime")
    (tmp_path / "tzdata.zi").write_text("# version 1999z\n", encoding="utf-8")
    zoneinfo.reset_tzpath(to=[str(tmp_path)])
    zoneinfo.ZoneInfo.clear_cache()
    tv._open_zone.cache_clear()
    yield
    zoneinfo.reset_tzpath()
    zoneinfo.ZoneInfo.clear_cache()
    tv._open_zone.cache_clear()


def test_zone_and_recorded_version_come_from_the_package(other_system_data):
    noon = datetime(2026, 7, 1, 12)
    assert zoneinfo.ZoneInfo("Asia/Seoul").utcoffset(noon) == timedelta(0)  # 대조: 시스템 자료가 먼저다.
    zone = tv.zone("Asia/Seoul")
    assert zone.utcoffset(noon) == SEOUL
    assert (zone.key, str(zone)) == ("Asia/Seoul", "Asia/Seoul")
    assert tv.zone("Asia/Seoul") is zone
    assert tv.tzdata_version() == tzdata.IANA_VERSION
    resolved = tv.resolve(tv.parse("2026-07-01"), source_zone=None, unit_zone="Asia/Seoul")
    assert resolved.us == coords.local_start_us(datetime(2026, 7, 1), "Asia/Seoul")
    assert coords.iso(resolved.us).startswith("2026-06-30T15:00:00")


@pytest.mark.parametrize("name", ["UTC", "US/Pacific", "Asia/Seoul", "America/Argentina/Buenos_Aires"])
def test_every_listed_name_opens(name):
    assert tv.zone(name).key == name


def test_the_whole_list_opens():
    assert all(tv.zone(name).key == name for name in tv._zone_names())


@pytest.mark.parametrize("name", [
    "localtime", "posixrules", "zone.tab", "America", "asia/seoul", "../zones", "Asia/../Asia/Seoul",
    "/usr/share/zoneinfo/Asia/Seoul", "Asia/Seoul ", "", "Mars/Base", None, 9,
])
def test_other_names_are_rejected(other_system_data, name):
    with pytest.raises(VersionWriteError) as write:
        tv.zone(name)
    assert write.value.error == "invalid_time_zone"
    with pytest.raises(coords.ReadError) as read:
        coords.check_zone_name(name)
    assert read.value.error == "invalid_time_zone"
