# Agent capabilities

What the agent can do beyond calling single Houdini tools. Settings are in `data/core_config.json`.

## Tools the agent uses on itself

| Tool | Use |
|---|---|
| `find_tools` | Searches the whole tool library. Only a selection is sent with each request; matches become callable on the next step. |
| `run_tool_script` | Runs a short script of tool calls: loops, repeated parts, reading many nodes. Only printed text returns to the model. |
| `recall_result` | Reads back a tool result that was cleared from context. |
| `update_plan` | Closes or skips a plan step with a reason. |
| `load_skill` | Loads a full procedure. |
| `delegate_tasks` | Sends up to four read-only investigations to parallel helpers. |
| `explore_variants` | Tries 2–8 parameter sets, measures each, restores the originals. |
| `request_review`, `record_review`, `iteration_history` | The artist review loop. |

`agent_tools_enabled: false` turns all of them off; `disabled_agent_tools` hides single ones.

**Scripts are interpreted, not executed as Python.** They have no imports, no `hou` and no file access, and stop at
limits on steps, tool calls (`tool_script_max_calls`) and time (`tool_script_max_seconds`). Every call passes the
same validation, policies and confirmations as a direct one. If a script fails half-way, earlier calls stay applied
and the agent is told which.

## Plans that track themselves

A step closes only when a tool created or edited its node and set its planned parameters. The status is shown to
the model each round and saved after each change. If a turn stops early, type `continue`: finished steps are checked
against the scene, and work goes on from the first open one. This works for the most recent build in the same `.hip`,
for `resume_max_age_days`.

## Artist review

The agent cannot judge motion or look. After a simulation, cache or flipbook it hands over a version with exact file
paths and specific questions, then stops. It cannot hand over files that do not exist or ask "does it look good?".
Your answer, or Accept/Reject, is stored with the parameters that produced the version, so later versions do not
return to values you turned down. `/reviews` shows the history of the open scene.

## Procedures

Seven ship with the package: pyro, FLIP, RBD, Vellum, procedural modelling, simulation debugging, and iteration and
caching. Add your own in `data/skills/<name>/SKILL.md`. **Accept** also saves the build as a procedure when it made at
least four edits; `skill_learning_enabled: false` stops that. See `data/skills/README.md`.

## Policies

Create `data/policies.json` to protect parts of a scene:

```json
{
  "rules": [
    {
      "id": "hero-is-locked",
      "tools": ["*"],
      "args": {"*": "/obj/HERO*"},
      "action": "deny",
      "message": "HERO is approved. Work on a copy."
    },
    {
      "id": "ask-before-python",
      "tools": ["execute_python"],
      "action": "confirm"
    }
  ]
}
```

- `action` is `deny`, `confirm` or `warn`. The strictest match wins.
- In `args`, the key is an argument name, or `*` for any argument.
- Path rules cannot see inside code, so give `execute_python` a rule of its own.
- If the file has an error, every change asks for confirmation until it is fixed.
- MCP clients cannot be asked, so `confirm` refuses them unless Houdini runs with
  `HOUDINIMIND_MCP_ALLOW_DANGEROUS=1`. `deny` always applies.

Without any rule, export, bake, HDA and documentation tools ask before they overwrite an existing file, and the prompt names
it. Files written by `execute_python` or by a node you cook yourself are not checked. Run `/policy` after editing.

## Escalation

Set `model_routing.escalation` to a stronger model. It is used after two failed rounds in a row, until a tool succeeds.
