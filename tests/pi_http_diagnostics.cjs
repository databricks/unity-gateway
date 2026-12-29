// Observe Node's native HTTP lifecycle without recording request content or destinations.
try {
  const channel = require('node:diagnostics_channel');
  const fs = require('node:fs');
  const path = require('node:path');
  const caseId = /^[0-9a-f]{24}$/.test(process.env.UG_PI_HTTP_CASE_ID || '')
    ? process.env.UG_PI_HTTP_CASE_ID : null;
  const filename = path.join(process.env.UG_PI_HTTP_DIAGNOSTICS_DIR,
    `pi-launch-diagnostics-http-${caseId || 'unavailable'}-${process.pid}.jsonl`);
  if (process.env.UG_PI_HTTP_NODE_OPTIONS_WAS_SET === '1') {
    process.env.NODE_OPTIONS = process.env.UG_PI_HTTP_ORIGINAL_NODE_OPTIONS;
  } else {
    delete process.env.NODE_OPTIONS;
  }
  delete process.env.UG_PI_HTTP_ORIGINAL_NODE_OPTIONS;
  delete process.env.UG_PI_HTTP_NODE_OPTIONS_WAS_SET;
  delete process.env.UG_PI_HTTP_DIAGNOSTICS_DIR;
  delete process.env.UG_PI_HTTP_CASE_ID;
  const requests = new WeakMap();
  const rows = [];
  const temporary = filename + '.tmp';
  let nextId = 0;
  let writing = false;
  let dirty = false;
  function finish() {
    writing = false;
    if (dirty) { dirty = false; flush(); }
  }
  function renameSnapshot(attempt) {
    try {
      fs.rename(temporary, filename, (error) => {
        if (error && ['EPERM', 'EBUSY', 'EACCES'].includes(error.code) && attempt < 20) {
          setTimeout(() => renameSnapshot(attempt + 1), 25).unref();
          return;
        }
        finish();
      });
    } catch (_) { finish(); }
  }
  function flush() {
    if (writing) { dirty = true; return; }
    writing = true;
    try {
      fs.writeFile(temporary, rows.join('\n') + '\n', (error) => {
        if (error) { finish(); return; }
        renameSnapshot(0);
      });
    } catch (_) { writing = false; }
  }
  function record(event, request, status) {
    try {
      const info = request ? requests.get(request) : null;
      const row = {event, at: new Date().toISOString(), case_id: caseId, pid: process.pid,
        node_version: process.versions.node, local_request_id: info?.id ?? null,
        request_kind: info?.kind ?? null};
      if (Number.isInteger(status) && status >= 100 && status <= 599) row.status = status;
      rows.push(JSON.stringify(row));
      if (rows.length > 128) rows.shift();
      flush();
    } catch (_) { /* Instrumentation must not break the agent. */ }
  }
  function observe(name, callback) {
    channel.subscribe(name, (message) => {
      try { callback(message); } catch (_) { /* Ignore malformed events. */ }
    });
  }
  observe('undici:request:create', ({request}) => {
    const kind = typeof request.path === 'string' &&
      /:(?:streamGenerateContent|generateContent)(?:\?|$)/.test(request.path)
      ? 'gemini_generate' : 'other';
    requests.set(request, {id: ++nextId, kind});
    record('request_created', request);
  });
  observe('undici:request:bodySent', ({request}) => record('request_body_sent', request));
  observe('undici:request:headers', ({request, response}) =>
    record('response_headers', request, response?.statusCode));
  observe('undici:request:trailers', ({request}) => record('response_complete', request));
  observe('undici:request:error', ({request}) => record('request_error', request));
  record('observer_ready');
} catch (_) { /* Instrumentation must not break the agent. */ }
