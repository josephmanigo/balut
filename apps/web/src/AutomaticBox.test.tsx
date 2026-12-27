import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AutomaticBox } from "./AutomaticBox";
import { boxRequest, uploadBoxFrame, getSourceModels } from "./api";
import type { BoxStatus, SourcePrediction } from "./api";

vi.mock("./api", () => ({ boxRequest: vi.fn(), uploadBoxFrame: vi.fn(), getSourceModels: vi.fn() }));
const blank: BoxStatus = { cameraUrl: "", enabled: false, calibrated: false, connected: false, state: "not_connected", error: null, preview: null, result: null };
const prediction: SourcePrediction = { predictionId: "auto-test", modelId: "egg-grade", sourcePrediction: "DAY_16", analysisOutcome: "CLASSIFIED", recaptureRequested: false, recaptureReasons: [], operationalOutcome: "NOT_AUTHORIZED", operationalUseAuthorized: false, reviewRequired: false, createdAt: "2026-10-14T10:00:00Z" };

describe("automatic camera capture", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getSourceModels).mockResolvedValue({ releaseId: "retained", analysisModelId: "egg-grade", models: [] });
  });
  it("loads capture without fetching the model catalog or displaying model-status messages", async () => {
    vi.mocked(getSourceModels).mockResolvedValue({ releaseId: "camera-trial-20261018", experimental: true, analysisModelId: "egg-grade", models: [] });
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, state: "remove_egg", result: { ...prediction, modelReleaseId: "retained" } });
    const { unmount } = render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await screen.findByRole("heading", { name: "Day 16" });
    expect(getSourceModels).not.toHaveBeenCalled();
    expect(screen.queryByText(/experimental|Earlier model result/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Camera model · experimental")).not.toBeInTheDocument();
    unmount();
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, state: "remove_egg", result: { ...prediction, modelReleaseId: "camera-trial-20261018" } });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await screen.findByRole("heading", { name: "Day 16" });
    expect(getSourceModels).not.toHaveBeenCalled();
    expect(screen.queryByText("Current experimental camera model")).not.toBeInTheDocument();
    expect(screen.queryByText("Earlier model result · place a new egg to test the camera model.")).not.toBeInTheDocument();
  });
  it("requests status without camera images while History is visible and cancels on unmount", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true });
    const { unmount } = render(<AutomaticBox locale="en" active={false} onSaved={() => {}} />);
    await screen.findByRole("heading", { name: "Connect your box." });
    expect(boxRequest).toHaveBeenCalledWith("status", undefined, expect.objectContaining({ preview: false, signal: expect.any(AbortSignal) }));
    const signal = vi.mocked(boxRequest).mock.calls[0][2]?.signal;
    expect(signal?.aborted).toBe(false);
    unmount();
    expect(signal?.aborted).toBe(true);
  });
  it("waits for slow status requests and stops polling a hidden browser tab", async () => {
    vi.useFakeTimers();
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
    let finish!: (value: BoxStatus) => void;
    vi.mocked(boxRequest).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    try {
      const { unmount } = render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(boxRequest).toHaveBeenCalledTimes(1);
      const signal = vi.mocked(boxRequest).mock.calls[0][2]?.signal;
      visibility.mockReturnValue("hidden"); hidden.mockReturnValue(true);
      fireEvent(document, new Event("visibilitychange"));
      expect(signal?.aborted).toBe(true);
      await act(async () => { finish(blank); await vi.advanceTimersByTimeAsync(5000); });
      expect(boxRequest).toHaveBeenCalledTimes(1);
      visibility.mockReturnValue("visible"); hidden.mockReturnValue(false);
      fireEvent(document, new Event("visibilitychange"));
      expect(boxRequest).toHaveBeenCalledTimes(2);
      unmount();
    } finally { visibility.mockRestore(); hidden.mockRestore(); vi.useRealTimers(); }
  });
  it("checks connected cloud status every half second so removal does not wait for idle polling", async () => {
    vi.useFakeTimers();
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, connected: true, state: "capturing_views" });
    try {
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(boxRequest).toHaveBeenCalledTimes(2);
      vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, connected: true, state: "waiting" });
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(boxRequest).toHaveBeenCalledTimes(3);
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(boxRequest).toHaveBeenCalledTimes(5);
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(boxRequest).toHaveBeenCalledTimes(6);
    } finally { vi.useRealTimers(); }
  });
  it("backs off failed status requests instead of retrying four times per second", async () => {
    vi.useFakeTimers();
    vi.mocked(boxRequest).mockRejectedValue(new Error("offline"));
    try {
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(boxRequest).toHaveBeenCalledTimes(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(boxRequest).toHaveBeenCalledTimes(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(boxRequest).toHaveBeenCalledTimes(3);
      await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
      expect(boxRequest).toHaveBeenCalledTimes(3);
    } finally { vi.useRealTimers(); }
  });
  it("explains a blurry multi-view recapture without inventing an age", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, state: "recapture", result: { ...prediction,
      sourcePrediction: null, recaptureRequested: true, analysisOutcome: "RECAPTURE_REQUIRED", recaptureReasons: ["IMAGE_TOO_BLURRY"] } });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    expect(await screen.findByText("Video is too blurry. Check camera focus and reduce movement in the holder.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Unable to classify" })).toBeInTheDocument();
    expect(screen.queryByText("Another image needed")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Day 16" })).not.toBeInTheDocument();
  });
  it("uses the requested Reject name while preserving an Unfertilized source record", async () => {
    vi.mocked(getSourceModels).mockResolvedValue({ releaseId: "unfertilized-trial", experimental: true,
      displayName: "Day 16/18 + Unfertilized · experimental", analysisModelId: "egg-grade",
      models: [{id: "egg-grade", classOrder: ["DAY_16", "DAY_18", "UNFERTILIZED"], input: "one egg"}] });
    vi.mocked(boxRequest).mockResolvedValue({...blank,state:"remove_egg",result:{...prediction,sourcePrediction:"UNFERTILIZED"}});
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    expect(await screen.findByRole("heading",{name:"Reject"})).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Balut not confirmed." })).toBeInTheDocument();
    expect(screen.getByText("Research estimate · appearance only")).toBeInTheDocument();
    expect(screen.queryByText("Day 16/18 + Unfertilized · experimental")).not.toBeInTheDocument();
    expect(screen.queryByText("Unfertilized has not been checked with this camera.")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading",{name:"Unfertilized"})).not.toBeInTheDocument();
  });
  it("does not present focus as the only fix when the model also rejects unfamiliar views", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, state: "recapture", result: { ...prediction,
      sourcePrediction: null, recaptureRequested: true, analysisOutcome: "RECAPTURE_REQUIRED",
      recaptureReasons: ["MULTIVIEW_INSUFFICIENT_ACCEPTED_VIEWS", "AMBIGUOUS_APPEARANCE", "IMAGE_TOO_BLURRY", "UNFAMILIAR_APPEARANCE"] } });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    expect(await screen.findByText("The live view does not match what the model learned. Check that candling light reveals the egg's interior; camera-specific training may be needed.")).toBeInTheDocument();
    expect(screen.getByText("Some views also have low detail. Check lens focus and reduce vibration.")).toBeInTheDocument();
    expect(screen.queryByText("Image too blurry · check camera focus, then replace the egg.")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Day 16" })).not.toBeInTheDocument();
  });
  it.each(["object_detected", "settling", "capturing_views", "analyzing"])("only says scanning for %s", async state => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, connected: true, state, eggPresence: "unknown", result: prediction });
    const saved = vi.fn();
    render(<AutomaticBox locale="en" onSaved={saved} />);
    expect(await screen.findByRole("heading", { name: "Scanning…" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/^Scanning…$/);
    expect(saved).not.toHaveBeenCalled();
    expect(screen.queryByText("Egg detected")).not.toBeInTheDocument();
    expect(screen.queryByText("Day 16")).not.toBeInTheDocument();
  });
  it.each([["en", "Scanning egg…"], ["fil", "Sinusuri ang itlog…"]] as const)(
    "keeps an unverified egg scanning without a grade in %s", async (locale, message) => {
      const saved = vi.fn();
      vi.mocked(boxRequest).mockResolvedValue({ ...blank, connected: true, state: "balut_unconfirmed",
        eggPresence: "unknown", result: prediction });
      render(<AutomaticBox locale={locale} onSaved={saved} />);
      expect(await screen.findByRole("heading", { name: message })).toBeInTheDocument();
      expect(screen.getByRole("status").textContent).toBe(message);
      expect(saved).not.toHaveBeenCalled();
    });
  it("previews camera brightness immediately, saves it once and resets to 100%", async () => {
    vi.useFakeTimers();
    try {
      const current = { ...blank, connected: true, enabled: true, state: "waiting", brightness: 100 };
      vi.mocked(boxRequest).mockImplementation(async (action, body) => {
        if (action === "brightness") current.brightness = Number(body?.brightness);
        return { ...current };
      });
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await Promise.resolve(); });
      const slider = screen.getByRole("slider", { name: "Camera brightness" });
      fireEvent.change(slider, { target: { value: "105" } });
      fireEvent.change(slider, { target: { value: "115" } });
      expect(screen.getByText("115%")).toBeInTheDocument();
      expect(document.querySelector(".box-camera-stage")).toHaveStyle({ filter: "brightness(115%)" });
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      expect(boxRequest).toHaveBeenCalledWith("brightness", { brightness: 115 });
      expect(boxRequest).not.toHaveBeenCalledWith("brightness", { brightness: 105 });
      fireEvent.click(screen.getByRole("button", { name: "Reset" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      expect(boxRequest).toHaveBeenCalledWith("brightness", { brightness: 100 });
      expect(slider).toHaveValue("100");
    } finally { vi.useRealTimers(); }
  });
  it("shows capture without asking for multiple angles", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, calibrated: true, connected: true,
      enabled: true, state: "capturing_views", capturedViews: 2, targetViews: 3 });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    expect(await screen.findByRole("heading", { name: "Scanning…" })).toBeInTheDocument();
    expect(screen.queryByText("Egg detected")).not.toBeInTheDocument();
    expect(screen.queryByText(/Views captured|three views|Leave the egg rotating/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /capture|analyze|start/i })).not.toBeInTheDocument();
  });
  it("keeps uncertain video scans automatic and hides the previous result while retrying", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, connected: true,
      calibrated: true, enabled: true, state: "settling", result: { ...prediction,
        sourcePrediction: null, analysisOutcome: "RECAPTURE_REQUIRED", recaptureRequested: true,
        recaptureReasons: ["UNFAMILIAR_APPEARANCE"] } });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await screen.findByRole("heading", { name: "Scanning…" });
    expect(screen.queryByRole("heading", { name: "Unable to classify" })).not.toBeInTheDocument();
    expect(screen.queryByText("Another image needed")).not.toBeInTheDocument();
    expect(screen.queryByText("Latest saved result")).not.toBeInTheDocument();
  });
  it("keeps USB controls inside collapsed setup without a manual cloud address or start button", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, cameraUrl: "http://127.0.0.1:8767", state: "offline" });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    const setup = await screen.findByText("Box setup");
    expect(setup.closest("details")).not.toHaveAttribute("open");
    expect(setup.closest("details")).toContainElement(screen.getByRole("button", { name: "Connect USB camera" }));
    expect(setup.closest("details")).toContainElement(screen.getByRole("button", { name: "Connect EMEET / webcam" }));
    await userEvent.setup().click(setup);
    expect(screen.getByRole("button", { name: "Connect USB camera" })).toBeDisabled();
    expect(screen.getByText(/Use Chrome or Edge on a computer/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Camera address")).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /empty.*start/i })).not.toBeInTheDocument();
  });
  it("opens the browser's USB picker only after the operator clicks Connect", async () => {
    const requestPort = vi.fn().mockRejectedValue(new DOMException("Cancelled", "NotFoundError"));
    Object.defineProperty(navigator, "serial", { value: { requestPort, getPorts: async () => [], addEventListener: vi.fn(), removeEventListener: vi.fn() }, configurable: true });
    try {
      vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, cameraUrl: "http://127.0.0.1:8767" });
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await userEvent.setup().click(await screen.findByText("Box setup"));
      const button = screen.getByRole("button", { name: "Connect USB camera" });
      expect(screen.queryByText(/Plug in the box camera|After permission is saved/)).not.toBeInTheDocument();
      expect(requestPort).not.toHaveBeenCalled();
      await userEvent.setup().click(button);
      expect(requestPort).toHaveBeenCalledOnce();
      expect(await screen.findByRole("button", { name: "Connect USB camera" })).toBeEnabled();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } finally { Object.defineProperty(navigator, "serial", { value: undefined, configurable: true }); }
  });
  it("requires an empty-box confirmation before starting and keeps capture automatic", async () => {
    const user = userEvent.setup();
    let current = blank;
    vi.mocked(boxRequest).mockImplementation(async action => {
      if (action === "connect") current = { ...blank, cameraUrl: "http://192.168.1.50", connected: true, state: "needs_reference" };
      if (action === "reference") current = { ...current, calibrated: true, enabled: true, state: "waiting" };
      return current;
    });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await screen.findByRole("heading", { name: "Connect your box." });
    await user.type(screen.getByLabelText("Camera address"), "http://192.168.1.50");
    await user.click(screen.getByRole("button", { name: "Connect camera" }));
    expect(await screen.findByRole("heading", { name: "Start with an empty box." })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(boxRequest).not.toHaveBeenCalledWith("reference", expect.anything());
    await user.click(screen.getByRole("button", { name: "Box is empty — start" }));
    expect(await screen.findByRole("heading", { name: "Ready for an egg." })).toBeInTheDocument();
    expect(boxRequest).toHaveBeenCalledWith("reference", { emptyConfirmed: true });
    expect(screen.getByRole("button", { name: "Box is empty — start" }).closest("details")).not.toHaveAttribute("open");
    await user.click(screen.getByText("Box setup"));
    expect(screen.getByRole("button", { name: "Box is empty — start" }).closest("details")).toHaveAttribute("open");
    expect(screen.getByRole("button", { name: "Box is empty — start" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Analyze egg" })).not.toBeInTheDocument();
  });
  it("receives a saved result through polling without an upload or click", async () => {
    vi.useFakeTimers();
    try {
      const saved = vi.fn();
      vi.mocked(boxRequest).mockResolvedValue({ ...blank, enabled: true, calibrated: true, state: "waiting" });
      render(<AutomaticBox locale="en" onSaved={saved} />);
      await act(async () => { await Promise.resolve(); });
      vi.mocked(boxRequest).mockResolvedValue({ ...blank, calibrated: true, enabled: true, state: "remove_egg", result: prediction });
      await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
      expect(screen.getByRole("heading", { name: "Day 16" })).toBeInTheDocument();
      expect(screen.getByText("Remove the egg before placing the next one.")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
      expect(saved).toHaveBeenCalledOnce();
    } finally { vi.useRealTimers(); }
  });
  it("shows calibration performed during box setup without sending a false empty confirmation", async () => {
    vi.useFakeTimers();
    try {
      let current: BoxStatus = { ...blank, cloudCapture: true, cameraUrl: "http://127.0.0.1:8767", connected: true, state: "calibrating" };
      vi.mocked(boxRequest).mockImplementation(async () => current);
      const saved = vi.fn();
      render(<AutomaticBox locale="en" onSaved={saved} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.getByRole("heading", { name: "Saving the empty view." })).toBeInTheDocument();
      expect(screen.getByText(/Waiting up to 45 seconds/)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /empty.*start|saving empty/i })).not.toBeInTheDocument();
      expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      current = { ...current, calibrated: true, enabled: true, state: "waiting" };
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByRole("heading", { name: "Ready for an egg." })).toBeInTheDocument();
      expect(vi.mocked(boxRequest).mock.calls.every(args => args[0] === "status")).toBe(true);
      expect(saved).not.toHaveBeenCalled();
    } finally { vi.useRealTimers(); }
  });
  it("explains missing cloud calibration instead of silently learning an egg as the empty view", async () => {
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, cameraUrl: "http://127.0.0.1:8767", connected: true,
      state: "needs_reference", error: "No steady empty view was saved. Keep the box empty, steady the camera and lighting, then save again." });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("No steady empty view was saved.");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Camera calibration needed." })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /empty.*start/i })).not.toBeInTheDocument();
    expect(screen.getByText("Box setup").closest("details")).not.toHaveAttribute("open");
    expect(boxRequest).not.toHaveBeenCalledWith("reference", expect.anything());
  });
  it("shows automatic empty recognition after reconnecting without another setup click", async () => {
    vi.useFakeTimers();
    try {
      const saved = vi.fn();
      const current: BoxStatus = { ...blank, cloudCapture: true, cameraUrl: "http://127.0.0.1:8767",
        calibrated: true, enabled: true, connected: true, state: "checking_empty" };
      vi.mocked(boxRequest).mockResolvedValue(current);
      render(<AutomaticBox locale="en" onSaved={saved} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.getByRole("heading", { name: "Waiting for an empty view." })).toBeInTheDocument();
      expect(screen.getByText("Box setup").closest("details")).not.toHaveAttribute("open");
      expect(screen.queryByRole("button", { name: /empty.*start/i })).not.toBeInTheDocument();
      vi.mocked(boxRequest).mockResolvedValue({ ...current, state: "waiting" });
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByRole("heading", { name: "Ready for an egg." })).toBeInTheDocument();
      expect(screen.getByText("Box is empty. Place one egg and keep your hands clear.")).toBeInTheDocument();
      vi.mocked(boxRequest).mockResolvedValue({ ...current, state: "remove_egg", result: prediction });
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByText("Remove the egg before placing the next one.")).toBeInTheDocument();
      vi.mocked(boxRequest).mockResolvedValue({ ...current, state: "waiting", result: prediction });
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByRole("heading", { name: "Ready for an egg." })).toBeInTheDocument();
      expect(vi.mocked(boxRequest).mock.calls.every(args => args[0] === "status")).toBe(true);
      expect(saved).toHaveBeenCalledOnce();
    } finally { vi.useRealTimers(); }
  });
  it("shows disconnection rather than a ready-to-capture state", async () => {
    vi.mocked(boxRequest).mockRejectedValue(new Error("offline"));
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await waitFor(() => expect(screen.getByRole("heading", { name: "Connection interrupted." })).toBeInTheDocument());
    expect(screen.queryByText("Ready for an egg.")).not.toBeInTheDocument();
  });
  it("reports webcam presence and clears the previous grade when the egg leaves", async () => {
    vi.useFakeTimers();
    try {
      const current: BoxStatus = { ...blank, enabled: true, connected: true, calibrated: true,
        cloudCapture: true, state: "remove_egg", eggPresence: "present", result: prediction };
      vi.mocked(boxRequest).mockResolvedValue(current);
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.queryByText("Egg detected")).not.toBeInTheDocument();
      expect(screen.getByText("Latest saved result")).toBeInTheDocument();
      vi.mocked(boxRequest).mockResolvedValue({ ...current, state: "waiting", eggPresence: "empty" });
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByRole("heading", { name: "No egg detected." })).toBeInTheDocument();
      expect(screen.queryByText("Latest saved result")).not.toBeInTheDocument();
    } finally { vi.useRealTimers(); }
  });
  it.each(["checking_empty", "needs_reference"])("recovers %s only after the operator confirms an empty box", async state => {
    const user = userEvent.setup();
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, connected: true, state });
    render(<AutomaticBox locale="en" onSaved={() => {}} />);
    await user.click(await screen.findByText("Box is empty but still waiting?"));
    expect(boxRequest).not.toHaveBeenCalledWith("reference", expect.anything());
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, connected: true, state: "calibrating" });
    await user.click(screen.getByRole("button", { name: "Box is empty — update reference" }));
    expect(boxRequest).toHaveBeenCalledWith("reference", { emptyConfirmed: true });
    expect(await screen.findByRole("heading", { name: "Saving the empty view." })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Box is empty — update reference" })).not.toBeInTheDocument();
  });
  it("updates the live preview while automatic analysis is paused", async () => {
    vi.useFakeTimers();
    try {
      const paused = { ...blank, connected: true, calibrated: true, state: "paused", preview: "first-frame" };
      vi.mocked(boxRequest).mockResolvedValue(paused);
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await Promise.resolve(); });
      expect(screen.getByRole("img")).toHaveAttribute("src", "data:image/jpeg;base64,first-frame");
      vi.mocked(boxRequest).mockResolvedValue({ ...paused, preview: "next-frame" });
      await act(async () => { await vi.advanceTimersByTimeAsync(250); });
      expect(screen.getByRole("img")).toHaveAttribute("src", "data:image/jpeg;base64,next-frame");
      expect(screen.getByRole("heading", { name: "Automatic mode paused." })).toBeInTheDocument();
      expect(boxRequest).not.toHaveBeenCalledWith("enabled", expect.anything());
    } finally { vi.useRealTimers(); }
  });

  it("shows the direct USB image before a cloud upload finishes and releases its URL on disconnect", async () => {
    vi.useFakeTimers();
    const oldCreate = URL.createObjectURL, oldRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:direct-preview");
    URL.revokeObjectURL = vi.fn();
    let incoming: ReadableStreamDefaultController<Uint8Array>;
    const port = {
      readable: new ReadableStream<Uint8Array>({ start(controller) { incoming = controller; } }),
      writable: new WritableStream<Uint8Array>({ write() {
        incoming.enqueue(new Uint8Array([...new TextEncoder().encode("BALUT_JPEG 6 85e7bf70\n"), 255, 216, 0, 7, 255, 217, 10]));
      } }),
      getInfo: () => ({ usbVendorId: 0x0403, usbProductId: 0x6001 }),
      open: vi.fn(async () => {}), close: vi.fn(async () => {}),
      setSignals: async (signals: { requestToSend: boolean }) => {
        if (!signals.requestToSend) incoming.enqueue(new TextEncoder().encode("BALUT_USB_READY\n"));
      },
    };
    Object.defineProperty(navigator, "serial", { value: Object.assign(new EventTarget(), { getPorts: async () => [port] }), configurable: true });
    vi.mocked(uploadBoxFrame).mockImplementation(async () => { await new Promise(resolve => setTimeout(resolve, 600)); return true; });
    vi.mocked(boxRequest).mockResolvedValue({ ...blank, cloudCapture: true, preview: "old-cloud-image", state: "offline" });
    try {
      render(<AutomaticBox locale="en" onSaved={() => {}} />);
      await act(async () => { await Promise.resolve(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(121); });
      expect(screen.getByRole("img")).toHaveAttribute("src", "blob:direct-preview");
      expect(screen.getByRole("img").parentElement).toHaveClass("box-camera-direct");
      expect(screen.getByText("Live")).toBeInTheDocument();
      expect(uploadBoxFrame).toHaveBeenCalledOnce();
      expect(screen.getByText("Box setup").closest("details")).not.toHaveAttribute("open");
      fireEvent.click(screen.getByText("Box setup"));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Disconnect USB camera" })); await vi.advanceTimersByTimeAsync(600); });
      expect(screen.getByRole("img")).toHaveAttribute("src", "data:image/jpeg;base64,old-cloud-image");
      expect(screen.getByText("Last image")).toBeInTheDocument();
      expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:direct-preview");
      expect(port.close).toHaveBeenCalledOnce();
    } finally {
      Object.defineProperty(navigator, "serial", { value: undefined, configurable: true });
      URL.createObjectURL = oldCreate; URL.revokeObjectURL = oldRevoke;
      vi.useRealTimers();
    }
  });
});
