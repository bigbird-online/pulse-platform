// Fixed installed adapter. No command-line model, principal or tool overrides.
import { readFile, open, realpath } from "node:fs/promises";
import { createHash } from "node:crypto";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const root = process.cwd();
const attempt = process.env.HARNESS_REWRITE_ATTEMPT;
if (attempt && !/^[0-9]{6}$/.test(attempt)) throw new Error("Invalid continuation attempt");
const target = attempt ? join(root, "attempts", attempt) : root;
const hash = bytes => createHash("sha256").update(bytes).digest("hex");
// The wrapper verified these files against the journal manifest and hands over
// their digests: read each once, use only bytes of that digest.
async function verified(path, variable) {
  const digest = process.env[variable];
  if (!/^[0-9a-f]{64}$/.test(digest ?? "")) throw new Error();
  const bytes = await readFile(path);
  if (hash(bytes) !== digest) throw new Error();
  return bytes;
}
// The inputs the verifier reads (candidate.json, artifact-N, instructions.txt)
// as the wrapper verified them; the directory is writable by the same user, so
// they are checked again before the prompt and after the run.
function inputDigests() {
  const value = JSON.parse(process.env.HARNESS_REWRITE_VERIFIED_INPUTS ?? "null");
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
  for (const [name, digest] of Object.entries(value)) {
    if (!/^[^/\\]+$/.test(name) || name === "." || name === ".." ||
        !/^[0-9a-f]{64}$/.test(digest)) throw new Error();
  }
  return value;
}
async function intact(digests) {
  try {
    for (const [name, digest] of Object.entries(digests)) {
      const path = join(root, name);
      if (await realpath(path) !== path || hash(await readFile(path)) !== digest) return false;
    }
    return true;
  } catch { return false; }
}
async function fixed(name, value) {
  const handle = await open(join(target, name), "wx", 0o600);
  try { await handle.writeFile(JSON.stringify(value)); await handle.sync(); }
  finally { await handle.close(); }
}
let session;
let invoked = false;
let reason = "sdk_configuration_unavailable";
let inputs = null;
let changed = false;
try {
  const configBytes = await verified(join(target, "launch-config.json"), "HARNESS_REWRITE_CONFIG_SHA256");
  const originalBytes = attempt
    ? await verified(join(root, "launch-config.json"), "HARNESS_REWRITE_MANIFEST") : configBytes;
  // A probe hands no instructions digest: it stops before any prompt.
  const instructions = process.env.HARNESS_REWRITE_INSTRUCTIONS_SHA256 === undefined ? null
    : await verified(join(root, "instructions.txt"), "HARNESS_REWRITE_INSTRUCTIONS_SHA256");
  if (instructions !== null) {
    inputs = inputDigests();
    reason = "verifier_inputs_differ";
    if (!await intact(inputs)) throw new Error();
    reason = "sdk_configuration_unavailable";
  }
  const config = JSON.parse(configBytes);
  // The wrapper executes this runner from the admitted bytes, never a path in
  // the writable directory, so it does not inspect its own file.
  if (await realpath(root) !== root || await realpath(target) !== target ||
      config.effect_id !== process.env.HARNESS_REWRITE_DISPATCH ||
      config.runner !== "pi-sdk/v1") throw new Error();
  const selected = config.selection;
  if (!selected.tools.includes("bash")) throw new Error();
  const sdk = await import(pathToFileURL(config.sdk_entry).href);
  reason = "runtime_transport_unavailable";
  const transport = await import(pathToFileURL(config.http_entry).href);
  const settingsPath = join(config.agent_dir, "settings.json");
  let settingsBytes;
  let networkSettings = {};
  try {
    if (await realpath(settingsPath) !== settingsPath) throw new Error();
    const handle = await open(settingsPath, "r");
    try {
      const info = await handle.stat();
      if (!info.isFile() || info.size > 1048576) throw new Error();
      settingsBytes = await handle.readFile();
    } finally { await handle.close(); }
    const stored = JSON.parse(settingsBytes.toString("utf8").replace(/^\uFEFF/, ""));
    if (!stored || typeof stored !== "object" || Array.isArray(stored)) throw new Error();
    networkSettings = { httpProxy: stored.httpProxy, httpIdleTimeoutMs: stored.httpIdleTimeoutMs };
  } catch (error) { if (error?.code !== "ENOENT") throw error; }
  if (networkSettings.httpProxy !== undefined && typeof networkSettings.httpProxy !== "string") throw new Error();
  const timeout = transport.parseHttpIdleTimeoutMs(networkSettings.httpIdleTimeoutMs);
  if (networkSettings.httpIdleTimeoutMs !== undefined && timeout === undefined) throw new Error();
  const envProxy = ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"].some(key => Boolean(process.env[key]));
  // Same installed Pi networking implementation and precedence as its CLI.
  // Only this child process receives fallback environment values; no file is changed.
  transport.applyHttpProxySettings(networkSettings.httpProxy);
  transport.configureHttpDispatcher(timeout);
  await fixed("transport.json", {
    schema: "harness.native-transport/v1", implementation: "pi-http-dispatcher/v1",
    module_sha256: hash(await readFile(config.http_entry)),
    config_sha256: hash(configBytes),
    settings_sha256: settingsBytes ? hash(settingsBytes) : null,
    proxy_from_operator_settings: Boolean(networkSettings.httpProxy?.trim()),
    proxy_environment_already_present: envProxy,
    initialized: true
  });
  const settingsManager = sdk.SettingsManager.inMemory({
    compaction: { enabled: true }, retry: { enabled: true, maxRetries: 2 },
    cacheWarming: "off"
  });
  const resourceLoader = new sdk.DefaultResourceLoader({
    cwd: root, agentDir: config.agent_dir, settingsManager,
    noExtensions: true, noSkills: true, noPromptTemplates: true,
    noContextFiles: true, noThemes: true
  });
  await resourceLoader.reload();
  const modelRuntime = await sdk.ModelRuntime.create({
    authPath: join(config.agent_dir, "auth.json"),
    modelsPath: join(config.agent_dir, "models.json"),
    allowModelNetwork: false, refreshOnCreate: false
  });
  reason = "model_catalog_invalid";
  // Restore the selected provider's existing local catalog in this same runtime.
  // Network catalog refresh and editing the operator configuration are not needed.
  const catalog = await modelRuntime.refresh({
    allowNetwork: false, providers: [selected.provider]
  });
  if (catalog.aborted || catalog.errors.size || modelRuntime.getError()) throw new Error();
  reason = "exact_model_unavailable";
  const model = modelRuntime.getModel(selected.provider, selected.model);
  if (!model || model.provider !== selected.provider || model.id !== selected.model) throw new Error();
  const resuming = attempt && config.session_file;
  const sessionManager = resuming
    ? sdk.SessionManager.open(config.session_file, join(root, "session"), root)
    : sdk.SessionManager.create(root, join(root, "session"), { id: config.native_session_id });
  if (resuming && (sessionManager.getSessionId() !== config.native_session_id ||
      sessionManager.getSessionFile() !== config.session_file)) throw new Error();
  ({ session } = await sdk.createAgentSession({
    cwd: root, agentDir: config.agent_dir, modelRuntime, model,
    thinkingLevel: selected.thinking, tools: selected.tools,
    resourceLoader, settingsManager, sessionManager
  }));
  reason = "constructed_session_selection_differs";
  if (session.model?.provider !== selected.provider ||
      session.model?.id !== selected.model ||
      session.thinkingLevel !== selected.thinking ||
      JSON.stringify([...session.getActiveToolNames()].sort()) !==
        JSON.stringify([...selected.tools].sort())) throw new Error();
  const proof = {
    selection: selected, runner_sha256: config.runner_sha256,
    config_sha256: hash(configBytes)
  };
  if (!resuming) {
    // Session identity is bound to the unchanged original assignment. A first
    // launch recovered before spawn also records its actual adapter separately.
    const original = JSON.parse(originalBytes);
    sessionManager.appendCustomEntry("harness.verification-compute/v1", {
      selection: original.selection, runner_sha256: original.runner_sha256,
      config_sha256: hash(originalBytes)
    });
  }
  if (attempt) sessionManager.appendCustomEntry("harness.verification-continuation/v1", { ...proof, attempt });
  await fixed("selection.json", { schema: "harness.compute-selection/v1", ...proof });
  // Distinct admission: never impersonate the ordinary Pi CLI process title.
  process.title = "harness-pi-v1";
  let modelFailure = false;
  session.subscribe(event => {
    const message = event.message;
    if (event.type === "message_end" && message?.role === "assistant" &&
        ["error", "aborted"].includes(message.stopReason)) modelFailure = true;
    process.stdout.write(JSON.stringify(event) + "\n");
  });
  if (instructions === null) throw new Error();
  reason = "verifier_inputs_differ";
  // Same-user changes during the run are detected below, not prevented.
  if (!await intact(inputs)) throw new Error();
  const prompt = (attempt ? "Resume this SAME fixed assignment and Session after interruption. Inspect the original candidate and saved results first. Preserve the ACK and completed checks; submit only the outstanding verdict. This continuation is not human acceptance.\n" : "") +
    instructions.toString("utf8");
  reason = "native_model_interrupted";
  invoked = true;
  await session.prompt(prompt);
  if (!await intact(inputs)) { changed = true; throw new Error(); }
  if (modelFailure) { reason = "native_model_error"; throw new Error(); }
  await fixed("runner-result.json", { phase: "prompt_completed", model_invoked: true });
} catch {
  if (invoked && !changed && !await intact(inputs)) changed = true;
  // Fixed classifications cannot accidentally publish SDK credential errors.
  // Inputs that changed during the run void its verdict: never a clean result.
  await fixed("runner-result.json", changed
    ? { phase: "inputs_changed", reason: "verifier_inputs_changed_during_run", model_invoked: true }
    : { phase: invoked ? "model_interrupted" : "pre_model_failure", reason, model_invoked: invoked });
  process.exitCode = 2;
} finally { session?.dispose(); }
