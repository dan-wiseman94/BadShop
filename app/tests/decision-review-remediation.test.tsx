import { QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";
import { Chat } from "../src/components/Chat";
import { AssetRow, Settings } from "../src/components/Settings";
import { action, queries } from "../src/data";
import * as native from "../src/native";
import { RpcClient, rpc } from "../src/rpc";
import { useUI } from "../src/store";
import type { MethodMap, Session } from "../src/types";

function wrapper({ children }: { children: React.ReactNode }) {
  return <QueryClientProvider client={queries}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  useUI.setState({ ...useUI.getInitialState(), status: "ready" });
});

afterEach(() => {
  cleanup();
  queries.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  useUI.setState({ ...useUI.getInitialState(), status: "ready" });
});

it("decodes binary BSM1 archive responses for session.download and remix.download", async () => {
  class FakeBinarySocket {
    static OPEN = 1;
    static instances: FakeBinarySocket[] = [];
    readyState = 0;
    binaryType = "blob";
    sent: string[] = [];
    onopen?: () => void;
    onmessage?: (event: { data: string | ArrayBuffer }) => void;
    onclose?: () => void;
    constructor(public url: string) {
      FakeBinarySocket.instances.push(this);
    }
    send(value: string) {
      this.sent.push(value);
    }
    close() {
      this.readyState = 3;
      this.onclose?.();
    }
  }
  vi.stubGlobal("WebSocket", FakeBinarySocket);
  const client = new RpcClient();
  const ready = client.connect({ port: 9123, token: "tok" });
  const socket = FakeBinarySocket.instances[0]!;
  socket.readyState = 1;
  socket.onopen?.();
  socket.onmessage?.({
    data: JSON.stringify({
      type: "welcome",
      protocol: 1,
      core_instance_id: "core-1",
      build_id: "b1",
      event_seq: 0,
      capabilities: ["binary-artifact-v1"],
    }),
  });
  await ready;

  const dlPromise = client.archive("session.download", { clean_copy: true });
  const req = JSON.parse(socket.sent[1]!);
  expect(req).toMatchObject({
    method: "session.download",
    params: { clean_copy: true },
    response_encoding: "binary-artifact-v1",
  });
  const payloadBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0xaa, 0xbb]);
  const headerBytes = new TextEncoder().encode(
    JSON.stringify({
      jsonrpc: "2.0",
      id: req.id,
      result: {
        filename: "Project-clean.badshop",
        mime: "application/x-badshop",
        byte_length: payloadBytes.byteLength,
      },
    }),
  );
  const frame = new Uint8Array(8 + headerBytes.byteLength + payloadBytes.byteLength);
  frame.set([0x42, 0x53, 0x4d, 0x31], 0);
  new DataView(frame.buffer).setUint32(4, headerBytes.byteLength);
  frame.set(headerBytes, 8);
  frame.set(payloadBytes, 8 + headerBytes.byteLength);
  socket.onmessage?.({ data: frame.buffer });

  const archive = await dlPromise;
  expect(archive.filename).toBe("Project-clean.badshop");
  expect(archive.mime).toBe("application/x-badshop");
  expect(archive.byteLength).toBe(6);
  expect(archive.blob.size).toBe(6);
  expect(archive.blob.type).toBe("application/x-badshop");
  const readBack = await new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(archive.blob);
  });
  expect(readBack).toEqual(payloadBytes);
  client.disconnect();
});

it("selects the reopened session's final step and output artifact on session.open", async () => {
  const reopened: MethodMap["session.get"][1] = {
    id: "reopened-doc",
    schema: 6,
    name: "Saved Meme",
    created_at: 0,
    provider_profile_id: null,
    approval_mode: "ask_changes",
    model_context_mode: "project",
    messages: [],
    transcript: [],
    active_branch_id: null,
    recipes: [],
    undo_branch_id: null,
    pause_before_finish: false,
    retained_hidden_artifacts: 0,
    context_preview_ids: ["out1"],
    context: {
      core_instance_id: "core",
      document_id: "reopened-doc",
      document_incarnation: "inc-2",
      branch_id: null,
      revision: 3,
      event_seq: 5,
    },
    path: "/tmp/saved.badshop",
    document_revision: 3,
    unsaved_changes: false,
    turn_running: false,
    batch_running: false,
    pending_approvals: [],
    restorable: null,
    bypass_tools: [],
    run_id: null,
    last_turn_outcome: null,
    stream_text: "",
    read_only_reason: null,
    provider_usage: null,
    scripted_provider: false,
    manual_history: { undo: null, redo: null },
    creative: {
      style: "geocities", density: "balanced", era_strictness: "inspired", exact_text: true,
      seed: 1, fit: "contain", takes: 1, remember_history: true, animation_delay: 100,
      export_profile: "original", favorite_styles: [], favorite_briefs: [], saved_searches: [],
      locks: {}, mixer: {}, source_roles: {},
    },
    artifacts: {
      out1: {
        id: "out1", label: "Final meme", width: 320, height: 240, format: "PNG", mime: "image/png",
        frames: 1, produced_by: "step-final", source: null, original_id: null, blob_id: "b1",
        invocation_id: "inv1", output_key: "result", inputs: [], legacy_identity: false,
      },
    },
    steps: [
      {
        id: "step-final", index: 1, tool: "layout", params: { template: "desktop-error" },
        actor: "user", status: "done", invocation_id: "inv1", output_ports: { result: "out1" },
        input_bindings: {}, operation_id: null, batch_row: null, batch_item: null,
        outputs: ["out1"], result_text: "done", data: null, error: null, reason: null,
        edited: false, started_at: null, finished_at: null, cache_key: null,
        previous_outputs: [], locked_fields: [], bypassed: false, lock_review: false, lock_approved: false,
      },
    ],
  };
  vi.spyOn(rpc, "request").mockResolvedValue(reopened);
  await action("session.open", { path: "/tmp/saved.badshop" });
  expect(useUI.getState().selectedStep).toBe("step-final");
  expect(useUI.getState().selectedArtifact).toEqual({ invocationId: "inv1", outputKey: "result" });
});

it("offers Re-download when a present asset fails integrity verification and truthful copy in hosted mode", () => {
  const corruptAsset = {
    name: "fonts/Anton-Regular.ttf",
    label: "Anton Bold",
    approx_mb: 1,
    present: true,
    verified: false,
  };
  render(<AssetRow asset={corruptAsset} />, { wrapper });
  expect(screen.getByText(/Integrity check failed/)).toBeVisible();
  expect(screen.getByRole("button", { name: /Re-download/ })).toBeEnabled();

  cleanup();
  sessionStorage.setItem("badshop.hosted.core_token:wss://core.example", "secret");
  queries.setQueryData(["settings.get"], {
    approval_mode: "ask_changes",
    auto_replay: true,
    output_dir: null,
    step_budget: 40,
    tool_timeout_s: 120,
    tool_memory_mb: 3072,
    fake_provider_script: null,
    hosted_mode: true,
  });
  queries.setQueryData(["providers.list"], []);
  queries.setQueryData(["assets.status"], [{ name: "local-vision/m.gguf", label: "Model", approx_mb: 100, present: false, verified: false }]);
  render(
    <Settings
      initialTab="assets"
      updates={{
        automatic: false, track: "stable", setTrack: () => {}, info: null, phase: "idle",
        error: "", progress: null, check: async () => {}, install: async () => {},
        cancel: async () => {}, localOnly: false, setAutomatic: () => {},
      }}
    />,
    { wrapper },
  );
  expect(screen.getByText(/Downloaded once onto the connected processing server/)).toBeVisible();
  expect(screen.getByText("Server-hosted AI")).toBeVisible();
  expect(screen.queryByText(/Your photos stay on this computer/)).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Storage" }));
  expect(screen.getByText(/Connected to a hosted processing server/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /Disconnect & forget server token/ }));
  expect(sessionStorage.getItem("badshop.hosted.core_token:wss://core.example")).toBeNull();
});

it("shows outgoing AI visual context mode, cumulative turn usage, and preserves unsent chat drafts across disconnect", async () => {
  const session: Session = {
    id: "chat-doc",
    name: "Meme",
    path: null,
    provider_profile_id: "p1",
    approval_mode: "ask_changes",
    model_context_mode: "project",
    retained_hidden_artifacts: 1,
    context_preview_ids: ["img1"],
    provider_usage: {
      actual_model: "gpt-4.1-mini",
      duration_ms: 400,
      request_bytes: 2048,
      input_tokens: 180,
      output_tokens: 20,
      turn_requests: 3,
      turn_duration_ms: 1500,
      turn_request_bytes: 6144,
      turn_input_tokens: 520,
      turn_output_tokens: 65,
      turn_missing_usage: 0,
    },
    messages: [],
    steps: [],
    artifacts: {
      img1: {
        id: "img1", label: "Private photo", width: 100, height: 100, format: "PNG", mime: "image/png",
        frames: 1, produced_by: null, source: null, original_id: null, blob_id: "b1",
        invocation_id: null, output_key: null, inputs: [], legacy_identity: false,
      },
    },
    turn_running: false,
    pending_approvals: [],
    restorable: null,
    unsaved_changes: false,
    document_revision: 1,
  };
  queries.setQueryData(["session.get"], session);
  queries.setQueryData(["providers.list"], [{ id: "p1", kind: "api", label: "Selected provider", model: "fixture-model" }]);
  const request = vi.spyOn(rpc, "request").mockResolvedValue({
    ...session,
    model_context_mode: "attachments_only",
    context_preview_ids: [],
  } as never);

  render(<Chat attachments={[]} onAttachments={() => {}} onImport={() => {}} onPaste={() => {}} />, { wrapper });
  expect(screen.getByText(/1 image .*0 attached, 1 from active project/)).toBeVisible();
  expect(screen.getByText(/Selected provider.*fixture-model/)).toBeVisible();
  expect(screen.getByText(/recent conversation/i)).toBeVisible();
  expect(screen.getByRole("img", { name: "From active project: Private photo" })).toBeVisible();
  fireEvent.click(screen.getByText("Last model turn"));
  expect(screen.getByText(/3 requests/)).toBeVisible();
  expect(screen.getByText(/Input tokens: 520/)).toBeVisible();

  fireEvent.click(screen.getByText("Direction options"));
  fireEvent.change(screen.getByLabelText("Visual context"), { target: { value: "attachments_only" } });
  await waitFor(() => expect(request).toHaveBeenCalledWith("session.set_context_mode", { mode: "attachments_only" }, undefined, undefined, false, undefined));

  cleanup();
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.spyOn(native, "getConnection").mockRejectedValue(new Error("offline"));
  useUI.setState({ chatDraft: "Put laser eyes on the pigeon and save my draft", status: "disconnected" });
  render(<App />, { wrapper });
  await act(async () => {});
  expect(screen.getByRole("region", { name: "Preserved chat draft" })).toHaveTextContent("Put laser eyes on the pigeon and save my draft");
  expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
});
