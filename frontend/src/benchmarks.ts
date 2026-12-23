// Actual measured local benchmark results sourced verbatim from docs/benchmarks.md.
// All runs executed against isolated disposable Docker Compose stacks on a single host
// with accelerated pickup/delivery timings (not real-world road delivery times).

export interface HistoricalBenchmarkRow {
  id: string;
  label: string;
  flags: string;
  riders: number;
  orders: number;
  durationSec: number;
  reqPerSec: number;
  deliveredWithin120s: string;
  dbOfferP50Ms: number;
  dbOfferP95Ms: number;
  dbAssignP95Ms: number;
  acceptedBatches: number;
  violations: number;
  errors: number;
}

export const GITHUB_REPO_URL = "https://github.com/Arrow2520/tomato-live-backend";

export const HISTORICAL_BENCHMARKS: HistoricalBenchmarkRow[] = [
  {
    id: "p7-200-clean",
    label: "Standard 100×200 (Phase 7)",
    flags: "batch=off, surge=off",
    riders: 100,
    orders: 200,
    durationSec: 69.72,
    reqPerSec: 139.83,
    deliveredWithin120s: "200 / 200",
    dbOfferP50Ms: 243.98,
    dbOfferP95Ms: 424.52,
    dbAssignP95Ms: 2630.49,
    acceptedBatches: 0,
    violations: 0,
    errors: 0,
  },
  {
    id: "p7-300-eval",
    label: "Evaluator-Scale 100×300 (Phase 7)",
    flags: "batch=off, surge=off",
    riders: 100,
    orders: 300,
    durationSec: 96.8,
    reqPerSec: 157.73,
    deliveredWithin120s: "300 / 300",
    dbOfferP50Ms: 246.48,
    dbOfferP95Ms: 404.3,
    dbAssignP95Ms: 2146.66,
    acceptedBatches: 0,
    violations: 0,
    errors: 0,
  },
  {
    id: "p7-200-rl",
    label: "Rate-Limited 100×200 (Phase 7)",
    flags: "rl=on, 5% dup",
    riders: 100,
    orders: 200,
    durationSec: 68.73,
    reqPerSec: 173.71,
    deliveredWithin120s: "200 / 200",
    dbOfferP50Ms: 214.67,
    dbOfferP95Ms: 388.69,
    dbAssignP95Ms: 1750.35,
    acceptedBatches: 0,
    violations: 0,
    errors: 0,
  },
  {
    id: "p8-200-base",
    label: "Baseline 100×200 (Phase 8)",
    flags: "batch=off, surge=off",
    riders: 100,
    orders: 200,
    durationSec: 66.84,
    reqPerSec: 180.91,
    deliveredWithin120s: "200 / 200",
    dbOfferP50Ms: 233.19,
    dbOfferP95Ms: 416.77,
    dbAssignP95Ms: 1529.27,
    acceptedBatches: 0,
    violations: 0,
    errors: 0,
  },
  {
    id: "p8-200-bs",
    label: "Batch + Surge 100×200 (Phase 8)",
    flags: "batch=on, surge=on",
    riders: 100,
    orders: 200,
    durationSec: 66.8,
    reqPerSec: 171.36,
    deliveredWithin120s: "200 / 200",
    dbOfferP50Ms: 295.82,
    dbOfferP95Ms: 516.78,
    dbAssignP95Ms: 2444.25,
    acceptedBatches: 50,
    violations: 0,
    errors: 0,
  },
  {
    id: "p8-300-bs",
    label: "Batch + Surge 100×300 (Phase 8)",
    flags: "batch=on, surge=on",
    riders: 100,
    orders: 300,
    durationSec: 97.64,
    reqPerSec: 159.77,
    deliveredWithin120s: "300 / 300",
    dbOfferP50Ms: 323.24,
    dbOfferP95Ms: 637.84,
    dbAssignP95Ms: 3311.64,
    acceptedBatches: 37,
    violations: 0,
    errors: 0,
  },
];
