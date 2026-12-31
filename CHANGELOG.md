# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]
### Added
- Agent-level tools: `find_tools`, `run_tool_script`, `recall_result`, `update_plan`, `load_skill`, `delegate_tasks`, `explore_variants`, `request_review`, `record_review`, `iteration_history`.
- Plan status kept from real tool results, a plan check against Houdini's node list, and `continue` to resume an interrupted build.
- Procedures (`SKILL.md`): seven shipped, studio ones in `data/skills/`, and learned ones from accepted builds.
- Review history per scene: versions, parameter changes and artist feedback.
- Tool policies in `data/policies.json`, which also apply over MCP. Confirmation prompts now say when a file or cache would be overwritten, and documentation snapshots ask before overwriting.
- Optional `model_routing.escalation` model for turns that keep failing.
- MCP bridge: compact mode, scripted calls, procedures, tool annotations, streamable-http.
- Benchmark: `python scripts/benchmark.py` runs ten fixed prompts in headless Houdini, scores each by measuring the scene, and compares two runs.
- Panel commands `/plan`, `/reviews`, `/policy`, `/skill library`, `/skill forget`.

### Changed
- The turn token budget is now enforced; it was never counted before. The default input limit is 800,000 tokens per turn.
- Eight inspection tools no longer count as scene edits.
- Scene actions in the panel are disabled when it runs outside Houdini.

### Fixed
- MCP bridge failed to start with version 2 of the `mcp` SDK, and its SSE transport failed with any version.
- The bridge passed `null` for omitted arguments, overriding tool defaults, and never found the system prompt.
- Long builds dropped the plan, rules and retrieved knowledge from context together.
- Live scene state was computed but never sent to the model.
- The plan completion check against the scene never ran.
- Token counting crashed on machines without internet access.
- CI failed because newer `ruff` versions also format Markdown; only Python is checked now.
- A failed QA model request no longer discards a finished turn.

## [2.0.0] - 2026-05-14
### Added
- Agentic controller, workflow state, precondition, clarification, credential, budgeting, and retry support.
- Cognitive memory and expanded RAG 2.0 retrieval components.
- Additional Houdini knowledge, recipes, documentation, and agent workflow references.

### Changed
- Updated the Houdini panel, agent loop, tool registry, model adapter, MCP server, and retrieval pipeline for the next major release.
- Expanded tests for agent foundations, intelligence logic, MCP bridge configuration, agentic control, and cognitive memory.

## [1.0.0] - 2026-04-28
### Added
- Initial public release of HoudiniMind.
- Multi-agent framework for driving SideFX Houdini 21 via a curated, schema-validated tool API.
- Local-first execution using Ollama for privacy and performance.
- Hierarchical planning and verification pipeline (Plan → Act → Observe → Verify).
- Vision-guided self-correction and multi-view semantic scoring.
- Deep RAG integration with 700+ SOP node docs and FX recipes.
- Model Context Protocol (MCP) server for external editor integration (Cursor, etc.).
- Tool API with built-in JSON Schema validation of every call.
