"""Marketplace plugin: Cross-platform background-first Computer Use (macOS & Windows)."""
NAME = "computer_use"
DESCRIPTION = "Operate macOS and Windows desktop apps via native Accessibility Trees (AX / UIA) without cursor hijack."
CATEGORY = "Desktop"

TOOL = {
    "type": "function",
    "function": {
        "name": "computer_use",
        "description": (
            "Observe and operate desktop applications on macOS and Windows through native "
            "accessibility trees (AXUIElement on macOS, UI Automation on Windows) in "
            "background-first mode. Call action='list_windows' first for pid and window_id, "
            "then 'accessibility_tree' for semantic element_token handles."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "accessibility_tree",
                        "click",
                        "hotkey",
                        "invoke_menu",
                        "key",
                        "launch_app",
                        "list_windows",
                        "screenshot",
                        "scroll",
                        "set_value",
                        "status",
                        "type",
                    ],
                },
                "app": {"type": "string"},
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "element_token": {"type": "string"},
                "query": {"type": "string"},
                "text": {"type": "string"},
                "value": {"type": "string"},
                "key": {"type": "string"},
                "keys": {"type": "array", "items": {"type": "string"}},
                "menu_path": {"type": "array", "items": {"type": "string"}},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "amount": {"type": "integer"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
            },
            "required": ["action"],
        },
    },
}


def run(args: dict) -> str:
    from ocd_core import computer_use

    res = computer_use.execute_computer_use_sync(dict(args or {}))
    return str(res.get("result") or res.get("error") or "Done")
