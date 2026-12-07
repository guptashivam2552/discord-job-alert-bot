import asyncio
from datetime import timedelta

from conftest import NOW, make_job, run
from jobbot.emailer import BrevoEmailer, build_html, build_subject, build_text
from jobbot.emails import MAX_EMAILS_PER_WATCH, is_clear_request, mask, parse_emails
from jobbot.poller import Poller
from jobbot.service import JobService
from jobbot.store import MemoryBackend, Store
from jobbot.util import utcnow
from test_poller import FakePublisher, FakeSource, jobs_posted_now, run_poll


# ------------------------------------------------------------------ address parsing


def test_parse_emails_lowercases_dedupes_and_keeps_order():
    valid, invalid = parse_emails(" Bob@Example.com, alice@x.org ,bob@example.com;; carol@sub.example.co.in ")
    assert valid == ["bob@example.com", "alice@x.org", "carol@sub.example.co.in"]
    assert invalid == []


def test_parse_emails_reports_bad_addresses():
    valid, invalid = parse_emails("ok@x.com, nope, a@b, two words@x.com, @x.com")
    assert valid == ["ok@x.com"]
    assert len(invalid) == 4


def test_parse_emails_caps_the_list():
    text = ",".join(f"user{i}@x.com" for i in range(MAX_EMAILS_PER_WATCH + 3))
    valid, invalid = parse_emails(text)
    assert len(valid) == MAX_EMAILS_PER_WATCH and len(invalid) == 3


def test_clear_words_and_masking():
    assert is_clear_request(" None ") and is_clear_request("clear") and not is_clear_request("a@b.co")
    assert mask("jane.doe@example.com") == "j***@example.com"


# --------------------------------------------------------------------- watch editing


def make_store():
    store = Store(MemoryBackend())
    run(store.start())
    return store


def add(store, **kw):
    args = dict(
        guild_id=1, channel_id=10, role="software engineer", yoe_min=3, yoe_max=10,
        location="India", workplace="any", notify_role_id=None, created_by=5,
    )
    args.update(kw)
    return run(store.add_watch(**args))


def test_emails_are_stored_with_the_watch_and_survive_a_reload():
    store = make_store()
    watch = add(store, emails=["a@x.com", "b@y.org"])
    assert watch.emails == ["a@x.com", "b@y.org"]
    reloaded = Store(store.backend)
    run(reloaded.start())
    assert reloaded.get_watch(watch.id).emails == ["a@x.com", "b@y.org"]


def test_edit_changes_only_the_given_fields_and_rebuilds_the_query():
    store = make_store()
    watch = add(store, notify_role_id=77, emails=["a@x.com"])
    updated = run(store.update_watch(watch.id, role="backend engineer, sde", location="Bangalore", yoe_max=6.0))
    assert updated is watch
    assert watch.query.roles == ("backend engineer", "sde")
    assert watch.query.yoe_max == 6 and watch.query.yoe_min == 3
    assert watch.query.locations == ("bangalore",) or "bangalore" in [x.lower() for x in watch.query.locations]
    assert watch.notify_role_id == 77 and watch.emails == ["a@x.com"]


def test_edit_can_clear_the_role_and_the_emails():
    store = make_store()
    watch = add(store, notify_role_id=77, emails=["a@x.com"])
    run(store.update_watch(watch.id, notify_role_id=None, emails=[]))
    assert watch.notify_role_id is None and watch.emails == []
    reloaded = Store(store.backend)
    run(reloaded.start())
    assert reloaded.get_watch(watch.id).emails == [] and reloaded.get_watch(watch.id).notify_role_id is None


def test_edit_keeps_seen_jobs_and_baselines_and_skips_no_op_writes():
    store = make_store()
    watch = add(store)
    run(store.mark_seen(10, ["fake:1"]))
    run(store.add_baselines([(watch.id, "instahyre")]))
    ops = store.ops
    run(store.update_watch(watch.id, role="software engineer"))  # same value: nothing to write
    assert store.ops == ops
    run(store.update_watch(watch.id, role="data engineer"))
    assert store.ops == ops + 1  # exactly one statement
    assert store.is_seen(10, "fake:1") and store.has_baseline(watch.id, "instahyre")


def test_edit_of_unknown_watch_or_field():
    store = make_store()
    assert run(store.update_watch(99, role="x")) is None
    watch = add(store)
    try:
        run(store.update_watch(watch.id, channel_id=5))
    except ValueError:
        pass
    else:
        raise AssertionError("channel_id must not be editable")


# ----------------------------------------------------------------------- email body


def jobs_for_email(count):
    return [
        make_job(
            job_id=str(i), title=f"Engineer <{i}>", company=f"Co{i}", location="Bengaluru",
            url=f"https://example.com/jobs/{i}?a=1&b=2", posted_at=NOW - timedelta(minutes=5),
            yoe_min=3 if i % 2 == 0 else None, yoe_max=5 if i % 2 == 0 else None,
        )
        for i in range(count)
    ]


def test_one_email_holds_every_job_with_its_link():
    watch = add(make_store(), emails=["a@x.com"])
    jobs = jobs_for_email(40)
    page = build_html(watch, jobs, NOW)
    text = build_text(watch, jobs, NOW)
    for job in jobs:
        assert f'href="https://example.com/jobs/{job.job_id}?a=1&amp;b=2"' in page
        assert job.url in text
    assert "40 new jobs" in build_subject(watch, jobs)
    assert "&lt;3&gt;" in page and "<3>" not in page  # titles are escaped


def test_experience_is_shown_only_when_the_listing_states_it():
    watch = add(make_store(), emails=["a@x.com"])
    known = build_text(watch, [make_job(yoe_min=3, yoe_max=5)], NOW)
    unknown = build_text(watch, [make_job()], NOW)
    assert "3-5 yrs" in known
    job_lines = unknown.split("\n", 2)[2]  # skip the header, which describes the search itself
    assert "yrs" not in job_lines and "experience" not in unknown.lower()


def test_payload_has_one_version_per_recipient_and_no_secret():
    watch = add(make_store(), emails=["a@x.com", "b@y.org"])
    emailer = BrevoEmailer("secret-key-123", "alerts@example.com", "Alerts")
    body = emailer.payload(watch, jobs_for_email(2), NOW)
    assert body["messageVersions"] == [{"to": [{"email": "a@x.com"}]}, {"to": [{"email": "b@y.org"}]}]
    assert body["sender"] == {"email": "alerts@example.com", "name": "Alerts"}
    assert "secret-key-123" not in str(body) and "secret-key-123" not in repr(emailer)


class RecordingEmailer:
    def __init__(self, *, fail=False, slow=0.0):
        self.calls = []
        self.fail = fail
        self.slow = slow

    async def send_watch_email(self, watch, jobs):
        if self.slow:
            await asyncio.sleep(self.slow)
        if self.fail:
            raise RuntimeError("brevo down")
        self.calls.append((watch.id, list(jobs)))
        return True


def poller_with_email(source, emailer, *, emails=("a@x.com",), role="software engineer"):
    store = make_store()
    run(
        store.add_watch(
            guild_id=1, channel_id=10, role=role, yoe_min=3, yoe_max=10, location="India or remote",
            workplace="both", notify_role_id=None, created_by=1, emails=list(emails),
        )
    )
    publisher = FakePublisher()
    return Poller(JobService([source]), store, publisher, emailer), store, publisher


# ------------------------------------------------------------------------- poller


def test_email_gets_the_exact_jobs_posted_to_discord_once():
    source = FakeSource()
    emailer = RecordingEmailer()
    poller, _, publisher = poller_with_email(source, emailer)
    jobs_posted_now(source, [str(i) for i in range(21)])

    async def scenario():
        poller.service._cache.clear()
        report = await poller.run_once()
        await poller.drain_emails()
        return report

    report = run(scenario())
    assert report.posted == 21 and source.fetches == 1  # no extra fetching for the e-mail
    assert len(emailer.calls) == 1
    _, mailed = emailer.calls[0]
    assert mailed == publisher.posts[0][1] and len(mailed) == 21  # same list, nothing capped


def test_no_email_when_the_watch_has_none_or_nothing_is_new_or_discord_failed():
    source = FakeSource()
    emailer = RecordingEmailer()
    poller, _, publisher = poller_with_email(source, emailer, emails=())
    jobs_posted_now(source, ["a"])
    run_poll(poller)
    assert emailer.calls == []

    poller, store, publisher = poller_with_email(source, emailer)
    publisher.deliver = False

    async def failed_discord():
        poller.service._cache.clear()
        await poller.run_once()
        await poller.drain_emails()

    run(failed_discord())
    assert emailer.calls == [] and not store.is_seen(10, "fake:a")

    publisher.deliver = True

    async def twice():
        poller.service._cache.clear()
        await poller.run_once()
        await poller.drain_emails()
        poller.service._cache.clear()
        await poller.run_once()  # nothing new now
        await poller.drain_emails()

    run(twice())
    assert len(emailer.calls) == 1


def test_a_failing_or_slow_emailer_never_affects_discord_or_seen_marking():
    source = FakeSource()
    emailer = RecordingEmailer(fail=True)
    poller, store, publisher = poller_with_email(source, emailer)
    jobs_posted_now(source, ["a", "b"])

    async def scenario():
        poller.service._cache.clear()
        report = await poller.run_once()
        await poller.drain_emails()
        return report

    report = run(scenario())
    assert report.posted == 2 and len(publisher.posts) == 1
    assert store.is_seen(10, "fake:a") and store.is_seen(10, "fake:b")

    slow = RecordingEmailer(slow=30)
    poller, store, publisher = poller_with_email(source, slow)

    async def slow_scenario():
        poller.service._cache.clear()
        started = asyncio.get_running_loop().time()
        report = await poller.run_once()
        took = asyncio.get_running_loop().time() - started
        for task in list(poller._email_tasks):
            task.cancel()
        return report, took

    report, took = run(slow_scenario())
    assert report.posted == 2 and took < 5  # the run did not wait for the 30 s e-mail


def test_poller_without_an_emailer_works_as_before():
    source = FakeSource()
    poller, _, publisher = poller_with_email(source, None)
    jobs_posted_now(source, ["a"])
    assert run_poll(poller).posted == 1


def test_jobs_command_has_no_email_path():
    import inspect

    from jobbot import commands

    source = inspect.getsource(commands.register_commands)
    assert "email" not in source.lower()
