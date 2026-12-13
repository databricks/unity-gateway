export const RECIPE_FIELD = 'smart_router_recipe_name';
// Root request field carrying the session's configured default model, which a ug launch
// sends when one resolves; `UG_CLAUDE_SEND_DEFAULT_MODEL=0` opts a launch out.
export const DEFAULT_MODEL_FIELD = 'default_model';
export const DISABLED_RECIPE = 'DISABLED';
// Matches `routing.ROUTER_NAME` in Python: the recipe when a launch carried none of its own.
export const DEFAULT_RECIPE = 'stable';
export const CLI_MODULE = 'ucode.cli';
export const CLI_AGENT = 'claude';
export const ENABLE_ROUTING_FLAG = '--enable-smart-routing';
export const DISABLE_ROUTING_FLAG = '--disable-smart-routing';
// Omnigent matches the "Smart Router is on" and "Smart Router is off" replies exactly; update Omnigent if either changes.
export const SMART_ROUTER_ON_REPLY = 'Smart Router is on';
export const SMART_ROUTER_OFF_REPLY = 'Smart Router is off';
// Omnigent matches this warning exactly; update Omnigent if it changes.
export const UNSUPPORTED_MODEL_LIST_WARNING = "⚠ smart routing unsupported";
export const VALIDATION_FAILED_WARNING = "⚠ Smart Router couldn't validate this session's model list";
// Matches `route_validation.TIMED_OUT_FAILURE_REASON` in Python.
export const VALIDATION_TIMED_OUT_REASON = "Smart Router didn't respond in time";
export const LOGS_DETAILS_HINT = '(/smart-router logs for details)';
export const UNSUPPORTED_ROUTER_STATE = `ERROR ${LOGS_DETAILS_HINT}`;
export const OMNI_LAUNCH_MODE = 'omni';
export const SMART_ROUTING_KEY = 'ENABLE_SMART_ROUTING_V2';
export const SUBAGENT_ONLY_KEY = 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY';
export const TRUE_ENV_VALUES: readonly string[] = ['1', 'true', 'yes', 'on'];
export const FALSE_ENV_VALUES: readonly string[] = ['0', 'false', 'no', 'off'];

export function envBool(value: string | undefined): boolean {
  return TRUE_ENV_VALUES.includes((value ?? '').trim().toLowerCase());
}

// The default-model report is on by default, so only an explicit false value turns it off;
// unset and any other value leave it on.
export function envDisabled(value: string | undefined): boolean {
  return FALSE_ENV_VALUES.includes((value ?? '').trim().toLowerCase());
}

export const MODEL_SET_PREFIX = '<local-command-stdout>Set model to ';
export const MODEL_KEPT_PREFIX = '<local-command-stdout>Kept model';
