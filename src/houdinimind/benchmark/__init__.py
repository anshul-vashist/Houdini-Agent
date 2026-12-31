# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Agent benchmark.

Runs fixed prompts in headless Houdini and scores each by measuring the scene.

  __main__.py  command line; starts one hython process per prompt
  session.py   what runs inside hython: scene setup, one agent turn, checks
  checks.py    the scene measurements
  report.py    totals, Markdown report, comparison of two runs
"""
