from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

Support = Literal["auto", "manual", "incompatible"]


@dataclass(slots=True)
class SetupContext:
    """Everything an agent needs to render and apply its configuration."""

    base_url: str
    api_key_env: str
    path_override: Path | None = None
    force: bool = False
    dry_run: bool = False
    print_only: bool = False
    wire_api: str = "responses"


@dataclass(slots=True)
class ApplyResult:
    agent: str
    action: str
    path: Path | None = None
    backup: Path | None = None
    content: str | None = None
    next_steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    message: str | None = None


class PrintOnlyAgent:
    """Manual/incompatible agents: never touch the vendor's internal storage."""

    name: str
    display_name: str
    support: Support

    def target_path(self, ctx: SetupContext) -> Path | None:
        return None

    def render(self, ctx: SetupContext) -> str:
        raise NotImplementedError

    def apply(self, ctx: SetupContext) -> ApplyResult:
        return ApplyResult(agent=self.name, action="printed", content=self.render(ctx))


@runtime_checkable
class AgentSpec(Protocol):
    name: str
    display_name: str
    support: Support

    def target_path(self, ctx: SetupContext) -> Path | None: ...

    def render(self, ctx: SetupContext) -> str: ...

    def apply(self, ctx: SetupContext) -> ApplyResult: ...


def resolve_path(default: Path, ctx: SetupContext) -> Path:
    """Honour ``--path`` without letting it leak into other agents."""
    return ctx.path_override or default


def commit_write(
    agent: str,
    path: Path,
    content: str,
    *,
    action: str = "updated",
    message: str | None = None,
) -> ApplyResult:
    """Back up an existing file, then atomically replace it.

    Callers must only invoke this when the file is really being written, so a
    backup is never created for a no-op, a dry run or a printed config.
    """
    from ..backup import atomic_write, backup_file

    backup = backup_file(path) if os.path.lexists(path) else None
    atomic_write(path, content)
    return ApplyResult(agent=agent, action=action, path=path, backup=backup, message=message)


def create_config(
    agent: str,
    path: Path,
    content: str,
    ctx: SetupContext,
    *,
    next_steps: Iterable[str] = (),
) -> ApplyResult:
    """Create a new config file, reporting ``would-create`` for ``--dry-run``."""
    steps = list(next_steps)
    if ctx.print_only:
        return ApplyResult(
            agent=agent, action="printed", path=path, content=content, next_steps=steps
        )
    if ctx.dry_run:
        return ApplyResult(agent=agent, action="would-create", path=path, next_steps=steps)
    result = commit_write(agent, path, content, action="created")
    result.next_steps = steps
    return result


def apply_overwrite(
    agent: str,
    path: Path,
    content: str,
    ctx: SetupContext,
    *,
    refusal: str,
    next_steps: Iterable[str] = (),
) -> ApplyResult:
    """Refuse an existing file unless ``--force``; otherwise back up and replace.

    Any path present via ``lexists`` counts as existing, so a dangling symlink
    is refused without ``--force`` and with ``--force`` is backed up as a link
    and replaced without ever writing to its target.
    """
    steps = list(next_steps)
    if not os.path.lexists(path):
        return create_config(agent, path, content, ctx, next_steps=steps)
    if not ctx.force:
        if ctx.print_only:
            return ApplyResult(
                agent=agent,
                action="printed",
                path=path,
                content=content,
                next_steps=steps,
                message=f"file exists; {refusal}",
            )
        if ctx.dry_run:
            return ApplyResult(
                agent=agent,
                action="would-refuse",
                path=path,
                next_steps=steps,
                message=refusal,
            )
        return ApplyResult(
            agent=agent, action="refused", path=path, next_steps=steps, error=refusal
        )
    if ctx.print_only:
        return ApplyResult(
            agent=agent, action="printed", path=path, content=content, next_steps=steps
        )
    if ctx.dry_run:
        return ApplyResult(agent=agent, action="would-update", path=path, next_steps=steps)
    result = commit_write(agent, path, content, action="updated")
    result.next_steps = steps
    return result


def finalize(
    agent: str,
    path: Path,
    original: str,
    merged: str,
    ctx: SetupContext,
    *,
    dry_run_content: str | None = None,
    message: str | None = None,
    next_steps: Iterable[str] = (),
) -> ApplyResult:
    """Report or apply an already-validated merge of an existing file."""
    steps = list(next_steps)
    if ctx.print_only:
        return ApplyResult(
            agent=agent,
            action="printed",
            path=path,
            content=merged,
            next_steps=steps,
            message=message,
        )
    changed = merged != original
    if ctx.dry_run:
        return ApplyResult(
            agent=agent,
            action="would-update" if changed else "would-noop",
            path=path,
            content=dry_run_content if changed else None,
            next_steps=steps,
            message=message,
        )
    if not changed:
        return ApplyResult(agent=agent, action="noop", path=path, next_steps=steps, message=message)
    return commit_write(agent, path, merged, action="updated", message=message)


def config_next_steps(api_key_env: str, *, restart: str) -> list[str]:
    return [
        f"export {api_key_env}=<your client API key>",
        restart,
        "The key is read from the environment; it is never written to disk.",
    ]
