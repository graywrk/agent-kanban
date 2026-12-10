"""Task organization: priority + preferred_model ordering, created_by,
project filter, and the new MCP tools (create/update/release/cancel,
projects, progress/artifact reads) and the project PATCH route.
"""
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from agent_kanban.mcp_server import mcp
from agent_kanban.models import Artifact, Comment, ProgressEvent, Task, TaskPriority, TaskStatus
from agent_kanban.schemas import TaskCreate
from agent_kanban.services import (
    cancel_task,
    create_task,
    get_next_task,
    release_task,
)

from tests.test_mcp_server import _to_dict


@pytest.fixture(autouse=True)
def _bind_mcp_to_test_db(db_url):
    """Make mcp_server resolve sessions to the per-test throwaway DB.

    Same fixture as test_mcp_server.py: mcp_server resolves the engine from
    current settings on each call; db_url set DATABASE_URL, clearing the
    lru_cache makes the next get_settings() return the test URL.
    """
    from agent_kanban.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _make_task(
    session,
    title: str,
    *,
    status: TaskStatus = TaskStatus.READY,
    priority: TaskPriority = TaskPriority.MEDIUM,
    preferred_model: str | None = None,
    project_id: int | None = None,
    assigned_to: str | None = None,
) -> Task:
    task = Task(
        title=title,
        status=status,
        priority=priority,
        preferred_model=preferred_model,
        project_id=project_id,
        assigned_to=assigned_to,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


# ---- get_next_task ordering ----


async def test_next_task_priority_order_beats_age(session):
    """A newer critical task beats an older medium one."""
    old_medium = await _make_task(session, "old medium")
    new_critical = await _make_task(session, "new critical", priority=TaskPriority.CRITICAL)
    nxt = await get_next_task(session, None, None, None, agent="codex")
    assert nxt is new_critical
    nxt2 = await get_next_task(session, None, None, None, agent=None)
    assert nxt2 is new_critical
    assert old_medium.status == TaskStatus.READY


async def test_next_task_prefers_matching_agent_then_neutral(session):
    """Preference rank: match first, then neutral, then mismatched. None of
    the three groups hide behind another."""
    await _make_task(session, "wants hermes", preferred_model="hermes")
    await _make_task(session, "neutral")
    await _make_task(session, "wants codex", preferred_model="codex")
    order = []
    for _ in range(3):
        t = await get_next_task(session, None, None, None, agent="codex")
        order.append(t.title)
        t.status = TaskStatus.IN_PROGRESS
        await session.commit()
    assert order == ["wants codex", "neutral", "wants hermes"]


async def test_next_task_priority_within_preference_group(session):
    """Priority orders inside each preference group."""
    await _make_task(session, "match low", priority=TaskPriority.LOW, preferred_model="codex")
    await _make_task(session, "match high", priority=TaskPriority.HIGH, preferred_model="codex")
    first = await get_next_task(session, None, None, None, agent="codex")
    assert first.title == "match high"


async def test_next_task_priority_full_rank_order(session):
    """critical > high > medium > low, oldest-first inside one rank."""
    await _make_task(session, "low", priority=TaskPriority.LOW)
    await _make_task(session, "medium", priority=TaskPriority.MEDIUM)
    await _make_task(session, "high", priority=TaskPriority.HIGH)
    await _make_task(session, "critical", priority=TaskPriority.CRITICAL)
    order = []
    for _ in range(4):
        t = await get_next_task(session, None, None, None, agent=None)
        order.append(t.title)
        t.status = TaskStatus.IN_PROGRESS
        await session.commit()
    assert order == ["critical", "high", "medium", "low"]


# ---- release_task / cancel_task services ----


async def test_release_task_returns_to_ready(session):
    task = await _make_task(session, "t")
    claim = await session.get(Task, task.id)
    claim.status = TaskStatus.IN_PROGRESS
    claim.claimed_by = "codex"
    await session.commit()

    released = await release_task(session, task.id, "codex")
    assert released.status == TaskStatus.READY
    assert released.claimed_by is None
    assert released.claimed_at is None


async def test_release_task_rejects_non_claimer(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()
    with pytest.raises(PermissionError):
        await release_task(session, task.id, "hermes")


async def test_cancel_task_sets_cancelled(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()
    cancelled = await cancel_task(session, task.id, "codex")
    assert cancelled.status == TaskStatus.CANCELLED


async def test_cancel_task_rejects_non_claimer(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()
    with pytest.raises(PermissionError):
        await cancel_task(session, task.id, "hermes")


async def test_status_change_does_not_overwrite_newer_release(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()
    task_id = task.id

    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    async with factory() as other:
        await release_task(other, task_id, "codex")

    # The first session still holds the previous version of the ORM row.
    with pytest.raises((ValueError, PermissionError)):
        await cancel_task(session, task_id, "codex")
    await session.refresh(task)
    assert task.status == TaskStatus.READY
    assert task.claimed_by is None


@pytest.mark.parametrize("transition", [release_task, cancel_task])
async def test_terminal_task_status_is_preserved(session, transition):
    task = await _make_task(session, "done", status=TaskStatus.DONE)
    task.claimed_by = "codex"
    await session.commit()
    with pytest.raises(ValueError, match="active claim"):
        await transition(session, task.id, "codex")
    await session.refresh(task)
    assert task.status == TaskStatus.DONE


# ---- MCP create_task / update_task ----


async def test_mcp_create_task_sets_created_by_and_fields(session):
    result = await mcp.call_tool(
        "create_task",
        {
            "agent": "codex",
            "title": "filed by agent",
            "description": "found a bug",
            "priority": "high",
            "preferred_model": "glm",
        },
    )
    task = _to_dict(result)
    assert task["created_by"] == "codex"
    assert task["priority"] == "high"
    assert task["preferred_model"] == "glm"
    assert task["status"] == "todo"
    row = await session.get(Task, task["id"])
    assert row.created_by == "codex"
    assert row.priority == TaskPriority.HIGH


async def test_mcp_create_task_rejects_wrong_agent(session):
    with pytest.raises(Exception):
        await mcp.call_tool(
            "create_task", {"agent": "not-codex", "title": "x"}
        )


async def test_mcp_update_task_claimer_can_edit(session):
    task = await create_task(session, TaskCreate(title="t"))
    task.status = TaskStatus.IN_PROGRESS
    task.claimed_by = "codex"
    await session.commit()

    result = await mcp.call_tool(
        "update_task",
        {"task_id": task.id, "agent": "codex", "priority": "critical", "title": "renamed"},
    )
    updated = _to_dict(result)
    assert updated["priority"] == "critical"
    assert updated["title"] == "renamed"


async def test_mcp_update_task_rejects_non_claimer(session):
    task = await create_task(session, TaskCreate(title="t"))
    task.status = TaskStatus.IN_PROGRESS
    task.claimed_by = "hermes"
    await session.commit()
    with pytest.raises(Exception):
        await mcp.call_tool(
            "update_task", {"task_id": task.id, "agent": "codex", "title": "nope"}
        )


# ---- MCP release/cancel/projects/reads ----


async def test_mcp_release_task_roundtrip(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()

    result = await mcp.call_tool(
        "release_task", {"task_id": task.id, "agent": "codex"}
    )
    released = _to_dict(result)
    assert released["status"] == "ready"
    assert released["claimed_by"] is None


async def test_mcp_cancel_task_roundtrip(session):
    task = await _make_task(session, "t", status=TaskStatus.IN_PROGRESS)
    task.claimed_by = "codex"
    await session.commit()

    result = await mcp.call_tool(
        "cancel_task", {"task_id": task.id, "agent": "codex"}
    )
    assert _to_dict(result)["status"] == "cancelled"


async def test_mcp_projects_list_and_create(session):
    created = _to_dict(
        await mcp.call_tool(
            "create_project",
            {"agent": "codex", "name": "PlastShop", "repo_path": "/srv/repos/ps"},
        )
    )
    assert created["name"] == "PlastShop"
    listed = _to_dict(await mcp.call_tool("list_projects", {}))
    assert [p["name"] for p in listed] == ["PlastShop"]


async def test_mcp_get_task_and_list_progress(session):
    task = await create_task(session, TaskCreate(title="t"))
    got = _to_dict(await mcp.call_tool("get_task", {"task_id": task.id}))
    assert got["id"] == task.id
    missing = _to_dict(await mcp.call_tool("get_task", {"task_id": 99999}))
    assert missing is None
    events = _to_dict(await mcp.call_tool("list_progress", {"task_id": task.id}))
    assert events == []


async def test_mcp_list_artifacts_empty(session):
    task = await create_task(session, TaskCreate(title="t"))
    arts = _to_dict(await mcp.call_tool("list_artifacts", {"task_id": task.id}))
    assert arts == []


async def test_mcp_list_tasks_project_filter(session):
    proj = _to_dict(
        await mcp.call_tool("create_project", {"agent": "codex", "name": "p1"})
    )
    await _make_task(session, "in project", project_id=proj["id"])
    await _make_task(session, "no project")
    listed = _to_dict(
        await mcp.call_tool("list_tasks", {"project_id": proj["id"]})
    )
    assert [t["title"] for t in listed] == ["in project"]


@pytest.mark.parametrize("assignment", [None, "codex", "hermes"])
async def test_mcp_task_read_tools_share_assignment_policy(session, assignment):
    task = await _make_task(session, "assigned task", assigned_to=assignment)
    comment = Comment(task_id=task.id, author="user", content="note")
    session.add_all([
        ProgressEvent(task_id=task.id, agent="codex", kind="text", payload={"content": "note"}),
        Artifact(task_id=task.id, kind="log", path="/example/result.log"),
        comment,
    ])
    await session.commit()
    allowed = assignment in (None, "codex")
    args = {"task_id": task.id}
    assert bool(_to_dict(await mcp.call_tool("get_task", args))) == allowed
    for tool in ("list_progress", "list_artifacts", "get_comments"):
        rows = _to_dict(await mcp.call_tool(tool, args))
        assert len(rows) == int(allowed)
    await session.refresh(comment)
    assert comment.seen_by_agent == allowed


# ---- REST ----


async def test_rest_project_patch(authed_client, session):
    from agent_kanban.schemas import ProjectCreate
    from agent_kanban.services import create_project

    proj = await create_project(session, ProjectCreate(name="before"))
    res = await authed_client.patch(
        f"/api/projects/{proj.id}", json={"name": "after", "default_branch": "main"}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["name"] == "after"
    assert body["default_branch"] == "main"

    missing = await authed_client.patch("/api/projects/99999", json={"name": "x"})
    assert missing.status_code == 404


async def test_rest_task_create_sets_created_by_from_session(authed_client, session):
    res = await authed_client.post(
        "/api/tasks",
        json={"title": "human filed", "priority": "low", "created_by": "spoofed"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["created_by"] == "user"  # principal.agent_name for sessions
    assert body["priority"] == "low"


async def test_rest_list_tasks_project_id_filter(authed_client, session):
    from agent_kanban.schemas import ProjectCreate
    from agent_kanban.services import create_project

    proj = await create_project(session, ProjectCreate(name="p"))
    await _make_task(session, "mine", project_id=proj.id)
    await _make_task(session, "other")
    res = await authed_client.get(f"/api/tasks?project_id={proj.id}")
    assert res.status_code == 200
    titles = [t["title"] for t in res.json()]
    assert titles == ["mine"]


async def test_board_routes_require_user_session(authed_client):
    from agent_kanban.server import create_app

    resp = await authed_client.post("/api/tokens", json={"agent_name": "codex"})
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test", headers=headers,
    ) as agent:
        assert (await agent.get("/api/me")).status_code == 200
        for path in (
            "/api/tasks", "/api/tasks/1", "/api/tasks/1/progress", "/api/progress/last",
            "/api/tasks/1/comments", "/api/artifacts/1/content",
        ):
            assert (await agent.get(path)).status_code == 403
        assert (await agent.post("/api/ws-ticket")).status_code == 403
        assert (await agent.patch("/api/projects/1", json={"name": "new"})).status_code == 403
