"""
The time one submission's translation may take, worked out from the TaaS settings. Standalone (no imports from the app) so
the settings validator (app/config.py) and the translation activity (app/temporal/feedback_translation_activity.py) use the
same numbers: the activity saves its results only when every request is back, so an activity deadline shorter than the
permitted request plan would throw the finished work away and the retry would repeat it. A plan that does not fit is
refused at startup instead.
"""
import math

# What the budget assumes about one submission: at most this many (method, language) groups, each of at most this many
# distinct texts (a Google Forms response has about 20 to 30 answers). TAAS_MAX_BATCH_SIZE decides how many requests that is.
BUDGET_GROUPS = 4
BUDGET_TEXTS_PER_GROUP = 40
BUDGET_MIN_SECONDS = 1800
# Five hours: the largest timeout and retries the settings allow (600 s, 5 retries) with the default batch size need 14,524 s.
BUDGET_MAX_SECONDS = 5 * 3600


def worst_case_translation_seconds(timeout_seconds: float, max_retries: int, max_batch_size: int) -> int:
    """
    The worst case of one submission: every request of the plan takes (retries + 1) attempts of `timeout_seconds` each plus the
    doubling waits between them (1 s, 2 s ...). The requests run one after another: BUDGET_GROUPS groups of up to
    BUDGET_TEXTS_PER_GROUP texts, split into requests of `max_batch_size` (a small batch size means more requests).
    """
    worst_request = (max_retries + 1) * timeout_seconds + sum(2 ** n for n in range(max_retries))
    requests = BUDGET_GROUPS * math.ceil(BUDGET_TEXTS_PER_GROUP / max_batch_size)
    return math.ceil(requests * worst_request)


def activity_timeout_seconds(timeout_seconds: float, max_retries: int, max_batch_size: int) -> int:
    """The start_to_close_timeout of the translation activity: the worst case, at least BUDGET_MIN_SECONDS, at most BUDGET_MAX_SECONDS."""
    return min(BUDGET_MAX_SECONDS,
               max(BUDGET_MIN_SECONDS, worst_case_translation_seconds(timeout_seconds, max_retries, max_batch_size)))
