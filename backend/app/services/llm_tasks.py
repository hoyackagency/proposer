"""A fixed sequence of model calls, one per task, each straight to a Hermes profile (WS14: CrewAI retired).

Every crew Proposer ran was tool-less and sequential with one model call per task, so a task is a persona (the
system message) plus a description, the expected output and the raw replies of the earlier tasks it names (the user
message). The words mirror the framing CrewAI sent, so the model sees the same instructions.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services import hermes_client


class TaskGraphError(RuntimeError):
    """A task reads an output that is produced later or never. A RuntimeError, not a ValueError: the write routes
    map ValueError to 404, and a malformed task list is a server fault."""


@dataclass(frozen=True)
class Persona:
    role: str
    goal: str
    backstory: str


@dataclass(frozen=True)
class TaskSpec:
    name: str
    persona: Persona
    description: str
    expected_output: str
    context: tuple[str, ...] = ()  # names of earlier tasks whose raw replies this task reads, in this order


def system_message(persona: Persona) -> str:
    return f"You are {persona.role}. {persona.backstory}\nYour personal goal is: {persona.goal}"


def user_message(task: TaskSpec, outputs: dict[str, str]) -> str:
    text = f"{task.description}\n\nThis is the expected criteria for your final answer: {task.expected_output}"
    if task.context:
        text += "\n\nThis is the context you're working with:\n" + "\n\n".join(outputs[name] for name in task.context)
    return text


def run_sequence(profile: str, tasks: list[TaskSpec], *, timeout: float) -> dict[str, str]:
    """Run the tasks in order, one hermes_client.chat_text call each; every task's raw reply by name.

    The first failed call raises (hermes_client.HermesError) and nothing after it is sent.
    """
    seen: set[str] = set()
    for task in tasks:
        missing = [name for name in task.context if name not in seen]
        if missing:
            raise TaskGraphError(f"Task {task.name!r} reads {missing} which run later or not at all.")
        seen.add(task.name)
    outputs: dict[str, str] = {}
    for task in tasks:
        messages = [
            {"role": "system", "content": system_message(task.persona)},
            {"role": "user", "content": user_message(task, outputs)},
        ]
        outputs[task.name] = hermes_client.chat_text(profile, messages, timeout=timeout)
    return outputs
