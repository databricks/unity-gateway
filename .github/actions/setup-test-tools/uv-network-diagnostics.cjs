// setup-uv reports only "fetch failed"; preserve the transport code without request contents.
const diagnostics = require('node:diagnostics_channel');
const requests = new WeakMap();
const codes = new Set([
  'ENOTFOUND', 'EAI_AGAIN', 'ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT',
  'ENETUNREACH', 'EHOSTUNREACH', 'EPROTO', 'UND_ERR_ABORTED',
  'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_HEADERS_TIMEOUT',
  'UND_ERR_BODY_TIMEOUT', 'UND_ERR_SOCKET', 'UND_ERR_RES_CONTENT_LENGTH_MISMATCH',
  'CERT_HAS_EXPIRED', 'ERR_TLS_CERT_ALTNAME_INVALID',
  'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'UNABLE_TO_GET_ISSUER_CERT_LOCALLY',
  'DEPTH_ZERO_SELF_SIGNED_CERT', 'SELF_SIGNED_CERT_IN_CHAIN',
]);
let count = 0;
for (const [channel, event] of [
  ['create', 'request_start'], ['headers', 'response_headers'],
  ['trailers', 'response_complete'], ['error', 'request_error'],
]) {
  diagnostics.channel(`undici:request:${channel}`).subscribe(({ request, response, error }) => {
    try {
      if (request.path !== '/astral-sh/versions/main/v1/uv.ndjson') return;
      if (!requests.has(request)) {
        if (count >= 20) return;
        requests.set(request, { id: ++count, started: performance.now() });
      }
      const { id, started } = requests.get(request);
      const code = error?.code ?? error?.cause?.code;
      console.error('[uv-manifest]', JSON.stringify({
        event, request: id, at: new Date().toISOString(), node: process.version,
        elapsed_ms: Math.round(performance.now() - started),
        status: response?.statusCode ?? null,
        error_code: codes.has(code) ? code : null,
      }));
    } catch {
      // Optional diagnostics must not replace setup-uv's result.
    }
  });
}
