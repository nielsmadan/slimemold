def test_this_fails_on_purpose_to_exercise_the_failed_checks_notice() -> None:
    raise AssertionError("deliberate failure; this pull request is never merged")
