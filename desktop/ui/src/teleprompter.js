// Typewriter captions under the core, in sync with the spoken audio.
//
// Rishan's reference is CarterUI (github.com/rishanpan/CarterUI): text broken into
// short lines, each line revealed like a mechanical typewriter with a blinking
// caret, centred under the core. What CarterUI cannot do (it types on a fixed 1 s
// timer per line) is stay in step with real speech, so this keeps its look and
// drives the characters from the audio clock instead.
//
// Sync model: while PCM is playing, characters advance at
//   cps = characters / measured audio seconds
// which is self-correcting: the first frames of a sentence tell us how fast this
// voice is reading *this* sentence, and the caret lands on the last word as the
// last sample plays. If the audio queue drains before the text finishes (a dropped
// frame), typing accelerates instead of hanging mid-word.
//
// It never invents text: `say()` only ever types what the assistant actually said.

const LINE_MAX = 50; // CarterUI's line length, kept so the look transfers
const MIN_CPS = 6;
const MAX_CPS = 90;
// How long the speaker must stay silent before the caption decides the audio is
// really over: longer than the seam between two synthesised sentences, short
// enough that a viewer would not notice the caption waiting.
const SILENCE_GRACE_MS = 1200;

export class Teleprompter {
  constructor({ root = document.body } = {}) {
    this.root = root;
    this.el = null;
    this.lineEl = null;
    this.target = '';
    this.owner = null;
    this.shown = 0;
    this.audioSeconds = 0;
    this.audioChars = 0;
    this.clipQueue = [];
    this.timeline = [];
    this.lastCps = 0;
    this.lastPlayed = 0;
    this.silentSince = 0;
    this.catchUp = false;
    this.startedAt = 0;
    // The last `played` the caption was measured against. A value that goes
    // backwards means the audio clock restarted under text that is still on
    // screen, which is exactly how B-15 measured 196 of 332 characters shown
    // with `played: 0` (driver pending-audio): the words survived a clock reset.
    this.lastPlayed = 0;
    this.typing = false;
    this.streaming = false;
    // One identity per reply. A probe can tell "the reply I started" from the one that
    // was on screen a millisecond before it, instead of reading a foreign audio clock.
    this.replyId = 0;
    this.raf = 0;
    this.fadeTimer = 0;
    this.coreEl = null;
    // 8.0: the reference clip (see notes/typewriter note) types whole words, and a reply whose
    // audio never reports "drained" used to leave the finished line on screen forever.
    this.typewriter = true;
    this.lastProgressAt = 0;
    // The speaker's drain event, bound by main.js; see `watchDrain()`.
    this.speakerIdle = null;
    this.drainWatch = null;
    this.drainAt = 0;
    // Word timings straight from the TTS (P0-2 decision: timestamp_granularities:["word"]),
    // so the reveal lands on the voice instead of being interpolated from audio length.
    this.wordTable = [];
  }

  ensure() {
    if (this.el) return this.el;
    const box = document.createElement('div');
    box.id = 'jr-caption';
    // QA reads a reply from here and from nowhere else: a notice goes to
    // `#toast[data-jarvis-toast]` and is never speech (BUG-03 measured a toast
    // as an answer once). The marker keeps that separable without CSS classes.
    box.dataset.jarvisCaption = '1';
    box.className = 'caption-strip'; // the class the overlap test looks for
    box.setAttribute('role', 'status');
    box.setAttribute('aria-live', 'polite');
    box.innerHTML = '<div class="jr-caption-line"><span class="jr-caption-text"></span><span class="jr-caption-caret"></span></div>';
    this.root.append(box);
    this.el = box;
    this.textEl = box.querySelector('.jr-caption-text');
    this.caretEl = box.querySelector('.jr-caption-caret');
    this.lineEl = box.querySelector('.jr-caption-line');
    // The strip only calls place() while it types, so a cap released by a fade could stay
    // released when a window opens or resizes underneath a live strip — caption_clearance saw
    // exactly that once inside the full suite and never standalone (a 466 px window left
    // uncapped under a strip whose top was 504.75). Re-run the cap whenever the workspace or the
    // viewport changes while the strip is visible; the `capping` flag stops the observer seeing
    // our own maxHeight writes.
    let healFrame = 0;
    const heal = () => {
      if (this.capping || healFrame) return;
      healFrame = requestAnimationFrame(() => {
        healFrame = 0;
        if (this.el?.classList.contains('active')) this.place();
      });
    };
    if (typeof MutationObserver === 'function') {
      const work = document.querySelector('.workspace');
      this.watch = new MutationObserver(heal);
      if (work) this.watch.observe(work, { childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class'] });
      // The strip lives on body, not in the workspace, and its own wrapping moves the lane's
      // top — so it is observed too, which is what keeps the cap right as a reply grows.
      const body = document.body;
      if (body) {
        this.watch.observe(body, { childList: true });
        this.watch.observe(box, { attributes: true, attributeFilter: ['style', 'class'], characterData: true, subtree: true });
      }
    }
    // A resize settles over several frames: the strip rewraps, the windows reflow, and the dock
    // moves. One pass at event time left a 3 px overlap at 1000x640 on the MSI (measured with
    // 1080p-sized coordinates, i.e. the pass ran before the new layout existed), so follow it.
    window.addEventListener('resize', () => {
      heal();
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(heal);
      setTimeout(heal, 120);
      setTimeout(heal, 400);
    });
    // A rewrap can change the strip's height with nothing for the mutation observer to see.
    // The bundled faces are `font-display: swap`, so a caption laid out in the fallback is
    // capped for one line and grows a second when Poppins arrives; nothing on the strip's own
    // attributes or text changes, so heal() never runs. Run 48975928221 is that shape: at
    // 1000x640 @ 125 % the window kept the 458 px cap computed from the one-line strip
    // (top 528.25) while the two-line strip's top was 506.5, so the window ended at 515.9 and
    // its footer at 515.1, both inside the caption. ResizeObserver reports the strip's own size
    // change, after layout and before paint, so the cap lands in the frame the strip grows.
    //
    // It re-caps windows only, never the whole place(): place() can switch data-mode, and a
    // mode switch changes the strip's own font and padding. Resizing the observed element from
    // inside its own callback is what makes Chromium log "ResizeObserver loop completed with
    // undelivered notifications", which a Windows row would read as a page error. The strip's
    // height cannot move it relative to the dock (both are anchored to the bottom), so the
    // dock lift does not need re-running here.
    if (typeof ResizeObserver === 'function') {
      this.sizer = new ResizeObserver(() => {
        if (this.el?.classList.contains('active')) this.keepWindowsClear();
      });
      this.sizer.observe(box);
    }
    // A font that lands between two size observations: re-place fully, from outside any
    // observer callback, so the mode and the dock lift are re-read too.
    const refont = () => {
      if (this.el?.classList.contains('active')) this.place();
    };
    if (document.fonts?.addEventListener) document.fonts.addEventListener('loadingdone', refont);
    if (document.fonts?.ready?.then) document.fonts.ready.then(refont).catch(() => {});
    this.heal = heal;
    return box;
  }

  // A non-core view is anything that puts a window or a fullscreen view in the
  // workspace: map, workspace, news, research, desk, documents, settings. On those
  // the caption is a compact strip in the corner (CSS `data-mode='docked'`), never
  // a wide block over the middle of a map or a window. The core's own docked
  // position stays as a fallback for a layout the workspace check cannot see.
  onCoreView() {
    const desktop = document.querySelector('.desktop');
    if (desktop?.classList.contains('engaged')) return false;
    const work = document.querySelector('.workspace');
    if (work && work.children.length) return false;
    const core = this.coreEl || (this.coreEl = document.querySelector('.core'));
    if (!core) return true;
    const rect = core.getBoundingClientRect();
    return rect.left + rect.width / 2 <= window.innerWidth * 0.62;
  }

  // Under the core when it is centred; a docked strip when a view is open.
  place() {
    const core = this.coreEl || (this.coreEl = document.querySelector('.core'));
    if (!this.el) return;
    const docked = !this.onCoreView();
    const mode = docked ? 'docked' : 'below-core';
    if (this.el.dataset.mode !== mode) this.el.dataset.mode = mode;
    if (docked) {
      this.el.style.top = '';
      this.el.style.bottom = '';
      this.keepDockClear();
      this.keepWindowsClear();
      return;
    }
    if (!core) return;
    const rect = core.getBoundingClientRect();
    // Below the clock and the state word, not just below the ring: the first
    // version typed straight through the clock.
    const stateEl = this.root.querySelector('#corestate') || this.root.querySelector('.clock');
    const floor = stateEl ? stateEl.getBoundingClientRect().bottom : rect.bottom;
    let top = Math.max(rect.bottom, floor) + 18;
    // Never let the card grow into the dock: measured against the dock's real top, so
    // a short window moves the line up instead of overlapping a target.
    const dock = this.root.querySelector('.dock');
    if (dock) {
      const dockTop = dock.getBoundingClientRect().top;
      const height = this.el.getBoundingClientRect().height || 0;
      if (dockTop > 0 && height) top = Math.min(top, dockTop - height - 14);
    }
    const topPx = `${Math.round(top)}px`;
    if (this.el.style.top !== topPx) this.el.style.top = topPx;
    this.el.style.bottom = '';
    this.keepWindowsClear();
  }

  /** The dock is centred along the bottom, and at 1440x900 the corner strip
   * crossed its left edge by 12 px (run 48951788517). Lift the strip above the
   * dock's band. Trimming its width instead wrapped the text, which moved the
   * caption's top and made the window cap chase it — a review caught that
   * oscillation. Height is unchanged by a move, so one placement is stable. */
  keepDockClear() {
    if (!this.el) return;
    this.el.style.bottom = ''; // back to the stylesheet's band unless this dock needs more
    const dock = this.root.querySelector('.dock');
    if (!dock) return;
    const strip = this.el.getBoundingClientRect();
    const box = dock.getBoundingClientRect();
    if (box.width < 4) return;
    // On the first frame after a mode switch the strip can have no width yet, and a
    // transform still in flight moves its measured left. Use the stylesheet's own
    // max-width from its anchored left edge, so the decision is the same on every frame.
    const maxWidth = parseFloat(getComputedStyle(this.el).maxWidth)
      || Math.min(560, innerWidth * 0.52);
    // offsetLeft, not getBoundingClientRect().left: while the mode transition moves
    // the strip it is still translateX(-50%), so the measured left is half a caption
    // off-screen. The anchored left edge is the one the overlap rule is about.
    const left = this.el.offsetLeft;
    const right = left + maxWidth;
    const overlapsX = right > box.left - 12 && left < box.right + 12;
    if (!overlapsX) return;
    // 12 px, the same clearance keepWindowsClear uses. Rounding down would put
    // the strip back inside the dock by up to half a pixel on a fractional pass.
    this.el.style.bottom = `${Math.ceil(innerHeight - box.top + 12)}px`;
  }

  /** No window may sit under the caption.
   *
   * The strip is an overlay in a lane of its own: above the status bar when docked,
   * under the core when centred. Panels already reserve that lane for their *content*
   * (`--caption-h` in polish.css), but a window's box can still reach into it, and
   * then the strip covers the window's own footer. B-07 measured exactly that at
   * 1000x640: the strip's top at 546 and a window ending at 567.55, 21.5 px of a
   * control hidden behind text.
   *
   * So the window keeps its top and its width, and its height is capped to end above
   * the strip; the body scrolls inside, nothing is lost. The cap is remembered
   * alongside the window's natural height, because otherwise each frame would see a
   * window that no longer overlaps (it was just capped) and grow it back — an
   * oscillation at 60 Hz while the caption types.
   */
  keepWindowsClear() {
    if (!this.el || this.capping) return;
    this.capping = true;
    // "Live" is text on screen *and* visible: a faded strip that still holds its text and its
    // rect is exactly the state an acceptance harness can measure, and releasing the cap there
    // reported "caption over a window" for a caption nobody could see. The fade now empties the
    // text (below), so this is also what makes the two agree.
    const hasText = (this.el.textContent || '').trim().length > 0;
    const live = hasText && this.el.classList.contains('active');
    const strip = live ? this.el.getBoundingClientRect() : null;
    // 12 px, not 8: the acceptance rule is "at least 8 px below any window", and a sub-pixel
    // layout pass after a resize can eat a couple of them.
    const gap = 12;
    for (const node of this.root.querySelectorAll('.window')) {
      // Released only when the strip goes or when the window has already been capped and no
      // longer needs it — never decided from a remembered "natural" height. That bookkeeping
      // was the weak point: a window that grew after its first cap (a headline list arriving)
      // kept a stale natural height, so the cap could be dropped and never re-applied, and the
      // strip sat on the window (2 rows, intermittently, in the acceptance matrix).
      if (!strip || strip.height < 4) {
        this.releaseWindow(node);
        continue;
      }
      const capped = node.dataset.jrCaptionCap === '1';
      const box = node.getBoundingClientRect();
      // Cap every window that shares the strip's columns and starts above it, not
      // only one that already reaches the lane. The news window is short while its
      // feed loads, so the old check skipped it, and it then grew to 499 px under
      // the caption once the rows arrived (run 48951788517, 1000x640). A max-height
      // above the natural height changes nothing until the window tries to grow.
      const overlapsX = box.right > strip.left - gap && box.left < strip.right + gap;
      const startsAboveLane = box.top < strip.top - gap;
      if (!overlapsX || !startsAboveLane) {
        this.releaseWindow(node);
        continue;
      }
      // Floor, not round: rounding up by half a pixel is how a clearance rule
      // becomes a 1 px collision on a fractional layout pass.
      //
      // No "too little left to be a window, leave it" branch: releasing hands the window its
      // natural height back, which is precisely the state that covers the caption, so a small
      // remaining height is capped too and the body scrolls. `startsAboveLane` already means
      // there is at least `gap` of room, so this cannot go negative.
      const cap = Math.max(0, Math.floor(strip.top - gap - box.top));
      // A caption in the wrong lane must not shrink a window to nothing. This is how
      // the P0-4 matrix saw "0 windows on screen": the strip had been placed under a
      // centred core before the workspace engaged, so every news window's top sat
      // above it and the cap came out at 0. Re-place the caption once (engaged now
      // docks it above the dock); if it cannot move, the window keeps its height and
      // the overlay is the thing that yields.
      if (cap < 120 && !this.replacing) {
        this.replacing = true;
        this.capping = false;
        const before = this.el.getBoundingClientRect().top;
        this.place();
        this.capping = true;
        const moved = Math.abs(this.el.getBoundingClientRect().top - before) > 1;
        this.replacing = false;
        if (moved) return this.keepWindowsClear();
        this.releaseWindow(node);
        continue;
      }
      if (!capped) node.dataset.jrCaptionPreviousMaxHeight = node.style.maxHeight;
      node.dataset.jrCaptionCap = '1';
      if (node.style.maxHeight !== `${cap}px`) node.style.maxHeight = `${cap}px`;
    }
    this.capping = false;
  }

  releaseWindow(node) {
    if (!node.dataset.jrCaptionCap) return;
    delete node.dataset.jrCaptionNatural;
    delete node.dataset.jrCaptionCap;
    node.style.maxHeight = node.dataset.jrCaptionPreviousMaxHeight || '';
    delete node.dataset.jrCaptionPreviousMaxHeight;
  }

  /** Give every window its own height back: the caption is gone. */
  releaseWindows() {
    if (!this.el) return;
    // A lifted strip (above the dock) must not keep its inline bottom once it is
    // gone: the next caption may be centred, where that bottom would float it.
    this.el.style.bottom = '';
    for (const node of this.root.querySelectorAll('.window')) this.releaseWindow(node);
  }

  /** The baseline keeps a transcript strip in a centred box; while the caption is
   *  typing the same words it is redundant, and on a map it sits over the middle. */
  setTranscriptQuiet(quiet) {
    document.body.classList.toggle('jr-caption-live', Boolean(quiet));
  }

  /** Start (or restart) a caption for a reply.
   *
   * One reply has one owner, and the voice loop wins. On a voice-loop turn the
   * socket describes the same answer a second time (`state.appendAssistant`
   * extends it, `turn.done` repeats it), which restarted the line from zero near
   * The end of a long reply — the live probe: 49 of 352 characters on screen
   * when the audio stopped. A socket caption may never take over from a spoken
   * one; the loop always may, whichever arrives first.
   */
  say(text, owner = null, { streaming = false } = {}) {
    const raw = String(text || '').replace(/\s+/g, ' ');
    const clean = streaming ? raw.trimStart() : raw.trim();
    if (!clean) return;
    if (owner !== 'voice' && this.owner === 'voice') return;
    this.ensure();
    clearTimeout(this.fadeTimer);
    this.streaming = streaming;
    // Also applied here: Settings can flip the switch before any caption exists.
    this.el.classList.toggle('instant', !this.typewriter);
    this.owner = owner || this.owner;
    this.target = clean;
    this.shown = 0;
    this.audioSeconds = 0;
    this.audioChars = 0;
    this.clipQueue = [];
    this.timeline = [];
    this.lastCps = 0;
    this.lastPlayed = 0;
    this.silentSince = 0;
    this.catchUp = false;
    this.startedAt = performance.now();
    this.lastProgressAt = this.startedAt;
    this.wordTable = [];
    this.wordCursor = 0;
    this.typing = true;
    this.releaseDrain();
    this.replyId += 1;
    // The clock that belongs to THIS reply. A clock with another id is the previous
    // utterance's, and reading it here is what published `drift: -1.283` at 1 ms into
    // B-15 (run 49027087576) before the reply had made a sound.
    this.clockId = this.clock?.()?.id ?? null;
    // A reply must be able to end even if the renderer stops running frames. B-15 on
    // Windows (run 49018465582) ended with 332 of 332 characters shown, played ==
    // scheduled == 20.325, playing false, and `typing` still true: every path that
    // clears it lived in the once-a-frame tick, and a throttled WebView2 ran no more
    // of them. One small timer, only while a line is typing, is the way out.
    clearInterval(this.settleTimer);
    this.settleTimer = setInterval(() => this.settleDone(), 300);
    this.el.classList.add('active');
    this.el.classList.remove('done');
    this.setTranscriptQuiet(true);
    this.place();
    // Publish this reply at once, before any frame runs. The object a probe reads used
    // to survive from the PREVIOUS reply until this one's first tick, so a sample taken
    // at the row's first millisecond paired a caption that had just reset to zero with
    // the last turn's audio clock: run 49027087576's `worstSample` was `at: 1 ms,
    // audioSeconds: 11.287, drift: -1.283`, which is not this reply's drift at all.
    // `played: null` claims no clock until there is one, so no drift is invented.
    this.publish({ played: null, playedRaw: null, finishedAudio: false, driver: 'reply-start' });
    if (!this.raf) this.tick();
  }

  /** More text for the same reply (streaming tokens): extend, do not restart. */
  append(text, owner = null) {
    const clean = String(text || '').replace(/\s+/g, ' ');
    if (owner !== 'voice' && this.owner === 'voice') return undefined;
    if (!this.typing) return this.say(clean, owner, { streaming: true });
    this.target = (this.target + clean).replace(/ {2,}/g, ' ');
    return undefined;
  }

  /** A final packet is a reconciliation, not a second answer or a new clock. */
  finalize(text, words) {
    const final = String(text || '').replace(/\s+/g, ' ').trim();
    if (!final) return;
    if (this.owner !== 'socket') this.say(final, 'socket', { streaming: true });
    else if (this.target.trim() !== final) {
      this.target = final;
      this.shown = Math.min(this.shown, final.length);
    }
    if (Array.isArray(words) && words.length) this.setWords(words);
    this.render();
  }

  endStream() {
    this.streaming = false;
    if (!this.typing || !this.el) return;
    this.settleDone();
  }

  /** One place that decides a reply's caption is over.
   *
   * Called from the render loop, from `endStream()`, and from a timer. The last one is
   * what matters on Windows: a fully revealed caption with its audio drained still read
   * `typing: true`, because `finish()` could only be reached from a frame and the
   * renderer had stopped producing them (run 49018465582). It also covers a reply whose
   * text is final before its last sample plays: no later packet is coming, so the line
   * is over even if the queue has a tail.
   */
  settleDone() {
    if (!this.typing) {
      clearInterval(this.settleTimer);
      this.settleTimer = 0;
      return;
    }
    const clock = this.clockNow();
    // Streaming text may still arrive; only a closed reply can settle this way. A
    // LOCAL reply is the exception, and only when every character it knows about has
    // been spoken and its audio has finished: then nothing in this reply is still
    // coming, so a speak() promise that has not called endStream() is not going to
    // (run 49021811728: 332/332 shown, played == scheduled, `streaming: true`).
    //
    // No stillness wait here. It was 1.5 s, and that was a timer: B-15 (run 49027087576)
    // sat in exactly this state for ~25 s with `typing: true` because an occluded
    // renderer had throttled every timer in the page to about one a minute. The queue is
    // empty and the whole reply is on screen, so there is nothing left to wait for. A
    // local reply's text is known in full when it starts, so `shown >= target` cannot be
    // true while later sentences have yet to be spoken.
    if (this.streaming) {
      if (this.owner !== 'voice') return;
      if (this.replyPhase?.()?.startsWith?.('synth')) return;
      if (!clock || !(clock.scheduled > 0)) return;
      if (clock.playing) {
        // The tail is still playing. Wait on the queue's own end event, not on a timer.
        this.watchDrain();
        return;
      }
      if (this.shown < this.target.length) return;
      this.streaming = false;
    }
    if (clock && clock.scheduled > 0 && !clock.playing && this.shown < this.target.length) {
      // Once the last real sample played, the remaining text may complete immediately;
      // no trailing transcription should keep the voice busy.
      this.shown = this.target.length;
      this.render();
    }
    if (this.shown >= this.target.length) this.finish();
  }

  /** Close the caption when the speaker's queue ends, without a page timer.
   *
   * Registered by `setSpeakerIdle()` (main.js binds it to `Speaker.whenDrained()`). One
   * shot: a reply that is not settled by that drain registers again on its next attempt,
   * and `finish()` drops any watch still pending.
   */
  watchDrain() {
    if (this.drainWatch || !this.speakerIdle) return;
    // A drain that disagrees with the clock (a test double, or an event that arrives
    // before its own audio is accounted for) must not re-register in a tight loop: the
    // re-arm waits a moment, and the 300 ms timer is the backstop in that case.
    if (performance.now() - (this.drainAt || 0) < 50) return;
    this.drainWatch = this.speakerIdle(() => {
      this.drainWatch = null;
      this.drainAt = performance.now();
      this.settleDone();
    }) || null;
  }

  /** Drop a pending drain watch: the reply it belonged to is over or replaced. */
  releaseDrain() {
    if (!this.drainWatch) return;
    try { this.drainWatch(); } catch { /* already gone */ }
    this.drainWatch = null;
  }

  /** Bind the drain above. `fn(done)` registers `done`, and returns an unsubscribe. */
  setSpeakerIdle(fn) {
    this.speakerIdle = fn;
  }

  /** This reply's clock, and nothing else.
   *
   * `say()` records the id the speaker is on. A clock carrying another id is the
   * previous utterance still winding down, and reading it here is what published
   * `drift: -1.283` at 1 ms into B-15 (run 49027087576), before this reply had made a
   * sound. A clock without an id is a test double and is trusted.
   */
  clockNow() {
    const clock = this.clock?.();
    if (!clock) return null;
    if (this.clockId != null && clock.id !== undefined && clock.id !== this.clockId) {
      // One reset lands after `say()` on the local path: the main wrapper resets the
      // clock, then `VoiceLoop.speak()` stops the previous queue, which is a second
      // reset. That clock starts empty, so it is this reply's clock and the caption
      // adopts it. A previous reply's clock still carries its audio and stays rejected.
      if (clock.scheduled === 0 && clock.played === 0) {
        this.clockId = clock.id;
        return clock;
      }
      return null;
    }
    return clock;
  }

  /** Audio the speaker just queued; used to measure the reading rate.
   *
   * `chars` is how much of the target that audio actually speaks. It matters on
   * the voice loop, which synthesises one clip per sentence: without it the rate
   * was `whole reply / first sentence's audio`, which spent a six-sentence answer
   * in ~7 s against 37 s of speech. Streaming socket frames pass no `chars` —
   * there the frame is the text received so far, which is the old behaviour.
   */
  audio(seconds, chars) {
    if (!this.typing) return;
    const duration = Math.max(0, Number(seconds) || 0);
    this.audioSeconds += duration;
    if (Number.isFinite(chars) && chars > 0) {
      this.audioChars += chars;
      // One chunk of the utterance: the audio it takes, and the characters it says.
      // The caption maps played seconds through this list, so a 40 s reply drifts by
      // milliseconds instead of the ~10 s a wall clock produced.
      this.timeline.push({ at: this.audioSeconds, seconds: duration, chars });
    }
  }

  /** Characters that the given number of played seconds should have revealed. */
  charsAt(played) {
    if (this.timeline.length) {
      let total = 0;
      for (const chunk of this.timeline) {
        const start = chunk.at - chunk.seconds;
        if (played >= chunk.at) {
          total += chunk.chars;
          continue;
        }
        if (played > start && chunk.seconds > 0) {
          total += chunk.chars * ((played - start) / chunk.seconds);
        }
        return Math.round(total);
      }
      return Math.round(total);
    }
    // Streaming PCM frames carry no character counts; spread the line over the
    // audio that is actually scheduled.
    if (this.audioSeconds > 0) {
      return Math.round(this.target.length * Math.min(1, played / this.audioSeconds));
    }
    return 0;
  }

  /** The next clip to be played speaks this many characters (voice-loop path). */
  clip(chars) {
    const count = Number(chars);
    if (Number.isFinite(count) && count > 0) this.clipQueue.push(count);
  }

  /** Take the character count for the clip the speaker is about to push. */
  takeClip() {
    return this.clipQueue.length ? this.clipQueue.shift() : 0;
  }

  /** Characters of this reply no clip has been booked for yet.
   *
   * The last resort when a clip arrives without its own count: booking that audio nowhere
   * leaves `audioSeconds` short of what the speaker actually scheduled, so `secondsAt()`
   * maps the rest of the line onto audio the reply does not have and the caption runs
   * ahead of the voice (run 48695708046: 16.4 s booked for a reply that played 24.6 s). */
  restChars() {
    return Math.max(0, this.target.length - this.audioChars);
  }

  rate() {
    // Test aid: a screenshot run can slow the typewriter down to catch a frame
    // mid-sentence. Not a user setting and not persisted.
    if (Number(window.__jrCaptionRate) > 0) return Number(window.__jrCaptionRate);
    // Characters per second implied by the audio we have for the text it covers.
    if (this.audioSeconds > 0.2 && this.audioChars > 0) {
      const cps = this.audioChars / this.audioSeconds;
      return Math.max(MIN_CPS, Math.min(MAX_CPS, cps));
    }
    return 15; // ~150 wpm before the first frame arrives
  }

  tick() {
    this.raf = requestAnimationFrame(() => this.tick());
    if (!this.typing) return;

    // Preferred: the speaker's own clock. `played` is seconds of this utterance's
    // audio that have passed through the graph, so the text cannot run ahead of the
    // voice or lag behind it — the two failure modes the wall clock produced.
    const clock = this.clockNow();
    if (clock && clock.scheduled > 0.05) {
      // Publish the raw reading too: clamping hides a clock that has run past
      // what was booked, and that disagreement is the thing B-15 measures.
      const rawPlayed = Math.max(0, clock.played);
      const played = Math.min(rawPlayed, clock.scheduled);
      // The clock restarting under a line that is already partly shown is the
      // bug B-15 measured: the words stayed, the audio they were measured
      // against did not, so the caption claimed ~14 s of voice it never had.
      // Text may lag the voice; it may never lead it.
      if (this.lastPlayed > 0.05 && played + 0.05 < this.lastPlayed) this.rebaseTo(played);
      this.lastPlayed = played;
      const finishedAudio = clock.playing === false && played >= clock.scheduled - 0.05;
      // If the queue has drained but characters remain (text arrived after the last
      // chunk), finish the line rather than holding it forever.
      let want = !this.typewriter ? this.target.length : this.revealAt(played);
      if (finishedAudio && !this.streaming && want < this.target.length) {
        this.catchUp = true;
        want = Math.min(this.target.length, Math.max(want, this.shown) + Math.ceil((this.target.length - this.shown) * 0.25) + 1);
      }
      // No snapping here. The comment that used to sit on this line promised it belonged to
      // the interpolation fallback only, and then ran it for every reply without word
      // timings - which is every reply on the local voice path. Snapping down to the last
      // space sheds up to one whole word of the audio clock, and B-15 measures the audio
      // clock: run 48696710139 (04ef868) worst drift 0.599 s against a 0.5 budget, with the
      // clock itself correct at 16.4 s of audio for 332 characters. One word at that rate is
      // ~0.6 s, which is the whole overrun. A frame-accurate clock should place the caret
      // mid-word; that is the same choice Rishan made for timed replies (03:10).
      const before = this.shown;
      this.shown = Math.min(this.target.length, Math.max(this.shown, want));
      if (this.shown !== before) this.lastProgressAt = performance.now();
      this.render();
      this.maybeFinish(finishedAudio);
      this.publish({ played, playedRaw: rawPlayed, finishedAudio, driver: 'audio' });
      return;
    }

    // While an audible reply is open, wait for its first samples. Do not
    // type at a speculative wall-clock rate during provider/model latency.
    if (this.streaming && this.typewriter) {
      // No audio is queued for this utterance AND the clock reports nothing
      // played. Only then can this be a clock that restarted under words already
      // on screen. A stream gap with a clock that merely has no queued chunks
      // keeps its played value, and must not wipe text the user already heard.
      if (this.lastPlayed > 0.05 && (!clock || clock.played <= 0.05)) {
        this.shown = 0;
        this.lastPlayed = 0;
        this.lastProgressAt = performance.now();
      }
      this.render();
      this.publish({ played: 0, finishedAudio: false, driver: 'pending-audio' });
      return;
    }

    // Fallback: no audio graph yet (first frames, a silent turn, or a browser with no
    // AudioContext). Same behaviour as before, measured against the target text.
    const playing = (this.speakerPlaying?.() ?? true) !== false;
    if (playing) {
      this.silentSince = 0;
    } else if (!this.silentSince) {
      this.silentSince = performance.now();
    }
    const audioDrained = !playing && performance.now() - this.silentSince > SILENCE_GRACE_MS;
    const cps = this.rate() * (audioDrained ? 6 : 1);
    if (Math.abs(cps - this.lastCps) > 0.5 && this.shown > 0) {
      this.startedAt = performance.now() - (this.shown / cps) * 1000;
    }
    this.lastCps = cps;
    const next = this.typewriter
      ? Math.min(this.target.length, Math.floor((performance.now() - this.startedAt) / 1000 * cps))
      : this.target.length;
    const before = this.shown;
    this.shown = Math.max(this.shown, this.atWordBoundary(next));
    if (this.shown !== before) this.lastProgressAt = performance.now();
    this.render();
    this.maybeFinish(audioDrained);
    this.publish({ played: null, finishedAudio: audioDrained, driver: 'fallback' });
  }

  /** Pull the visible text back to what the (restarted) audio clock supports. */
  rebaseTo(played) {
    const supported = Math.max(0, Math.round(this.charsAt(played)));
    if (this.shown > supported) {
      this.shown = supported;
      this.lastProgressAt = performance.now();
    }
  }

  /** One place that writes the DOM, so every driver behaves identically. */
  render() {
    // Typewriter off: the whole reply at once, and no caret (a subtitle, not an effect).
    const displayed = this.typewriter ? this.target.slice(0, this.shown) : this.target;
    if (this.textEl.textContent !== displayed) this.textEl.textContent = displayed;
    this.lineEl.classList.toggle('wrapped', this.target.length > LINE_MAX);
    this.caretEl.classList.toggle('waiting', this.shown >= this.target.length && this.typing);
  }

  /** Test hook for E2E runs: a stable read of what the caption is doing. */
  publish(state) {
    window.__jarvisCaption = {
      mode: this.el?.dataset.mode || 'below-core',
      replyId: this.replyId,
      target: this.target.length,
      shown: this.shown,
      wordChars: this.wordsAt(Number(state.played) || 0),
      linearChars: Math.round(this.charsAt(Number(state.played) || 0)),
      typing: this.typing,
      // Whether the reply's text is still open, and where the local loop is while it
      // is. Together they tell a frozen renderer apart from a reply whose speak()
      // never resolved, named down to the await.
      streaming: this.streaming,
      voicePhase: this.replyPhase?.() || null,
      playing: Boolean(this.speakerPlaying?.()),
      driver: state.driver,
      played: state.played,
      playedRaw: state.playedRaw ?? state.played,
      audioSeconds: Number(this.audioSeconds.toFixed(3)),
      // What the speaker has queued against it. These two belong on the row together: they
      // disagree exactly when a clip's audio was booked nowhere. The cap at `audioSeconds`
      // means a reply where the second number is the larger one cannot keep its caption in
      // step, however well the reveal tracks `played`.
      scheduled: Number((this.clockNow()?.scheduled || 0).toFixed(3)),
      // Positive = text is ahead of the voice, negative = behind it, in seconds.
      drift: state.played === null
        ? null
        : Number((state.played - this.secondsAt(this.shown)).toFixed(3)),
      box: this.el ? (() => {
        const r = this.el.getBoundingClientRect();
        return { left: Math.round(r.left), top: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height) };
      })() : null,
    };
  }

  /** Whole words only. The reference clip advances word for word and a half-typed word reads as
   *  a glitch, so a character position is quantised back to the last complete word. */
  atWordBoundary(position) {
    const text = this.target;
    if (position >= text.length) return text.length;
    const end = text.lastIndexOf(' ', position);
    return end <= 0 ? 0 : end;
  }

  /** Typewriter on/off, from Settings. Off shows the whole reply at once: no per-word
   *  reveal, no caret — the caption is then a normal subtitle, not an effect. */
  setTypewriter(on) {
    this.typewriter = Boolean(on);
    this.el?.classList.toggle('instant', !this.typewriter);
    if (!this.typewriter && this.el) this.render();
  }

  /** Finish when the line is complete and nothing is arriving.
   *
   * `drained` is the audio path's own answer. The wall-clock backstop covers the case
   * where it never gives one — a dropped frame, or a socket turn with no clock — which
   * left the finished line on screen for good. That was Rishan's "the caption does not
   * fade after he stops talking". */
  maybeFinish(drained) {
    if (this.streaming || this.shown < this.target.length) return;
    if (drained || performance.now() - this.lastProgressAt > SILENCE_GRACE_MS) this.finish();
  }
  /** Word timings from the TTS (P0-2 decision; contract in jarvis-v8/notes/contract-changes.md).
   *
   * 21:xx: each entry is one *spoken phrase's* word, with cumulative `s`/`e` milliseconds
   * from the first audio sample of the turn, in played-audio time — already rescaled per
   * phrase for the speaking speed, so this class must NOT apply a rate factor of its own.
   * Entries may also arrive as `{text, start}` in seconds from an estimator; both are read.
   *
   * Provider words carry their own punctuation ("Sir.", "ready:") and may not match the caption
   * text character for character, so each word is located in the caption and recorded by the
   * index where it ENDS. Counting characters from the word list instead drifted whenever the
   * two texts differed — the ~5 % lead seen in testing.
   *
   * A table is only trusted when it covers most of the caption: a short or unrelated table
   * would hold the line still while the voice ran on, which is worse than interpolating.
   */
  setWords(words, { partial = false } = {}) {
    const list = Array.isArray(words) ? words : [];
    const parsed = [];
    for (const entry of list) {
      const raw = String(entry?.word ?? entry?.text ?? entry?.t ?? '').trim();
      if (!raw) continue;
      const milliseconds = Number(entry?.s);
      const seconds = Number(entry?.start);
      const start = Number.isFinite(milliseconds) && entry?.s !== null
        ? milliseconds / 1000
        : seconds;
      if (!Number.isFinite(start) || start < 0) continue;
      const endMs = Number(entry?.e);
      const endS = Number(entry?.end);
      const end = Number.isFinite(endMs) && entry?.e !== null ? endMs / 1000 : endS;
      // Letters and digits only: this is what is searched for, never what is displayed.
      const bare = raw.replace(/[^\p{L}\p{N}']+/gu, '');
      if (!bare) continue; // a punctuation-only token carries no text to reveal
      parsed.push({ bare, start, end });
    }
    if (!parsed.length) return false;

    // A table that starts at 0 is a full replay (turn.done repeats the turn); anything else is
    // the next spoken phrase of a paced delivery, so it continues where the last one stopped.
    // Times stay cumulative across the turn, which is what makes that safe.
    const fresh = this.wordTable.length === 0 || parsed[0].start <= 0.05;
    const { table, cursor, matched } = this.align(parsed, fresh ? 0 : this.wordCursor || 0, fresh ? [] : this.wordTable);
    const ok = fresh && !partial
      ? matched >= Math.max(8, this.target.trim().length * 0.6)
      : matched > 0;
    if (!ok) return false;
    this.wordTable = table;
    this.wordCursor = cursor;
    return true;
  }

  /** Locate each spoken word in the caption text, and keep its own time window and the
   *  character span it covers. Rishan (03:10): the reveal is LETTER by letter inside each
   *  word's window, so a word is only the anchor for when its letters start and finish. */
  align(parsed, from, seed) {
    const target = this.target;
    const lower = target.toLowerCase();
    let cursor = from;
    let matched = 0;
    const table = seed.slice();
    for (const { bare, start, end } of parsed) {
      const at = lower.indexOf(bare.toLowerCase(), cursor);
      if (at < 0) continue;
      // The word and its own trailing punctuation; a following space travels with its last
      // letter, so a line never stops on a bare word mark.
      let stop = at + bare.length;
      while (stop < target.length && !/\s/.test(target[stop])) stop += 1;
      table.push({
        start,
        end: Number.isFinite(end) && end > start ? end : null,
        from: cursor, // characters already on screen when this word begins
        to: stop,     // characters on screen when its last letter lands
      });
      cursor = stop;
      matched += bare.length;
    }
    return { table, cursor, matched };
  }

  /** How far the letter-by-letter table may trail the audio-anchored estimate, in characters.
   *
   *  B-15's budget is 0.5 s, and a reply reads at roughly 13-15 characters a second, so the cap has
   *  to sit under ~6 characters to stay inside it. It only ever applies when the table is *slower*
   *  than the clip — the normal case is the table leading, so this costs nothing visually. */
  static get MAX_LAG() {
    return 6;
  }

  /** What to show after `played` seconds: the word table's letter position, kept honest by the
   *  linear estimate from the real audio timeline.
   *
   *  B-15: on a 40 s reply the reveal ended 8.3 s behind the voice, growing through the reply —
   *  the table was pacing slower than the clip, and nothing checked it. The linear estimate is
   *  coarse but anchored (characters per measured audio second), so the table is allowed to lead
   *  it and may trail it by at most MAX_LAG characters. */
  revealAt(played) {
    const timed = this.wordsAt(played);
    if (timed === null) return this.charsAt(played);
    const linear = this.charsAt(played);
    return Math.max(Math.min(timed, this.target.length), linear - Teleprompter.MAX_LAG);
  }

  /** Characters that should be on screen after `played` seconds of this reply's audio, or
   *  null when no timing table was accepted (the caller then interpolates). */
  wordsAt(played) {
    if (!this.wordTable.length) return null;
    const table = this.wordTable;
    const limit = Math.min(this.target.length, table[table.length - 1].to);
    if (played < table[0].start) return 0;
    let revealed = 0;
    for (let i = 0; i < table.length; i += 1) {
      const word = table[i];
      const next = table[i + 1];
      // A word with its own end time uses it; an estimator that sends only starts falls back to
      // the next word's start, so every word still has a window to type inside.
      const windowEnd = word.end !== null ? word.end : next ? next.start : word.start;
      // Between two words — the real 100 ms / 50 ms pauses the server now sends — the reveal holds at
      // what has already landed. Returning the end of the reply here was a jump to the finish.
      if (played < word.start) return revealed;
      if (played < windowEnd) {
        const span = Math.max(0.001, windowEnd - word.start);
        const progress = Math.max(0, Math.min(1, (played - word.start) / span));
        const width = Math.max(1, word.to - word.from);
        // The first letter lands as the word starts and the last exactly as its window closes;
        // what must never happen is the whole word at the start of its window (Rishan, 03:10).
        const letters = Math.max(1, Math.min(width, Math.ceil(progress * width)));
        return Math.min(limit, word.from + letters);
      }
      revealed = word.to;
      if (!next) return limit;
    }
    return revealed;
  }

  secondsAt(chars) {
    if (!this.timeline.length) {
      return this.audioSeconds > 0 ? (chars / Math.max(1, this.target.length)) * this.audioSeconds : 0;
    }
    let remaining = chars;
    for (const chunk of this.timeline) {
      if (remaining <= chunk.chars) {
        return chunk.at - chunk.seconds + chunk.seconds * (remaining / Math.max(1, chunk.chars));
      }
      remaining -= chunk.chars;
    }
    return this.timeline[this.timeline.length - 1].at;
  }

  finish() {
    if (!this.typing) return;
    this.typing = false;
    this.releaseDrain();
    clearInterval(this.settleTimer);
    this.settleTimer = 0;
    this.textEl.textContent = this.target;
    this.el.classList.add('done');
    cancelAnimationFrame(this.raf);
    this.raf = 0;
    // Publish the end. A row finishes on `!typing`, and this is the only object it can
    // read: a reply that settled from `endStream()` or the settle timer ran no tick
    // afterwards, so the last published state still said `typing: true` with the audio
    // drained. B-15 measured exactly that shape for four runs while the caption itself had
    // already finished, and no amount of correct playback could have made the row pass.
    this.publish({ played: this.lastPlayed, finishedAudio: true, driver: 'done' });
    // Keep the finished line readable, then fade like CarterUI does. Docked used to
    // clear after 1.4 s, which is a glance and not a reading: over a map or a view the
    // caption is often the only copy of the answer (V8.2 §2.3). Reading time is now
    // proportional to the line, with the same hard cap for both modes.
    clearTimeout(this.fadeTimer);
    const docked = this.el.dataset.mode === 'docked';
    const chars = String(this.target || '').length;
    const linger = Math.min(10_000, Math.max(docked ? 2600 : 2600, 2200 + chars * (docked ? 45 : 14)));
    this.fadeTimer = setTimeout(() => {
      this.el.classList.remove('active', 'done');
      this.setTranscriptQuiet(false);
      // The line is over: empty it, so nothing can measure a caption that has faded. That is
      // Rishan's "captions fade out after he finishes speaking", and it is what stops a faded
      // strip from keeping the window cap hostage or being scored as an overlay.
      this.target = '';
      this.shown = 0;
      this.owner = null;
      this.wordTable = [];
      this.wordCursor = 0;
      this.textEl.textContent = '';
      this.releaseWindows();
    }, linger);
  }

  /** Barge-in or a new turn: drop the caption immediately. */
  clear() {
    this.typing = false;
    this.streaming = false;
    clearInterval(this.settleTimer);
    this.settleTimer = 0;
    this.target = '';
    this.shown = 0;
    this.owner = null;
    this.lastPlayed = 0;
    this.audioSeconds = 0;
    this.audioChars = 0;
    this.clipQueue = [];
    this.timeline = [];
    this.wordTable = [];
    this.wordCursor = 0;
    this.silentSince = 0;
    cancelAnimationFrame(this.raf);
    this.raf = 0;
    clearTimeout(this.fadeTimer);
    if (this.el) {
      this.el.classList.remove('active', 'done');
      this.textEl.textContent = '';
    }
    this.setTranscriptQuiet(false);
    this.releaseWindows();
    this.publish({ played: null, finishedAudio: true, driver: 'idle' });
  }

  setSpeakerPlaying(fn) {
    this.speakerPlaying = fn;
  }

  /** The audio clock: what has really played, so the text follows the voice. */
  setClock(fn) {
    this.clock = fn;
  }

  /** Where the local voice loop is (null for the socket path). */
  setReplyPhase(fn) {
    this.replyPhase = fn;
  }

  /** Test aid: show a caption line without a turn, e.g. for layout checks.
   *
   * Layout probes measure the line as a *finished* paragraph. Typing restarts from zero on every
   * say(), so a probe that re-shows to keep the caption alive was measuring "The|" — a 7.9 px
   * strip — and scoring the caption as too narrow or not visible. So this draws the whole line at
   * once and holds it: real replies still type, because say() resets `shown` for them.
   */
  show(text) {
    this.owner = null;
    this.say(String(text || 'This is the caption, at the width it really uses.'), 'test');
    if (!this.el) return null;
    this.wordTable = [];
    this.wordCursor = 0;
    this.shown = this.target.length;
    this.typing = false;
    this.el.classList.add('active');
    this.el.classList.remove('done');
    this.render();
    this.place();
    // The mode switch above lands its styles one frame later, and the first place()
    // can still see a strip with no width or the previous dock band. One deferred
    // pass settles both; it only moves the strip, so it cannot loop with its size.
    requestAnimationFrame(() => {
      if (this.el?.classList.contains('active')) this.place();
    });
    // `window.__jarvisCaption` is the state probes read; the typing loop normally publishes it,
    // and this path does not loop, so publish it here or every layout wait times out.
    this.publish({ played: null, finishedAudio: true, driver: 'probe' });
    return this.el.dataset.mode || null;
  }
}
