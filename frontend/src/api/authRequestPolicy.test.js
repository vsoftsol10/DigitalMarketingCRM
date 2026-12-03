import assert from "node:assert/strict";
import test from "node:test";

import {
  isLoginRequest,
  shouldRefreshAfter401,
} from "./authRequestPolicy.js";

test("recognizes the login endpoint with a trailing slash or query", () => {
  assert.equal(isLoginRequest({ url: "/auth/login/" }), true);
  assert.equal(isLoginRequest({ url: "https://api.example.test/api/auth/login/?next=/" }), true);
});

test("does not classify other auth endpoints or missing URLs as login", () => {
  assert.equal(isLoginRequest({ url: "/auth/refresh/" }), false);
  assert.equal(isLoginRequest({}), false);
});

test("does not refresh and replay a rejected login request", () => {
  assert.equal(shouldRefreshAfter401({ url: "/auth/login/" }), false);
  assert.equal(shouldRefreshAfter401({ url: "/auth/refresh/" }), true);
});
