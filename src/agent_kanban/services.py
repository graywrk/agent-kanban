"""Business logic shared by REST routes and MCP tools.

Authorization rule (spec §5.3): mutations require task.claimed_by == calling agent.
We raise PermissionError on violation so callers can map to HTTP 403 / MCP error.
"""
from datetime import UTC, datetime
from pathlib import Path
from typing import Optional

from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from agent_kanban.events import event_bus
from agent_kanban.git import GitError, collect_diff, collect_diffstats, resolve_base_branch
from agent_kanban.models import (
    Artifact,
    Comment,
    ProgressEvent,
    Project,
    Task,
    TaskPriority,
    TaskStatus,
)
from agent_kanban.schemas import (
    ArtifactCreate,
    ClaimResult,
    ProgressCreate,
    ProjectCreate,
    ProjectUpdate,
    TaskCreate,
    TaskRead,
    TaskUpdate,
)


def _to_task_read(task: Task) -> TaskRead:
    # ClaimResult.task is typed TaskRead; bridge ORM -> schema explicitly.
    return TaskRead.model_validate(task, from_attributes=True)


def _check_claimer(task: Task, agent: str) -> None:
    if task.claimed_by != agent:
        raise PermissionError(
            f"task {task.id} is claimed by {task.claimed_by!r}, not {agent!r}"
        )


def _is_path_allowed(path: str, allowed_roots: list[str]) -> bool:
    p = Path(path).expanduser().resolve()
    for root in allowed_roots:
        try:
            p.relative_to(Path(root).expanduser().resolve())
            return True
        except ValueError:
            continue
    return False


async def _publish_task_event(channel: str, evt_type: str, task: Task) -> None:
    payload = {
        "type": evt_type,
        "task_id": task.id,
        "status": task.status.value if isinstance(task.status, TaskStatus) else task.status,
    }
    await event_bus.publish(channel, payload)
    await event_bus.publish(f"task:{task.id}", payload)


# ---- Task CRUD ----
async def create_task(session: AsyncSession, data: TaskCreate) -> Task:
    task = Task(**data.model_dump())
    session.add(task)
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_created", task)
    return task


async def update_task(session: AsyncSession, task_id: int, data: TaskUpdate) -> Task:
    task = await session.get(Task, task_id)
    if task is None:
        raise ValueError(f"task {task_id} not found")
    changes = data.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(task, k, v)
    task.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_updated", task)
    return task


def _assigned_to_or_open(agent: Optional[str]):
    """SQLAlchemy filter: task is unassigned OR assigned to the given agent.

    When ``agent`` is None (the REST/UI path), returns no filter — the board
    shows every task to the human operator regardless of assignment.
    """
    if agent is None:
        return None
    return (Task.assigned_to.is_(None)) | (Task.assigned_to == agent)


def _priority_rank() -> "case":
    """SQL ordering expression: critical first, then high, medium, low."""
    return case(
        (Task.priority == TaskPriority.CRITICAL, 0),
        (Task.priority == TaskPriority.HIGH, 1),
        (Task.priority == TaskPriority.MEDIUM, 2),
        else_=3,
    )


def _preference_rank(agent: Optional[str]) -> Optional["case"]:
    """SQL ordering expression for the soft preferred_model hint.

    Tasks preferring the given agent come first, then neutral tasks (no
    preference), then tasks preferring someone else. Returns None when there
    is no agent context, in which case preference plays no role.
    """
    if agent is None:
        return None
    return case(
        (Task.preferred_model == agent, 0),
        (Task.preferred_model.is_(None), 1),
        else_=2,
    )


async def list_tasks(
    session: AsyncSession,
    status: Optional[TaskStatus] = None,
    tags_any: Optional[list[str]] = None,
    agent: Optional[str] = None,
    project_id: Optional[int] = None,
) -> list[Task]:
    """List tasks. When ``agent`` is given (MCP path), only tasks that are
    unassigned OR assigned to that agent are returned — hard-assignment hiding.
    The UI path (agent=None) sees everything. ``project_id`` narrows to one
    project when given."""
    stmt = select(Task).order_by(Task.sort_order, Task.created_at)
    if status is not None:
        stmt = stmt.where(Task.status == status)
    if project_id is not None:
        stmt = stmt.where(Task.project_id == project_id)
    assigned_filter = _assigned_to_or_open(agent)
    if assigned_filter is not None:
        stmt = stmt.where(assigned_filter)
    result = await session.execute(stmt)
    tasks = result.scalars().all()
    if tags_any:
        tasks = [t for t in tasks if any(tag in t.tags for tag in tags_any)]
    return list(tasks)


async def get_task(session: AsyncSession, task_id: int, agent: Optional[str] = None) -> Task:
    stmt = select(Task).where(Task.id == task_id)
    visibility = _assigned_to_or_open(agent)
    if visibility is not None:
        stmt = stmt.where(visibility)
    task = (await session.execute(stmt)).scalar_one_or_none()
    if task is None:
        raise ValueError(f"task {task_id} not found")
    return task


async def get_next_task(
    session: AsyncSession,
    tags_any: Optional[list[str]],
    tags_all: Optional[list[str]],
    exclude_tags: Optional[list[str]],
    agent: Optional[str] = None,
) -> Optional[Task]:
    """Return the next READY task. Ordering: tasks preferring this agent
    first, then neutral tasks, then tasks preferring another agent; within
    each group by priority (critical first), then sort_order, then oldest.
    When ``agent`` is given (MCP path), only tasks unassigned OR assigned to
    that agent are eligible — other agents' reserved tasks are invisible."""
    stmt = select(Task).where(Task.status == TaskStatus.READY)
    assigned_filter = _assigned_to_or_open(agent)
    if assigned_filter is not None:
        stmt = stmt.where(assigned_filter)
    order_by = []
    pref_rank = _preference_rank(agent)
    if pref_rank is not None:
        order_by.append(pref_rank)
    order_by.extend([_priority_rank(), Task.sort_order, Task.created_at])
    stmt = stmt.order_by(*order_by)
    result = await session.execute(stmt)
    for task in result.scalars():
        if tags_any and not any(t in task.tags for t in tags_any):
            continue
        if tags_all and not all(t in task.tags for t in tags_all):
            continue
        if exclude_tags and any(t in task.tags for t in exclude_tags):
            continue
        return task
    return None


# ---- Claiming ----
async def claim_task(session: AsyncSession, task_id: int, agent: str) -> ClaimResult:
    # Pre-check the hard-assignment guard so we can return a precise reason
    # ("reserved for X") instead of the generic "not ready" below. The atomic
    # UPDATE additionally enforces it, so there's no TOCTOU window.
    existing = await session.get(Task, task_id)
    if existing is not None and existing.assigned_to and existing.assigned_to != agent:
        return ClaimResult(
            ok=False,
            reason=f"task is reserved for {existing.assigned_to!r}",
            task=None,
        )
    # Atomic conditional update: only flips if status is still READY.
    stmt = (
        update(Task)
        .where(Task.id == task_id, Task.status == TaskStatus.READY, _assigned_to_or_open(agent))
        .values(
            status=TaskStatus.IN_PROGRESS,
            claimed_by=agent,
            claimed_at=datetime.now(UTC).replace(tzinfo=None),
            updated_at=datetime.now(UTC).replace(tzinfo=None),
        )
        .returning(Task.id)
    )
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        # Either doesn't exist, no longer READY, or (edge case above) reserved.
        task = await session.get(Task, task_id)
        if task is None:
            return ClaimResult(ok=False, reason="task not found")
        return ClaimResult(
            ok=False,
            reason=f"task is {task.status.value}, not ready",
            task=None,
        )
    await session.commit()
    task = await session.get(Task, task_id)
    assert task is not None
    await _publish_task_event("board", "task_claimed", task)
    return ClaimResult(ok=True, task=_to_task_read(task))


_ACTIVE_CLAIM_STATES = (TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED, TaskStatus.REVIEW)


async def _transition_claimed_task(
    session: AsyncSession,
    task: Task,
    agent: str,
    target: TaskStatus,
    *,
    clear_claim: bool = False,
) -> Task:
    """Change status only if the observed claim and task state still hold."""
    _check_claimer(task, agent)
    if task.status not in _ACTIVE_CLAIM_STATES:
        raise ValueError("task does not have an active claim")
    changes = {"status": target, "updated_at": datetime.now(UTC).replace(tzinfo=None)}
    if clear_claim:
        changes.update(claimed_by=None, claimed_at=None)
    stmt = (
        update(Task)
        .where(
            Task.id == task.id,
            Task.claimed_by == agent,
            Task.status == task.status,
            Task.claimed_at.is_not_distinct_from(task.claimed_at),
            Task.updated_at == task.updated_at,
            _assigned_to_or_open(agent),
        )
        .values(**changes)
        .returning(Task)
    )
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    updated = result.scalar_one_or_none()
    if updated is None:
        raise ValueError("task changed; reload it before retrying")
    return updated


async def release_task(session: AsyncSession, task_id: int, agent: str) -> Task:
    """Give an actively claimed task back to the ready pool."""
    task = await get_task(session, task_id)
    task = await _transition_claimed_task(session, task, agent, TaskStatus.READY, clear_claim=True)
    await session.commit()
    await _publish_task_event("board", "task_released", task)
    return task


async def cancel_task(session: AsyncSession, task_id: int, agent: str) -> Task:
    """Cancel an actively claimed task."""
    task = await get_task(session, task_id)
    task = await _transition_claimed_task(session, task, agent, TaskStatus.CANCELLED)
    await session.commit()
    await _publish_task_event("board", "task_cancelled", task)
    return task


# ---- Progress ----
async def post_progress(
    session: AsyncSession, task_id: int, data: ProgressCreate
) -> ProgressEvent:
    task = await get_task(session, task_id)
    _check_claimer(task, data.agent)
    payload: dict = {"content": data.content}
    if data.kind.value == "artifact_ref" and data.artifact:
        # Copy so we can mutate; data.artifact is the agent-supplied dict.
        payload["artifact"] = dict(data.artifact)
        # Look up the most recent Artifact row for this task + path so the UI
        # can fetch the file via /api/artifacts/{id}/content. Never raises — a
        # select won't fail; if no row matches, the payload is left as-is and
        # the UI falls back to the file:/// path.
        art_path = data.artifact.get("path")
        if art_path:
            stmt = (
                select(Artifact)
                .where(Artifact.task_id == task_id, Artifact.path == art_path)
                .order_by(Artifact.id.desc())
                .limit(1)
            )
            result = await session.execute(stmt)
            row = result.scalars().first()
            if row is not None:
                payload["artifact"]["id"] = row.id
    blocked = False
    if data.kind.value == "status_change" and data.status:
        payload["status"] = data.status
        if data.status.get("to") == "blocked":
            task = await _transition_claimed_task(session, task, data.agent, TaskStatus.BLOCKED)
            blocked = True
    ev = ProgressEvent(
        task_id=task_id,
        agent=data.agent,
        kind=data.kind,
        payload=payload,
    )
    session.add(ev)
    await session.commit()
    await session.refresh(ev)
    if blocked:
        # Lifecycle event fans out to the board channel AND task:{id}. Skip the
        # redundant task-channel "progress" publish below so subscribers see a
        # single authoritative "task_blocked" event for this transition.
        await session.refresh(task)
        await _publish_task_event("board", "task_blocked", task)
        return ev
    await event_bus.publish(
        f"task:{task_id}",
        {"type": "progress", "event_id": ev.id, "kind": ev.kind.value},
    )
    return ev


async def complete_task(
    session: AsyncSession, task_id: int, agent: str, summary: Optional[str] = None
) -> Task:
    task = await get_task(session, task_id)
    task = await _transition_claimed_task(session, task, agent, TaskStatus.DONE)
    if summary:
        session.add(
            ProgressEvent(
                task_id=task_id,
                agent=agent,
                kind="text",
                payload={"content": summary},
            )
        )
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_completed", task)
    return task


async def _maybe_collect_review_diff(
    session: AsyncSession, task: Task, agent: str
) -> None:
    """Best-effort: if the task has repo_path + branch + a resolvable base,
    collect the diff and store it as a progress_event(kind=diff). On git
    failure, store a kind=error event so the user sees what went wrong.
    Never raises — review must succeed regardless of git.
    """
    if not task.repo_path or not task.branch:
        return
    base = await resolve_base_branch(session, task)
    if base is None:
        return
    # Collect the unified diff — failure here means we can't render anything.
    try:
        diff_text = await collect_diff(task.repo_path, base, task.branch)
    except GitError as exc:
        session.add(
            ProgressEvent(
                task_id=task.id,
                agent=agent,
                kind="error",
                payload={"content": f"diff collection failed: {exc}"},
            )
        )
        return
    except Exception as exc:  # defensive: never break review on a git surprise
        session.add(
            ProgressEvent(
                task_id=task.id,
                agent=agent,
                kind="error",
                payload={"content": f"diff collection raised {type(exc).__name__}: {exc}"},
            )
        )
        return

    # Collect per-file stats — failure here degrades to empty stats, not a lost diff.
    try:
        diffstats = await collect_diffstats(task.repo_path, base, task.branch)
    except Exception:
        diffstats = []

    files = [s["path"] for s in diffstats]
    stats = {
        s["path"]: (
            f"+{s['added']} -{s['deleted']}" if s["added"] >= 0 and s["deleted"] >= 0
            else "binary"
        )
        for s in diffstats
    }
    session.add(
        ProgressEvent(
            task_id=task.id,
            agent=agent,
            kind="diff",
            payload={"content": diff_text, "files": files, "stats": stats},
        )
    )


async def request_review(
    session: AsyncSession, task_id: int, agent: str, summary: Optional[str] = None
) -> Task:
    task = await get_task(session, task_id)
    task = await _transition_claimed_task(session, task, agent, TaskStatus.REVIEW)
    if summary:
        session.add(
            ProgressEvent(
                task_id=task_id,
                agent=agent,
                kind="text",
                payload={"content": summary},
            )
        )
    # Phase 3: best-effort diff auto-collection.
    await _maybe_collect_review_diff(session, task, agent)
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_review_requested", task)
    return task


async def set_task_branch(
    session: AsyncSession, task_id: int, agent: str, branch: str
) -> Task:
    task = await get_task(session, task_id)
    _check_claimer(task, agent)
    task.branch = branch
    task.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_updated", task)
    return task


async def set_task_pr(
    session: AsyncSession,
    task_id: int,
    agent: str,
    pr_url: str,
    pr_status: str,
) -> Task:
    task = await get_task(session, task_id)
    _check_claimer(task, agent)
    task.pr_url = pr_url
    task.pr_status = pr_status
    task.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.commit()
    await session.refresh(task)
    await _publish_task_event("board", "task_updated", task)
    return task


# ---- Comments ----
async def list_comments(
    session: AsyncSession,
    task_id: int,
    since_id: Optional[int],
    mark_seen_by: Optional[str],
    agent: Optional[str] = None,
) -> list[Comment]:
    stmt = select(Comment).where(Comment.task_id == task_id)
    visibility = _assigned_to_or_open(agent)
    if visibility is not None:
        stmt = stmt.join(Task, Task.id == Comment.task_id).where(visibility)
    if since_id is not None:
        stmt = stmt.where(Comment.id > since_id)
    # Unseen first.
    stmt = stmt.order_by(Comment.seen_by_agent.asc(), Comment.id.asc())
    result = await session.execute(stmt)
    comments = list(result.scalars())
    if mark_seen_by is not None:
        # seen_by_agent is a read-receipt for messages TO the agent. The reading
        # agent should not mark its own comments as "seen by itself" — they were
        # authored by it, never "unseen" from its perspective.
        for c in comments:
            if not c.seen_by_agent and c.author != mark_seen_by:
                c.seen_by_agent = True
        await session.commit()
    return comments


async def post_comment(
    session: AsyncSession, task_id: int, author: str, content: str
) -> Comment:
    c = Comment(task_id=task_id, author=author, content=content)
    session.add(c)
    await session.commit()
    await session.refresh(c)
    await event_bus.publish(
        f"task:{task_id}",
        {"type": "comment", "comment_id": c.id, "author": author},
    )
    return c


async def post_comment_with_status(
    session: AsyncSession,
    task_id: int,
    author: str,
    content: str,
    target_status: Optional[TaskStatus],
) -> Comment:
    """Post a comment and optionally transition the task status, atomically.

    Both the comment insert and the status update commit together. If the
    status update fails, the comment is not persisted either.
    """
    # Validate task exists.
    task = await get_task(session, task_id)
    # Insert comment (no commit yet).
    c = Comment(task_id=task_id, author=author, content=content)
    session.add(c)
    # Apply status transition if any.
    if target_status is not None:
        task.status = target_status
        task.updated_at = datetime.now(UTC).replace(tzinfo=None)
    # Single commit for both.
    await session.commit()
    await session.refresh(c)
    await event_bus.publish(
        f"task:{task_id}",
        {"type": "comment", "comment_id": c.id, "author": author},
    )
    if target_status is not None:
        await _publish_task_event("board", "task_updated", task)
    return c


# ---- Artifacts ----
async def post_artifact(
    session: AsyncSession, task_id: int, data: ArtifactCreate
) -> Artifact:
    task = await get_task(session, task_id)
    _check_claimer(task, data.agent)
    allowed_roots = [
        Path.home() / ".agent-kanban" / "artifacts" / str(task_id),
    ]
    if task.repo_path:
        allowed_roots.append(task.repo_path)
    if not _is_path_allowed(data.path, [str(r) for r in allowed_roots]):
        raise ValueError(
            f"artifact path {data.path!r} is not inside an allowed root"
        )
    # NOTE: ArtifactCreate carries `agent` for authorization, but the Artifact
    # table has no agent column — drop it before constructing the ORM object.
    art = Artifact(task_id=task_id, **data.model_dump(exclude={"agent"}))
    session.add(art)
    await session.commit()
    await session.refresh(art)
    return art


# ---- Projects ----
async def list_projects(session: AsyncSession) -> list[Project]:
    result = await session.execute(select(Project).order_by(Project.created_at))
    return list(result.scalars())


async def create_project(session: AsyncSession, data: ProjectCreate) -> Project:
    project = Project(**data.model_dump())
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project


async def update_project(
    session: AsyncSession, project_id: int, data: ProjectUpdate
) -> Project:
    project = await session.get(Project, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    changes = data.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(project, k, v)
    await session.commit()
    await session.refresh(project)
    return project


# ---- Progress / Artifact reads (shared by REST and MCP) ----
async def list_progress_events(
    session: AsyncSession,
    task_id: int,
    since_id: Optional[int] = None,
    agent: Optional[str] = None,
) -> list[ProgressEvent]:
    stmt = (
        select(ProgressEvent)
        .where(ProgressEvent.task_id == task_id)
        .order_by(ProgressEvent.created_at, ProgressEvent.id)
    )
    visibility = _assigned_to_or_open(agent)
    if visibility is not None:
        stmt = stmt.join(Task, Task.id == ProgressEvent.task_id).where(visibility)
    if since_id is not None:
        stmt = stmt.where(ProgressEvent.id > since_id)
    result = await session.execute(stmt)
    return list(result.scalars())


async def list_artifacts_for_task(
    session: AsyncSession, task_id: int, agent: Optional[str] = None
) -> list[Artifact]:
    stmt = select(Artifact).where(Artifact.task_id == task_id).order_by(Artifact.id)
    visibility = _assigned_to_or_open(agent)
    if visibility is not None:
        stmt = stmt.join(Task, Task.id == Artifact.task_id).where(visibility)
    result = await session.execute(stmt)
    return list(result.scalars())
