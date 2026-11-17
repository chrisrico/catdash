"""getLitterRobot4Activity rejects limit > 10000 with an `errors` payload and no
rows. That went unnoticed for days (2026-11-13 → 11-17): the collector logged
"0 new activities" every run. Lock in the clamp and the loud failure."""

import asyncio
import unittest

from catdash import collector


class FakeRobot:
    serial = "LR4X"

    def __init__(self, response):
        self.response = response
        self.sent = None

    async def _post(self, json):
        self.sent = json
        return self.response

    def _parse_activity(self, raw):
        return raw["value"]


class FetchActivitiesTest(unittest.TestCase):
    def test_limit_is_clamped_to_api_max(self):
        robot = FakeRobot(
            {"data": {"getLitterRobot4Activity": [
                {"timestamp": "2026-11-17 16:37:46.000000000", "value": "Pet Weight Recorded: 11.2 lbs"}
            ]}}
        )
        rows = asyncio.run(collector._fetch_activities(robot, 50000, "2026-11-12"))
        self.assertEqual(robot.sent["variables"]["limit"], 10000)
        self.assertEqual(rows[0]["weight_lbs"], 11.2)

    def test_graphql_errors_raise_instead_of_returning_nothing(self):
        robot = FakeRobot(
            {
                "data": None,
                "errors": [{"errorType": "TimestreamQueryValidationError",
                            "message": 'Invalid value for "limit"'}],
            }
        )
        with self.assertRaisesRegex(RuntimeError, "TimestreamQueryValidationError"):
            asyncio.run(collector._fetch_activities(robot, 100, "2026-11-12"))
