from dataclasses import replace
from datetime import timedelta

from conftest import NOW, make_job, run
from jobbot.models import Job
from jobbot.poller import MAX_WINDOW, MIN_WINDOW, Poller, window_for
from jobbot.service import JobService
from jobbot.sources.base import JobSource, SourceError
from jobbot.store import MemoryBackend, Store


class FakeSource(JobSource):
    def __init__(self, name="fake", *, undated=False, needs_enrich=False):
        self.name = name
        self.label = name.title()
        self.undated = undated
        self.needs_enrich = needs_enrich
        self.jobs: list[Job] = []
        self.fail = False
        self.fetches = 0
        self.details: dict[str, tuple[float, float]] = {}

    async def fetch(self, query, window):
        self.fetches += 1
        if self.fail:
            raise SourceError(self.name, "boom")
        return list(self.jobs)

    async def enrich(self, job):
        low, high = self.details.get(job.job_id, (3.0, 5.0))
        return replace(job, yoe_min=low, yoe_max=high, needs_detail=False)


class FakePublisher:
    def __init__(self):
        self.posts: list[tuple[int, list[Job]]] = []
        self.notices: list[tuple[int, str]] = []
        self.deliver = True

    async def post_jobs(self, watch, jobs):
        if not self.deliver:
            return False
        self.posts.append((watch.id, list(jobs)))
        return True

    async def post_notice(self, channel_id, text):
        self.notices.append((channel_id, text))


def setup(*sources, watches=1, role="software engineer", channel=10):
    store = Store(MemoryBackend())
    run(store.start())
    for _ in range(watches):
        run(
            store.add_watch(
                guild_id=1, channel_id=channel, role=role, yoe_min=3, yoe_max=10,
                location="India or remote", workplace="both", notify_role_id=None, created_by=1,
            )
        )
    publisher = FakePublisher()
    poller = Poller(JobService(list(sources)), store, publisher)
    return poller, store, publisher


def fresh_job(job_id, **kw):
    return make_job(source="fake", job_id=job_id, title="Software Engineer", posted_at=NOW, **kw)


def run_poll(poller):
    # Real runs are an hour apart, longer than the 10 minute fetch cache.
    poller.service._cache.clear()
    return run(poller.run_once())


def jobs_posted_now(source, ids):
    from jobbot.util import utcnow

    source.jobs = [
        make_job(source=source.name, job_id=i, company=f"Co{i}", title="Software Engineer", posted_at=utcnow() - timedelta(minutes=10))
        for i in ids
    ]


def test_window_for_is_clamped():
    assert window_for(None, NOW) == MIN_WINDOW
    assert window_for(NOW - timedelta(minutes=60), NOW) == MIN_WINDOW
    assert window_for(NOW - timedelta(hours=5), NOW) == timedelta(hours=5, minutes=5)
    assert window_for(NOW - timedelta(days=3), NOW) == MAX_WINDOW


def test_job_is_posted_once_across_runs():
    source = FakeSource()
    poller, store, publisher = setup(source)
    jobs_posted_now(source, ["a", "b"])
    first = run_poll(poller)
    assert first.posted == 2
    assert len(publisher.posts) == 1 and len(publisher.posts[0][1]) == 2
    second = run_poll(poller)
    assert second.posted == 0 and len(publisher.posts) == 1


def test_old_jobs_are_not_posted_by_the_hourly_run():
    source = FakeSource()
    poller, _, publisher = setup(source)
    source.jobs = [make_job(source="fake", job_id="old", posted_at=NOW - timedelta(days=2))]
    assert run_poll(poller).posted == 0
    assert publisher.posts == []


def test_two_watches_in_a_channel_do_not_double_post():
    source = FakeSource()
    poller, _, publisher = setup(source, watches=2)
    jobs_posted_now(source, ["a"])
    run_poll(poller)
    assert sum(len(p[1]) for p in publisher.posts) == 1


def test_undated_source_is_baselined_then_only_new_jobs_post():
    source = FakeSource("undated", undated=True)
    poller, store, publisher = setup(source)
    source.jobs = [
        make_job(source="undated", job_id=str(i), company=f"Co{i}", posted_at=None, title="Software Engineer") for i in range(5)
    ]
    first = run_poll(poller)
    assert first.posted == 0 and first.baselined == 5 and publisher.posts == []

    source.jobs.append(make_job(source="undated", job_id="new", company="CoNew", posted_at=None, title="Software Engineer"))
    second = run_poll(poller)
    assert second.posted == 1
    assert [j.job_id for j in publisher.posts[0][1]] == ["new"]


def test_enrichment_rejects_experience_mismatch_and_remembers_it():
    source = FakeSource("undated", undated=True, needs_enrich=True)
    poller, store, publisher = setup(source)
    run_poll(poller)  # nothing yet
    source.jobs = []
    # baseline first with an empty listing
    run_poll(poller)
    source.details = {"ok": (3.0, 5.0), "junior": (0.0, 1.0)}
    source.jobs = [
        make_job(source="undated", job_id="ok", company="CoOk", posted_at=None, needs_detail=True),
        make_job(source="undated", job_id="junior", company="CoJr", posted_at=None, needs_detail=True),
    ]
    report = run_poll(poller)
    assert report.posted == 1
    assert [j.job_id for j in publisher.posts[0][1]] == ["ok"]
    # the rejected one is remembered, so it is not looked at again
    assert store.is_seen(10, "undated:junior")


def test_every_job_is_posted_and_nothing_reposted_later():
    source = FakeSource()
    poller, store, publisher = setup(source)
    jobs_posted_now(source, [str(i) for i in range(21)])
    report = run_poll(poller)
    assert report.posted == 21
    assert len(publisher.posts) == 1 and len(publisher.posts[0][1]) == 21
    assert all(store.is_seen(10, f"fake:{i}") for i in range(21))
    assert run_poll(poller).posted == 0


def test_failed_delivery_is_retried_next_run():
    source = FakeSource()
    poller, store, publisher = setup(source)
    jobs_posted_now(source, ["a"])
    publisher.deliver = False
    assert run_poll(poller).posted == 0
    assert not store.is_seen(10, "fake:a")
    publisher.deliver = True
    assert run_poll(poller).posted == 1


def test_outage_notice_is_sent_once_and_resets_on_recovery():
    good, bad = FakeSource("good"), FakeSource("bad")
    bad.fail = True
    poller, store, publisher = setup(good, bad)
    for _ in range(5):
        run_poll(poller)
    assert len(publisher.notices) == 1
    assert "bad" in publisher.notices[0][1]
    assert store.status("bad").consecutive_failures == 5
    assert store.status("good").last_ok_at is not None

    bad.fail = False
    poller.service._cache.clear()
    run_poll(poller)
    assert store.status("bad").consecutive_failures == 0 and not store.status("bad").notified


def test_no_watches_means_no_requests_and_no_database_statements():
    source = FakeSource()
    poller, store, _ = setup(source, watches=0)
    ops_before = store.ops
    report = run_poll(poller)
    assert source.fetches == 0 and report.db_ops == 0 and store.ops == ops_before


def test_database_statements_per_run_stay_tiny():
    source = FakeSource()
    poller, store, _ = setup(source, watches=3)
    jobs_posted_now(source, ["a", "b", "c"])
    first = run_poll(poller)
    assert first.db_ops <= 3  # one batched insert for seen jobs + one status upsert (+ prune check)
    quiet = run_poll(poller)
    assert quiet.db_ops <= 1  # just the source status upsert
