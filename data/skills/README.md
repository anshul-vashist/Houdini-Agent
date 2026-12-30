# HoudiniMind User Skills

Place custom skill `.py` files here. Each file must export a `register()` function.

## Minimal example

```python
def my_tool(node_path: str) -> dict:
    return {"status": "ok", "message": "done", "data": {"node": node_path}}

def register():
    return {
        "name": "my_skill",
        "version": "1.0",
        "description": "A custom skill",
        "tools": {
            "my_tool": my_tool,
        },
        "schemas": [
            {
                "type": "function",
                "function": {
                    "name": "my_tool",
                    "description": "Does something custom",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "node_path": {"type": "string", "description": "Houdini node path"}
                        },
                        "required": ["node_path"]
                    }
                }
            }
        ],
    }
```

Skills are loaded automatically at panel startup. Hot-reload via `/skill reload <name>`.

# Procedures (SKILL.md)

A `.py` file adds a *tool*. A folder with a `SKILL.md` adds a *procedure* the agent can read before building:

```
data/skills/hero-smoke/SKILL.md
```

```markdown
---
name: hero-smoke
description: Our studio setup for hero smoke plumes, with approved resolutions and source noise.
keywords: smoke plume pyro
---
1. …
```

Only the description is shown to the model until it loads the procedure. A folder here overrides a shipped
procedure of the same name (`src/houdinimind/agent/skills/library/`). Accepted builds are saved to `learned/`.
List them with `/skill library`; delete a learned one with `/skill forget <name>`.
