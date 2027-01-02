"""YAML files written by hand or uploaded, read without surprises.

``yaml.safe_load`` keeps the last of two equal keys without a word, lets a few
hundred bytes of nested aliases stand for billions of values, and lets a deeply
nested file end in a ``RecursionError``. :func:`load` refuses all three with a
``yaml.YAMLError``, like any other invalid file.
"""

from __future__ import annotations

from typing import Any

import yaml

__all__ = ["MAX_ALIASED_NODES", "load"]

MAX_ALIASED_NODES = 100_000
"""Values that the aliases of one file may stand for, all together."""

_MERGE_TAG = "tag:yaml.org,2002:merge"


class _StrictLoader(yaml.SafeLoader):
    """Checks the nodes while they are composed: before a merge key (``<<``)
    adds the keys it inherits, and before an alias is expanded."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._sizes: dict[yaml.Node, int] = {}
        """Values under each finished node, those behind its aliases included."""
        self._aliased = 0

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        alias = self.check_event(yaml.AliasEvent)
        mark = self.peek_event().start_mark  # type: ignore[no-untyped-call]
        node = super().compose_node(parent, index)
        if not alias:
            self._sizes[node] = 1 + sum(self._sizes[child] for child in _children(node))
        elif node not in self._sizes:
            raise yaml.composer.ComposerError(None, None, "an alias inside its own anchor", mark)
        else:
            self._aliased += self._sizes[node]
            if self._aliased > MAX_ALIASED_NODES:
                raise yaml.composer.ComposerError(
                    None,
                    None,
                    f"the aliases stand for more than {MAX_ALIASED_NODES:,} values",
                    mark,
                )
        return node

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        seen: set[tuple[str, str]] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == _MERGE_TAG:
                continue
            if (key.tag, key.value) in seen:
                raise yaml.composer.ComposerError(
                    None, None, f"the key {key.value!r} appears twice", key.start_mark
                )
            seen.add((key.tag, key.value))
        return node


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.MappingNode):
        return [child for pair in node.value for child in pair]
    return list(node.value) if isinstance(node, yaml.SequenceNode) else []


def load(text: str) -> Any:
    """The data in ``text``; ``yaml.YAMLError`` when it is not valid, repeats a
    key, is nested too deeply or expands too much."""
    try:
        return yaml.load(text, Loader=_StrictLoader)
    except RecursionError:
        raise yaml.YAMLError("the values are nested too deeply") from None
