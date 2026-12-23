<template>
  <div id="main-content">
    <div class="sol-root" :class="{ 'is-wide': wide, 'has-rail-info': railInfo, 'is-kiosk': kioskMode }">
      <main class="sol-area-stage">
        <!-- Was a full-width banner row above the stage. On a phone that
             spent 44 px of a 640 px screen on a wordmark; now it floats over
             the Sun, and the Sun got the row back. Rendered HERE rather than
             inside SolarView3D so it paints with the entry chunk, before the
             engine has downloaded.

             Brand mark and title share one row (E5): they used to be
             positioned completely independently (brand pinned top-left,
             title centered with a max-width guessing how much room the
             brand needed) and at the title's max-width they collided
             exactly -- see the arithmetic on `.sol-topbar` in <style>
             below. A grid row reserves the brand's column structurally, so
             the title can't advance into it no matter how long the
             subtitle string or how large the guest's font size gets. -->
        <div class="sol-topbar">
          <div class="sol-topbar-brand">
            <brand-mark class="sol-brand" />
          </div>
          <p class="sol-title no-select" aria-label="Sol — the Sun right now">
            <span class="sol-title-name">Sol</span>
            <span class="sol-title-sub">the Sun right now</span>
          </p>
        </div>

        <!-- The whole app. Async because the WWT engine + three.js live only
             in this chunk, and its module scope installs wwtPinia on the app
             instance stashed by setAppHandle() below — main.ts must never
             import the engine (CLAUDE.md "Entry chunk must stay
             engine-free"). Mounted immediately now that there is nothing
             else to look at; never unmounted, because tearing down
             <WorldWideTelescope> leaves the engine's global texture caches
             pointing at a destroyed GL context and the Sun comes back black
             (footgun 17). -->
        <solar-view-3d />

        <!-- A phone tab reopened hours later still shows the data it loaded
             (field lines, regions and events load once). After 30+ minutes
             hidden, the page checks index.json and offers a reload when the
             pipeline has published since (T3). A reload, not a refetch: the
             engine cannot be remounted (footgun 17) and the URL holds state. -->
        <button v-if="newerData && !kioskMode" type="button" class="sol-newer" @click="reloadPage">
          New data is available · Refresh
        </button>
      </main>

      <!-- Desktop rail. On a phone these are overlays the guest opens from
           a button (see SolarView3D / TopBar); here there is room to leave
           them open, so the buttons that would duplicate them are hidden. -->
      <info-modal v-if="railInfo" inline class="sol-area-info" />
      <layer-panel v-if="wide" class="sol-area-layers" />

      <sun-stats class="sol-area-stats" :layout="wide ? 'two' : 'auto'" />
    </div>

    <info-modal v-if="!railInfo && sheet === 'info'" @close="sheet = null" />

    <!-- Kiosk only. Bottom right, inside the strip `.sol-root.is-kiosk`
         reserves, so the pill can never cover the stats bar (portrait) or
         the right-hand rail and the 3D scrubber (landscape). -->
    <button
      v-if="kioskMode"
      type="button"
      class="sol-take-home"
      @click="showTakeHomeQr"
    >
      <font-awesome-icon icon="qrcode" />
      <span>Take it with you</span>
    </button>

    <p v-if="attractActive" class="sol-attract-hint" aria-hidden="true">
      Touch to explore
    </p>

    <!-- Async so qrcode.vue stays out of the entry chunk: only a kiosk guest
         tapping the pill (or an intercepted credit link) ever needs it. -->
    <kiosk-qr-modal v-if="qrUrl" :url="qrUrl" :title="qrTitle" @close="closeQr" />
  </div>
</template>

<script lang="ts">
import { defineAsyncComponent, defineComponent, getCurrentInstance, h, onMounted, ref } from "vue";

import BrandMark from "./components/BrandMark.vue";
import InfoModal from "./components/InfoModal.vue";
import LayerPanel from "./components/LayerPanel.vue";
import SunStats from "./components/SunStats.vue";
import { attractActive, initAttract, stopAttract } from "./kiosk/attract";
import { KIOSK_RELOAD_HOUR, installKioskGuards, scheduleDailyReload } from "./kiosk/kiosk";
import { statsTrack } from "./kiosk/kioskStats";
import { isReachableFromPhone, takeHomeUrl } from "./kiosk/takeHome";
import { kiosk, railInfo, setAppHandle, sheet, textureChannel, wide } from "./state/useAppState";
import { initDeepLink } from "./state/useDeepLink";
import { type DiskStill, diskStillCaption, fetchDiskStill } from "./data/diskStill";

/** Above this width the stage moves left and the controls become a right rail. */
const WIDE_QUERY = "(min-width: 900px)";

/** Rail tall enough for the info panel too. A narrower rail wraps its text
 *  onto more lines, so it needs more height for the same three panels. */
const RAIL_INFO_QUERY =
  "(min-width: 1200px) and (min-height: 800px), (min-width: 900px) and (min-height: 860px)";

/** A tab hidden this long re-checks index.json when it comes back (T3). */
const STALE_TAB_MS = 30 * 60 * 1000;

/** How often a page that stays open looks for a newer publish. */
const DATA_CHECK_MS = 30 * 60 * 1000;

/** Newer by at least this much (s), so two runs close together do not count. */
const NEWER_MIN_S = 3 * 3600;

/** Give up on the 3D chunk after this long (a dead network, not a slow one). */
const CHUNK_TIMEOUT_MS = 30000;

// Placeholders for the async 3D chunk. Render functions rather than SFCs so
// they add nothing to the entry bundle; the classes live in assets/sol.less
// (global) because a render function gets no scoped-style attribute.
const chunkLoading = defineComponent({
  name: "SolarView3DLoading",
  render() {
    return h("div", { class: "sol-3d-placeholder no-select" }, [
      h("div", { class: "sol-spinner" }),
      h("p", { class: "sol-3d-text" }, "3D view coming online…"),
    ]);
  },
});

const chunkFailed = defineComponent({
  name: "SolarView3DFailed",
  setup() {
    // Today's Sun as a flat picture, so a failed 3D download still shows the
    // Sun (T33). The old copy pointed at a "Sun Now" view that no longer
    // exists.
    const still = ref<DiskStill | null>(null);
    onMounted(() => { void fetchDiskStill().then((s) => { still.value = s; }); });
    return () => h("div", { class: "sol-3d-placeholder no-select" }, [
      still.value
        ? h("img", { class: "sol-3d-still", src: still.value.url, alt: diskStillCaption(still.value) })
        : null,
      h("p", { class: "sol-3d-text" }, "The 3D view couldn't load."),
      still.value ? h("p", { class: "sol-3d-text" }, diskStillCaption(still.value)) : null,
      h("p", { class: "sol-3d-text" }, "The live numbers below still work."),
      // A reload, not a remount: footgun 17, and the URL already carries state.
      h("button", { type: "button", class: "sol-3d-retry", onClick: () => window.location.reload() },
        "Try again"),
    ]);
  },
});

/**
 * The WWT engine (~330 KB gz) and three.js live ONLY in this chunk, and the
 * chunk's module scope installs wwtPinia on the app instance stashed by
 * setAppHandle() below. Keeping main.ts engine-free is the whole reason the
 * disk view paints in well under a second on a phone.
 */
const solarView3d = defineAsyncComponent({
  loader: () => import(/* webpackChunkName: "solar3d" */ "./components/SolarView3D.vue"),
  loadingComponent: chunkLoading,
  errorComponent: chunkFailed,
  timeout: CHUNK_TIMEOUT_MS,
  delay: 0,
  // One automatic retry: a single dropped request on lobby Wi-Fi should not
  // cost the guest the 3D view.
  onError(_error, retry, fail, attempts) {
    if (attempts <= 1) { retry(); } else { fail(); }
  },
});

/**
 * The QR modal pulls in qrcode.vue, which only a lobby touchscreen ever shows
 * — so it gets its own chunk rather than a place in the entry bundle every
 * phone guest downloads. Local fetch on a kiosk: no placeholder needed.
 */
const kioskQrModal = defineAsyncComponent(
  () => import(/* webpackChunkName: "kioskqr" */ "./components/KioskQrModal.vue"),
);

/**
 * Root hub. Deliberately thin: every panel owns its own data and reads shared
 * knobs straight from src/state/useAppState.ts, so this file stays a layout.
 */
export default defineComponent({
  name: "SolApp",

  components: {
    "brand-mark": BrandMark,
    "info-modal": InfoModal,
    "kiosk-qr-modal": kioskQrModal,
    "layer-panel": LayerPanel,
    "solar-view-3d": solarView3d,
    "sun-stats": SunStats,
  },

  props: {
    kioskMode: {
      type: Boolean,
      default: false,
    },
    kioskHomeUrl: {
      type: String,
      default: "",
    },
  },

  setup() {
    // Read the incoming QR/deep link before the first render, then keep the
    // URL in step with the state (replaceState, debounced).
    initDeepLink();
    return { attractActive, railInfo, sheet, wide };
  },

  data() {
    return {
      mediaQuery: null as MediaQueryList | null,
      railInfoQuery: null as MediaQueryList | null,
      dataCheckTimer: 0,

      /** T3: generated_unix of the index this page loaded with. */
      dataVersion: 0,
      /** When the tab was last hidden (ms), for the stale-tab check. */
      hiddenSince: 0,
      /** True once the pipeline has published since this page loaded. */
      newerData: false,
      // Kiosk: the QR modal is open exactly while qrUrl is non-empty.
      qrUrl: "",
      qrTitle: "",
      kioskCleanups: [] as (() => void)[],
    };
  },

  watch: {
    // The attract loop starting means nobody is standing here — so a QR left
    // open by the last guest shouldn't sit over the top of it.
    attractActive(active: boolean) {
      if (!active) { return; }
      this.closeQr();
      // Data that arrived while a guest was here waits for them to leave.
      if (this.newerData) { this.reloadPage(); }
    },

  },

  mounted() {
    // Stash the app instance for the 3D milestone's async loader (it needs
    // app.use(wwtPinia) / app.component(...) after mount, because main.ts must
    // not pull the WWT engine into the entry chunk).
    const instance = getCurrentInstance();
    if (instance) { setAppHandle(instance.appContext.app); }

    // main.ts derives the prop from ?kiosk=1; keep the shared flag in step so
    // components that only see the state module (e.g. DiskMovie's autoplay)
    // agree with the prop.
    if (this.kioskMode) {
      kiosk.value = true;
      this.installKiosk();
    }

    this.mediaQuery = window.matchMedia(WIDE_QUERY);
    wide.value = this.mediaQuery.matches;
    this.mediaQuery.addEventListener("change", this.onWideChange);
    this.railInfoQuery = window.matchMedia(RAIL_INFO_QUERY);
    railInfo.value = this.railInfoQuery.matches;
    this.railInfoQuery.addEventListener("change", this.onRailInfoChange);
    window.addEventListener("keydown", this.onKeydown);

    void this.fetchDataVersion().then((v) => { this.dataVersion = v; });
    document.addEventListener("visibilitychange", this.onVisibility);
    this.dataCheckTimer = window.setInterval(() => { void this.checkForNewerData(); }, DATA_CHECK_MS);
  },

  beforeUnmount() {
    this.mediaQuery?.removeEventListener("change", this.onWideChange);
    this.railInfoQuery?.removeEventListener("change", this.onRailInfoChange);
    window.removeEventListener("keydown", this.onKeydown);
    window.clearInterval(this.dataCheckTimer);
    this.kioskCleanups.forEach((off) => off());
    this.kioskCleanups = [];
    document.removeEventListener("visibilitychange", this.onVisibility);
  },

  methods: {
    /** generated_unix of the live index.json, or 0 if it cannot be read. */
    async fetchDataVersion(): Promise<number> {
      try {
        const url = new URL("data/index.json", document.baseURI).href;
        const response = await fetch(url, { cache: "no-store" });
        if (!response.ok) { return 0; }
        /* eslint-disable-next-line @typescript-eslint/naming-convention -- pipeline JSON key */
        const doc = await response.json() as { generated_unix?: number };
        return Number(doc.generated_unix) || 0;
      } catch {
        return 0;
      }
    },

    async onVisibility(): Promise<void> {
      if (document.visibilityState === "hidden") {
        this.hiddenSince = Date.now();
        return;
      }
      const away = this.hiddenSince ? Date.now() - this.hiddenSince : 0;
      this.hiddenSince = 0;
      if (away < STALE_TAB_MS) { return; }
      await this.checkForNewerData();
    },

    /**
     * Has the pipeline published since this page loaded?
     *
     * Runs on a timer as well as on return to the tab: imagery polls itself,
     * but field lines, regions and events load once, so a screen left open
     * showed day-old field lines over new pictures. A phone gets the Refresh
     * chip. A kiosk has nobody to tap it, so it reloads by itself, but only
     * while the attract loop runs; the watcher above covers a guest being
     * there now.
     */
    async checkForNewerData(): Promise<void> {
      if (this.newerData || !this.dataVersion || document.visibilityState === "hidden") { return; }
      const latest = await this.fetchDataVersion();
      if (latest - this.dataVersion < NEWER_MIN_S) { return; }
      this.newerData = true;
      if (this.kioskMode && this.attractActive) { this.reloadPage(); }
    },

    reloadPage(): void {
      window.location.reload();
    },

    onWideChange(event: MediaQueryListEvent): void {
      wide.value = event.matches;
      this.sheet = null;
    },

    onRailInfoChange(event: MediaQueryListEvent): void {
      railInfo.value = event.matches;
      if (this.sheet === "info") { this.sheet = null; }
    },

    // --- kiosk (lobby touchscreen) ----------------------------------------

    /**
     * Everything ?kiosk=1 turns on. Installed synchronously at mount so the
     * exhibit is locked down before the first image has even loaded; every
     * piece hands back a teardown, because dev HMR remounts this component and
     * stacked listeners/intervals were the M-W7 bug waiting to happen.
     */
    installKiosk(): void {
      // No navigation, ever: an external link (the credits in InfoModal)
      // becomes a QR the guest scans instead. Also kills the context menu,
      // page pinch-zoom and pull-to-refresh.
      this.kioskCleanups.push(installKioskGuards({
        onExternalLink: (url, title) => this.showQr(url, title, url),
      }));

      // 3 am maintenance reload — but only while the attract loop is running,
      // so no guest ever watches the exhibit blink. Sheds WWT's tile cache
      // over a multi-day run.
      this.kioskCleanups.push(scheduleDailyReload(
        KIOSK_RELOAD_HOUR,
        () => this.attractActive,
      ));

      // Idle → attract loop, plus the anonymous local usage stats.
      initAttract();
      this.kioskCleanups.push(stopAttract);
    },

    /** `detail` is what the stats rollup counts this QR under. */
    showQr(url: string, title: string, detail: string): void {
      this.qrUrl = url;
      this.qrTitle = title || "Scan to visit";
      this.sheet = null;
      statsTrack("qr", detail);
    },

    closeQr(): void {
      this.qrUrl = "";
    },

    /**
     * The take-home pill: a QR of exactly what's on the screen right now, so
     * the guest's phone opens the Sun painted the way the lobby screen had it
     * (M-W7 / "Dome to Phone"). Counted by channel, which is the interesting
     * question.
     */
    showTakeHomeQr(): void {
      const url = takeHomeUrl(this.kioskHomeUrl, textureChannel.value);
      if (!isReachableFromPhone(url)) {
        // Loud for the operator, invisible to the guest: a QR that opens
        // nothing off the museum network is worse than no QR.
        console.error(`[kiosk] take-home QR refused: ${url} is not reachable from a guest's phone. Set kioskHomeUrl in main.ts.`);
        return;
      }
      this.showQr(url, "Take it with you", textureChannel.value);
      statsTrack("takeHome");
    },

    /**
     * Escape closes the topmost thing that is open, one per press. This
     * listener is registered before the 3D view's and marks the event used,
     * so a sheet closes before the card underneath it.
     */
    onKeydown(event: KeyboardEvent): void {
      if (event.key !== "Escape" || event.defaultPrevented) { return; }
      if (this.qrUrl) { this.closeQr(); } else if (this.sheet) { this.sheet = null; } else { return; }
      event.preventDefault();
    },
  },
});
</script>

<style lang="less" scoped>
.sol-root {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  overflow: hidden;
  background: var(--sol-bg);
  color: var(--sol-text);
  -webkit-tap-highlight-color: transparent;
  user-select: none;
  padding-bottom: env(safe-area-inset-bottom);
}

.sol-area-stats {
  flex: 0 0 auto;
}

// One row, over the canvas: the brand mark's column and the title pill.
// `pointer-events: none` on the row because neither is a drag control --
// a guest dragging the Sun must not have the drag swallowed by chrome
// floating on top of it (the brand mark opts itself back in; see its own
// comment in BrandMark.vue).
//
// TOP-left is genuinely free (the reset button owns top-right, the scrubber
// the whole bottom edge). The whole 3D view is `position: relative` /
// `z-index: 0` (its own footgun 27 comment), so `z-index: 6` here only has
// to clear that single number to sit over everything the 3D view draws
// except the card slot (SolarView3D.vue, z-index 20 -- a deliberate
// modal-ish overlay).
//
// Column 1 reserves EXACTLY the brand mark's box: 0.75rem inset + 48px
// (3rem) width = 3.75rem, plus 0.5rem of designed margin = 4.25rem. The
// right padding reserves `.sv-buttons`' column the same approximate way
// SolarView3D.vue's own `.sv-unobserved` does (44px + 0.5rem inset ~= 3.25rem,
// rounded up to 3.75rem) -- E5 only ever measured a problem on the LEFT.
// The title, centered WITHIN the remaining column (`justify-self: center`
// below), can therefore never reach into either reserved area no matter how
// long the subtitle string or how large the guest's font size is --
// structural, unlike the old `left: 50%` + `max-width: calc(100% - 7.5rem)`,
// which applied ONE symmetric inset to two obstacles that are NOT symmetric
// distances from their own edges (52px vs 60px): the smaller one (the
// button stack) had slack, the larger one (the brand mark) had none, so the
// title's max-width case touched the brand mark exactly (E5, measured at
// 320/360px: brand mark 12-60, title's maxed-out box starting at 60 too).
// T3's "New data is available" chip: top center, over the stage. z-index 6
// clears the stage's stacking context (footgun 27), same as the title row.
.sol-newer {
  position: absolute;
  top: 3.2rem;
  left: 50%;
  transform: translateX(-50%);
  z-index: 6;
  min-height: 44px;
  padding: 0 1.1rem;
  border-radius: 22px;
  border: 1px solid rgba(var(--sol-select-rgb), 0.5);
  background: var(--sol-surface);
  color: var(--sol-text);
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}

.sol-topbar {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 6;
  display: grid;
  grid-template-columns: 4.25rem 1fr;
  padding-right: 3.75rem;
  pointer-events: none;
}

// Purely a positioning anchor: `brand-mark`'s own root is `position:
// absolute` (BrandMark.vue), so it needs a positioned ancestor to anchor
// `.sol-brand`'s top/left against. This box's top-left corner coincides
// with `.sol-topbar`'s (first grid column, no row/column gap before it),
// which is the same point `.sol-area-stage` used to be for the same
// purpose -- so `.sol-brand`'s top/left values below are unchanged.
.sol-topbar-brand {
  position: relative;
}

.sol-brand {
  top: calc(env(safe-area-inset-top) + 0.75rem);
  left: 0.75rem;
}

.sol-title {
  justify-self: center;
  align-self: start;
  // Grid items default to `min-width: auto`, which -- unlike a plain
  // `overflow: hidden` block -- can force the 1fr TRACK wider than the
  // column's share if the title's min-content width (e.g. "Sol") needed it,
  // pushing the whole grid wider than the row. `min-width: 0` lets the
  // existing `overflow: hidden` + `.sol-title-sub`'s `text-overflow:
  // ellipsis` do the clipping instead, the horizontal analogue of the
  // `min-height: 0` chain in CLAUDE.md footgun 28.
  min-width: 0;
  max-width: 100%;
  margin: 0;
  margin-top: calc(env(safe-area-inset-top) + 0.5rem);
  display: flex;
  align-items: baseline;
  gap: 0.4rem;
  padding: 0.28rem 0.85rem;
  border: var(--sol-panel-border);
  border-radius: 999px;
  // No backdrop-filter: it re-blurs on every canvas repaint (footgun 39).
  background: var(--sol-surface);
  white-space: nowrap;
  overflow: hidden;
  pointer-events: none;
}

.sol-title-name {
  flex: 0 0 auto;
  font-family: "Overpass", system-ui, sans-serif;
  font-weight: 600;
  font-size: 1.05rem;
  line-height: 1.1;
  // Was gold. This is the single most prominent piece of chrome in the app --
  // a gold wordmark on a deep ground -- and it is most of why the palette read
  // as LSU. The display face carries the title; it does not need a hue.
  color: var(--sol-text);
}

.sol-title-sub {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: 0.76rem;
  color: var(--sol-text-dim);
}

// The Sun gets every pixel the chrome doesn't need.
.sol-area-stage {
  position: relative;
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
}

.sol-area-stage > * {
  flex: 1 1 auto;
  min-height: 0;
}

// --- phone on its side ----------------------------------------------------
// Height is what is scarce here: the timeline plus a row of chips under it took
// 45% of a 375 px screen. So the chips become a column on the right and the
// Sun and the timeline get the full height. Not `.is-wide`: a phone past
// 900 px across has the rail already. Keep this query in step with the ones in
// SunStats.vue and SolarView3D.vue.
@media (orientation: landscape) and (max-height: 500px) {
  .sol-root:not(.is-wide) {
    flex-direction: row;

    .sol-area-stats {
      width: 11rem;
      padding: 0.5rem calc(env(safe-area-inset-right) + 0.5rem) 0.5rem 0.25rem;
      overflow-y: auto;
      overscroll-behavior: contain;
    }

    // Beside the brand mark, not centered: the layers sheet opens at the top
    // right and a centered title would sit on it.
    .sol-title {
      justify-self: start;
    }

    .sol-title-sub {
      display: none;
    }
  }
}

// --- kiosk (lobby touchscreen) -------------------------------------------
// Reserve a strip along the bottom of the app for the take-home pill. Cheaper
// and far more robust than trying to dodge whatever is currently down there:
// the strip shortens the layout box itself, so in BOTH layouts (portrait flex
// column, landscape grid) the stats bar and the 3D scrubber end above it.
.sol-root.is-kiosk {
  padding-bottom: calc(env(safe-area-inset-bottom) + 3.2rem);
}

.sol-take-home {
  position: absolute;
  right: 0.75rem;
  bottom: calc(env(safe-area-inset-bottom) + 0.45rem);
  z-index: 30;
  display: flex;
  align-items: center;
  gap: 0.55rem;
  // Thumb-sized: this is the one control every guest is invited to press.
  min-height: 48px;
  padding: 0.5rem 1.15rem;
  border: 1px solid rgba(243, 73, 130, 0.55);
  border-radius: 999px;
  background: var(--sol-surface);
  color: var(--sol-ember);
  font-size: 1rem;
  font-weight: 700;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

// "Still here?" prompt while the attract loop runs. Shares the reserved strip
// with the pill, so it needs the room a lobby screen has — hidden on a narrow
// one, where the two would touch.
.sol-attract-hint {
  display: none;
}

@media (min-width: 600px) {
  .sol-attract-hint {
    display: block;
    position: absolute;
    left: 0.75rem;
    bottom: calc(env(safe-area-inset-bottom) + 0.45rem);
    z-index: 30;
    margin: 0;
    padding: 0.7rem 1.2rem;
    border: 1px solid var(--sol-hairline);
    border-radius: 999px;
    background: var(--sol-surface);
    color: var(--sol-text);
    font-size: 1rem;
    font-weight: 600;
    pointer-events: none;
  }
}

@media (min-width: 600px) and (prefers-reduced-motion: no-preference) {
  .sol-attract-hint {
    animation: sol-attract-pulse 2.4s ease-in-out infinite;
  }
}

@keyframes sol-attract-pulse {
  0%, 100% { opacity: 0.65; }
  50% { opacity: 1; }
}

// --- landscape / desktop -------------------------------------------------
// Stage on the left at ~65%, everything else in a rail on the right. Same
// components, same state — only the boxes move.
// Each rail occupant gets its own grid row so nothing can overlap; the stage
// spans all three of them.
.sol-root.is-wide {
  display: grid;
  grid-template-columns: 65fr 35fr;
  // THREE rows, matching grid-template-areas below. These MUST stay the same
  // length: leaving four row sizes here against a two-row area map put the
  // stage in an `auto` row, and the 3D canvas has no intrinsic height, so it
  // collapsed to nothing.
  // Without the info panel the layers row takes the slack; with it, info does
  // (`.has-rail-info` below). Either way layers can shrink and scroll, so a
  // short window or an open explainer never pushes the stats off the screen.
  grid-template-rows: 0 minmax(0, 1fr) auto;
  // The "top" row went with the banner -- the title is an overlay on the stage
  // now, so the Sun runs the full height of the window.
  grid-template-areas:
    "stage  info"
    "stage  layers"
    "stage  stats";
  // NO column gap. The rail items carry `margin-left: var(--sol-rail-gutter)`
  // below, and that margin IS the gutter between the stage and the rail. A
  // 0.5rem gap on top of it put the rail 1.25rem from the stage before the
  // stage's own overlay insets were even counted, so the scrubber sat 26px
  // from the stats panel while the rail's panels sit 12px apart (measured
  // 2026-09-11, 1920px window). With the gap gone, SolarView3D's `.is-wide`
  // rule runs the scrubber to the grid line and the margin alone separates
  // the two -- one gutter, from one token, on every seam in the layout.
  column-gap: 0;
  // Spacing between the rail's panels comes from the grid, so all three gaps
  // are the same by construction rather than by three components agreeing.
  row-gap: var(--sol-rail-gutter);

  .sol-area-stage {
    grid-area: stage;
    min-width: 0;
  }

  // One gutter, one width, one rhythm. Each of these components can also
  // appear as a phone overlay, where they size themselves — so the rail sets
  // the geometry here rather than any of them assuming it.
  // ONE inset for all three, horizontally AND vertically. The gutter used to
  // be applied left/right here with a padding-bottom only on the stats item, so
  // the top panel sat flush against the top edge while the bottom one was inset
  // -- and the column read as slightly lopsided for no reason anyone could name.
  //
  // MARGIN, not padding, and that is the whole fix for "the layers panel sticks
  // out farther left and right than the info panel and the stats": two of these
  // three grid items ARE the bordered panel, because the rail's classes land on
  // the component ROOTS -- `.sol-area-layers` is `.layer-panel` itself and
  // `.sol-area-stats` is `.sun-stats` itself, while `.sol-area-info` is
  // `.im-inline`, a WRAPPER around `.im-panel`. So a padding gutter landed
  // inside two of the three borders: those panels' boxes spanned the entire
  // column while the info panel's was inset by it. Measured 2026-08-24 in a
  // 1920px window: layers 1251..1920 (hard against the window edge) against
  // info's panel at 1263..1908. Margin sits OUTSIDE the border, so it insets
  // the panel whether the item is the panel or a wrapper around one -- and as a
  // bonus `.layer-panel` gets its own symmetric `--sol-panel-pad` back, which
  // the padding gutter had been overriding to a lopsided `16px 12px`.
  .sol-area-info,
  .sol-area-layers,
  .sol-area-stats {
    margin-right: var(--sol-rail-gutter);
    margin-left: var(--sol-rail-gutter);
  }

  // Every rail child is a PANEL of the same width. `.layer-panel` carries
  // `min-width: 15rem` for the phone popover, where it has no column to fill;
  // in the rail that is a floor its neighbours do not have, so at a narrow
  // "wide" window (the breakpoint is 900px, giving this 35% column ~291px of
  // content) it could force itself wider than the info panel above it. The
  // column decides the width here, nothing else.
  .sol-area-layers :deep(.layer-panel) {
    min-width: 0;
  }

  .sol-area-info {
    grid-area: info;
    // PADDING here, unlike the side gutters above, and deliberately: this item
    // is `.im-inline`, which carries `height: 100%` (InfoModal.vue) so that the
    // panel can fill the 1fr row and scroll inside it. A grid item at 100%
    // height plus a top MARGIN overflows its area by exactly the margin, and
    // would push into the layers row below. Padding is inside that 100% and,
    // on a wrapper with no border or ground of its own, is visually identical.
    padding-top: var(--sol-rail-gutter);
    // Load-bearing: without it the info panel's content sets a floor on this
    // grid item's height and the 1fr row stops constraining anything.
    min-height: 0;
  }

  .sol-area-layers {
    grid-area: layers;
    align-self: start;
    max-height: 100%;
    overflow-y: auto;
  }

  &.has-rail-info {
    grid-template-rows: minmax(8rem, 1fr) minmax(0, auto) auto;
  }

  // SunStats is a bare strip of chips on a phone, where it sits at the bottom
  // of the screen and needs no frame. In the rail it is the third member of a
  // column of cards, and being the only one without a border, a ground and a
  // radius was the single biggest thing making the right-hand side look
  // unfinished. Same tokens as `.layer-panel` and `.im-panel`, so all three are
  // one design and cannot drift apart.
  //
  // These five declarations sat in a nested `:deep(.sun-stats)` block and did
  // NOTHING for it -- `:deep()` compiles to a DESCENDANT selector, and
  // `.sun-stats` is not a descendant of `.sol-area-stats`, it IS that element
  // (the rail class is bound onto the child component's root). So the rule
  // matched no element in the document and the framing never shipped; measured
  // 2026-08-24 the panel's computed border was `0px none` and its background
  // `rgba(0, 0, 0, 0)`. They belong directly on the item: Vue's scoped CSS
  // stamps a child component's ROOT node with this component's scope id, which
  // is exactly why `.sol-area-stats` can style it and `:deep()` was never
  // needed.
  //
  // The `padding` also replaces the phone gutter `.sun-stats` sets for itself
  // (SunStats.vue) rather than adding to it -- one class deeper than that rule,
  // so it wins -- because the rail's own inset is a margin now and two insets
  // would make this panel's content narrower than its neighbours'.
  .sol-area-stats {
    grid-area: stats;
    align-self: end;
    margin-bottom: var(--sol-rail-gutter);
    // `.sun-stats` sets `width: 100%` for the phone, where it is a strip at the
    // bottom of the screen. On a grid item that 100% resolves against the whole
    // grid AREA and then the side margins push it outward, so the panel ran 12px
    // past the window's right edge (measured 1263..1932 in a 1920px window).
    // `auto` lets the default `stretch` fill the area MINUS the margins, which
    // is what makes this panel exactly as wide as the two above it.
    width: auto;
    padding: var(--sol-panel-pad);
    border: var(--sol-panel-border);
    border-radius: var(--sol-panel-radius);
    background: var(--sol-surface);
    box-shadow: var(--sol-panel-shadow);
  }
}
</style>
