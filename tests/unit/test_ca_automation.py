from zoneinfo import ZoneInfo

from scripts.configure_ca_automation import desired_jobs


def test_canadian_source_jobs_keep_national_and_ontario_sources_separate():
    jobs = desired_jobs()
    assert len({(j["country_code"], j["source"]) for j in jobs.values()}) == len(jobs)
    assert all(j["source"] != "all" and not j["fill_missing"] for j in jobs.values())
    for job in jobs.values():
        ZoneInfo(job["timezone"])
        assert job["enabled"]
    assert jobs["ca-on-pho-daily"]["source"] == "pho_idto_monthly"
    assert jobs["ca-on-pho-daily"]["daily_time"] == "09:35"
    assert jobs["ca-phac-measles-daily"]["country_code"] == "CA"


def test_default_schedule_rollout_is_limited_to_current_national_and_ontario_sources():
    jobs = desired_jobs()
    assert set(jobs) == {
        "ca-cndss-daily", "ca-phac-respiratory-daily", "ca-phac-measles-daily", "ca-on-pho-daily",
    }
