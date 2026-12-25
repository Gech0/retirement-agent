"""注入式时钟：查询日一律走这里，不用 datetime.now() 硬编码。"""
from datetime import date, datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))


class Clock:
    def today(self) -> date:
        return datetime.now(CST).date()

    def now(self) -> datetime:
        return datetime.now(CST)


class FixedClock(Clock):
    def __init__(self, d: date):
        self._d = d

    def today(self) -> date:
        return self._d

    def now(self) -> datetime:
        return datetime(self._d.year, self._d.month, self._d.day, 9, 0, tzinfo=CST)
