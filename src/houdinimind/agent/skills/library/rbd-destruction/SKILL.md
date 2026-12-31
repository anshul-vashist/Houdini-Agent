---
name: rbd-destruction
description: Fracture geometry and simulate destruction with RBD material fracture, constraints and the SOP bullet solver.
keywords: rbd destruction fracture break shatter collapse concrete glass wood debris bullet
nodes: rbdmaterialfracture::3.0, rbdconfigure, rbdconstraintsfromrules, rbdconstraintproperties::2.0, rbdbulletsolver, rbdio::2.0, clean, fuse::2.0
parms: rbdmaterialfracture::3.0.materialtype, rbdconstraintproperties::2.0.constrainttype, rbdconstraintproperties::2.0.glue_strength, rbdbulletsolver.substeps, rbdbulletsolver.startframe, rbdbulletsolver.ground_bounce
---
# RBD destruction (SOP level)

## Chain
clean closed geometry → `rbdmaterialfracture::3.0` → `rbdconfigure` → `rbdbulletsolver` → `rbdio::2.0`

RBD nodes carry three streams in parallel: geometry, constraints, proxy geometry. Wire all three between
consecutive nodes. Leaving out the constraint stream makes everything fall apart on the first frame.

1. **Input.** Must be watertight and consistently oriented. Run `check_geometry_issues`, then `clean` and
   `fuse::2.0` if needed. Give separate objects separate `name` values before fracturing.
2. **`rbdmaterialfracture::3.0`.** Choose `materialtype`: concrete makes chunks, glass radial cracks from
   impact points, wood splinters along the grain. Fracture finely only near the impact.
3. **`rbdconfigure`.** Set density or mass, friction, bounce. Mark pieces that must hold still as inactive.
4. **Constraints.** Glue strength is the main art-direction control. Add a second, stronger level through
   clusters so that large chunks survive the first hit.
5. **`rbdbulletsolver`.** Turn on the ground plane or give it collision geometry.

## Order of tuning
1. Hold test: no impact, 48 frames. Nothing may move. If it does, pieces overlap or the glue is too weak.
2. Impact with few pieces, to settle timing.
3. `glue_strength` in steps of 10 times until it brackets the look, then narrow down.
4. More pieces. Break timing changes with piece count, so review again.
5. Secondary debris and dust come last, driven by the cached pieces.

## Checks before asking for review
- Piece count, and that every piece has a unique `name`.
- No piece moves before the impact frame, and none falls through the ground.

## Ask the artist
- Does it break at the right moment and in the right place?
- Do the chunks look too even in size?
- Do the pieces feel as heavy as the material should be?
