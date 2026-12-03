export function isLoginRequest(config) {
  const requestPath = config?.url
    ?.split(/[?#]/, 1)[0]
    .replace(/\/+$/, "");

  return typeof requestPath === "string" && requestPath.endsWith("/auth/login");
}

export function shouldRefreshAfter401(config) {
  return !isLoginRequest(config);
}
