"""Component dependency and exclusion graph validation (specification 5)."""
from collections.abc import Collection, Mapping, Sequence

from app.offer_templates.contracts import Issue


def _error(path: str, code: str, message: str) -> Issue:
    return Issue(path=path, code=code, severity="error", message=message)


def validate_graph(
    nodes: Sequence[str],
    depends_on: Mapping[str, Sequence[str]],
    excludes: Mapping[str, Sequence[str]] | None = None,
    *,
    selected: Collection[str] | None = None,
    path_prefix: str = "components",
) -> list[Issue]:
    excludes = excludes or {}
    issues: list[Issue] = []
    index: dict[str, int] = {}
    for i, key in enumerate(nodes):
        if key in index:
            issues.append(_error(f"{path_prefix}/{i}/key", "duplicate_key", f"'{key}' is defined more than once."))
        else:
            index[key] = i
    for field, edges, code in (("depends_on", depends_on, "unknown_dependency"), ("excludes", excludes, "unknown_exclusion")):
        for key, i in index.items():
            for j, target in enumerate(edges.get(key, ())):
                if target not in index:
                    issues.append(_error(f"{path_prefix}/{i}/{field}/{j}", code, f"'{key}' refers to '{target}', which does not exist."))
    graph = {key: [target for target in depends_on.get(key, ()) if target in index] for key in index}
    state: dict[str, int] = {}  # 1 while on the stack, 2 when finished
    reported: set[frozenset[str]] = set()

    def report(cycle: list[str]) -> None:
        if frozenset(cycle) in reported:
            return
        reported.add(frozenset(cycle))
        first = min(range(len(cycle)), key=lambda n: index[cycle[n]])
        ordered = cycle[first:] + cycle[:first]
        issues.append(_error(f"{path_prefix}/{index[ordered[0]]}/depends_on", "dependency_cycle",
                             "Dependency cycle: " + " -> ".join(ordered + ordered[:1]) + "."))

    for root in index:  # iterative depth-first search: the same order as a recursive one, with no recursion limit
        if root in state:
            continue
        stack: list[str] = [root]
        frames = [iter(graph[root])]
        state[root] = 1
        while frames:
            for target in frames[-1]:
                if state.get(target) == 1:
                    report(stack[stack.index(target):])
                elif target not in state:
                    state[target] = 1
                    stack.append(target)
                    frames.append(iter(graph[target]))
                    break
            else:
                state[stack.pop()] = 2
                frames.pop()

    closures: dict[str, set[str]] = {}  # each node's closure is computed once, however many exclusions name it

    def closure(key: str) -> set[str]:
        if key in closures:
            return closures[key]
        found = closures[key] = set()
        todo = list(graph[key])
        while todo:
            target = todo.pop()
            if target not in found:
                found.add(target)
                todo.extend(graph[target])
        return found

    for key, i in index.items():
        for j, other in enumerate(excludes.get(key, ())):
            if other in index and (other == key or other in closure(key) or key in closure(other)):
                issues.append(_error(f"{path_prefix}/{i}/excludes/{j}", "excludes_dependency",
                                     f"'{key}' excludes '{other}', but one of them depends on the other."))
    if selected is not None:
        for key, i in index.items():
            if key not in selected:
                continue
            for target in graph[key]:
                if target not in selected:
                    issues.append(_error(f"{path_prefix}/{i}", "dependency_not_selected",
                                         f"'{key}' requires '{target}', which is not in the quote."))
            for other in excludes.get(key, ()):
                if other in index and other != key and other in selected:
                    issues.append(_error(f"{path_prefix}/{i}", "excluded_together", f"'{key}' cannot be combined with '{other}'."))
    return issues
