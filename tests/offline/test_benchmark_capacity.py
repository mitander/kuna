"""Check the inputs and decisions of the sustained trial without simulating a campaign."""

import unittest

from kuna_tooling.benchmark_capacity import Pressure, check_service, workload


class CapacityPlanTests(unittest.TestCase):
    def test_offers_and_retention_name_the_declared_publications(self) -> None:
        pressures: tuple[Pressure, ...] = ("byte", "entry")
        for pressure in pressures:
            seed, plan, retained = workload(pressure)
            seed_sizes = (
                [8388608] * 124 + [1048576, 65536, 4096] if pressure == "byte" else [65536] * 256
            )
            self.assertEqual(
                [(v.index, v.version, v.size_bytes) for v in seed],
                [(index, 0, size) for index, size in enumerate(seed_sizes)],
            )
            arrival_sizes = (
                (8388608, 8388608, 8388608, 1048576)
                if pressure == "byte"
                else (4096, 65536, 1048576)
            )
            # Each slot names a publication by age in rounds, independent of the generated plan.
            slots = (
                ("GET", 4, 0),
                ("GET", 5, 0),
                ("PUT", 0, 0),
                ("PUT", 8, 1),
                ("GET", 4, 0),
                ("GET", 5, 0),
            )
            self.assertEqual(len(plan), 1200)
            for turn in range(200):
                expected: list[tuple[str, int, int, int]] = []
                for method, age, version in slots:
                    arrival = turn - age
                    if arrival < 0:
                        index, size = len(seed_sizes) + arrival, seed_sizes[arrival]
                    else:
                        index, size = 1000 + arrival, arrival_sizes[arrival % len(arrival_sizes)]
                    expected.append((method, index, version, size))
                with self.subTest(pressure=pressure, turn=turn):
                    offers = plan[turn * 6 : (turn + 1) * 6]
                    self.assertEqual(
                        [(m, v.index, v.version, v.size_bytes) for m, v in offers], expected
                    )

            self.assertEqual(
                [(v.index, v.version) for v in retained],
                [(i, 1 if i < 1192 else 0) for i in range(1184, 1200)],
            )

    def test_no_observations_cannot_pass_as_completed_service(self) -> None:
        _, plan, _ = workload("entry")
        with self.assertRaisesRegex(ValueError, "missing required work"):
            check_service(plan, [])
