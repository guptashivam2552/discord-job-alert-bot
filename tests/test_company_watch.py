from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from conftest import make_job, run
from test_poller import FakePublisher, FakeSource
from jobbot.commands import BotAccessGroup, CompanyWatchGroup, WatchGroup, has_bot_access
from jobbot.companies import (
    MAX_COMPANIES_PER_WATCH,
    company_matches,
    job_in_companies,
    join_companies,
    normalize_company,
    parse_companies,
    split_companies,
)
from jobbot.emailer import build_subject, build_text
from jobbot.models import SearchQuery
from jobbot.poller import Poller
from jobbot.publisher import ping_for
from jobbot.service import JobService
from jobbot.sources.linkedin import MAX_COMPANY_REQUESTS, build_param_sets
from jobbot.store import MemoryBackend, Store
from jobbot.util import utcnow


# ------------------------------------------------------------------ company names


def test_normalize_drops_legal_suffixes_and_punctuation():
    assert normalize_company("Google India Pvt. Ltd.") == "google india"
    assert normalize_company("Procter & Gamble Inc") == "procter and gamble"
    assert normalize_company("Acme Labs") == "acme labs"  # 'labs' is not a suffix
    assert normalize_company("  ") == ""


def test_company_match_is_whole_word_and_allows_subsidiaries():
    assert company_matches("Google India Pvt Ltd", "Google")
    assert company_matches("Google", "google")
    assert company_matches("Meta Platforms", "Meta")
    assert not company_matches("Metadata Systems", "Meta")  # not a word boundary
    assert not company_matches("Stripe", "Google")
    assert not company_matches("Google", "")
    assert job_in_companies("Stripe", ["Razorpay", "Stripe"])


def test_parse_companies_dedupes_caps_and_rejects_bad_names():
    valid, rejected = parse_companies("Google, stripe; Google\nRazorpay, x, ||")
    assert valid == ["Google", "stripe", "Razorpay"]
    assert "x" in rejected  # too short
    many = ", ".join(f"Company{i}" for i in range(MAX_COMPANIES_PER_WATCH + 2))
    valid, rejected = parse_companies(many)
    assert len(valid) == MAX_COMPANIES_PER_WATCH and len(rejected) == 2
    assert parse_companies("")[0] == []


def test_storage_format_round_trips():
    assert split_companies(join_companies(["Google", "Stripe, Inc"])) == ["Google", "Stripe, Inc"]
    assert split_companies("") == []


# --------------------------------------------------------------------- store


def make_store():
    store = Store(MemoryBackend())
    run(store.start())
    return store


def add_company(store, **kw):
    args = dict(
        guild_id=1, channel_id=10, role="software engineer", yoe_min=3, yoe_max=10,
        location="India or remote", workplace="any", notify_role_id=None, created_by=5,
        companies=["Google"], delivery="email", emails=["a@x.com"],
    )
    args.update(kw)
    return run(store.add_watch(**args))


def add_channel(store, **kw):
    args = dict(
        guild_id=1, channel_id=10, role="software engineer", yoe_min=3, yoe_max=10,
        location="India or remote", workplace="any", notify_role_id=None, created_by=5,
    )
    args.update(kw)
    return run(store.add_watch(**args))


def test_company_watch_is_separate_from_channel_watches_and_persists():
    store = make_store()
    channel = add_channel(store)
    company = add_company(store, notify_user_id=99, delivery="both")
    assert not channel.is_company_watch and company.is_company_watch
    assert company.seen_scope == -company.id and channel.seen_scope == 10
    assert store.watches_for_channel(10) == [channel]
    assert store.company_watches(1) == [company]
    assert store.watch_count(channel_id=10) == 1 and store.company_count(1) == 1

    reloaded = Store(store.backend)
    run(reloaded.start())
    again = reloaded.get_watch(company.id)
    assert again.companies == ["Google"] and again.delivery == "both"
    assert again.notify_user_id == 99 and again.emails == ["a@x.com"]
    assert again.query.companies == ("Google",)


def test_company_fields_can_be_edited_and_the_query_follows():
    store = make_store()
    company = add_company(store)
    run(store.update_watch(company.id, companies=["Stripe", "Razorpay"], delivery="discord", notify_user_id=7))
    assert company.companies == ["Stripe", "Razorpay"] and company.delivery == "discord"
    assert company.query.companies == ("Stripe", "Razorpay")
    reloaded = Store(store.backend)
    run(reloaded.start())
    assert reloaded.get_watch(company.id).companies == ["Stripe", "Razorpay"]


def test_delivery_rules_per_watch_kind():
    store = make_store()
    channel = add_channel(store, emails=["a@x.com"])
    email_only = add_company(store, delivery="email")
    discord_only = add_company(store, delivery="discord", emails=[])
    both = add_company(store, delivery="both")
    assert channel.delivers_to_discord and channel.delivers_by_email  # regular watch unchanged
    assert not email_only.delivers_to_discord and email_only.delivers_by_email
    assert discord_only.delivers_to_discord and not discord_only.delivers_by_email
    assert both.delivers_to_discord and both.delivers_by_email


# ---------------------------------------------------------------- mentions


def test_ping_mentions_only_the_chosen_role_and_user():
    store = make_store()
    watch = add_company(store, notify_role_id=5, notify_user_id=9, delivery="both")
    text, mentions = ping_for(watch)
    assert text == "<@&5> <@9> "
    assert [o.id for o in mentions.roles] == [5] and [o.id for o in mentions.users] == [9]
    assert mentions.everyone is False

    plain = add_company(store, delivery="both")
    text, mentions = ping_for(plain)
    assert text == "" and mentions.roles is False and mentions.users is False


# ------------------------------------------------------------- LinkedIn searches


def test_linkedin_company_searches_are_one_per_company_and_capped():
    query = SearchQuery(roles=("software engineer",), companies=("Google", "Stripe"))
    sets = build_param_sets(query, timedelta(hours=1))
    assert [p["keywords"] for p in sets] == ["Google", "Stripe"]
    assert all(p.get("geoId") for p in sets)  # India location kept

    many = SearchQuery(roles=("software engineer",), companies=tuple(f"Co{i}" for i in range(12)))
    assert len(build_param_sets(many, timedelta(hours=1))) == MAX_COMPANY_REQUESTS


def test_company_query_does_not_change_the_plain_cache_key():
    plain = SearchQuery(roles=("software engineer",))
    company = SearchQuery(roles=("software engineer",), companies=("Google",))
    assert plain.cache_key == company.cache_key  # sources that ignore companies share one fetch


# ------------------------------------------------------------------- poller


class RecordingEmailer:
    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    async def send_watch_email(self, watch, jobs):
        if self.fail:
            raise RuntimeError("brevo down")
        self.calls.append((watch.id, [j.job_id for j in jobs]))
        return True


def company_job(job_id, company, **kw):
    return make_job(
        source="fake", job_id=job_id, company=company, title="Software Engineer",
        posted_at=utcnow() - timedelta(minutes=10), **kw,
    )


def build(source, watches, *, emailer=None, publisher=None):
    store = make_store()
    for spec in watches:
        if spec.get("companies"):
            add_company(store, **spec)
        else:
            add_channel(store, **spec)
    publisher = publisher or FakePublisher()
    poller = Poller(JobService([source]), store, publisher, emailer)
    return poller, store, publisher


def cycle(poller):
    """One hourly run. Background e-mails are awaited inside the same event loop."""
    async def go():
        poller.service._cache.clear()
        report = await poller.run_once()
        await poller.drain_emails()
        return report

    return run(go())


def test_email_gets_only_the_watched_companies_and_no_discord_post():
    source = FakeSource()
    source.jobs = [
        company_job("g1", "Google India Pvt Ltd"),
        company_job("s1", "Stripe"),
        company_job("g2", "Google Cloud"),
    ]
    emailer = RecordingEmailer()
    poller, store, publisher = build(source, [dict(companies=["Google"], delivery="email")], emailer=emailer)
    report = cycle(poller)
    assert [(w, sorted(ids)) for w, ids in emailer.calls] == [(1, ["g1", "g2"])]
    assert publisher.posts == []
    assert report.posted == 0
    assert store.is_seen(-1, "fake:g1")
    assert not store.is_seen(-1, "fake:s1")  # other companies are never recorded for this watch


def test_no_matching_jobs_means_no_email_and_no_post():
    source = FakeSource()
    source.jobs = [company_job("s1", "Stripe")]
    emailer = RecordingEmailer()
    poller, _, publisher = build(source, [dict(companies=["Google"], delivery="both")], emailer=emailer)
    cycle(poller)
    assert emailer.calls == [] and publisher.posts == []


def test_discord_delivery_skips_jobs_the_channel_already_has():
    source = FakeSource()
    # Different company names: the service de-duplicates identical company/title/location jobs.
    source.jobs = [company_job("g1", "Google"), company_job("g2", "Google Cloud")]
    emailer = RecordingEmailer()
    poller, store, publisher = build(
        source, [dict(companies=["Google"], delivery="discord", emails=[])], emailer=emailer
    )
    run(store.mark_seen(10, ["fake:g1"]))  # a channel watch already posted g1
    cycle(poller)
    assert [j.job_id for j in publisher.posts[0][1]] == ["g2"]
    assert emailer.calls == []  # discord-only never e-mails


def test_both_with_failed_discord_sends_no_email_and_retries_both_next_run():
    source = FakeSource()
    source.jobs = [company_job("g1", "Google")]
    emailer = RecordingEmailer()
    publisher = FakePublisher()
    publisher.deliver = False
    poller, store, _ = build(
        source, [dict(companies=["Google"], delivery="both", emails=["a@x.com"])],
        emailer=emailer, publisher=publisher,
    )
    cycle(poller)
    assert emailer.calls == [] and not store.is_seen(-1, "fake:g1") and not store.is_seen(10, "fake:g1")

    publisher.deliver = True
    cycle(poller)
    assert len(publisher.posts) == 1 and emailer.calls == [(1, ["g1"])]
    cycle(poller)  # nothing new: no second post or e-mail
    assert len(publisher.posts) == 1 and len(emailer.calls) == 1


def test_company_and_channel_watch_with_the_same_search_fetch_once():
    source = FakeSource()
    source.jobs = [company_job("g1", "Google")]
    emailer = RecordingEmailer()
    poller, _, _ = build(
        source,
        [dict(), dict(companies=["Google"], delivery="email")],
        emailer=emailer,
    )
    cycle(poller)
    assert source.fetches == 1


def test_company_scope_is_independent_of_the_channel_scope():
    source = FakeSource()
    source.jobs = [company_job("g1", "Google")]
    emailer = RecordingEmailer()
    poller, store, publisher = build(
        source,
        [dict(), dict(companies=["Google"], delivery="email")],
        emailer=emailer,
    )
    cycle(poller)
    assert [j.job_id for j in publisher.posts[0][1]] == ["g1"]  # channel watch posted it
    assert emailer.calls == [(2, ["g1"])]  # the company watch still e-mails it


def test_email_only_company_watch_waits_when_no_emailer_is_configured():
    source = FakeSource()
    source.jobs = [company_job("g1", "Google")]
    poller, store, publisher = build(source, [dict(companies=["Google"], delivery="email")], emailer=None)
    report = cycle(poller)
    assert report.watches == 0 and source.fetches == 0
    assert not store.is_seen(-1, "fake:g1")  # nothing consumed; delivered once e-mail exists
    assert publisher.posts == []


def test_each_job_is_detailed_at_most_once_per_run():
    class CountingSource(FakeSource):
        def __init__(self):
            super().__init__(needs_enrich=True)
            self.detail_calls = 0

        async def enrich(self, job):
            self.detail_calls += 1
            return replace(job, yoe_min=3.0, yoe_max=5.0, needs_detail=False)

    source = CountingSource()
    source.jobs = [company_job("g1", "Google India", needs_detail=True)]
    emailer = RecordingEmailer()
    poller, _, _ = build(
        source,
        [
            dict(companies=["Google"], delivery="email"),
            dict(companies=["Google India"], delivery="email"),
        ],
        emailer=emailer,
    )
    cycle(poller)
    assert source.detail_calls == 1
    assert emailer.calls == [(1, ["g1"]), (2, ["g1"])]


def test_outage_notices_skip_company_watches():
    bad = FakeSource()
    bad.fail = True
    poller, _, publisher = build(
        bad, [dict(companies=["Google"], delivery="email")], emailer=RecordingEmailer()
    )
    for _ in range(4):
        cycle(poller)
    assert publisher.notices == []


def test_a_failing_email_never_stops_discord_or_seen_marking():
    source = FakeSource()
    source.jobs = [company_job("g1", "Google")]
    poller, store, publisher = build(
        source,
        [dict(companies=["Google"], delivery="both", emails=["a@x.com"])],
        emailer=RecordingEmailer(fail=True),
    )
    report = cycle(poller)
    assert report.posted == 1 and len(publisher.posts) == 1
    assert store.is_seen(-1, "fake:g1") and store.is_seen(10, "fake:g1")


# --------------------------------------------------------------- e-mail body


def test_company_e_mail_subject_and_grouping():
    store = make_store()
    watch = add_company(store, companies=["Google", "Stripe"])
    jobs = [
        company_job("1", "Stripe"),
        company_job("2", "Google India Pvt Ltd"),
        company_job("3", "Google Cloud"),
    ]
    subject = build_subject(watch, jobs)
    assert subject == "3 new jobs at Google, Stripe"
    body = build_text(watch, jobs)
    assert body.count("== Google India Pvt Ltd ==") == 1
    assert body.count("== Stripe ==") == 1
    assert "/companywatch edit" in body and "company watch #" in body


# ------------------------------------------------------------- /companywatch commands


def fake_interaction(guild_id=1, channel_id=10, user_id=5):
    interaction = MagicMock()
    interaction.guild_id = guild_id
    interaction.channel_id = channel_id
    interaction.channel = None  # skip the channel permission check
    interaction.guild = None
    interaction.user.id = user_id
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def sent_text(interaction) -> str:
    calls = interaction.followup.send.await_args_list or []
    if calls:
        return calls[-1].args[0] if calls[-1].args else calls[-1].kwargs.get("content", "")
    call = interaction.response.send_message.await_args
    return call.args[0] if call and call.args else ""


def command(group, name):
    return group.get_command(name)


def test_add_command_saves_a_company_watch_with_email_by_default():
    store = make_store()
    group = CompanyWatchGroup(SimpleNamespace(store=store, emailer=None))
    interaction = fake_interaction()
    run(command(group, "add").callback(
        group, interaction, companies="Google, Stripe", emails="a@x.com, b@x.com"
    ))
    watches = store.company_watches(1)
    assert len(watches) == 1
    watch = watches[0]
    assert watch.companies == ["Google", "Stripe"]
    assert watch.delivery == "email" and watch.emails == ["a@x.com", "b@x.com"]
    assert watch.notify_role_id is None and watch.notify_user_id is None
    assert store.watches_for_channel(10) == []  # not a channel watch
    assert "Company watch **#" in sent_text(interaction)


def test_add_command_refuses_email_delivery_without_addresses():
    store = make_store()
    group = CompanyWatchGroup(SimpleNamespace(store=store, emailer=None))
    interaction = fake_interaction()
    run(command(group, "add").callback(group, interaction, companies="Google", delivery="email"))
    assert store.company_watches(1) == []
    assert "at least one e-mail" in sent_text(interaction)


def test_add_command_rejects_bad_companies_and_bad_emails():
    store = make_store()
    group = CompanyWatchGroup(SimpleNamespace(store=store, emailer=None))
    interaction = fake_interaction()
    run(command(group, "add").callback(group, interaction, companies="x", emails="a@x.com"))
    assert store.company_watches(1) == []
    interaction = fake_interaction()
    run(command(group, "add").callback(group, interaction, companies="Google", emails="not-an-email"))
    assert store.company_watches(1) == []


def test_discord_watch_with_mentions_then_edit_and_pause_resume_remove():
    store = make_store()
    group = CompanyWatchGroup(SimpleNamespace(store=store, emailer=None))
    run(command(group, "add").callback(
        group, fake_interaction(), companies="Google", delivery="discord", notify_user=SimpleNamespace(id=9),
    ))
    watch = store.company_watches(1)[0]
    assert watch.delivery == "discord" and watch.notify_user_id == 9 and watch.emails == []

    run(command(group, "edit").callback(
        group, fake_interaction(), watch_id=watch.id, companies="Stripe", delivery="both", emails="a@x.com",
    ))
    assert watch.companies == ["Stripe"] and watch.delivery == "both" and watch.emails == ["a@x.com"]

    run(command(group, "edit").callback(group, fake_interaction(), watch_id=watch.id, clear_notify_user=True))
    assert watch.notify_user_id is None

    run(command(group, "pause").callback(group, fake_interaction(), watch_id=watch.id))
    assert watch.enabled is False
    run(command(group, "resume").callback(group, fake_interaction(), watch_id=watch.id))
    assert watch.enabled is True
    run(command(group, "remove").callback(group, fake_interaction(), watch_id=watch.id))
    assert store.company_watches(1) == []


def test_companywatch_commands_do_not_touch_other_guilds_or_channel_watches():
    store = make_store()
    channel = add_channel(store)
    company = add_company(store, guild_id=2)
    group = CompanyWatchGroup(SimpleNamespace(store=store, emailer=None))
    run(command(group, "remove").callback(group, fake_interaction(guild_id=1), watch_id=company.id))
    assert store.get_watch(company.id) is not None  # wrong guild: untouched
    run(command(group, "remove").callback(group, fake_interaction(guild_id=1), watch_id=channel.id))
    assert store.get_watch(channel.id) is not None  # a channel watch is never a company watch


# ------------------------------------------------------------ bot access role


def access_interaction(*, perms=None, role_ids=(), store=None, guild_id=1):
    interaction = fake_interaction(guild_id=guild_id)
    interaction.permissions = perms or discord.Permissions.none()
    interaction.user.roles = [SimpleNamespace(id=r) for r in role_ids]
    interaction.client = SimpleNamespace(store=store)
    return interaction


def test_access_role_round_trips_through_the_store():
    store = make_store()
    assert store.access_role_id(1) is None
    run(store.set_access_role(1, 77))
    assert store.access_role_id(1) == 77 and store.access_role_id(2) is None
    reloaded = Store(store.backend)
    run(reloaded.start())
    assert reloaded.access_role_id(1) == 77
    run(reloaded.set_access_role(1, None))
    assert reloaded.access_role_id(1) is None
    again = Store(store.backend)
    run(again.start())
    assert again.access_role_id(1) is None


def test_role_holders_get_access_whatever_their_permissions():
    store = make_store()
    run(store.set_access_role(1, 77))
    for permission in ("manage_channels", "manage_guild"):
        assert has_bot_access(access_interaction(role_ids=[5, 77], store=store), permission)
        assert not has_bot_access(access_interaction(role_ids=[5], store=store), permission)


def test_permissions_still_work_and_no_role_set_means_permissions_only():
    store = make_store()
    channel_staff = access_interaction(perms=discord.Permissions(manage_channels=True), store=store)
    assert has_bot_access(channel_staff, "manage_channels")
    assert not has_bot_access(channel_staff, "manage_guild")  # Manage Channels is not Manage Server
    assert has_bot_access(access_interaction(perms=discord.Permissions(administrator=True), store=store), "manage_guild")
    assert not has_bot_access(access_interaction(role_ids=[77], store=store), "manage_channels")  # nothing set


def test_access_role_is_per_server():
    store = make_store()
    run(store.set_access_role(1, 77))
    assert not has_bot_access(access_interaction(role_ids=[77], store=store, guild_id=2), "manage_guild")


def test_every_management_command_uses_the_staff_check_but_listing_and_jobs_stay_open():
    store = make_store()
    run(store.set_access_role(1, 77))
    bot = SimpleNamespace(store=store, emailer=None)
    watch, company = WatchGroup(bot), CompanyWatchGroup(bot)
    holder = access_interaction(role_ids=[77], store=store)
    stranger = access_interaction(role_ids=[5], store=store)
    for group in (watch, company):
        for name in ("add", "edit", "pause", "resume", "remove"):
            checks = group.get_command(name).checks
            assert len(checks) == 1
            assert run(checks[0](holder)) is True
            try:
                run(checks[0](stranger))
            except discord.app_commands.MissingPermissions:
                pass
            else:  # pragma: no cover
                raise AssertionError(f"{name} let a stranger in")
        assert group.get_command("list").checks == []


def test_botaccess_commands_set_show_and_clear_the_role():
    store = make_store()
    group = BotAccessGroup(SimpleNamespace(store=store, emailer=None))
    role = MagicMock()
    role.id = 77
    role.is_default.return_value = False

    run(group.get_command("set").callback(group, fake_interaction(), role=role))
    assert store.access_role_id(1) == 77

    shown = fake_interaction()
    shown.guild = MagicMock()
    shown.guild.get_role.return_value = role
    run(group.get_command("show").callback(group, shown))
    assert "Access role" in sent_text(shown)

    run(group.get_command("clear").callback(group, fake_interaction()))
    assert store.access_role_id(1) is None


def test_botaccess_refuses_everyone_and_reports_a_deleted_role():
    store = make_store()
    group = BotAccessGroup(SimpleNamespace(store=store, emailer=None))
    everyone = MagicMock()
    everyone.id = 1
    everyone.is_default.return_value = True
    run(group.get_command("set").callback(group, fake_interaction(), role=everyone))
    assert store.access_role_id(1) is None

    run(store.set_access_role(1, 88))
    shown = fake_interaction()
    shown.guild = MagicMock()
    shown.guild.get_role.return_value = None  # the role was deleted in Discord
    run(group.get_command("show").callback(group, shown))
    assert "no longer exists" in sent_text(shown)
