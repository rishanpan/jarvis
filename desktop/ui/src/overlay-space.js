// V8.1 F01: the caption is an overlay, the surface beneath it is full-bleed.
//
// 8.0's P0-4 reserved a caption lane and pushed `.mapview`/`.visionview` up by it.
// That kept the caption off the map, but it also shrank and re-centred the map every
// time Jarvis spoke — the E01 bug ("assistant speech changes the map viewport"). The
// V8.1 contract (SPEC §4.2, A01) is the opposite: the surface keeps its rect before,
// during and after a caption, and the caption paints over it with a transparent
// scrim. Only static, always-present chrome may offset a surface; nothing here may
// react to the caption.
//
// What remains is chrome that never depends on caption geometry:
//   * the core docks bottom-right in Deskview, in the chrome band, never over the
//     feed's central 60 % (matches the reference clips);
//   * the docked caption wins the paint order inside its own corner.
//
// Injected as a style element rather than edited into ui/index.html or polish.css:
// The caption lane lives in polish.css, and a second owner appending
// rules to the same sheet is how a layout rule gets lost.

const CSS = `
  .desktop { --jr-core-dock: 127px; }

  /* No rule here may set a surface's inset from caption state. The map and the
     camera stay full-bleed while a reply is speaking (V8.1 F01 / A01). */
  /* A workspace scroll would move an absolutely positioned surface: at 1920x1080
     the research window's focus scrolled the workspace 7 px, and capping that window
     for the caption changed scrollHeight and clamped scrollTop, so the map shifted
     without any rule touching it. While a full-bleed surface is open the workspace
     does not scroll; windows stay draggable inside the viewport. */
  .desktop:has(.mapview) .workspace,
  .desktop:has(.v18-desk) .workspace,
  .desktop:has(.visionview) .workspace {
    overflow: clip;
  }

  /* The surface itself is anchored to the frame, not to the scroll container. Even
     with scrollTop pinned at 0, a capping pass changed the workspace's overflow area
     and moved an absolute map's top by 7 px at 1920x1080 (A01). Fixed geometry is
     independent of that: 8 px is the shell frame, 5 px on the narrow layout. */
  .desktop:has(.mapview) .mapview,
  .desktop:has(.visionview) .visionview,
  .desktop:has(.v18-desk) .v18-desk {
    position: fixed;
    inset: 8px;
    /* A full-bleed surface may fade in, never slide: 'appear' translates Y by 7 px
       for half a second, so a measurement taken during it reported "the caption
       moved the map" (A01) when the map was still arriving. Opacity-only keeps the
       rect stable from the first frame. */
    animation: jr-surface-in 320ms ease-out;
  }
  @keyframes jr-surface-in {
    from { opacity: 0; }
    to { opacity: 1; }
  }
  @media (max-width: 700px) {
    .desktop:has(.mapview) .mapview,
    .desktop:has(.visionview) .visionview,
    .desktop:has(.v18-desk) .v18-desk {
      inset: 5px;
    }
  }

  /* The core docks in Deskview the way the videos show it: bottom right, in the
     chrome, never over the feed. The transition is the same one .engaged uses, so
     it slides rather than jumps. */
  .desktop:has(.v18-desk) .core {
    left: calc(100% - 97px);
    top: calc(100% - 99px);
    width: var(--jr-core-dock);
    height: var(--jr-core-dock);
  }
  @media (max-width: 700px) {
    .desktop:has(.v18-desk) .core {
      left: calc(100% - 55px); top: calc(100% - 57px);
      width: 77px; height: 77px;
    }
  }
  .desktop:has(.v18-desk) .corestate {
    top: auto; bottom: 30px; left: auto; right: 35px; transform: none; font-size: 9px;
  }

  /* A window may never paint over the strip's text: the strip wins the paint
     order inside its own corner. */
  #jr-caption[data-mode='docked'] { z-index: 47; }
`;

/**
 * Install the static overlay contract. Kept as a function because main.js already
 * calls it once at boot, and because it is the one place that owns the core's
 * Deskview dock.
 */
export function installOverlaySpace(doc = document) {
  if (doc.getElementById('jr-overlay-space')) return;
  const style = doc.createElement('style');
  style.id = 'jr-overlay-space';
  style.textContent = CSS;
  doc.head.append(style);
}
