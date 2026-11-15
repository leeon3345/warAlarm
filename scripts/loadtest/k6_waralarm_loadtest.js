/**
 * WarAlarm NCP 3-VM Load & Failover Test Script for Grafana k6 (v2.4.0)
 *
 * Verified endpoints (src/war_alarm/api/*, deploy/ncp/lb-mon/nginx/nginx.conf):
 *   - GET /api/v1/map/incidents?days=7&severity=critical,high,caution  (Nginx L1 + Redis L2 cached in prod)
 *   - GET /api/v1/incidents?limit=20                                   (Uncached PostgreSQL paginated API)
 *   - GET /health/ready                                                (Uncached DB connectivity probe)
 *   - GET /                                                            (Uncached SSR dashboard shell)
 *
 * Prerequisites & Reporting Rules by MODE (use scripts/loadtest/run_ncp_benchmark.sh to block mixed state):
 *   1) MODE=baseline (TRUE Cache-OFF baseline; script FAILS if either cache is active):
 *      - Applies sequentially across all 3 hosts and blocks benchmark start until verified:
 *        * vm-web01 & vm-web02-data: WAR_ALARM_REDIS_CACHE_ENABLED=false docker compose up -d --force-recreate --no-deps api
 *        * vm-lb-mon: NGINX_CONF_PATH=./nginx/nginx.baseline.conf docker compose up -d --force-recreate --no-deps nginx
 *      - Pre-flight verifies each backend container/direct HTTP header (10.30.2.11:8000 & 10.30.2.12:8000)
 *        plus N Nginx entrypoint HTTP probes before launching k6, and rolls back to cache_on on failure/exit.
 *      k6 run -e BASE_URL=https://<DOMAIN_OR_LB> -e MODE=baseline \
 *        --summary-export evidence/k6_baseline.json scripts/loadtest/k6_waralarm_loadtest.js
 *
 *   2) MODE=cache_on (Nginx L1 + Redis L2 enabled on all 3 hosts):
 *      - Note on X-Redis-Cache telemetry: Nginx proxy_cache replays cached upstream headers on L1 HIT/STALE/UPDATING.
 *        Therefore k6 counts Redis X-Redis-Cache headers ONLY on upstream-originating responses (MISS/EXPIRED/BYPASS)
 *        under waralarm_redis_cache_upstream_*, while authoritative Redis L2 Hit Rate MUST be queried from
 *        Prometheus metric war_alarm_map_cache_requests_total{outcome="hit"|"miss"|...}.
 *      k6 run -e BASE_URL=https://<DOMAIN_OR_LB> -e MODE=cache_on \
 *        --summary-export evidence/k6_cache_on.json scripts/loadtest/k6_waralarm_loadtest.js
 *
 *   3) MODE=failover (Uncached upstream-only failover + post-stop zero-downtime vs outage RTO measurement):
 *      - Exercises ONLY uncached /api/v1/incidents and /health/ready so 5s Nginx L1 cache never masks failure.
 *      - Logs per-request HTTP failures ([FAILOVER_HTTP_FAILURE] with req_start_epoch_ms & req_end_epoch_ms)
 *        across both scenarios and counts waralarm_failover_failed_requests_total strictly per HTTP request
 *        (status !== 200), so run_ncp_benchmark.sh attributes failures to pre-fault vs fault/post-fault intervals.
 *      - probeFailoverRto logs [FAILOVER_PROBE] (with probe_start_epoch_ms & probe_end_epoch_ms) so
 *        run_ncp_benchmark.sh correlates post-stop probes (probe_start_epoch_ms >= fault_done_epoch_ms) after
 *        docker stop waralarm_web01_api completes, reporting both fault_done_to_first_ok_ms (1st healthy probe)
 *        and fault_done_to_stabilized_confirmed_ms (RECOVERY_STREAK-th probe completion).
 *      - Optional FAULT_STOPPED_EPOCH_MS (alias FAULT_INJECTED_EPOCH_MS) can be passed for standalone k6 runs
 *        after fault stop has already completed.
 *      - If 0 HTTP failures occur in the fault/post-fault window, report "무중단 전환" alongside separate
 *        post-stop stabilization timings, degraded probes, and Prometheus 15s-granularity cutover timelines.
 *      k6 run -e BASE_URL=https://<DOMAIN_OR_LB> -e MODE=failover -e DURATION=120s \
 *        --summary-export evidence/k6_failover.json scripts/loadtest/k6_waralarm_loadtest.js
 *
 *   TLS Note:
 *      TLS certificate verification is ENABLED by default. Only pass -e INSECURE_SKIP_TLS_VERIFY=true
 *      for temporary self-signed staging certificates.
 */

import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const BASE_URL = (__ENV.BASE_URL || "https://127.0.0.1").replace(/\/+$/, "");
const MODE = (__ENV.MODE || "cache_on").toLowerCase();
const TARGET_VUS = Number(__ENV.TARGET_VUS || 20);
const HOLD_DURATION = __ENV.DURATION || (MODE === "failover" ? "90s" : "60s");
const FAILOVER_VUS = Number(__ENV.FAILOVER_VUS || 10);
const RECOVERY_STREAK_TARGET = Number(__ENV.RECOVERY_STREAK || 5);
const DEGRADED_LATENCY_MS = Number(__ENV.DEGRADED_LATENCY_MS || 500);
const FAULT_STOPPED_EPOCH_MS = __ENV.FAULT_STOPPED_EPOCH_MS
  ? Number(__ENV.FAULT_STOPPED_EPOCH_MS)
  : __ENV.FAULT_INJECTED_EPOCH_MS
    ? Number(__ENV.FAULT_INJECTED_EPOCH_MS)
    : 0;

if (!["baseline", "cache_on", "failover"].includes(MODE)) {
  throw new Error(`Unsupported MODE='${MODE}'. Expected baseline, cache_on, or failover.`);
}

// Custom observability metrics
const mapLatencyMs = new Trend("waralarm_map_incidents_duration_ms", true);
const incidentsLatencyMs = new Trend("waralarm_incidents_list_duration_ms", true);
const readinessLatencyMs = new Trend("waralarm_health_ready_duration_ms", true);
const errorRate = new Rate("waralarm_http_error_rate");

// Cache telemetry & verification guards
const NGINX_REPLAY_STATUSES = new Set(["HIT", "UPDATING", "STALE", "REVALIDATED"]);

const nginxHitTotal = new Counter("waralarm_nginx_cache_hit_total");
const nginxMissTotal = new Counter("waralarm_nginx_cache_miss_total");
const nginxExpiredTotal = new Counter("waralarm_nginx_cache_expired_total");
const nginxBypassTotal = new Counter("waralarm_nginx_cache_bypass_total");
const nginxStaleUpdatingTotal = new Counter("waralarm_nginx_cache_updating_or_stale_total");
const nginxReplayedTotal = new Counter("waralarm_nginx_replayed_response_total");
const nginxOffTotal = new Counter("waralarm_nginx_cache_off_total");
const nginxOtherTotal = new Counter("waralarm_nginx_cache_other_total");

// X-Redis-Cache is ONLY sampled on non-replayed upstream responses (Nginx MISS/EXPIRED/BYPASS/OFF/"").
// Authoritative Redis L2 hit ratio comes from Prometheus war_alarm_map_cache_requests_total.
const redisUpstreamHitTotal = new Counter("waralarm_redis_cache_upstream_hit_total");
const redisUpstreamMissTotal = new Counter("waralarm_redis_cache_upstream_miss_total");
const redisUpstreamDisabledTotal = new Counter("waralarm_redis_cache_upstream_disabled_total");
const redisUpstreamErrorTotal = new Counter("waralarm_redis_cache_upstream_error_total");
const redisUpstreamOtherTotal = new Counter("waralarm_redis_cache_upstream_other_total");

const baselineCacheLeakTotal = new Counter("waralarm_baseline_cache_leak_total");
const cacheOnDisabledLeakTotal = new Counter("waralarm_cache_on_disabled_leak_total");
const failoverCachedLeakTotal = new Counter("waralarm_failover_cached_leak_total");

// Failover, cutover degradation & RTO metrics
const failoverFailedRequestsTotal = new Counter("waralarm_failover_failed_requests_total");
const failoverDegradedProbesTotal = new Counter("waralarm_failover_degraded_probes_total");
const failoverOutageWindowsTotal = new Counter("waralarm_failover_outage_windows_total");
const failoverStabilizedWindowsTotal = new Counter("waralarm_failover_stabilized_windows_total");
const failoverRtoMs = new Trend("waralarm_failover_rto_ms", true);
const failoverFaultToRecoverMs = new Trend("waralarm_failover_fault_to_recover_ms", true);
const failoverFaultToFirstOkMs = new Trend("waralarm_failover_fault_to_first_ok_ms", true);
const failoverFaultToStabilizedConfirmedMs = new Trend(
  "waralarm_failover_fault_to_stabilized_confirmed_ms",
  true
);

function buildOptions() {
  // Verify TLS certificates strictly by default; opt in explicitly only for self-signed staging tests.
  const skipTlsVerify = (__ENV.INSECURE_SKIP_TLS_VERIFY || "false").toLowerCase() === "true";

  if (MODE === "failover") {
    return {
      insecureSkipTLSVerify: skipTlsVerify,
      scenarios: {
        steady_failover_load: {
          executor: "constant-vus",
          vus: FAILOVER_VUS,
          duration: HOLD_DURATION,
          exec: "failoverLoadTick",
        },
        rto_probe: {
          executor: "constant-vus",
          vus: 1,
          duration: HOLD_DURATION,
          exec: "probeFailoverRto",
        },
      },
      thresholds: {
        waralarm_failover_cached_leak_total: ["count==0"],
        waralarm_incidents_list_duration_ms: ["p(95)<2000"],
      },
    };
  }

  const commonThresholds = {
    http_req_failed: ["rate<0.01"],
    waralarm_http_error_rate: ["rate<0.01"],
    waralarm_incidents_list_duration_ms: ["p(95)<800"],
  };

  if (MODE === "baseline") {
    commonThresholds.waralarm_baseline_cache_leak_total = ["count==0"];
    commonThresholds.waralarm_map_incidents_duration_ms = ["p(95)<1500"];
  } else {
    commonThresholds.waralarm_cache_on_disabled_leak_total = ["count==0"];
    commonThresholds.waralarm_map_incidents_duration_ms = ["p(95)<250"];
  }

  return {
    insecureSkipTLSVerify: skipTlsVerify,
    stages: [
      { duration: "15s", target: TARGET_VUS },
      { duration: HOLD_DURATION, target: TARGET_VUS },
      { duration: "10s", target: 0 },
    ],
    thresholds: commonThresholds,
  };
}

export const options = buildOptions();

function headerValue(res, name) {
  if (!res || !res.headers) {
    return "";
  }
  const target = name.toLowerCase();
  for (const key of Object.keys(res.headers)) {
    if (key.toLowerCase() === target) {
      return String(res.headers[key] || "").trim();
    }
  }
  return "";
}

function recordCacheHeaders(res) {
  const nginxStatus = headerValue(res, "X-Cache-Status").toUpperCase();
  if (nginxStatus === "HIT") {
    nginxHitTotal.add(1);
  } else if (nginxStatus === "MISS") {
    nginxMissTotal.add(1);
  } else if (nginxStatus === "EXPIRED") {
    nginxExpiredTotal.add(1);
  } else if (nginxStatus === "BYPASS") {
    nginxBypassTotal.add(1);
  } else if (nginxStatus === "UPDATING" || nginxStatus === "STALE" || nginxStatus === "REVALIDATED") {
    nginxStaleUpdatingTotal.add(1);
  } else if (nginxStatus === "OFF") {
    nginxOffTotal.add(1);
  } else {
    nginxOtherTotal.add(1);
  }

  const isNginxCacheReplay = NGINX_REPLAY_STATUSES.has(nginxStatus);
  if (isNginxCacheReplay) {
    nginxReplayedTotal.add(1);
  }

  const redisStatus = headerValue(res, "X-Redis-Cache").toLowerCase();
  if (!isNginxCacheReplay) {
    // Only record Redis L2 header outcome when the request actually reached FastAPI upstream.
    if (redisStatus === "hit") {
      redisUpstreamHitTotal.add(1);
    } else if (redisStatus === "miss") {
      redisUpstreamMissTotal.add(1);
    } else if (redisStatus === "disabled") {
      redisUpstreamDisabledTotal.add(1);
    } else if (redisStatus === "error") {
      redisUpstreamErrorTotal.add(1);
    } else {
      redisUpstreamOtherTotal.add(1);
    }
  }

  if (MODE === "baseline") {
    if (nginxStatus !== "OFF" || redisStatus !== "disabled") {
      baselineCacheLeakTotal.add(1);
    }
  } else if (MODE === "cache_on") {
    const nginxCacheActive = ["HIT", "MISS", "EXPIRED", "UPDATING", "STALE", "REVALIDATED"].includes(nginxStatus);
    const redisCacheActive = ["hit", "miss"].includes(redisStatus);
    if (!nginxCacheActive || !redisCacheActive) {
      cacheOnDisabledLeakTotal.add(1);
    }
  }

  return { nginxStatus, redisStatus, isNginxCacheReplay };
}

export default function () {
  const commonParams = { timeout: "10s" };

  // 1. Hot-path geo-spatial crisis map endpoint (Nginx L1 + Redis L2 target in cache_on; OFF in baseline)
  const mapRes = http.get(
    `${BASE_URL}/api/v1/map/incidents?days=7&severity=critical,high,caution`,
    Object.assign({ tags: { endpoint: "map_incidents", mode: MODE } }, commonParams)
  );
  mapLatencyMs.add(mapRes.timings.duration);
  const { nginxStatus, redisStatus, isNginxCacheReplay } = recordCacheHeaders(mapRes);

  const mapChecks = {
    "map incidents status is 200": (r) => r.status === 200,
    "map incidents body has status=success": (r) => {
      try {
        return r.status === 200 && JSON.parse(r.body).status === "success";
      } catch (_) {
        return false;
      }
    },
  };

  if (MODE === "baseline") {
    mapChecks["baseline enforces Nginx X-Cache-Status=OFF"] = () => nginxStatus === "OFF";
    mapChecks["baseline enforces Redis X-Redis-Cache=disabled"] = () => redisStatus === "disabled";
  } else {
    mapChecks["cache_on enforces Nginx L1 cache active"] = () => nginxStatus !== "OFF" && nginxStatus !== "";
    if (!isNginxCacheReplay) {
      mapChecks["cache_on enforces Redis L2 cache active on upstream call"] = () =>
        redisStatus === "hit" || redisStatus === "miss";
    }
  }

  const mapOk = check(mapRes, mapChecks);
  errorRate.add(!mapOk);

  // 2. Paginated incidents list (uncached PostgreSQL query)
  const listRes = http.get(
    `${BASE_URL}/api/v1/incidents?limit=20`,
    Object.assign({ tags: { endpoint: "incidents_list", mode: MODE } }, commonParams)
  );
  incidentsLatencyMs.add(listRes.timings.duration);
  const listOk = check(listRes, {
    "incidents list status is 200": (r) => r.status === 200,
  });
  errorRate.add(!listOk);

  // 3. Periodic readiness probe & lighter SSR shell traffic
  if (__ITER % 5 === 0) {
    const readyRes = http.get(
      `${BASE_URL}/health/ready`,
      Object.assign({ tags: { endpoint: "health_ready", mode: MODE } }, commonParams)
    );
    readinessLatencyMs.add(readyRes.timings.duration);
    const readyOk = check(readyRes, { "health ready is 200": (r) => r.status === 200 });
    errorRate.add(!readyOk);
  }

  if (__ITER % 10 === 0) {
    const webRes = http.get(
      `${BASE_URL}/`,
      Object.assign({ tags: { endpoint: "dashboard_html", mode: MODE } }, commonParams)
    );
    const webOk = check(webRes, { "dashboard html is 200": (r) => r.status === 200 });
    errorRate.add(!webOk);
  }

  sleep(0.2);
}

// --- Failover Mode: strictly uncached endpoints + dedicated 1-VU RTO timeline tracker ---

export function failoverLoadTick() {
  const commonParams = { timeout: "5s" };

  const reqStartMs = Date.now();
  const listRes = http.get(
    `${BASE_URL}/api/v1/incidents?limit=20`,
    Object.assign({ tags: { endpoint: "incidents_list", mode: "failover" } }, commonParams)
  );
  const reqEndMs = Date.now();
  incidentsLatencyMs.add(listRes.timings.duration);

  const listBypassed = headerValue(listRes, "X-Cache-Status") === "";
  if (!listBypassed) {
    failoverCachedLeakTotal.add(1);
  }

  const listHttpOk = listRes.status === 200;
  const listCheckOk = check(listRes, {
    "failover uncached incidents status is 200": () => listHttpOk,
    "failover incidents bypasses Nginx cache": () => listBypassed,
  });
  errorRate.add(!listCheckOk);
  if (!listHttpOk) {
    failoverFailedRequestsTotal.add(1);
    console.log(
      `[FAILOVER_HTTP_FAILURE] ${JSON.stringify({
        scenario: "steady_failover_load",
        endpoint: "/api/v1/incidents",
        req_start_epoch_ms: reqStartMs,
        req_end_epoch_ms: reqEndMs,
        ts_iso: new Date(reqEndMs).toISOString(),
        status: listRes.status,
        duration_ms: Number(listRes.timings.duration.toFixed(2)),
      })}`
    );
  }

  sleep(0.2);
}

// Single-VU persistent state inside rto_probe scenario (1 VU only so state spans all probe iterations)
let rtoState = {
  inOutage: false,
  hadOutagePostFault: false,
  outageWindows: 0,
  outageWindowsSinceFault: 0,
  outageStartMs: 0,
  outageStartIso: "",
  firstOkCandidateMs: 0,
  firstOkCandidateIso: "",
  consecutiveOk: 0,
  postFaultFirstOkMs: 0,
  postFaultFirstOkIso: "",
  postFaultOkStreak: 0,
  postFaultStabilized: false,
  degradedProbes: 0,
};

export function probeFailoverRto() {
  const commonParams = { timeout: "3s" };
  const readyStartMs = Date.now();
  const readyRes = http.get(
    `${BASE_URL}/health/ready`,
    Object.assign({ tags: { endpoint: "health_ready_probe", mode: "failover" } }, commonParams)
  );
  const readyEndMs = Date.now();

  const listStartMs = readyEndMs;
  const listRes = http.get(
    `${BASE_URL}/api/v1/incidents?limit=20`,
    Object.assign({ tags: { endpoint: "incidents_probe", mode: "failover" } }, commonParams)
  );
  const nowMs = Date.now();
  const nowIso = new Date(nowMs).toISOString();
  const probeStartMs = readyStartMs;

  readinessLatencyMs.add(readyRes.timings.duration);
  incidentsLatencyMs.add(listRes.timings.duration);

  if (headerValue(readyRes, "X-Cache-Status") !== "" || headerValue(listRes, "X-Cache-Status") !== "") {
    failoverCachedLeakTotal.add(1);
  }

  const readyOk = readyRes.status === 200;
  const listOk = listRes.status === 200;
  const probeHealthy = readyOk && listOk;
  const failedHttpCount = (readyOk ? 0 : 1) + (listOk ? 0 : 1);

  errorRate.add(!readyOk);
  errorRate.add(!listOk);

  if (!readyOk) {
    failoverFailedRequestsTotal.add(1);
    console.log(
      `[FAILOVER_HTTP_FAILURE] ${JSON.stringify({
        scenario: "rto_probe",
        endpoint: "/health/ready",
        req_start_epoch_ms: readyStartMs,
        req_end_epoch_ms: readyEndMs,
        ts_iso: new Date(readyEndMs).toISOString(),
        status: readyRes.status,
        duration_ms: Number(readyRes.timings.duration.toFixed(2)),
      })}`
    );
  }
  if (!listOk) {
    failoverFailedRequestsTotal.add(1);
    console.log(
      `[FAILOVER_HTTP_FAILURE] ${JSON.stringify({
        scenario: "rto_probe",
        endpoint: "/api/v1/incidents",
        req_start_epoch_ms: listStartMs,
        req_end_epoch_ms: nowMs,
        ts_iso: nowIso,
        status: listRes.status,
        duration_ms: Number(listRes.timings.duration.toFixed(2)),
      })}`
    );
  }

  console.log(
    `[FAILOVER_PROBE] ${JSON.stringify({
      probe_start_epoch_ms: probeStartMs,
      probe_end_epoch_ms: nowMs,
      ts_iso: nowIso,
      healthy: probeHealthy,
      failed_http_requests: failedHttpCount,
      ready_status: readyRes.status,
      incidents_status: listRes.status,
      ready_ms: Number(readyRes.timings.duration.toFixed(2)),
      incidents_ms: Number(listRes.timings.duration.toFixed(2)),
    })}`
  );

  const probeMaxLatencyMs = Math.max(readyRes.timings.duration, listRes.timings.duration);
  if (probeHealthy && probeMaxLatencyMs > DEGRADED_LATENCY_MS) {
    failoverDegradedProbesTotal.add(1);
    rtoState.degradedProbes += 1;
    console.log(
      `[FAILOVER_EVENT] ${JSON.stringify({
        event: "degraded_probe",
        probe_start_epoch_ms: probeStartMs,
        epoch_ms: nowMs,
        ts_iso: nowIso,
        ready_ms: Number(readyRes.timings.duration.toFixed(2)),
        incidents_ms: Number(listRes.timings.duration.toFixed(2)),
        threshold_ms: DEGRADED_LATENCY_MS,
      })}`
    );
  }

  if (!probeHealthy) {
    if (FAULT_STOPPED_EPOCH_MS === 0 || nowMs >= FAULT_STOPPED_EPOCH_MS) {
      rtoState.hadOutagePostFault = true;
    }
    rtoState.postFaultOkStreak = 0;
    rtoState.postFaultFirstOkMs = 0;
    rtoState.postFaultFirstOkIso = "";
    if (!rtoState.inOutage) {
      rtoState.inOutage = true;
      rtoState.outageStartMs = probeStartMs;
      rtoState.outageStartIso = new Date(probeStartMs).toISOString();
      console.log(
        `[FAILOVER_EVENT] ${JSON.stringify({
          event: "outage_detected",
          probe_start_epoch_ms: probeStartMs,
          epoch_ms: nowMs,
          ts_iso: nowIso,
          ready_status: readyRes.status,
          incidents_status: listRes.status,
          ready_ms: Number(readyRes.timings.duration.toFixed(2)),
          incidents_ms: Number(listRes.timings.duration.toFixed(2)),
        })}`
      );
    }
    rtoState.consecutiveOk = 0;
    rtoState.firstOkCandidateMs = 0;
    rtoState.firstOkCandidateIso = "";
  } else {
    if (rtoState.inOutage) {
      if (rtoState.consecutiveOk === 0) {
        rtoState.firstOkCandidateMs = nowMs;
        rtoState.firstOkCandidateIso = nowIso;
      }
      rtoState.consecutiveOk += 1;
      if (rtoState.consecutiveOk >= RECOVERY_STREAK_TARGET) {
        const measuredRtoMs = Math.max(0, rtoState.firstOkCandidateMs - rtoState.outageStartMs);
        failoverRtoMs.add(measuredRtoMs);
        failoverOutageWindowsTotal.add(1);
        rtoState.outageWindows += 1;
        if (FAULT_STOPPED_EPOCH_MS === 0 || rtoState.firstOkCandidateMs >= FAULT_STOPPED_EPOCH_MS) {
          rtoState.outageWindowsSinceFault += 1;
        }

        const logPayload = {
          event: "recovered",
          outage_start_epoch_ms: rtoState.outageStartMs,
          outage_start_iso: rtoState.outageStartIso,
          recovered_epoch_ms: rtoState.firstOkCandidateMs,
          recovered_iso: rtoState.firstOkCandidateIso,
          confirmed_epoch_ms: nowMs,
          confirmed_at_iso: nowIso,
          confirm_streak: RECOVERY_STREAK_TARGET,
          rto_ms: measuredRtoMs,
        };
        if (FAULT_STOPPED_EPOCH_MS > 0 && rtoState.firstOkCandidateMs >= FAULT_STOPPED_EPOCH_MS) {
          const faultToRecoverMs = rtoState.firstOkCandidateMs - FAULT_STOPPED_EPOCH_MS;
          failoverFaultToRecoverMs.add(faultToRecoverMs);
          logPayload.fault_stopped_epoch_ms = FAULT_STOPPED_EPOCH_MS;
          logPayload.fault_to_recover_ms = faultToRecoverMs;
        }
        console.log(`[FAILOVER_EVENT] ${JSON.stringify(logPayload)}`);

        rtoState.inOutage = false;
        rtoState.outageStartMs = 0;
        rtoState.outageStartIso = "";
        rtoState.firstOkCandidateMs = 0;
        rtoState.firstOkCandidateIso = "";
        rtoState.consecutiveOk = 0;
      }
    }

    // Strictly evaluate post-stop stabilization only on probes initiated AFTER container stop completed.
    if (FAULT_STOPPED_EPOCH_MS > 0 && probeStartMs >= FAULT_STOPPED_EPOCH_MS && !rtoState.postFaultStabilized) {
      if (rtoState.postFaultOkStreak === 0) {
        rtoState.postFaultFirstOkMs = probeStartMs;
        rtoState.postFaultFirstOkIso = new Date(probeStartMs).toISOString();
      }
      rtoState.postFaultOkStreak += 1;
      if (rtoState.postFaultOkStreak >= RECOVERY_STREAK_TARGET) {
        const faultToFirstOkMs = Math.max(0, rtoState.postFaultFirstOkMs - FAULT_STOPPED_EPOCH_MS);
        const faultToConfirmedMs = Math.max(0, nowMs - FAULT_STOPPED_EPOCH_MS);
        failoverFaultToFirstOkMs.add(faultToFirstOkMs);
        failoverFaultToStabilizedConfirmedMs.add(faultToConfirmedMs);
        failoverStabilizedWindowsTotal.add(1);
        rtoState.postFaultStabilized = true;
        console.log(
          `[FAILOVER_EVENT] ${JSON.stringify({
            event: rtoState.hadOutagePostFault ? "post_fault_stabilized_after_outage" : "zero_downtime_stabilized",
            fault_stopped_epoch_ms: FAULT_STOPPED_EPOCH_MS,
            first_ok_epoch_ms: rtoState.postFaultFirstOkMs,
            first_ok_iso: rtoState.postFaultFirstOkIso,
            stabilized_confirmed_epoch_ms: nowMs,
            stabilized_confirmed_iso: nowIso,
            confirm_streak: RECOVERY_STREAK_TARGET,
            fault_to_first_ok_ms: faultToFirstOkMs,
            fault_to_stabilized_confirmed_ms: faultToConfirmedMs,
            outage_windows_since_fault: rtoState.outageWindowsSinceFault,
            degraded_probes: rtoState.degradedProbes,
          })}`
        );
      }
    }
  }

  sleep(0.2);
}
