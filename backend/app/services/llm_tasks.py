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
    profile: str | None = None  # the Hermes profile that answers this task (WS18); None: the sequence's profile
    reasoning_effort: str | None = None  # None keeps the profile's own effort


def system_message(persona: Persona) -> str:
    return f"You are {persona.role}. {persona.backstory}\nYour personal goal is: {persona.goal}"


def user_message(task: TaskSpec, outputs: dict[str, str]) -> str:
    text = f"{task.description}\n\nThis is the expected criteria for your final answer: {task.expected_output}"
    if task.context:
        text += "\n\nThis is the context you're working with:\n" + "\n\n".join(outputs[name] for name in task.context)
    return text


def _messages(task: TaskSpec, outputs: dict[str, str]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system_message(task.persona)},
        {"role": "user", "content": user_message(task, outputs)},
    ]


def run_sequence(
    profile: str, tasks: list[TaskSpec], *, timeout: float, prior: dict[str, str] | None = None
) -> dict[str, str]:
    """Run the tasks in order, one hermes_client.chat_text call each; every task's raw reply by name.

    Each call goes to the task's own profile when it names one, else to `profile`.

    `prior` holds replies of tasks already run (a sequence split around a check); a task may read them as context,
    and they are not returned. The first failed call raises (hermes_client.HermesError) and nothing after it is sent.
    """
    prior = dict(prior or {})
    seen: set[str] = set(prior)
    for task in tasks:
        missing = [name for name in task.context if name not in seen]
        if missing:
            raise TaskGraphError(f"Task {task.name!r} reads {missing} which run later or not at all.")
        seen.add(task.name)
    outputs: dict[str, str] = {}
    for task in tasks:
        outputs[task.name] = hermes_client.chat_text(
            task.profile or profile, _messages(task, prior | outputs), timeout=timeout,
            **({"reasoning_effort": task.reasoning_effort} if task.reasoning_effort else {}),
        )
    return outputs


def follow_up(profile: str, task: TaskSpec, outputs: dict[str, str], reply: str, message: str, *, timeout: float) -> str:
    """One more turn of a task already run, as one self-contained call; the new reply.

    The call is the task's system message and one user message: the task's own user text, its reply, then `message`
    (last). The earlier turns are folded into that message, not sent as assistant and user turns, because this call
    runs in a gateway session of its own and the gateway ignores earlier turns in the request (the history of a
    session comes from its store): only the system prompt and the last message would reach the model.

    `outputs` are the replies its context reads, as they were when the task ran. The turn goes to the profile that
    answered the task (its own, else `profile`).
    """
    system, user = _messages(task, outputs)
    folded = (
        f"{user['content']}\n\nYour previous reply to the task above:\n{reply}"
        f"\n\nFollow-up on that reply:\n{message}"
    )
    return hermes_client.chat_text(
        task.profile or profile, [system, {"role": "user", "content": folded}], timeout=timeout,
        **({"reasoning_effort": task.reasoning_effort} if task.reasoning_effort else {})
    )
