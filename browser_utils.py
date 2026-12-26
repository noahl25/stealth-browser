"""Shared browser primitives used by the MCP server."""

from __future__ import annotations

import contextlib
import secrets
from typing import Any


_boundary_nonce = ""


def _get_boundary_nonce() -> str:
    global _boundary_nonce
    if not _boundary_nonce:
        _boundary_nonce = secrets.token_hex(4)
    return _boundary_nonce


def wrap_page_content(text: str) -> str:
    """Wrap untrusted page text in nonce-tagged boundary markers."""
    nonce = _get_boundary_nonce()
    return f"<<<PAGE_CONTENT_{nonce}>>>\n{text}\n<<<END_PAGE_CONTENT_{nonce}>>>"


INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "option",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "tab",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "spinbutton",
        "scrollbar",
        "treeitem",
        "gridcell",
        "row",
        "columnheader",
        "rowheader",
    }
)


class RefStore:
    """Map short refs such as ``@e1`` to XPath selectors for one page."""

    def __init__(self) -> None:
        self._refs: dict[str, str] = {}

    def clear(self) -> None:
        self._refs.clear()

    def add(self, xpath: str) -> str:
        ref = f"@e{len(self._refs) + 1}"
        self._refs[ref] = xpath
        return ref

    def resolve(self, ref_or_selector: str) -> str:
        """Resolve a stored ref, or pass a regular selector through unchanged."""
        selector = ref_or_selector.strip()
        if selector.startswith("@e"):
            xpath = self._refs.get(selector)
            if not xpath:
                raise ValueError(
                    f"Unknown ref {selector}. Run snapshot first to get fresh refs."
                )
            return f"xpath={xpath}"
        return selector

    @property
    def count(self) -> int:
        return len(self._refs)


async def take_snapshot(
    page: Any,
    refs: RefStore,
    interactive_only: bool = True,
    max_chars: int = 50_000,
) -> str:
    """Build a compact ref-indexed accessibility snapshot via CDP."""
    refs.clear()

    cdp = await page.context.new_cdp_session(page)
    try:
        dom_root = await cdp.send("DOM.getDocument", {"depth": -1})
        ax_tree = await cdp.send("Accessibility.getFullAXTree")

        backend_to_xpath: dict[int, str] = {}

        # Iteration handles deeply nested pages without recursion or DOM mutation.
        pending = [(dom_root.get("root", {}), "")]
        while pending:
            node, xpath = pending.pop()
            backend_node_id = node.get("backendNodeId")
            if backend_node_id and xpath:
                backend_to_xpath[backend_node_id] = xpath
            positions: dict[str, int] = {}
            for child in node.get("children", []):
                tag = child.get("localName") or child.get("nodeName", "")
                if not tag or tag.startswith("#"):
                    pending.append((child, xpath))
                    continue
                positions[tag] = positions.get(tag, 0) + 1
                pending.append((child, f"{xpath}/{tag}[{positions[tag]}]"))

        lines: list[str] = []
        total_length = 0

        for node in ax_tree.get("nodes", []):
            if node.get("ignored"):
                continue
            role = node.get("role", {}).get("value", "")
            name = node.get("name", {}).get("value", "")
            if not role or role in {
                "none",
                "generic",
                "InlineTextBox",
                "StaticText",
                "paragraph",
                "Section",
                "group",
            }:
                continue
            if interactive_only and role not in INTERACTIVE_ROLES:
                if role not in {
                    "heading",
                    "img",
                    "dialog",
                    "alert",
                    "navigation",
                    "banner",
                    "contentinfo",
                    "main",
                    "form",
                }:
                    continue

            backend_node_id = node.get("backendDOMNodeId")
            xpath = (
                backend_to_xpath.get(backend_node_id, "") if backend_node_id else ""
            )

            extras = []
            for prop in node.get("properties", []):
                property_name = prop.get("name", "")
                property_value = prop.get("value", {}).get("value", "")
                if property_name in {
                    "focused",
                    "checked",
                    "selected",
                    "expanded",
                    "disabled",
                    "required",
                } and property_value not in (False, None, "", "false"):
                    extras.append(property_name)
                elif property_name == "value" and property_value:
                    extras.append(f'value="{property_value}"')

            state = f" [{', '.join(extras)}]" if extras else ""
            if xpath and role in INTERACTIVE_ROLES:
                ref = refs.add(xpath)
                line = f'{ref} [{role}] "{name}"{state}'
            else:
                line = f'- [{role}] "{name}"{state}'

            lines.append(line)
            total_length += len(line)
            if total_length > max_chars:
                lines.append("... (truncated)")
                break

        return "\n".join(lines)
    finally:
        with contextlib.suppress(Exception):
            await cdp.detach()
