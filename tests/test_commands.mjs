/* Assertions for the command matcher.
   Pulls the real source out of static/index.html so this tests the shipped code,
   not a copy that can drift. Run: node tests/test_commands.mjs */

import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');

function region(startMarker, endMarker) {
  const a = html.indexOf(startMarker);
  const b = html.indexOf(endMarker, a);
  if (a < 0 || b < 0) throw new Error(`could not extract ${startMarker} .. ${endMarker}`);
  return html.slice(a, b);
}

// The word lists, and the matcher itself. Both are pure logic.
const words   = region('const PAUSE_WORDS', 'const S = {');
const matcher = region('const escapeRe', 'async function ask(question)');

// Stubs for everything handleUtterance reaches for at call time.
let fired = [];
const S = { state: 'paused', i: 4 };
const factory = new Function('S', 'log', `
  ${words}
  ${matcher}
  const pauseNarration  = () => log('pause');
  const resumeNarration = () => log('resume');
  const seekTo          = n  => log('seek:' + n);
  const ask             = q  => log('ask:' + q);
  // A UI side-effect, not matcher logic: restores the narration volume after a
  // sound turns out not to have been addressed to us.
  const unduck          = () => {};
  return { handleUtterance, isCommand, PAUSE_WORDS, RESUME_WORDS, REPEAT_WORDS, SKIP_WORDS };
`);
const api = factory(S, ev => fired.push(ev));

function run(state, utterance) {
  S.state = state;
  S.i = 4;
  fired = [];
  api.handleUtterance(utterance);
  return fired;
}

const CASES = [
  // [state, utterance, expected actions]
  ['paused',    'continue',                              ['resume']],
  ['paused',    'okay continue',                         ['resume']],
  ['paused',    'continue please',                       ['resume']],
  ['paused',    'how does this continue past layer six', ['ask:how does this continue past layer six']],
  ['paused',    'why did they stop using recurrence',    ['ask:why did they stop using recurrence']],
  ['narrating', 'pause',                                 ['pause']],
  ['narrating', 'pause what is multi head attention',    ['pause', 'ask:what is multi head attention']],
  // the two smaller fixes
  ['paused',    'next',                                  ['seek:5']],
  ['paused',    'carry on',                              ['resume']],
  // regressions worth pinning
  ['paused',    'repeat',                                ['seek:4']],
  ['paused',    'hold on',                               []],
  ['narrating', 'why did they stop using recurrence',    []],
  ['narrating', 'okay pause what is multi head attention', ['pause', 'ask:what is multi head attention']],

  // Hinglish: exactly what Saaras returns, danda and all (probe_commands_hi.py)
  ['narrating', 'रुको।',                                  ['pause']],
  ['narrating', 'रुकिए।',                                 ['pause']],
  ['paused',    'आगे।',                                   ['resume']],
  ['paused',    'चलो।',                                   ['resume']],
  ['paused',    'जारी रखो।',                              ['resume']],
  ['paused',    'अगला।',                                  ['seek:5']],
  ['paused',    'दोबारा।',                                ['seek:4']],
  ['narrating', 'रुको attention mechanism kya hai',        ['pause', 'ask:attention mechanism kya hai']],
  // romanisation variants -- Saaras returns what it hears, and "ruko" comes back
  // spelled several ways depending on how it was said
  ['narrating', 'roko',                                   ['pause']],
  ['narrating', 'rukho',                                  ['pause']],
  ['paused',    'chaliye',                                ['resume']],
  ['paused',    'aage badho',                             ['resume']],
  ['paused',    'dobara',                                 ['seek:4']],
  ['paused',    'phir se',                                ['seek:4']],
  // and the variants must not swallow a real question that contains one
  ['paused',    'is model ko aage badho karne se kya hota hai',
                ['ask:is model ko aage badho karne se kya hota hai']],
  // a Hindi question that merely contains a command word must still be a question
  ['paused',    'ye model aage kaise kaam karta hai',     ['ask:ye model aage kaise kaam karta hai']],
  ['paused',    'transformer mein attention kya karta hai', ['ask:transformer mein attention kya karta hai']],
];

let failures = 0;
console.log('\n  state      utterance                                    result');
console.log('  ' + '-'.repeat(88));
for (const [state, utterance, expected] of CASES) {
  const got = run(state, utterance);
  const ok = JSON.stringify(got) === JSON.stringify(expected);
  if (!ok) failures++;
  console.log(
    `  ${ok ? 'PASS' : 'FAIL'}  ${state.padEnd(10)} ${('"' + utterance + '"').padEnd(44)} ` +
    `${got.length ? got.join(' + ') : '(nothing)'}`
  );
  if (!ok) console.log(`        expected: ${expected.length ? expected.join(' + ') : '(nothing)'}`);
}
console.log('  ' + '-'.repeat(88));
console.log(`  ${CASES.length - failures}/${CASES.length} passed\n`);
process.exit(failures ? 1 : 0);
