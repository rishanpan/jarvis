// The one rule for a detection box on the desk feed (W7-ROWS).
//
// A model's box arrives normalised against the source frame, so it can legitimately
// describe an object that hangs off the edge (a person half in shot, a hand entering
// the frame). That is not malformed: it is clamped to the visible feed and painted.
// Only a box that could not describe anything at all is dropped, and it is dropped
// silently rather than painted somewhere invented:
//
//   - not four numbers          (a truncated or extruded shape)
//   - a coordinate outside 0..1 (a box anchored off the source, not merely hanging off)
//   - a zero or negative size
//   - a NaN or Infinity
//
// Run 49043733336 caught the old rule dropping box B ([0.90, 0.90, 0.50, 0.40]) because
// its right edge ran past 1.0, so one real object in shot painted nothing.
export function clampDetectionBox(box) {
  if (!Array.isArray(box) || box.length !== 4) return null;
  const [x, y, w, h] = box;
  if (![x, y, w, h].every(Number.isFinite)) return null;
  if (x < 0 || x > 1 || y < 0 || y > 1) return null;
  if (w <= 0 || h <= 0) return null;
  return { x, y, w: Math.min(w, 1 - x), h: Math.min(h, 1 - y) };
}
