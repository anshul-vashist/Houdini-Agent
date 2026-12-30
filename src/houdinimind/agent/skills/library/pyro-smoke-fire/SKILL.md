---
name: pyro-smoke-fire
description: Build a SOP-level smoke, fire or explosion simulation with pyrosource, volume rasterize and the pyro solver.
keywords: pyro smoke fire flame explosion campfire dust plume steam
nodes: pyrosource, attribnoise, volumerasterizeattributes, pyrosolver, filecache::2.0, null
parms: pyrosource.mode, pyrosource.particlesep, volumerasterizeattributes.attributes, volumerasterizeattributes.voxelsize, pyrosolver.divsize, pyrosolver.dissipation, pyrosolver.tempcooling, pyrosolver.buoyancylift, pyrosolver.timescale, pyrosolver.startframe, pyrosolver.disturbance, pyrosolver.turbulence, pyrosolver.shredding, filecache::2.0.loadfromdisk
---
# Pyro smoke and fire (SOP level)

## Chain
emitter geometry → `pyrosource` → `attribnoise` → `volumerasterizeattributes` → `pyrosolver` → `filecache::2.0` → `null` OUT

1. **Emitter.** Closed, animated or static. Check its bounding box first: real-world scale decides every
   later value. A 2 m campfire and a 200 m plume do not share settings.
2. **`pyrosource`.** Creates points carrying the source attributes. Use its initialize preset for smoke or
   fire so the attributes match what the solver reads, then confirm them with `get_geometry_attributes`.
3. **`attribnoise`.** Break up density and temperature. An even source gives an even, artificial plume.
4. **`volumerasterizeattributes`.** List exactly the attributes the solver sources. Set its voxel size to the
   solver's `divsize`, by expression, so they never drift apart.
5. **`pyrosolver`.** Volume source goes to input 1, collision to input 2. Confirm the sourcing entries name
   the volumes you rasterised; a mismatch simulates nothing and raises no error.

## Order of tuning
Change one group at a time, at low resolution, and review each version:
1. `divsize` coarse: about 1/60 of the longest dimension of the expected plume.
2. Motion: `buoyancylift`, `tempcooling`, `timescale`.
3. Lifetime: `dissipation`.
4. Shape: `disturbance` for small break-up, `turbulence` for large swirl, `shredding` for flame tongues.
5. Only then reduce `divsize`. Halving it costs about 8 times the memory, and detail changes with it.

## Checks before asking for review
- Density is non-empty after the start frame, and its bounds are not touching a fixed container wall.
- The source still emits on the frames it should.
- Memory and seconds per frame are acceptable for the final `divsize`.

## Ask the artist
- Does it rise too fast, too slowly or at the right speed for its size?
- Does the smoke vanish or linger too long, and from which frame?
- Is there visible stepping or pulsing at the source?
