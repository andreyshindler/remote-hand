"""Helpers for the UI tree returned by the agent's ``dump_ui``.

Tree format (keys are omitted when empty/false)::

    {"windows": [{"package": "...", "title": "...", "type": "application",
                  "active": true, "root": NODE}],
     "screen": [width, height]}

    NODE = {"class": "android.widget.TextView", "text": "...", "desc": "...",
            "resourceId": "com.app:id/title", "bounds": [l, t, r, b],
            "clickable": true, "scrollable": true, "editable": true,
            "checked": true, "selected": true, "enabled": false,
            "children": [NODE, ...]}
"""

from __future__ import annotations

from typing import Any, Iterator


def _short_class(cls: str | None) -> str:
    return (cls or "?").rsplit(".", 1)[-1]


def iter_nodes(node: dict[str, Any], depth: int = 0) -> Iterator[tuple[int, dict[str, Any]]]:
    yield depth, node
    for child in node.get("children") or []:
        if isinstance(child, dict):
            yield from iter_nodes(child, depth + 1)


def _interesting(n: dict[str, Any]) -> bool:
    return bool(
        n.get("text") or n.get("desc") or n.get("resourceId") or n.get("clickable")
        or n.get("scrollable") or n.get("editable")
    )


def suggest_selector(n: dict[str, Any]) -> str | None:
    if n.get("text"):
        return f'text: "{n["text"]}"'
    if n.get("resourceId"):
        return f'resourceId: "{n["resourceId"]}"'
    if n.get("desc"):
        return f'contentDesc: "{n["desc"]}"'
    return None


def render_outline(tree: Any, max_lines: int = 2000) -> str:
    """A readable, indented outline of the interesting nodes, for writing flows."""
    if not isinstance(tree, dict):
        return "(empty UI tree)"
    windows = tree.get("windows")
    if windows is None and "class" in tree:
        windows = [{"root": tree}]
    lines: list[str] = []
    screen = tree.get("screen")
    if screen:
        lines.append(f"screen: {screen[0]}x{screen[1]}")
    for w in windows or []:
        head = f"== window: {w.get('package') or '?'}"
        if w.get("title"):
            head += f" «{w['title']}»"
        if w.get("type"):
            head += f" [{w['type']}]"
        if w.get("active"):
            head += " (active)"
        lines.append(head)
        root = w.get("root")
        if not isinstance(root, dict):
            continue
        for depth, n in iter_nodes(root):
            if not _interesting(n):
                continue
            parts = [f"{'  ' * min(depth, 20)}[{_short_class(n.get('class'))}]"]
            if n.get("text"):
                parts.append(f'text="{n["text"]}"')
            if n.get("desc"):
                parts.append(f'desc="{n["desc"]}"')
            if n.get("resourceId"):
                parts.append(f"id={n['resourceId']}")
            flags = [f for f in ("clickable", "scrollable", "editable", "checked", "selected")
                     if n.get(f)]
            if n.get("enabled") is False:
                flags.append("disabled")
            if flags:
                parts.append("{" + ",".join(flags) + "}")
            b = n.get("bounds")
            if isinstance(b, list) and len(b) == 4:
                parts.append(f"@({b[0]},{b[1]},{b[2]},{b[3]})")
            lines.append(" ".join(parts))
            if len(lines) >= max_lines:
                lines.append("… (truncated)")
                return "\n".join(lines)
    return "\n".join(lines) if lines else "(no interesting nodes)"


def count_nodes(tree: Any) -> int:
    if not isinstance(tree, dict):
        return 0
    total = 0
    for w in tree.get("windows") or []:
        root = w.get("root")
        if isinstance(root, dict):
            total += sum(1 for _ in iter_nodes(root))
    return total
