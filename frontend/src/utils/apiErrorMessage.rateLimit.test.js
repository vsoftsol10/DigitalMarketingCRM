import assert from "node:assert/strict";
import test from "node:test";

import formatApiErrorMessage from "./apiErrorMessage.js";

const rateLimitError = (retryAfter) => ({
  response: {
    status: 429,
    data: {
      success: false,
      message: "Request was throttled.",
      errors: { detail: "Request was throttled." },
    },
    headers: retryAfter === undefined ? {} : { "retry-after": retryAfter },
  },
});

test("429 errors include a readable delay from Retry-After seconds", () => {
  assert.equal(
    formatApiErrorMessage(rateLimitError("42")),
    "Too many requests. Please try again in 42 seconds.",
  );
});

test("429 errors remain useful when Retry-After is missing", () => {
  assert.equal(
    formatApiErrorMessage(rateLimitError()),
    "Too many requests. Please try again shortly.",
  );
});

test("429 errors safely fall back when Retry-After is malformed", () => {
  assert.equal(
    formatApiErrorMessage(rateLimitError("not-a-duration")),
    "Too many requests. Please try again shortly.",
  );
});

test("503 errors show a fixed safe temporary-unavailable message", () => {
  assert.equal(
    formatApiErrorMessage({
      response: {
        status: 503,
        data: { message: "Sensitive provider details must not be shown." },
      },
    }),
    "The AI caption service is temporarily unavailable. Please try again shortly.",
  );
});

test("other server errors remain generic", () => {
  assert.equal(
    formatApiErrorMessage({
      response: {
        status: 502,
        data: { message: "Sensitive internal error details must not be shown." },
      },
    }),
    "The server couldn't complete your request. Please try again later.",
  );
});

test("caption request timeout explains that processing may continue and Retry is safe", () => {
  assert.equal(
    formatApiErrorMessage({ code: "ECONNABORTED", request: {} }),
    "This request timed out while the server may still be processing it. Retry the same request to safely check for its result.",
  );
});

test("idempotency in-progress conflicts show the safe backend message", () => {
  assert.equal(
    formatApiErrorMessage({
      response: {
        status: 409,
        data: {
          message: "This caption request is still processing. Retry the same request shortly to retrieve its result.",
        },
      },
    }),
    "This caption request is still processing. Retry the same request shortly to retrieve its result.",
  );
});
