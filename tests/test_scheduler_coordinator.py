import unittest

from webui import scheduler_coordinator


class SchedulerCoordinatorTest(unittest.TestCase):
    def test_only_one_check_cycle_can_run(self):
        self.assertTrue(scheduler_coordinator.try_acquire_check_cycle())
        try:
            self.assertFalse(scheduler_coordinator.try_acquire_check_cycle())
        finally:
            scheduler_coordinator.release_check_cycle()

        self.assertTrue(scheduler_coordinator.try_acquire_check_cycle())
        scheduler_coordinator.release_check_cycle()


if __name__ == "__main__":
    unittest.main()
