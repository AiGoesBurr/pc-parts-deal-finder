import http from "k6/http";
import { check, sleep } from "k6";

const BASE = __ENV.BASE_URL || "http://127.0.0.1:5000";
const PART = "/part/cpu/amd-ryzen-7-9800x3d";

export const options = {
  scenarios: {
    browse: {
      executor: "ramping-vus",
      startVUs: 0,
      stages: [
        { duration: "30s", target: 25 },
        { duration: "2m", target: 50 },
        { duration: "30s", target: 0 },
      ],
      gracefulRampDown: "30s",
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{endpoint:home}": ["p(95)<500"],
    "http_req_duration{endpoint:deals}": ["p(95)<800"],
    "http_req_duration{endpoint:part}": ["p(95)<800"],
    "http_req_duration{endpoint:api}": ["p(95)<500"],
  },
};

const targets = [
  { path: "/", endpoint: "home" },
  { path: "/deals", endpoint: "deals" },
  { path: PART, endpoint: "part" },
  { path: "/api/data/cpu?limit=100", endpoint: "api" },
  { path: "/api/data/gpu?limit=100", endpoint: "api" },
  { path: "/api/status", endpoint: "api" },
];

export default function () {
  const target = targets[Math.floor(Math.random() * targets.length)];
  const response = http.get(BASE + target.path, {
    tags: { endpoint: target.endpoint },
    headers: {
      // Give each VU its own client bucket so API rate limits do not turn the
      // load test into a 429 benchmark.
      "CF-Connecting-IP": `10.${(__VU >> 8) & 255}.${__VU & 255}.1`,
    },
  });
  check(response, {
    "status is 200": (r) => r.status === 200,
    "not an error page": (r) => !String(r.body || "").includes("Internal Server Error"),
  });
  sleep(1 + Math.random() * 2);
}
