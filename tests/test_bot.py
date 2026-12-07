from conftest import make_job, run
from jobbot.bot import JobBot
from jobbot.config import Settings
from jobbot.formatting import chunk_embeds, job_embed
from jobbot.http import HttpClient
from jobbot.service import JobService
from jobbot.store import MemoryBackend, Store


def make_bot():
    store = Store(MemoryBackend())
    run(store.start())
    settings = Settings(discord_token="x", enabled_sources=[])
    return JobBot(settings, store, JobService([]), HttpClient())


def test_commands_are_registered():
    bot = make_bot()

    async def check():
        names = {c.name for c in bot.tree.get_commands()}
        assert names == {"watch", "companywatch", "botaccess", "jobs", "botstatus"}
        access = next(c for c in bot.tree.get_commands() if c.name == "botaccess")
        assert {c.name for c in access.commands} == {"set", "clear", "show"}
        # Only /botaccess is hidden by permission; the others rely on the staff_only check so that
        # the bot access role can see them.
        assert access.default_permissions is not None and access.default_permissions.manage_guild
        for name in ("watch", "companywatch"):
            group = next(c for c in bot.tree.get_commands() if c.name == name)
            assert group.default_permissions is None
        company = next(c for c in bot.tree.get_commands() if c.name == "companywatch")
        assert {c.name for c in company.commands} == {"add", "edit", "list", "remove", "pause", "resume"}
        company_add = next(c for c in company.commands if c.name == "add")
        assert {"companies", "delivery", "emails", "notify_role", "notify_user"} <= {
            p.name for p in company_add.parameters
        }
        watch = next(c for c in bot.tree.get_commands() if c.name == "watch")
        assert {c.name for c in watch.commands} == {"add", "edit", "list", "remove", "pause", "resume"}
        add = next(c for c in watch.commands if c.name == "add")
        params = {p.name for p in add.parameters}
        assert {"role", "yoe_min", "yoe_max", "location", "workplace", "notify_role", "emails"} <= params
        edit = next(c for c in watch.commands if c.name == "edit")
        assert {
            "watch_id", "role", "yoe_min", "yoe_max", "location", "workplace",
            "notify_role", "clear_notify_role", "emails",
        } <= {p.name for p in edit.parameters}
        jobs_cmd = next(c for c in bot.tree.get_commands() if c.name == "jobs")
        assert "emails" not in {p.name for p in jobs_cmd.parameters}
        jobs = next(c for c in bot.tree.get_commands() if c.name == "jobs")
        assert {"since", "role", "yoe_min", "yoe_max", "location", "workplace"} <= {
            p.name for p in jobs.parameters
        }
        await bot.web.close()

    run(check())


def test_embed_contains_the_essentials():
    job = make_job(title="Backend Engineer", company="Zeta", location="Bengaluru", yoe_min=3, yoe_max=5)
    embed = job_embed(job)
    assert embed.title == "Backend Engineer" and embed.url == job.url
    assert "Zeta" in embed.description and "3-5 yrs" in embed.description
    assert embed.footer.text == "via Test"


def test_embeds_are_sent_ten_at_a_time():
    embeds = [job_embed(make_job(job_id=str(i))) for i in range(23)]
    assert [len(g) for g in chunk_embeds(embeds)] == [10, 10, 3]
