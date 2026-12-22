"""Guard the throughput measurement against counting the same song twice."""

from dataclasses import replace

import pytest

from gear_optimizer.domain.jobs import SharedRunContext, SongTask
from tools.verify.distinct import distinct_tasks


def test_distinct_sample_excludes_mode_and_difficulty_variants():
    context = SharedRunContext({}, {}, {})
    first = SongTask("normal.txt", "Example by Artist", "precise", context, 1, 1)
    tasks = [
        first,
        replace(first, mode="non-precise"),
        replace(first, file_path="hard.txt", song_name="Example (Hard) by Artist"),
        replace(first, file_path="other.txt", song_name="Other by Artist"),
    ]
    sample = distinct_tasks(tasks, 2)
    assert sample == distinct_tasks(tasks, 2)
    assert tasks[-1] in sample
    with pytest.raises(ValueError, match="distinct titles"):
        distinct_tasks(tasks, 3)
    with pytest.raises(ValueError, match="SongRepeats"):
        distinct_tasks([replace(first, repeat_total=2)], 1)
