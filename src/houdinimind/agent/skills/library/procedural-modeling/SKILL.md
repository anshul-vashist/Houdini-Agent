---
name: procedural-modeling
description: Build a clean, parametric SOP model from named parts with driven dimensions, correct contact and one OUT node.
keywords: model procedural furniture building prop table chair house architecture asset parametric
nodes: box, tube, copytopoints::2.0, matchsize, merge, null, polybevel::3.0, normal, sweep::2.0, boolean::2.0
parms: box.size, matchsize.justify_y, matchsize.doscale, polybevel::3.0.offset
---
# Procedural modelling

1. **Dimensions first.** Add one `null` named CONTROLS holding the overall size and part thickness. Other
   nodes read these by channel reference, so one edit resizes the model.
2. **Block out.** One branch per part, named for what it is. Get proportions right before any detail.
3. **Contact.** Never type an offset you worked out by hand. Use `get_stacking_offset`, or `matchsize` with
   the part below as reference.
4. **Repeats.** Repeated parts are one part and a point set through `copytopoints::2.0`. Let the points hold
   position, `orient` and `pscale`.
5. **Curved parts.** A curve through `sweep::2.0` stays editable; a deformed tube does not.
6. **Booleans.** Both inputs closed, and surfaces overlapping rather than coplanar.
7. **Finish.** `polybevel::3.0` on hard edges, then `normal`, then `merge` into a `null` named OUT with the
   display flag.

## Efficient building
Create repeated or similar parts with one `run_tool_script` loop, and read back only names and errors.

## Checks before finishing
- `get_all_errors` is clean and OUT carries the display flag.
- Bounding box matches the requested size, and nothing floats or sinks below the ground.
- Changing one CONTROLS value resizes the model without breaking contact.
