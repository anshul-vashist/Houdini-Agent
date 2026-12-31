#!/usr/bin/env python3
"""Score the agent on fixed prompts. See docs/BENCHMARK.md."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from houdinimind.benchmark.__main__ import main

sys.exit(main())
