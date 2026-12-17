// The `project` request tag a `/project` selection writes into `ANTHROPIC_CUSTOM_HEADERS`.
// Only the tag line's `project` key is ug's; every other tag and header line is kept.

export const REQUEST_TAGS_HEADER = 'Databricks-Ai-Gateway-Request-Tags';
const TAGS_LINE = /^databricks-ai-gateway-request-tags\s*:/i;

// The headers with `project` set (or removed for `null`), or undefined when nothing changes
// or the existing tag line is not a JSON object (a caller value ug does not own).
export function withProject(headers: string | undefined, project: string | null): string | undefined {
  const current = headers ?? '';
  const separator = current.includes('\r\n') ? '\r\n' : '\n';
  const lines = current === '' ? [] : current.split(/\r?\n/);
  const index = lines.findIndex((line) => TAGS_LINE.test(line));
  let tags: Record<string, unknown> = {};
  const existing = index >= 0 ? lines[index] : undefined;
  if (existing !== undefined) {
    try {
      const parsed: unknown = JSON.parse(existing.slice(existing.indexOf(':') + 1).trim());
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return undefined;
      tags = parsed as Record<string, unknown>;
    } catch {
      return undefined;
    }
  }
  if (project === null) {
    if (!('project' in tags)) return undefined;
    delete tags.project;
  } else {
    if (tags.project === project) return undefined;
    tags.project = project;
  }
  const line = Object.keys(tags).length ? `${REQUEST_TAGS_HEADER}: ${asciiJson(tags)}` : undefined;
  if (index >= 0) {
    if (line === undefined) lines.splice(index, 1);
    else lines[index] = line;
  } else if (line !== undefined) {
    lines.push(line);
  }
  return lines.join(separator);
}

// Header values must stay ASCII; matches the launcher's `json.dumps` escaping.
function asciiJson(value: unknown): string {
  return JSON.stringify(value).replace(/[\u007f-￿]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);
}

// The published projects ug passed at launch, or null when this is not a ug launch.
export function parseAvailableProjects(raw: string | undefined): string[] | null {
  if (typeof raw !== 'string') return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((name): name is string => typeof name === 'string' && name.trim() !== '');
  } catch {
    return [];
  }
}

export function validProjectName(name: string): boolean {
  return name !== '' && !/[\r\n]/.test(name);
}
