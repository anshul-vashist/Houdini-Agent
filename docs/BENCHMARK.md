# Benchmark

Ten fixed prompts, each run in its own headless Houdini (`hython`) and scored by measuring the finished scene. Use it to find out whether a change to the agent, its settings or the model helped.

## Run it

Ollama must be running. Houdini can stay open: the benchmark never touches its scene. Each run uses a Houdini licence.

```bash
python scripts/benchmark.py run --only fix_wiring table
```

Start with those two prompts to see that everything works, then run all ten:

```bash
python scripts/benchmark.py run --label new --repeat 3
```

Model output varies from run to run, so compare runs made with `--repeat 3` or more. If `hython` is not found, add `--hython` with its full path.

| Option | Effect |
|---|---|
| `--only ID …` | Run only these prompts |
| `--repeat N` | Runs per prompt (default 1) |
| `--model NAME` | Use another model |
| `--set KEY=VALUE` | Change a setting from `core_config.json` for this run |
| `--classic` | Switch off agent-level tools, the tracked plan and procedures |
| `--timeout-min N` | Limit per run (default 15) |
| `--allow-code` | Let the agent run Python and HScript without asking |

## Compare two runs

```bash
python scripts/benchmark.py run --label old --classic --repeat 3
```

```bash
python scripts/benchmark.py compare data/evals/results/<old> data/evals/results/<new>
```

`--classic` is not the previous release: bug fixes and context handling stay active.

## Results

Each run writes a folder below `data/evals/results/` with `report.md`, `report.json` and, per prompt, the scene, the agent's session log and Houdini's output.

- **Solved** means that the turn finished and every check passed.
- A check that could not be measured counts as not passed. So do the checks of a run that hit the time limit.
- A run in which the model never answered, or Houdini did not start, is not scored. The benchmark stops there.
- **Plan** is what the agent's own plan reports. It does not decide whether a prompt is solved.

The checks measure size, counts, wiring, attributes, errors and whether a simulation moves. They cannot judge the look. The report ends with the scenes to open and a question for each.

## What it may do on your computer

The benchmark works on a temporary copy of the agent's data, so your memory and history stay as they are, and each prompt starts without memory of the last one. Nobody is there to confirm risky steps, so these are refused: file arguments outside the result folder, renders, farm jobs, restoring backups, and running Python or HScript. An output path that the agent types into a node's parameter is not checked.

With `--allow-code` the model can run any code on your computer. Only use it with a model you trust.

## Change the prompts

They are in `data/evals/agent_benchmark.json`; the checks are in `src/houdinimind/benchmark/checks.py`. Editing a prompt or check makes older results incomparable, so add new prompts instead, or change the suite's name.
