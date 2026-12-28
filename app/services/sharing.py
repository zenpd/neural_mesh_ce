"""What a person reads of a document when the centre shows it itself: the pages, the downloads, a question to one graph.

There is no second rule here. The policy of the owning node is asked (mcp_nodes/policy.py), as a question with the
purpose of the Ask page would ask it, for a person of that company and without a grant. A document that needs the
approval of its owner, or whose item is in a blackout window, gives here what it gives there: its title.
"""
from __future__ import annotations

from typing import Any

from knowledge import packgen
from mcp_nodes.auth import CallerContext
from mcp_nodes.policy import evaluate_access
from mcp_nodes.server_config import NodeConfig, load_node_config, node_stamp
from shared.registry import is_shared

PURPOSE = "problem_solving"  # the purpose of a question on the Ask page until the person chooses another
_configs: dict[str, tuple[tuple, NodeConfig]] = {}


def _config(node: str) -> NodeConfig:
    """The rules of a node, read again when one of its files changed."""
    stamp = node_stamp(node, packgen.DATA)
    kept = _configs.get(node)
    if kept is None or kept[0] != stamp:
        kept = _configs[node] = (stamp, load_node_config(node, packgen.DATA))
    return kept[1]


def open_level(node: str, code: str, company: str) -> str:
    """What the catalogue item ``code`` of ``node`` gives a person of ``company``: "RAG" for the whole text, "SUM" for
    the summary, "MD" for the title alone. Rules that cannot be read give the title alone."""
    try:
        config = _config(node)
    except (OSError, ValueError):
        return "MD"
    person = CallerContext("centre", company, frozenset({"group_user"}), PURPOSE)
    released = ("ALLOWED", "ALLOWED_SUMMARY_ONLY")
    return next((mode for mode in ("RAG", "SUM") if evaluate_access(config, person, code, mode).code in released), "MD")


def level_of(node: str, record: dict[str, Any], company: str, roles: list[str]) -> str:
    """The same for one upload record. Its own company, a mesh admin and everybody at the shared node read all of it."""
    if "mesh_admin" in roles or node == company or is_shared(node):
        return "RAG"
    return open_level(node, record["document"]["datapoint"].split(":", 1)[1], company)


def may_read_text(node: str, record: dict[str, Any], company: str, roles: list[str]) -> bool:
    """Whether the person may read what the text of the record says."""
    return level_of(node, record, company, roles) == "RAG"
