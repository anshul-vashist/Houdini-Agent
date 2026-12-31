---
name: sim-iteration-and-caching
description: Iterate a simulation with the artist: cheap versions first, versioned caches, a preview, specific questions, then final quality.
keywords: iterate cache optimise optimize performance speed version preview flipbook final resolution memory review
nodes: filecache::2.0
parms: filecache::2.0.loadfromdisk, filecache::2.0.cachename, filecache::2.0.cachedir
---
# Iterating and caching simulations

1. **Read the history.** `iteration_history` shows what was tried and what the artist said. Do not go back to
   a rejected direction.
2. **Cheap first.** Pick a resolution that cooks a preview in minutes. Timing, scale and motion are decided
   here.
3. **Change with intent.** One or two related parameters per version, stated in the summary. If the artist
   named a problem, change what causes that problem only.
4. **Measured choices.** When the goal is a number (piece count, bounds, cook time), `explore_variants` tests
   several values and restores the originals. When the goal is a look, it cannot help: ask.
5. **Cache to a new version.** `filecache::2.0` in `$HIP/cache`, with the version in the name. Never write
   over an approved cache. Cache the source, the simulation and the post-process separately, so a meshing
   change does not repeat the simulation.
6. **Preview.** Create the flipbook, check the files exist, then call `request_review` with exact paths and
   one to four specific questions. End the turn.
7. **Final quality.** Only after approval. Resolution changes behaviour, so review one more version.

## Making it faster, in order
Smaller domain or fewer source points → lower resolution with detail added afterwards → fewer substeps →
cached upstream geometry → packed pieces. Measure cook time before and after each; undo what does not help.
