const assert = require('node:assert/strict');
global.window = {};
require('../../static/speech-text.js');
const normalize = window.normalizeSpeechText;

const examples = [
  ['PR #142 is ready.', 'Pull request one hundred forty two is ready.'],
  ['PR#999', 'Pull request nine hundred ninety nine'],
  ['PR 20', 'Pull request twenty'],
  ['Ticket #007 and #42', 'Ticket zero zero seven and number forty two'],
  ['Issue #10042', 'Issue ten thousand forty two'],
  ['BP-1234', 'B P one thousand two hundred thirty four'],
  ['#1234567', 'number one two three four five six seven'],
  ['CI failed on codex/fix-tts.', 'C I failed on codex slash fix T T S.'],
  ['worker_03 finished in 500ms', 'worker three finished in 500 milliseconds'],
  ['MCP server on port 5050', 'M C P server on port five zero five zero'],
  ['localhost:8080', 'localhost port eight zero eight zero'],
  ['127.0.0.1:5050', 'one hundred twenty seven dot zero dot zero dot one port five zero five zero'],
  ['**Run** `pytest` tests/test_api.py.', 'Run pie test tests slash test Ay P I dot pie.'],
  ['src/WorkerConfigModal.js', 'source slash Worker Config Modal dot J S'],
  ['GitHub CI/CD for C++ and C#', 'Git Hub C I slash C D for C plus plus and C sharp'],
  ['2.5s, 1GB, 22MB.', '2.5 seconds, 1 gigabyte, 22 megabytes.'],
  ['v1.02.3', 'version one point zero two point three'],
  ['[PR #5](https://example.org/a?query=42)', 'Pull request five'],
  ['https://u:p@example.org/api?key=private#x.', 'example dot org slash Ay P I.'],
  ['### Status\n- Build #15 failed.\n```sh\nexit 1\n```', 'Status Build fifteen failed. Code block omitted.'],
  ['   ', ''],
  [null, ''],
  ['  Ready?\n\nYes! ', 'Ready? Yes!'],
];
for (const [input, expected] of examples) assert.equal(normalize(input), expected, input);

for (const prose of [
  "We're ready for review. Nice work today!",
  'A well-known issue from 2026-12-22.',
  'I am at home. It is 3:45 p.m.',
  'The total is $12.50 for 3/4 of the order.',
  'The result is 0.25, or 25%.',
]) assert.equal(normalize(prose), prose);
