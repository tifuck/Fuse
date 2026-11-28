"""The dashboard job list reads a job's retained output only for jobs this
process does not hold live, and still shows it for them."""
from app import command_jobs, db
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import make_user, quick_user
from tests.core.tools._support import new_thread


def _job(uid, tid, ident, status, out, finished=None):
    db.execute(
        "INSERT INTO command_jobs (id,user_id,host_id,host,thread_id,command,cwd,background,timeout_ms,status,"
        "`out`,out_chars,created_at,started_at,finished_at) VALUES (?,?,1,'box',?,'make','/srv',1,60000,?,?,?,?,?,?)",
        (ident, uid, tid, status, out, len(out), db.now(), db.now(), finished),
    )


def test_a_run_code_moved_to_the_background_settles_how_it_ended_and_keeps_its_own_output(fresh_db):
    from app import chat_views
    uid = quick_user()
    _, tid = new_thread(uid)
    _job(uid, tid, "codejob00001", "completed", "the run's result", finished=db.now())
    moved = "[Fuse: run_code moved to the background as job codejob00001]"
    messages = [{"tools": [{"name": "run_code", "status": "done", "background": True, "execution_status": "running",
                            "job_id": "codejob00001", "child_id": "codejob00001", "output": moved, "code": "await sh('x')"}]}]
    with db.tx() as conn:
        chat_views.settle_command_traces(conn, uid, tid, messages)
    trace = messages[0]["tools"][0]
    assert (trace["status"], trace["execution_status"], trace["output"], trace["code"]) == ("done", "completed", moved, "await sh('x')")


def test_a_job_held_by_no_live_worker_lists_its_stored_output(fresh_db):
    uid = quick_user()
    _, tid = new_thread(uid)
    db.execute(
        "INSERT INTO command_jobs (id,user_id,host_id,host,thread_id,command,cwd,background,timeout_ms,status,"
        "`out`,created_at,started_at) VALUES ('coldjob00001',?,1,'box',?,'make','/srv',1,60000,'running','half',?,?)",
        (uid, tid, db.now(), db.now()),
    )

    listed = command_jobs.list_thread_jobs(uid, tid)
    assert [(job["id"], job["output"]) for job in listed] == [("coldjob00001", "half")]


def test_a_live_job_lists_only_the_output_past_what_the_page_holds(fresh_db):
    uid = quick_user()
    _, tid = new_thread(uid)
    _job(uid, tid, "livejob00001", "running", "")
    command_jobs._live["livejob00001"] = {**dict(db.fetchone("SELECT * FROM command_jobs WHERE id='livejob00001'")), "out": "", "out_chars": 0}
    try:
        command_jobs._append_out(command_jobs._live["livejob00001"], "x" * 10 + "new")
        [job] = command_jobs.list_thread_jobs(uid, tid, {"livejob00001": 10})
        assert (job["output"], job["output_from"], job["output_retained_chars"], job["output_chars"]) == ("new", 10, 13, 13)

        # A point the retained tail no longer covers: the whole tail.
        command_jobs._append_out(command_jobs._live["livejob00001"], "y" * command_jobs.OUT_TAIL_CHARS)
        [job] = command_jobs.list_thread_jobs(uid, tid, {"livejob00001": 10})
        assert "output_from" not in job and job["output"] == "y" * command_jobs.OUT_TAIL_CHARS
    finally:
        command_jobs._live.pop("livejob00001", None)


def test_finished_jobs_the_page_holds_are_not_sent_again(fresh_db):
    uid = make_user()
    thread, tid = new_thread(uid)
    _job(uid, tid, "donejob00001", "completed", "built", finished=db.now())

    with web_client() as web:
        sign_in(web, uid)
        first = web.get(f"/chat/threads/{thread['id']}/jobs").json()
        again = web.get(f"/chat/threads/{thread['id']}/jobs?done=donejob00001").json()

    assert [(job["id"], job["output"]) for job in first["recent"]] == [("donejob00001", "built")]
    assert "out" not in first["recent"][0]
    assert again["recent"] == []


def test_the_work_read_answers_subagents_and_commands_in_one(fresh_db):
    uid = make_user()
    thread, tid = new_thread(uid)
    _job(uid, tid, "livejob00002", "running", "half")
    _job(uid, tid, "donejob00002", "completed", "built", finished=db.now())

    with web_client() as web:
        sign_in(web, uid)
        base = f"/chat/threads/{thread['id']}"
        work = web.get(f"{base}/work?done=donejob00002").json()
        jobs = web.get(f"{base}/jobs?done=donejob00002").json()
        agents = web.get(f"{base}/agents").json()
        only_jobs = web.get(f"{base}/work?agents=0").json()
        only_agents = web.get(f"{base}/work?jobs=0").json()

    # A running job's clock moves between the reads; what it is does not.
    listed = lambda answer: [(job["id"], job["output"]) for job in answer["jobs"]]  # noqa: E731
    assert listed(work) == listed(jobs) == [("livejob00002", "half")]
    assert (work["jobs_live"], work["recent"], work["agents"], work["agents_live"]) == \
        (jobs["live_count"], jobs["recent"], agents["agents"], agents["live_count"]) == (1, [], [], 0)
    assert set(only_jobs) == {"jobs", "jobs_live", "recent"} and set(only_agents) == {"agents", "agents_live"}
