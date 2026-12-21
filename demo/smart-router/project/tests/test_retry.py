import unittest

from tinyledger.retry import RetryPolicy, run_with_retry


class RetryTests(unittest.TestCase):
    def test_success_after_transient_failures_uses_capped_delays(self):
        attempts = []
        sleeps = []
        events = []

        def operation():
            attempts.append(1)
            if len(attempts) < 4:
                raise TimeoutError("busy")
            return "saved"

        result = run_with_retry(operation, RetryPolicy(4, 0.1, 0.15),
                                sleep=sleeps.append,
                                on_retry=lambda number, exc: events.append(number))
        self.assertEqual(result, "saved")
        self.assertEqual(sleeps, [0.1, 0.15, 0.15])
        self.assertEqual(events, [1, 2, 3])

    def test_last_failure_is_propagated_without_final_sleep(self):
        sleeps = []
        error = TimeoutError("offline")

        def operation():
            raise error

        with self.assertRaises(TimeoutError) as caught:
            run_with_retry(operation, RetryPolicy(2, 1, 1), sleep=sleeps.append)
        self.assertIs(caught.exception, error)
        self.assertEqual(sleeps, [1])

    def test_permanent_failure_is_not_retried(self):
        sleeps = []

        def operation():
            raise ValueError("bad request")

        with self.assertRaises(ValueError):
            run_with_retry(operation, RetryPolicy(3, 1, 1), sleep=sleeps.append)
        self.assertEqual(sleeps, [])

    def test_first_success_needs_no_delay(self):
        self.assertEqual(run_with_retry(lambda: 42, RetryPolicy(1, 0, 0)), 42)
