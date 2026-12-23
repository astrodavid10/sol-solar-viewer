import { describe, expect, it } from "vitest";

import { STORM_KP, kpLabel } from "../../src/data/swpc";

// NOAA's storm level G1 begins at Kp "5-", which is published as 4.67. On
// 2026-12-23 the banner said storm (from NOAA's G scale) while the chip under
// it said "Active" (from Kp 4.67). Both now read STORM_KP.
describe("kpLabel", () => {
  it("calls 4.67 a storm, as NOAA does", () => {
    expect(kpLabel(4.67)).toEqual({ headline: "Storm!", detail: "Kp 4.67" });
    expect(4.67).toBeGreaterThanOrEqual(STORM_KP);
  });

  it("does not call the step below it one", () => {
    expect(kpLabel(4.33).headline).toBe("Active");
    expect(kpLabel(3.67).headline).toBe("Calm");
  });
});
