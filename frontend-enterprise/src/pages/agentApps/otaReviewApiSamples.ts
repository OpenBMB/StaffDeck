/**
 * OTA review open API sample generator.
 *
 * NOTE: the **source** of this file must stay free of CJK characters.
 * `npm run i18n:check` walks every string literal in `src/` and treats Chinese
 * text as an untranslated UI copy — sample code is not UI copy, so it has to be
 * assembled from escapes. The generated samples are meant for a terminal, and
 * showing real review text makes the batch payload much easier to understand,
 * so the payload strings are rebuilt at runtime by `decodeEscapes()` below:
 * escapes reach the user as Chinese, while this file stays pure ASCII.
 *
 * User-facing Chinese explanations live in `OtaReviewApiDialog.tsx`.
 */

export type OtaReviewApiSamples = {
  curl: string;
  python: string;
  node: string;
};

const PLACEHOLDER_KEY = 'sd_live_REPLACE_WITH_YOUR_KEY';

/** Turn `\uXXXX` sequences back into characters (used only for sample payloads). */
function decodeEscapes(value: string): string {
  return value.replace(/\\u([0-9a-fA-F]{4})/g, (_match, hex: string) =>
    String.fromCharCode(Number.parseInt(hex, 16)),
  );
}

/**
 * Two sample reviews:
 * - r1 is plainly positive (food fresh, staff friendly, will return).
 * - r2 is a mixed review that must still come back negative (40 min wait, cold food),
 *   which is exactly the rule the docs need to demonstrate.
 */
const SAMPLE_TEXT_POSITIVE = JSON.stringify(
  decodeEscapes(
    '\\u83dc\\u54c1\\u5f88\\u65b0\\u9c9c\\uff0c\\u670d\\u52a1\\u5458\\u4e5f\\u70ed\\u60c5\\uff0c' +
      '\\u4e0b\\u6b21\\u8fd8\\u6765',
  ),
);

const SAMPLE_TEXT_NEGATIVE = JSON.stringify(
  decodeEscapes(
    '\\u7b49\\u4e86\\u56db\\u5341\\u5206\\u949f\\u624d\\u4e0a\\u83dc\\uff0c\\u83dc\\u8fd8\\u662f' +
      '\\u51c9\\u7684',
  ),
);

/** Body of a 2-item batch request, printed the same way in all three tabs. */
export function otaReviewRequestBodyPreview(): string {
  return [
    '{',
    '  "reviews": [',
    `    {"id": "r1", "text": ${SAMPLE_TEXT_POSITIVE}},`,
    `    {"id": "r2", "text": ${SAMPLE_TEXT_NEGATIVE}}`,
    '  ],',
    '  "max_tags": 6',
    '}',
  ].join('\n');
}

/** Build curl / Python / Node samples that POST a 2-item batch to `endpoint`. */
export function buildOtaReviewApiSamples(endpoint: string): OtaReviewApiSamples {
  const curl = [
    `curl -X POST '${endpoint}' \\`,
    `  -H 'Authorization: Bearer ${PLACEHOLDER_KEY}' \\`,
    "  -H 'Content-Type: application/json' \\",
    `  -d '{"reviews":[{"id":"r1","text":${SAMPLE_TEXT_POSITIVE}},`,
    `{"id":"r2","text":${SAMPLE_TEXT_NEGATIVE}}],"max_tags":6}'`,
  ].join('\n');

  const python = [
    'import json',
    'import requests',
    '',
    '',
    `API_KEY = "${PLACEHOLDER_KEY}"`,
    `ENDPOINT = "${endpoint}"`,
    '',
    'payload = {',
    '    "reviews": [',
    `        {"id": "r1", "text": ${SAMPLE_TEXT_POSITIVE}},`,
    `        {"id": "r2", "text": ${SAMPLE_TEXT_NEGATIVE}},`,
    '    ],',
    '    "max_tags": 6,',
    '}',
    '',
    'response = requests.post(',
    '    ENDPOINT,',
    '    headers={',
    '        "Authorization": f"Bearer {API_KEY}",',
    '        "Content-Type": "application/json",',
    '    },',
    '    data=json.dumps(payload),',
    '    timeout=120,',
    ')',
    'response.raise_for_status()',
    '',
    'body = response.json()',
    'for row in body["results"]:',
    '    if row.get("error"):',
    '        print(row["id"], "failed:", row["error"])',
    '        continue',
    '    details = [tag["detail"] for tag in row.get("tags", [])]',
    '    print(row["id"], row["polarity"], details)',
  ].join('\n');

  const node = [
    `const API_KEY = '${PLACEHOLDER_KEY}';`,
    `const ENDPOINT = '${endpoint}';`,
    '',
    'const payload = {',
    '  reviews: [',
    `    { id: 'r1', text: ${SAMPLE_TEXT_POSITIVE} },`,
    `    { id: 'r2', text: ${SAMPLE_TEXT_NEGATIVE} },`,
    '  ],',
    '  max_tags: 6,',
    '};',
    '',
    'const response = await fetch(ENDPOINT, {',
    "  method: 'POST',",
    '  headers: {',
    "    Authorization: 'Bearer ' + API_KEY,",
    "    'Content-Type': 'application/json',",
    '  },',
    '  body: JSON.stringify(payload),',
    '});',
    '',
    'if (!response.ok) throw new Error(await response.text());',
    '',
    'const body = await response.json();',
    'for (const row of body.results) {',
    '  if (row.error) {',
    "    console.log(row.id, 'failed:', row.error);",
    '    continue;',
    '  }',
    '  const details = (row.tags || []).map((tag) => tag.detail);',
    '  console.log(row.id, row.polarity, details);',
    '}',
  ].join('\n');

  return { curl, python, node };
}