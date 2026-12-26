export const RECIPE_FIELD = 'smart_router_recipe_name';
// Root request field carrying the session's configured default model, which a ug launch
// sends when one resolves.
export const DEFAULT_MODEL_FIELD = 'default_model';
export const DISABLED_RECIPE = 'DISABLED';
// Matches `routing.ROUTER_NAME` in Python: the recipe when a launch carried none of its own.
export const DEFAULT_RECIPE = 'stable';
export const CLI_MODULE = 'ucode.cli';
export const SESSION_ENV_MODULE = 'ucode.smart_routing.session_env';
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
// One entry per conversation that turned OFF, holding when it was last saved or restored. The store has
// no TTL, so session.start drops entries older than this and a native ON removes one at once.
export const SAVED_OFF_KEY_PREFIX = 'smart-router-off:';
export const SAVED_OFF_TTL_MS = 30 * 24 * 60 * 60 * 1000;
// A timestamp this far ahead of the clock is clock skew; anything later is a bad write.
export const SAVED_OFF_CLOCK_SKEW_MS = 24 * 60 * 60 * 1000;
export const SAVED_OFF_READ_WARNING = "Could not read the saved Smart Router choice; keeping this launch's routing setting.";
export const SAVED_OFF_RESTORE_WARNING = "Could not restore the saved Smart Router OFF choice; keeping this launch's routing setting.";
export const SAVED_OFF_SAVE_WARNING = 'Smart Router changed for this session, but could not save the choice for resume.';
export const LOGS_DETAILS_HINT = '(/smart-router logs for details)';
export const UNSUPPORTED_ROUTER_STATE = `ERROR ${LOGS_DETAILS_HINT}`;
export const OMNI_LAUNCH_MODE = 'omni';
export const SMART_ROUTING_KEY = 'ENABLE_SMART_ROUTING_V2';
export const SUBAGENT_ONLY_KEY = 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY';
export const ROUTER_POLICIES_VERSION_KEY = 'ROUTER_POLICIES_VERSION';
export const ROUTING_CONTROL_KEYS: readonly string[] = [
  SMART_ROUTING_KEY,
  SUBAGENT_ONLY_KEY,
  'ENABLE_SMART_ROUTER_ORCHESTRATOR',
  'ENABLE_SMART_ROUTING_SAVINGS',
  'ENABLE_SMART_ROUTER_AUTO_MODE',
  'ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI',
  'ENABLE_SMART_ROUTING_EFFORT',
  'ENABLE_SMART_ROUTER_PROMPT_ROUTE',
  ROUTER_POLICIES_VERSION_KEY,
];
export const TRUE_ENV_VALUES: readonly string[] = ['1', 'true', 'yes', 'on'];

export function envBool(value: string | undefined): boolean {
  return TRUE_ENV_VALUES.includes((value ?? '').trim().toLowerCase());
}

export const MODEL_SET_PREFIX = '<local-command-stdout>Set model to ';
export const MODEL_KEPT_PREFIX = '<local-command-stdout>Kept model';
