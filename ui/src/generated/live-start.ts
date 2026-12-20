/* Generated from contracts/generated/live_start.schema.json. Do not edit by hand. */
export type Actorroutes = boolean;
/**
 * @minItems 1
 */
export type Agentids = [string, ...string[]];
export type Agentmodels = {
  [k: string]: LiveAgentModelChoice;
} | null;
/**
 * Optional per-alias model choice for a new research run.
 */
export type LiveAgentModelChoice = LiveAgentModelChoice1;
export type Credentialprofile = ("primary" | "backup") | null;
export type Maxcompletiontokens = number | null;
export type Model = "openai/gpt-oss-120b" | "qwen/qwen3.8-27b" | "gemini-3.5-flash-lite";
/**
 * Opt this actor into the pinned OpenRouter GPT-OSS route.
 */
export type Provider = "openrouter" | null;
export type Reasoningeffort = ("none" | "minimal" | "low" | "medium" | "high") | null;
/**
 * Optional starting task objectives keyed by selected agent ID. The question is the shared mission objective.
 */
export type Agentobjectives = {
  [k: string]: string;
} | null;
/**
 * Explicitly permit auxiliary Groq Qwen figure-reading calls using this run's selected credential profile.
 */
export type Allowvision = boolean;
export type Credentialprofile1 = ("primary" | "backup") | null;
export type Evidencetext = string;
export type Question = string;
export type Requestid = string;
export type Requiredagentids = string[];
export type Scope = string;

export interface LiveStartRequest {
  actorRoutes?: Actorroutes;
  agentIds: Agentids;
  agentModels?: Agentmodels;
  agentObjectives?: Agentobjectives;
  allowVision?: Allowvision;
  credentialProfile?: Credentialprofile1;
  evidenceText?: Evidencetext;
  question: Question;
  requestId: Requestid;
  requiredAgentIds?: Requiredagentids;
  scope?: Scope;
}
export interface LiveAgentModelChoice1 {
  credentialProfile?: Credentialprofile;
  maxCompletionTokens?: Maxcompletiontokens;
  model: Model;
  provider?: Provider;
  reasoningEffort?: Reasoningeffort;
}
