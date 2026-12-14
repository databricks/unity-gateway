import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import * as vscode from "vscode";
import { version } from "../package.json";
import { Tokens } from "./auth";
import {
  anthropicMessagesReplies,
  anthropicMessagesRequest,
  chatCompletionsReplies,
  chatCompletionsRequest,
  estimateTokens,
  responsesReplies,
  responsesRequest,
  type Reply,
} from "./formats";
import { streamEvents } from "./gateway";
import { listen, type OtelSetting, otelEndpoint, otelSettings, startReceiver } from "./otel";
import { DEFAULT_MODEL_SETTING, syncSettings } from "./settings";

// ug writes the wire name of the model it configured (WIRE_* in src/ucode/agents/copilot.py).
const APIS = ["anthropic", "completions", "responses"] as const;

export interface ModelSetting {
  readonly id: string;
  readonly name?: string;
  readonly family?: string;
  readonly api: (typeof APIS)[number];
  readonly maxInputTokens?: number;
  readonly maxOutputTokens?: number;
  /** The reasoning efforts the model accepts, lowest first. */
  readonly reasoningEfforts?: readonly string[];
}

export interface Settings {
  readonly workspace: string;
  readonly models: readonly ModelSetting[];
  readonly authCommand: string;
  /** The Model Provider Service the models belong to, or "" for the workspace's own models. */
  readonly provider: string;
  /** Headers for every gateway request: the workspace admin's, and the selected workspace on a host that serves several. */
  readonly headers?: Readonly<Record<string, string>>;
  /** Where Copilot's agents export traces when the workspace traces Copilot. */
  readonly otel?: OtelSetting;
  /** The workspace's default model, one of `models`, for new chat conversations. */
  readonly defaultModel?: string;
}

/** Routes a request to a Model Provider Service; its models aren't served without it. */
export const PROVIDER_HEADER = "Databricks-Model-Provider-Service";

const tokenLimits = (model: ModelSetting): Partial<ModelSetting> =>
  Object.fromEntries(
    (["maxInputTokens", "maxOutputTokens"] as const).flatMap((key) => {
      const value: unknown = model[key];
      return typeof value === "number" && Number.isInteger(value) && value > 0 ? [[key, value]] : [];
    }),
  );

const reasoningEfforts = (model: ModelSetting): Partial<ModelSetting> => {
  const value: unknown = model.reasoningEfforts;
  const efforts = Array.isArray(value) ? value.filter((effort): effort is string => typeof effort === "string" && effort !== "") : [];
  return efforts.length ? { reasoningEfforts: efforts } : {};
};

const EFFORT_LABELS: Readonly<Record<string, string>> = { xhigh: "Extra High" };

/** The picker's effort step; VS Code shows a `reasoningEffort` enum in the `navigation` group next to the model. */
export const reasoningEffortSchema = (efforts: readonly string[]) => ({
  properties: {
    reasoningEffort: {
      type: "string",
      title: "Thinking Effort",
      enum: [...efforts],
      enumItemLabels: efforts.map((effort) => EFFORT_LABELS[effort] ?? effort.charAt(0).toUpperCase() + effort.slice(1)),
      default: efforts.includes("medium") ? "medium" : efforts[0],
      group: "navigation",
    },
  },
});

/** The effort the user picked for `model`, if it's one the model accepts. */
export const selectedEffort = (model: ModelSetting, options: unknown): string | undefined => {
  const effort = (options as { modelConfiguration?: { reasoningEffort?: unknown } } | undefined)?.modelConfiguration?.reasoningEffort;
  return typeof effort === "string" && model.reasoningEfforts?.includes(effort) ? effort : undefined;
};

const managedHeaders = (value: unknown): Record<string, string> =>
  Object.fromEntries(
    Object.entries(value && typeof value === "object" && !Array.isArray(value) ? value : {}).filter(
      // The extension signs every request itself.
      (entry): entry is [string, string] => typeof entry[1] === "string" && entry[0].trim() !== "" && entry[0].toLowerCase() !== "authorization",
    ),
  );

const otelSetting = (value: unknown): OtelSetting | undefined => {
  const { port, secret } = (value && typeof value === "object" ? value : {}) as Record<string, unknown>;
  return typeof port === "number" && Number.isInteger(port) && port > 0 && port < 65536 && typeof secret === "string" && /^[\w-]+$/.test(secret)
    ? { port, secret }
    : undefined;
};

/** `ug configure` writes this file into the extension it packs, so each install carries its own setup. */
export const CONFIG_FILE = "ug-config.json";

/** Reads the config file's text; a missing or malformed file gives no models. */
export const readConfig = (text: string | undefined): Settings => {
  let config: Record<string, unknown> = {};
  try {
    const parsed: unknown = JSON.parse(text ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      config = parsed as Record<string, unknown>;
    }
  } catch {
    // Treated like a missing file.
  }
  const get = (key: string) => config[key];
  const models = get("models");
  const headers = managedHeaders(get("headers"));
  const otel = otelSetting(get("otel"));
  const defaultModel = get("defaultModel");
  const kept: ModelSetting[] = (Array.isArray(models) ? models : [])
    .filter(
      (model): model is ModelSetting =>
        typeof model?.id === "string" && model.id !== "" && APIS.includes(model.api),
    )
    .map((model) => ({
      id: model.id,
      ...(typeof model.name === "string" && model.name.trim() ? { name: model.name.trim() } : {}),
      ...(typeof model.family === "string" && model.family ? { family: model.family } : {}),
      api: model.api,
      ...tokenLimits(model),
      ...reasoningEfforts(model),
    }));
  return {
    workspace: String(get("workspace") ?? "").replace(/\/+$/, ""),
    models: kept,
    authCommand: String(get("authCommand") ?? ""),
    provider: typeof get("provider") === "string" ? String(get("provider")) : "",
    ...(Object.keys(headers).length > 0 ? { headers } : {}),
    ...(otel ? { otel } : {}),
    ...(typeof defaultModel === "string" && kept.some((model) => model.id === defaultModel) ? { defaultModel } : {}),
  };
};


/** The gateway attributes requests by this User-Agent. */
export const userAgent = (copilotChatVersion: unknown): string =>
  `ucode/${version} githubcopilotchat${typeof copilotChatVersion === "string" ? `/${copilotChatVersion}` : ""}`;

/** The User-Agent and the admin's headers, which win by name, as in `ug copilot`. */
export const requestHeaders = (copilotChatVersion: unknown, managed: Readonly<Record<string, string>> = {}): Record<string, string> => {
  const names = new Set(Object.keys(managed).map((name) => name.toLowerCase()));
  return {
    ...(names.has("user-agent") ? {} : { "User-Agent": userAgent(copilotChatVersion) }),
    ...managed,
  };
};

/** The gateway logs this as the usage table's client session id, as it does for Codex. */
export const SESSION_ID_HEADER = "session-id";

/** Copilot Chat passes its chat session's id to other providers' models as `_conversationId`, a
 * private option. Its subagents share their parent's, so a subagent gets no id of its own. */
export const sessionHeaders = (modelOptions: unknown): Record<string, string> => {
  const id = (modelOptions as { _conversationId?: unknown } | undefined)?._conversationId;
  // A value fetch rejects as a header would fail every request.
  return typeof id === "string" && /^[\x21-\x7e]{1,256}$/.test(id) ? { [SESSION_ID_HEADER]: id } : {};
};

type Model = vscode.LanguageModelChatInformation & Pick<ModelSetting, "api" | "reasoningEfforts">;

export class DatabricksModels implements vscode.LanguageModelChatProvider<Model> {
  private tokens: Tokens | undefined;
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeLanguageModelChatInformation = this.changed.event;

  constructor(
    private readonly settings: () => Settings,
    private readonly log: (line: string) => void,
    private readonly headers: () => Record<string, string> = () => ({}),
  ) {}

  /** Asks VS Code to list the models again. */
  refresh(): void {
    this.changed.fire();
  }

  async provideLanguageModelChatInformation(): Promise<Model[]> {
    const { workspace, models, authCommand } = this.settings();
    if (!workspace || !authCommand || models.length === 0) {
      this.log("No Databricks models: run `ug configure --agents copilot` to set them up.");
      return [];
    }
    return models.map(({ id, name, family, api, maxInputTokens, maxOutputTokens, reasoningEfforts }) => ({
      id,
      api,
      reasoningEfforts,
      name: name ?? id,
      // Copilot Chat tunes its prompts and tools by family, so this is the model's own name.
      family: family ?? id.split(".").pop() ?? id,
      version,
      detail: "Databricks",
      // The gateway reports no limits, so a model ug configure has none for gets Copilot's 128K default.
      maxInputTokens: maxInputTokens ?? 128_000,
      maxOutputTokens: maxOutputTokens ?? 32_000,
      capabilities: { toolCalling: true, imageInput: api !== "completions" || id.includes("claude") },
      ...(reasoningEfforts?.length ? { configurationSchema: reasoningEffortSchema(reasoningEfforts) } : {}),
    }));
  }

  async provideLanguageModelChatResponse(
    model: Model,
    messages: readonly vscode.LanguageModelChatRequestMessage[],
    options: vscode.ProvideLanguageModelChatResponseOptions,
    progress: vscode.Progress<vscode.LanguageModelResponsePart>,
    token: vscode.CancellationToken,
  ): Promise<void> {
    const { workspace, authCommand, provider } = this.settings();
    this.tokens ??= new Tokens(authCommand, (expiresAt) => this.log(`Fetched a Databricks token (expires ${new Date(expiresAt).toISOString()})`));
    const turn = {
      model: model.id,
      messages,
      tools: options.tools ?? [],
      toolRequired: options.toolMode === vscode.LanguageModelChatToolMode.Required,
      effort: selectedEffort(model, options),
    };
    const abort = new AbortController();
    const cancelled = token.onCancellationRequested(() => abort.abort());
    const headers = {
      ...sessionHeaders(options.modelOptions),
      ...this.headers(),
      ...(provider ? { [PROVIDER_HEADER]: provider } : {}),
    };
    const tokens = this.tokens;
    const stream = (path: string, body: object, extra: Record<string, string> = {}) =>
      streamEvents(workspace, path, body, tokens, { ...headers, ...extra }, abort.signal);
    // The gateway serves a Model Provider Service's OpenAI models only on its OpenAI route.
    const openai = provider ? "/ai-gateway/openai/v1" : "/ai-gateway/mlflow/v1";
    const apis: Record<ModelSetting["api"], () => AsyncIterable<Reply>> = {
      anthropic: () =>
        anthropicMessagesReplies(
          stream("/ai-gateway/anthropic/v1/messages", anthropicMessagesRequest(turn, model.maxOutputTokens), {
            "anthropic-version": "2023-06-01",
          }),
        ),
      responses: () => responsesReplies(stream(`${openai}/responses`, responsesRequest(turn))),
      completions: () => chatCompletionsReplies(stream(`${openai}/chat/completions`, chatCompletionsRequest(turn))),
    };
    try {
      for await (const reply of apis[model.api]()) {
        progress.report(reply);
      }
    } catch (error) {
      if (!token.isCancellationRequested) {
        this.log(`${model.id} failed: ${error instanceof Error ? error.message : String(error)}`);
        throw error;
      }
    } finally {
      cancelled.dispose();
    }
  }

  async provideTokenCount(_model: Model, input: string | vscode.LanguageModelChatRequestMessage): Promise<number> {
    return estimateTokens(input);
  }
}

const readConfigFile = (path: string): string | undefined => {
  try {
    return readFileSync(path, "utf8");
  } catch {
    return undefined;
  }
};

const COPILOT_CHAT = "GitHub.copilot-chat";
const TURN_ON_COMMAND = "workbench.action.chat.manage";
const TURN_ON = "Turn On Copilot Chat";
export const NOTICE_SHOWN_KEY = "copilotChatOffNoticeShown";

/** Runs `ready` now if Copilot Chat is on, or else once it's turned on, asking the user once per profile to turn it
 * on. VS Code turns Copilot Chat off in a profile that never finished its chat setup, and a prompt sent to a
 * Databricks model then asks the user to sign in to GitHub. */
export function whenCopilotChatIsOn(context: vscode.ExtensionContext, ready: (late: boolean) => void, log: (line: string) => void): void {
  // In a remote window Copilot Chat runs on the remote side, out of this extension's sight.
  if (vscode.env.remoteName || vscode.extensions.getExtension(COPILOT_CHAT)) {
    ready(false);
    return;
  }
  log("Copilot Chat is turned off in this VS Code profile, so the Databricks models aren't listed yet.");
  const listener = vscode.extensions.onDidChange(() => {
    const chat = vscode.extensions.getExtension(COPILOT_CHAT);
    if (!chat) {
      return;
    }
    listener.dispose();
    Promise.resolve(chat.activate())
      .catch((error: unknown) => log(`Copilot Chat didn't start: ${String(error)}`))
      .finally(() => ready(true));
  });
  context.subscriptions.push(listener);
  if (vscode.workspace.getConfiguration("chat").get("disableAIFeatures") === true || context.globalState.get(NOTICE_SHOWN_KEY)) {
    return;
  }
  void offerToTurnOn(context).catch((error: unknown) => log(`Couldn't turn on Copilot Chat: ${String(error)}`));
}

const VENDOR = "databricks-unity-gateway";
const OPEN_CHAT_COMMAND = "workbench.action.chat.open";
export const SWITCHED_KEY = "modelSwitchedForConfig";

/** Opens the chat on the configured default model, else the first model, once per `configKey`. VS Code applies the
 * default model setting only to an empty chat whose model the user didn't pick, VS Code didn't restore and Copilot
 * didn't set, so a chat left on a Copilot model would otherwise stay there. A developer's own default model wins. */
export async function switchToDefaultModel(
  context: vscode.ExtensionContext,
  settings: Settings,
  configKey: string,
  log: (line: string) => void,
): Promise<void> {
  const model = settings.models.find(({ id }) => id === settings.defaultModel) ?? settings.models[0];
  if (!model || context.globalState.get(SWITCHED_KEY) === configKey) {
    return;
  }
  const own = vscode.workspace.getConfiguration("chat").get("defaultModel");
  if (typeof own === "string" && own && own !== model.id) {
    return;
  }
  const [chat] = await vscode.lm.selectChatModels({ vendor: VENDOR, id: model.id });
  if (!chat) {
    return;
  }
  await context.globalState.update(SWITCHED_KEY, configKey);
  try {
    // VS Code's own command, not API: its model selector also reaches models outside the extension API.
    await vscode.commands.executeCommand(OPEN_CHAT_COMMAND, { modelSelector: { vendor: chat.vendor, id: chat.id } });
  } catch (error) {
    log(`Couldn't switch the chat to ${model.id}: ${String(error)}`);
    return;
  }
  if (vscode.workspace.getConfiguration("chat").get("defaultToCopilotHarness") === true) {
    switchToAgentHostCopy(context, model.id, log);
  }
}

export const AGENT_HOST_WAIT_MS = 60_000;

/** A Copilot session (VS Code's agent host) drops our own model id when a prompt is sent and asks for a GitHub
 * sign-in instead; it runs only its copy of the model, which it lists some seconds after ours and which the
 * extension API doesn't show. */
export function switchToAgentHostCopy(
  context: vscode.ExtensionContext,
  id: string,
  log: (line: string) => void,
  waitMs = AGENT_HOST_WAIT_MS,
): void {
  const selector = { modelSelector: { id: `${VENDOR}/${id}` } };
  let done = false;
  let trying = false;
  let again = false;
  const finish = () => {
    done = true;
    listener.dispose();
    clearTimeout(timer);
  };
  // One attempt at a time; a change during one gets one more try if it fails.
  const attempt = async (): Promise<void> => {
    if (done) {
      return;
    }
    if (trying) {
      again = true;
      return;
    }
    trying = true;
    try {
      await vscode.commands.executeCommand(OPEN_CHAT_COMMAND, selector);
      finish();
    } catch {
      // Not listed yet; the next model change tries again.
    } finally {
      trying = false;
    }
    if (again && !done) {
      again = false;
      await attempt();
    }
  };
  // Tries only when the models change: each attempt also reveals the chat view.
  const listener = vscode.lm.onDidChangeChatModels(() => void attempt());
  const timer = setTimeout(() => {
    if (!done) {
      log(`The Copilot session never listed ${id}; pick it in the chat's model picker.`);
    }
    finish();
  }, waitMs);
  context.subscriptions.push({ dispose: finish });
  void attempt();
}

const offerToTurnOn = async (context: vscode.ExtensionContext): Promise<void> => {
  const choice = await vscode.window.showInformationMessage("Databricks models need Copilot Chat, which is turned off.", TURN_ON);
  // Only once the user answered: a window closed first asks again next time.
  await context.globalState.update(NOTICE_SHOWN_KEY, true);
  if (choice !== TURN_ON) {
    return;
  }
  try {
    await vscode.commands.executeCommand(TURN_ON_COMMAND);
  } catch {
    // The command is VS Code's own, not API, so it may be gone in a later version.
    await vscode.window.showInformationMessage("To turn on Copilot Chat, click + in the chat's model picker.");
  }
};

export function activate(context: vscode.ExtensionContext): void {
  const output = vscode.window.createOutputChannel("Unity Gateway", { log: true });
  // Read once: ug changes the file only by reinstalling the extension, which takes a restart to load.
  const configText = readConfigFile(join(context.extensionPath, CONFIG_FILE));
  const settings = readConfig(configText);
  const configKey = createHash("sha256").update(configText ?? "").digest("hex");
  const headers = () => requestHeaders(vscode.extensions.getExtension(COPILOT_CHAT)?.packageJSON?.version, settings.headers);
  const provider = new DatabricksModels(() => settings, (line) => output.info(line), headers);
  context.subscriptions.push(output, vscode.lm.registerLanguageModelChatProvider(VENDOR, provider));
  const warn = (line: string) => output.warn(line);
  if (settings.otel && settings.workspace && settings.authCommand) {
    const receiver = startReceiver(settings.otel, settings.workspace, new Tokens(settings.authCommand), headers, warn);
    listen(receiver, settings.otel.port, warn);
    context.subscriptions.push({ dispose: () => receiver.close() });
  }
  // This also removes what an earlier configure had the extension write and this one doesn't.
  const wanted = {
    ...(settings.otel ? otelSettings(otelEndpoint(settings.otel)) : {}),
    ...(settings.defaultModel ? { [DEFAULT_MODEL_SETTING]: settings.defaultModel } : {}),
  };
  const sync = () =>
    syncSettings(vscode.workspace.getConfiguration(), context.globalState, wanted, warn, new Set([DEFAULT_MODEL_SETTING])).catch(
      (error: unknown) => warn(`Could not update VS Code's settings: ${String(error)}`),
    );
  const synced = sync();
  // VS Code lists a provider's models only when a chat view asks or the provider reports a change, so a window that
  // was open when ug installed the extension never lists them otherwise.
  whenCopilotChatIsOn(
    context,
    (late) => {
      provider.refresh();
      // Copilot Chat's own settings exist only once it's on.
      void (late ? sync() : synced)
        .then(() => switchToDefaultModel(context, settings, configKey, warn))
        .catch((error: unknown) => warn(`Couldn't switch to a Databricks model: ${String(error)}`));
    },
    warn,
  );
}
