// Inline `COMMITTED`, `FAILED`, `UNKNOWN`... become pills, as on oncer.dev.
const ONCER_STATUS_TONES = {
  COMMITTED: "green",
  FAILED: "red",
  DUPLICATE: "red",
  UNKNOWN: "amber",
  TIMEOUT: "amber",
  IN_FLIGHT: "blue",
  PENDING: "gray",
};

function oncerStatusPills() {
  for (const code of document.querySelectorAll(".md-typeset :not(pre) > code")) {
    const tone = ONCER_STATUS_TONES[code.textContent];
    if (tone) code.classList.add("oncer-status", `oncer-status--${tone}`);
  }
}

// document$ re-runs it after Material's instant page loads.
if (typeof document$ !== "undefined") document$.subscribe(oncerStatusPills);
else document.addEventListener("DOMContentLoaded", oncerStatusPills);
