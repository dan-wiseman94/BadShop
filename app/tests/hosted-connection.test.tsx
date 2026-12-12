import { QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { queries, startCore, WAKEUP_BANNER_DELAY_MS } from "../src/data";
import * as native from "../src/native";
import { deriveHealthUrl, resolveCoreWsUrl, rpc, RpcClient } from "../src/rpc";
import { useUI } from "../src/store";
import type { MethodMap } from "../src/types";

const hosted = { url: "wss://core.example", token: "secret", hosted: true };
const env = { VITE_BADSHOP_CORE_URL: " https://core.example " };
const banner = "Waking up processing server…";

afterEach(() => {
  cleanup();
  queries.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  sessionStorage.clear();
  history.replaceState(null, "", "/");
  useUI.setState({ status: "starting", waking: false, error: null });
});

it("normalizes secure endpoints and allows cleartext only on loopback", () => {
  const resolve = (url: string) => resolveCoreWsUrl({ url, token: "t" });
  expect(resolve(" https://core.example:8443/ws?q=1 ")).toBe("wss://core.example:8443/ws?q=1");
  expect(resolve(hosted.url)).toBe(hosted.url);
  for (const host of ["localhost", "127.0.0.1", "[::1]"])
    expect(resolve(`http://${host}:1234`)).toBe(`ws://${host}:1234`);
  for (const url of ["ws://core.example", "http://core.example", "file:///tmp/socket", "bad url"])
    expect(() => resolve(url)).toThrow();
  expect(resolveCoreWsUrl({ port: 9876, token: "t" })).toBe("ws://127.0.0.1:9876");
  for (const port of [undefined, -1, 0, 1.5, 65536])
    expect(() => resolveCoreWsUrl({ port, token: "t" })).toThrow();
  expect(deriveHealthUrl("wss://core.example:8443/ws?q=1")).toBe("https://core.example:8443/healthz");
  expect(deriveHealthUrl("ws://[::1]:9876")).toBe("http://[::1]:9876/healthz");
  expect(deriveHealthUrl("bad url")).toBeNull();
  expect(deriveHealthUrl("ftp://core.example")).toBeNull();
});

it("requires a fragment token and remembers it only for that endpoint", () => {
  expect(() => native.resolveHostedConnection(env)).toThrow(/provide a hosted core token/i);
  history.replaceState({ keep: 1 }, "", "/app/?q=1#core_token=a%2Bb&tab=edit");
  expect(native.resolveHostedConnection(env)).toEqual({ ...hosted, token: "a+b" });
  expect(location.pathname + location.search + location.hash).toBe("/app/?q=1#tab=edit");
  expect(history.state).toEqual({ keep: 1 });
  expect(native.resolveHostedConnection(env).token).toBe("a+b");
  expect(() => native.resolveHostedConnection({ VITE_BADSHOP_CORE_URL: "https://other.example" }))
    .toThrow(/provide a hosted core token/i);
  expect(() => native.resolveHostedConnection({})).toThrow(
    "Open badshop in the desktop app. Browser development requires a local core connection.");
});

it("opens the hosted socket and gives it 30 seconds for the welcome", async () => {
  vi.useFakeTimers();
  const close = vi.fn();
  const socket = vi.fn(class { close = close; });
  vi.stubGlobal("WebSocket", socket);
  const result = expect(new RpcClient().connect(hosted)).rejects.toThrow("The core did not answer.");
  expect(socket).toHaveBeenCalledWith(hosted.url);
  await vi.advanceTimersByTimeAsync(29_999);
  expect(close).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  await result;
  expect(close).toHaveBeenCalledOnce();
});

it("shows the banner and footer through a 503 retry and clears both when connected", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.spyOn(native, "getConnection").mockResolvedValue(hosted);
  const connect = vi.spyOn(rpc, "connect").mockResolvedValue();
  vi.spyOn(rpc, "request").mockImplementation(() => new Promise(() => {}));
  let respond!: (response: Response) => void;
  const fetchHealth = vi.fn().mockImplementationOnce(() => new Promise<Response>(resolve => { respond = resolve; }))
    .mockResolvedValueOnce(new Response(null, { status: 200 }));
  vi.stubGlobal("fetch", fetchHealth);
  render(<QueryClientProvider client={queries}><App /></QueryClientProvider>);
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  await tick(WAKEUP_BANNER_DELAY_MS - 1);
  expect(screen.queryByText(banner)).toBeNull();
  await tick(1);
  expect(screen.getAllByText(banner)).toHaveLength(2);
  expect(within(screen.getByRole("contentinfo")).getByText(banner)).toBeVisible();
  expect(screen.getAllByText(banner).find(el => el.getAttribute("role") === "status")).toHaveAttribute("aria-live", "polite");
  await act(async () => respond(new Response(null, { status: 503 })));
  expect(useUI.getState().waking).toBe(true);
  expect(connect).not.toHaveBeenCalled();
  await tick(1000);
  expect(fetchHealth).toHaveBeenCalledTimes(2);
  expect(fetchHealth).toHaveBeenCalledWith("https://core.example/healthz", {
    cache: "no-store", signal: expect.any(AbortSignal),
  });
  expect(connect).toHaveBeenCalledExactlyOnceWith(hosted);
  expect(useUI.getState()).toMatchObject({ status: "ready", waking: false });
  expect(screen.queryByText(banner)).toBeNull();
});

it.each([null, "autosave"])("recovers a new instance at the same endpoint with restorable=%s", async (restorable) => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response()));
  vi.spyOn(native, "getConnection").mockResolvedValue(hosted);
  let status!: Parameters<typeof rpc.onStatus>[0];
  vi.spyOn(rpc, "onStatus").mockImplementation((listener) => {
    status = listener;
    return () => {};
  });
  let instance = "first";
  vi.spyOn(rpc, "connect").mockImplementation(async () => {
    rpc.coreInstanceId = instance;
    status("ready");
  });
  const previous = { id: "doc", name: "Draft", unsaved_changes: true, steps: [], artifacts: {} };
  type SessionResult = MethodMap["session.get"][1];
  const startup = { id: "empty", name: "Untitled", restorable } as unknown as SessionResult;
  const restored = { ...previous, name: "Recovered" } as unknown as SessionResult;
  const request = vi.spyOn(rpc, "request").mockResolvedValue(startup);
  if (restorable) request.mockResolvedValueOnce(startup).mockResolvedValueOnce(restored);
  const dispose = startCore();
  try {
    await vi.advanceTimersByTimeAsync(0);
    expect(useUI.getState().status).toBe("ready");
    queries.setQueryData(["session.get"], previous);
    instance = "replacement";
    status("disconnected");
    const ready = vi.fn();
    const unsubscribe = useUI.subscribe((state) => {
      if (state.status === "ready") ready(queries.getQueryData(["session.get"]));
    });
    try {
      await vi.advanceTimersByTimeAsync(22_000); // Includes all six backoff intervals.
    } finally {
      unsubscribe();
    }
    expect(request).toHaveBeenCalledWith("session.get");
    if (restorable) {
      expect(request).toHaveBeenCalledWith("session.restore");
      expect(ready).toHaveBeenCalledExactlyOnceWith(expect.objectContaining(restored));
      expect(queries.getQueryData(["session.get"])).toMatchObject(restored);
    } else {
      expect(ready).not.toHaveBeenCalled();
      expect(useUI.getState().error).toMatch(/no autosaved session/);
      expect(queries.getQueryData(["session.get"])).toEqual(previous);
    }
  } finally {
    dispose();
  }
});

it("aborts an outstanding probe on disposal and ignores a late result", async () => {
  vi.useFakeTimers();
  vi.spyOn(native, "getConnection").mockResolvedValue(hosted);
  const connect = vi.spyOn(rpc, "connect");
  let respond!: (response: Response) => void;
  const fetchHealth = vi.fn((_url: string, _options: RequestInit) =>
    new Promise<Response>(resolve => { respond = resolve; }));
  vi.stubGlobal("fetch", fetchHealth);
  const dispose = startCore();
  await vi.advanceTimersByTimeAsync(WAKEUP_BANNER_DELAY_MS);
  dispose();
  expect(fetchHealth.mock.calls[0][1].signal?.aborted).toBe(true);
  respond(new Response());
  await vi.runAllTimersAsync();
  expect(useUI.getState().waking).toBe(false);
  expect(connect).not.toHaveBeenCalled();
});
