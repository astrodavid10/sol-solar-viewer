<template>
  <section class="sun-stats no-select" aria-label="Live space weather">
    <!-- Storm callout: only when NOAA says geomagnetic storm conditions are in
         effect. For a planetarium crowd this is THE actionable space-weather
         news, so it earns a banner rather than a chip. -->
    <transition-expand>
      <div
        v-if="auroraAlert && !auroraDismissed"
        class="ss-aurora"
        role="status"
        @click="auroraDismissed = true"
      >
        <span class="ss-aurora-glow" aria-hidden="true"></span>
        <span class="ss-aurora-text">{{ auroraAlert }}</span>
        <span class="ss-aurora-hint">tap to dismiss</span>
      </div>
    </transition-expand>

    <div class="ss-grid" :class="'is-' + layout">
      <stat-chip
        v-for="chip in chips"
        :key="chip.key"
        :label="chip.label"
        :value="chip.value"
        :detail="chip.detail"
        :observed-ms="chip.observedMs"
        :stale="chip.stale"
        :active="openKey === chip.key"
        @select="toggle(chip.key)"
      />
    </div>

    <!-- One line, plain language, only when asked for. -->
    <transition-expand>
      <p v-if="explainer" class="ss-explainer">{{ explainer }}</p>
    </transition-expand>
  </section>
</template>

<script lang="ts">
import { defineComponent, PropType } from "vue";

import StatChip from "./StatChip.vue";
import { STALE_MS, flareMagnitude, useSolarStats } from "../data/useSolarStats";
import { STORM_KP, flareLabel, kpLabel, sunspotLabel, windLabel } from "../data/swpc";
import { dataBaseUrl } from "../data/pfss";
import { RegionDay, loadRegionHistory, regionDayAt, utDate } from "../data/regions";
import { seriesAt } from "../data/swpc";
import { atNewestSlot, sceneUnix } from "../state/useAppState";
import { guestClock } from "../data/guestTime";

interface Chip {
  key: string;
  label: string;
  value: string;
  detail: string;
  observedMs: number | null;
  stale: boolean;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/**
 * A short local clock stamp for a scrubbed value, e.g. "11:00 AM".
 *
 * Local since T12 (plan 4.4): this used to be "16:00 UT" while the chips'
 * live values said local time and the scrubber said UTC, three clocks on one
 * screen. The scrubber above now states the date, local time and zone, so
 * the chip only needs the clock.
 *
 * TIME ONLY, no date, and that is a deliberate trade for horizontal room: the
 * scrubber sitting directly above these chips already states the playhead's
 * full date ("Aug 23, 16:14 UTC"), and every value a chip stamps is drawn from
 * within a couple of hours of that playhead -- one Kp bin, one hourly wind bin,
 * half a 4 h flare slot. So the date would repeat what is on screen one line
 * up, at the cost of the ~40px that used to push "hourly mean · Aug 23,
 * 16:00 UT" past the end of a two-column chip on a 320px phone. The one place
 * a date genuinely IS the value's identity -- the daily sunspot count, which
 * has no time of day at all -- still carries it, via `dayLabel`.
 */
function timeLabel(unixSeconds: number): string {
  if (!Number.isFinite(unixSeconds)) { return ""; }
  return guestClock(unixSeconds);
}

/** "Aug 21" from a `YYYY-MM-DD` UT date, parsed as UTC rather than local. */

function dayLabel(date: string): string {
  const parts = date.split("-");
  const month = Number(parts[1]) - 1;
  if (!(month >= 0 && month < 12)) { return date; }
  return `${MONTHS[month]} ${Number(parts[2])}`;
}

/** One sentence each. No jargon that isn't immediately unpacked. */
// Plain docent sentences (T12 and the guest-copy-voice rule): one idea each,
// what a thing is before what it means, no asides. `wind` is filled in with
// the travel time at the current speed.
const EXPLAINERS: Record<string, string> = {
  flare: "A flare is a sudden flash of light from the Sun's magnetic field. Scientists rate flares A, B, C, M and X. Each letter is ten times stronger than the one before. The number after the letter fills in the steps, so an M9 is almost an X. A flare is not the same as an eruption (CME). An eruption is a cloud of gas that leaves the Sun, and big flares often launch one.",
  wind: "The Sun sends out a steady stream of charged particles called the solar wind. At {speed} it takes about {days} to reach Earth.",
  kp: "Kp measures how much the solar wind is shaking Earth's magnetic field, on a scale from 0 to 9. A storm starts at 5, and NOAA counts 4.67 as a 5. During a storm the northern and southern lights spread toward the equator. People far from the poles may be able to see them.",
  sunspots: "These are the sunspots NOAA counted on that day. Each one is a patch of strong magnetism that cools the surface, so it looks dark. More sunspots mean a busier Sun. NOAA counts them once a day.",
};

/** "3 days" / "about 2 and a half days" travel time from the Sun to Earth. */
function windTravel(speedKms: number): string {
  const days = 1.496e8 / speedKms / 86400;
  const half = Math.round(days * 2) / 2;
  if (half === Math.floor(half)) { return `${half} day${half === 1 ? "" : "s"}`; }
  return `${Math.floor(half)} and a half days`;
}

/** How old a cached Kp or G-scale may be and still raise the storm banner. */
const STORM_MAX_AGE_MS = 6 * 3600 * 1000;

export default defineComponent({
  name: "SunStats",

  components: { "stat-chip": StatChip },

  props: {
    /**
     * "auto" = 2x2 on a narrow phone, 4x1 above 380 px (media query).
     * "two"  = always 2x2, for the narrow right-hand rail on desktop.
     */
    layout: {
      type: String as PropType<"auto" | "two">,
      default: "auto",
    },
  },

  setup() {
    // Calling the composable is what starts the fetch/poll cycle; the state
    // object it also returns is only needed by the retry affordance, which
    // lives in the disk viewer's error card instead.
    const { stats } = useSolarStats();
    // The moment under the field-line playhead. Reading it here is what makes
    // the sunspot chip follow the scrubber instead of always reporting now.
    return { stats, sceneUnix, atNewestSlot };
  },

  data() {
    return {
      openKey: "",
      auroraDismissed: false,
      /** `ar/regions.json`'s per-UT-day counts; empty until it loads. */
      history: [] as RegionDay[],
      abort: null as AbortController | null,
    };
  },

  async mounted() {
    // Optional enrichment: an absent or schema-1 product leaves this empty and
    // the chip falls back to the live active-region count.
    this.abort = new AbortController();
    const history = await loadRegionHistory(dataBaseUrl(), this.abort.signal);
    this.history = history;
  },

  beforeUnmount() {
    this.abort?.abort();
  },

  computed: {
    chips(): Chip[] {
      const flare = this.stats.flare;
      const wind = this.stats.wind;
      const kp = this.stats.kp;
      const snapshot = this.stats.snapshot;

      const windNow = this.windAtPlayhead;
      const windText = windLabel(windNow.value);
      const spots = this.spotDay;
      const kpNow = this.kpAtPlayhead;
      const flareNow = this.flareAtPlayhead;
      const kpText = kpLabel(kpNow.value);
      // A scrubbed slot with no flare in it is INFORMATION, not missing data:
      // we know nothing happened. flareLabel(null) returns NO_DATA ("—", "no
      // data right now"), which would tell the guest the opposite -- that we
      // could not find out. Most 4 h windows on the Sun contain no flare, so
      // this is the common case, not an edge one.
      const flareText = (!flareNow.live && flareNow.cls === null)
        ? { headline: "Quiet", detail: "no flare" }
        : flareLabel(flareNow.cls);
      // The chip's headline is now the CLASS ("M1.5"), so the plain-language
      // word has to reach the detail line -- and for a scrubbed value it has to
      // share that line with the timestamp. Composed here rather than in
      // `flareAtPlayhead` because only `flareLabel` knows the word.
      const flareDetail = flareNow.stamp
        ? `${flareText.detail} · ${flareNow.stamp}`
        : flareText.detail;

      return [
        {
          key: "flare",
          label: "Flare",
          value: flareText.headline,
          detail: flareDetail,
          // Same rule as the sunspot chip: the freshness dot answers "how long
          // ago did we MEASURE this", and for a deliberately historical value
          // that question has no useful answer. A green dot beside a
          // three-day-old reading is a lie told in colour.
          observedMs: flareNow.live ? flare.observedMs : null,
          stale: flareNow.live ? this.isStale(flare.fetchedAt) : false,
        },
        {
          key: "wind",
          // "Wind", not "Solar wind". The label shares a line with the value
          // now (StatChip's `.sc-head`) and never shrinks, so every character it
          // spends is one the value cannot have: "SOLAR WIND" + "425 km/s" +
          // the freshness dot overran a two-column chip on a 320px phone by
          // ~6px, and "WIND" leaves 37px of slack. Nothing is lost -- this is
          // an app about the Sun, the explainer one tap below says "solar
          // wind" in full, and the value's own unit (km/s) rules out the other
          // reading.
          label: "Wind",
          value: windText.headline,
          detail: windNow.live ? windText.detail : windNow.detail,
          observedMs: windNow.live ? wind.observedMs : null,
          stale: windNow.live ? this.isStale(wind.fetchedAt) : false,
        },
        {
          key: "kp",
          label: "Aurora",
          value: kpText.headline,
          detail: kpNow.live ? kpText.detail : kpNow.detail,
          observedMs: kpNow.live ? kp.observedMs : null,
          stale: kpNow.live ? this.isStale(kp.fetchedAt) : false,
        },
        {
          key: "sunspots",
          label: "Sunspots",
          value: spots.headline,
          detail: spots.detail,
          // Null on purpose whenever the value belongs to a scrubbed day: the
          // freshness dot answers "how long ago did we MEASURE this", and for a
          // deliberately historical number that question has no useful answer.
          // A green dot beside a three-day-old count would be a lie told in
          // color.
          observedMs: spots.live ? snapshot.observedMs : null,
          stale: false,
        },
      ];
    },

    /**
     * Is the playhead resting at "now"? Since T3: at the newest playhead slot.
     *
     * It used to be "within 3 h of sceneUnix by the wall clock". The newest
     * slot sits on a 4 h grid, and with stale field lines it was days old, so
     * the resting state read as history and every chip showed old values
     * while the aurora banner read live Kp (2026-10-04 audit).
     */
    atNow(): boolean {
      return this.atNewestSlot;
    },

    /**
     * Solar-wind speed for the moment under the playhead.
     *
     * From the pipeline's hourly series, which it accumulates across runs
     * because the upstream product is 2.8 MB and covers only ~24 h. A cold
     * cache therefore cannot fill the whole 72 h window -- and when the
     * playhead sits outside what the series actually covers there is simply no
     * measurement, so this falls back to the live reading and says so rather
     * than interpolating across a gap it knows nothing about.
     *
     * Tolerance is one bin: the series is hourly, so a point more than an hour
     * from the playhead is not a measurement of that moment.
     */
    windAtPlayhead(): { value: number | null; detail: string; live: boolean } {
      const live = { value: this.stats.wind.value, detail: "", live: true };
      if (this.atNow) { return live; }
      const series = this.stats.windSeries.value;
      if (!series || !series.points.length) { return live; }
      const point = seriesAt(series.points, this.sceneUnix, 1);
      if (!point) { return live; }
      return {
        value: point.v,
        detail: `hourly mean · ${timeLabel(point.t)}`,
        live: false,
      };
    },

    /**
     * Kp for the moment under the playhead.
     *
     * `noaa-planetary-k-index.json` has always been a 3-hourly series about a
     * week long -- the app fetched all of it and kept the last point, so the
     * aurora chip read "now" wherever the scrubber sat. Measured 2026-08-24 the
     * values across the 72 h window were 1.67 / 0.67 / 1.67 / 2.67, so this was
     * not a distinction without a difference.
     *
     * Falls back to the live reading when the series is missing or has no point
     * near the playhead, and says which through `live`.
     */
    kpAtPlayhead(): { value: number | null; detail: string; live: boolean } {
      const live = { value: this.stats.kp.value, detail: "", live: true };
      if (this.atNow) { return live; }
      const series = this.stats.kpSeries.value;
      if (!series || !series.length) { return live; }
      const point = seriesAt(series, this.sceneUnix);
      if (!point) { return live; }
      return {
        value: point.v,
        detail: `3-hour index · ${timeLabel(point.t)}`,
        live: false,
      };
    },

    /**
     * The strongest flare near the playhead, from the window the pipeline
     * already publishes.
     *
     * A DIFFERENT QUANTITY from the live chip, and the copy has to admit it.
     * Live, this chip shows GOES's *current* X-ray class -- an instantaneous
     * background measurement. There is no history of that, so a scrubbed
     * playhead instead answers the question the guest is actually asking:
     * "was anything happening then?" -- the biggest flare whose peak lands in
     * the same 4 h slot. "Quiet" when nothing did, which is honest: most 4 h
     * windows on the Sun contain no flare at all.
     */
    flareAtPlayhead(): { cls: string | null; stamp: string; live: boolean } {
      if (this.atNow) {
        const f = this.stats.flare.value;
        return { cls: f ? f.currentClass : null, stamp: "", live: true };
      }
      const window = this.stats.flareHistory.value;
      const events = window ? window.events : [];
      const half = 2 * 3600;                       // half the 4 h slot spacing
      let best: { cls: string; peakUnix: number } | null = null;
      for (const event of events) {
        if (Math.abs(event.peakUnix - this.sceneUnix) > half) { continue; }
        if (!best || flareMagnitude(event.cls) > flareMagnitude(best.cls)) {
          best = { cls: event.cls, peakUnix: event.peakUnix };
        }
      }
      if (!best) {
        return { cls: null, stamp: timeLabel(this.sceneUnix), live: false };
      }
      return {
        cls: best.cls,
        stamp: timeLabel(best.peakUnix),
        live: false,
      };
    },

    /**
     * The sunspot chip's value, for the day under the playhead.
     *
     * Three tiers, in order: the published daily history (what this is for),
     * the live active-region count (what the chip showed before the history
     * existed, and the fallback for an old data tree), and "—".
     *
     * `live` says which, so the caller knows whether a freshness dot means
     * anything.
     */
    spotDay(): { headline: string; detail: string; live: boolean } {
      const day = regionDayAt(this.history, this.sceneUnix);
      if (day) {
        // "in 5 regions", not "5 spotted regions": the shorter phrasing is what
        // fits beside a date in a two-column chip (21 chars against the old
        // 25), and "in" is what stops the count being misread as a second
        // measurement of the same thing the headline already gives. Every
        // region counted here has spots by construction -- `spottedRegionCount`
        // is exactly that -- so the word "spotted" was carrying no information
        // the sentence didn't already imply.
        const regions = day.spottedRegionCount === 1
          ? "in 1 region" : `in ${day.spottedRegionCount} regions`;
        // Name the date always, not just when scrubbed: NOAA issues one report
        // a day, so even "now" is a number with a date on it, and saying so is
        // what stops the chip implying a live count it never had.
        const today = utDate(Date.now() / 1000);
        const when = day.date === today ? "today" : dayLabel(day.date);
        return {
          headline: String(day.spotCount),
          detail: `${regions} · ${when}`,
          live: day.date === today,
        };
      }
      const snapshot = this.stats.snapshot;
      const text = sunspotLabel(snapshot.value ? snapshot.value.activeRegions : null);
      return {
        headline: text.headline,
        detail: snapshot.value ? text.detail : "daily count",
        live: true,
      };
    },

    explainer(): string {
      if (!this.openKey) { return ""; }
      const text = EXPLAINERS[this.openKey] ?? "";
      if (this.openKey !== "wind") { return text; }
      const speed = this.stats.wind.value;
      if (typeof speed !== "number" || !(speed > 0)) {
        return "The Sun sends out a steady stream of charged particles called the solar wind. It usually takes three to four days to reach Earth.";
      }
      return text.replace("{speed}", `${Math.round(speed)} km/s`).replace("{days}", windTravel(speed));
    },

    /**
     * Non-empty exactly when a geomagnetic storm is observed or in effect:
     * measured Kp at storm level, or NOAA's G scale >= 1 for today. Copy scales with
     * severity — a G3+ night deserves stronger wording than a G1 blip.
     */
    auroraAlert(): string {
      // Only on readings we can stand behind: fetched this session, or a
      // cached value under 6 h old. A returning guest whose SWPC fetch failed
      // used to see a days-old storm from the localStorage cache (T12).
      const fresh = (f: { ok: boolean; fetchedAt: number }): boolean =>
        f.ok || (f.fetchedAt > 0 && Date.now() - f.fetchedAt < STORM_MAX_AGE_MS);
      const kp = fresh(this.stats.kp) ? this.stats.kp.value : null;
      const g = fresh(this.stats.scales) && this.stats.scales.value ? this.stats.scales.value.gScale : null;
      const gLevel = g ?? 0;
      const storming = (kp !== null && kp >= STORM_KP) || gLevel >= 1;
      if (!storming) { return ""; }
      if (gLevel >= 3 || (kp !== null && kp >= 7)) {
        return "Strong geomagnetic storm. The northern and southern lights may be seen much closer to the equator than usual tonight.";
      }
      return "Geomagnetic storm. The northern and southern lights may be visible tonight in places near the poles.";
    },
  },

  methods: {
    /**
     * Staleness is measured from OUR last successful fetch, not from the
     * observation time. Kp is only published every three hours, so a two-hour-old
     * Kp is the newest number that exists — dimming it would be a lie. What
     * deserves dimming is a value we haven't been able to refresh: the
     * localStorage cache a returning guest sees before the network answers.
     * The freshness dot still reports the observation age honestly.
     */
    isStale(fetchedAt: number): boolean {
      if (!fetchedAt) { return false; }
      return Date.now() - fetchedAt > STALE_MS;
    },

    toggle(key: string): void {
      this.openKey = this.openKey === key ? "" : key;
    },
  },
});
</script>

<style lang="less" scoped>
.sun-stats {
  width: 100%;
  padding: 0.2rem 0.75rem 0.4rem;
}

// TWO columns, then FOUR. Never three, and never one.
//
// This was `repeat(auto-fit, minmax(150px, 1fr))`, which is content-driven and
// therefore fits as many 150px columns as happen to go -- so between ~490px and
// ~640px of stats width it chose THREE, and four chips in three columns is a
// row of three with one orphan underneath (the reported "3 and 1"). auto-fit
// has no way to say "2 or 4 but not 3": it does not know the count is four.
//
// So the count is stated instead. Two columns is the phone case and is what the
// chips are now sized for -- at the narrowest screen worth supporting (320px)
// two columns are (320 - 24 padding - 5.6 gap) / 2 = 145px each, 129px of it
// text, against a widest content of ~106px ("hourly mean · 16:00 UT" at
// 0.62rem). That headroom is what paid for dropping the old single-column
// fallback below 340px: the two-line chip (StatChip.vue) and the shorter detail
// strings (`timeLabel`, above) fit where the old three-line chip did not.
.ss-grid {
  display: grid;
  gap: 0.35rem;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

// One row of four, but only once ALL FOUR fit -- 4 * 150px + 3 gaps + the
// 0.75rem*2 side padding = 640px. Landscape phones and tablets are still
// `!wide` (sol.vue's 900px query) and there vertical space is the scarce
// dimension, so a single row keeps the Sun taller; the jump straight from 2 to
// 4 is what stops the 3+1 orphan appearing in between.
@media (min-width: 640px) {
  .ss-grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}

// A phone on its side: sol.vue moves this panel to a column on the right, so
// the chips stack one per row there. Same query as sol.vue's.
@media (orientation: landscape) and (max-height: 500px) {
  .ss-grid.is-auto {
    grid-template-columns: minmax(0, 1fr);
  }
}

// The desktop rail is a fixed narrow column, so it always wants 2x2 -- there
// auto-fit would give 2 anyway, but saying so keeps the rail stable while the
// window is dragged rather than flipping to 4 at some incidental width.
.ss-grid.is-two {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.ss-explainer {
  margin: 0.4rem 0 0;
  color: var(--sol-text-dim);
  font-size: 0.75rem;
  line-height: 1.35;
}

// Aurora storm callout — the one loud element in the app, on purpose.
.ss-aurora {
  position: relative;
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin: 0 0 0.45rem;
  padding: 0.5rem 0.75rem;
  border: 1px solid rgba(90, 235, 170, 0.5);
  border-radius: 10px;
  overflow: hidden;
  cursor: pointer;
  background: linear-gradient(100deg, rgba(20, 60, 45, 0.9), rgba(25, 45, 70, 0.9));
}

.ss-aurora-glow {
  position: absolute;
  inset: 0;
  background: linear-gradient(100deg, transparent 20%, rgba(90, 235, 170, 0.22) 50%, transparent 80%);
  background-size: 220% 100%;
  animation: ss-aurora-sweep 3.6s ease-in-out infinite;
  pointer-events: none;
}

@keyframes ss-aurora-sweep {
  0% { background-position: 120% 0; }
  100% { background-position: -120% 0; }
}

.ss-aurora-text {
  position: relative;
  color: #b8ffd9;
  font-size: 0.82rem;
  font-weight: 600;
  line-height: 1.3;
}

.ss-aurora-hint {
  position: relative;
  margin-left: auto;
  color: var(--sol-text-dim);
  font-size: 0.65rem;
  white-space: nowrap;
}
</style>
