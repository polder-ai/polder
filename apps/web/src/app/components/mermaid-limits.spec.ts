/** Which Mermaid sources are small enough to draw (#513). */

import mermaid from 'mermaid';

import { MERMAID_CONFIG } from './mermaid-diagrams.service';
import { isTooLargeDiagram } from './mermaid-limits';

const lines = (n: number, line: (i: number) => string) =>
  Array.from({ length: n }, (_, i) => line(i)).join('\n');
const words = (n: number) => Array(n).fill('word').join(' ');

describe('isTooLargeDiagram', () => {
  it.each([
    ['a block with many spaces', 'block-beta\nspace:100000'],
    ['blocks nested deeply', `block-beta\n${'block\n'.repeat(60)}a\n${'end\n'.repeat(60)}`],
    ['many blocks on one line', `block-beta\n${lines(201, (i) => `a${i}`).replaceAll('\n', ' ')}`],
    ['a very long message', `sequenceDiagram\nA->>B: ${words(2000)}`],
    ['a long label over many lines', `flowchart TD\nA["${lines(300, () => words(9))}"]`],
    [
      'a long note over many lines',
      `stateDiagram-v2\nnote right of a\n${lines(250, () => words(9))}\nend note`,
    ],
    ['a wide mindmap', `mindmap\n  root\n${lines(800, (i) => `    b${i}`)}`],
    ['many nodes with &', `flowchart TD\n${lines(500, (i) => `a${i}`).replaceAll('\n', ' & ')}`],
    ['many classes', `classDiagram\n${lines(200, (i) => `a${i} --> b${i}`)}`],
    ['many entities on one line', `erDiagram\n${lines(900, (i) => `a${i}`).replaceAll('\n', ' ')}`],
    ['many circles', `venn-beta\n${lines(40, (i) => `set a${i}`)}`],
    ['a wordy timeline', `timeline\n${lines(9, (i) => `${i} : ${words(300)}`)}`],
    [
      'long tasks with excluded days',
      `gantt\nexcludes weekends\n${lines(400, (i) => `t${i} : 2001-01-01, 9000d`)}`,
    ],
    ['tasks until a date with excluded days', 'gantt\nexcludes weekends\nt : 2001-01-01, until z'],
    [
      'excluded days on the first line',
      `gantt excludes weekends\n${lines(400, (i) => `t${i} : 2001-01-01, 9000d`)}`,
    ],
    [
      'an end date in another format, far away',
      'gantt\ndateFormat DD-MM-YYYY\nexcludes 25-12-2024\nt : 01-01-1000, 31-12-9999',
    ],
    ['an end date as a number', 'gantt\ndateFormat X\nexcludes 2024-12-25\nt : 0, 253370764800'],
    [
      'an end date that is not a date in YYYY-MM-DD',
      'gantt\ndateFormat YYYY-DD-MM\nexcludes 2024-12-25\nt : 1000-01-01, 9999-31-12',
    ],
    [
      'a far end date behind a text line',
      'gantt\ndateFormat DD-MM-YYYY\nexcludes 25-12-2024\naccDescr {\ntitle } t : 01-01-1000, 31-12-9999',
    ],
    [
      'deeply nested groups',
      `architecture-beta\n${lines(140, (i) => `group g${i}(cloud)[G] in g${i - 1}`)}`,
    ],
    ['many bare classes', `classDiagram\n${lines(260, (i) => `class A${i}`)}`],
    ['many classes named by a member', `classDiagram\n${lines(260, (i) => `A${i} : +int id`)}`],
  ])('refuses %s', (_name, source) => {
    expect(isTooLargeDiagram(source)).toBe(true);
  });

  it.each([
    [
      'a flowchart of 150 nodes with labeled edges and an & in every label',
      `flowchart TD\n${lines(150, (i) => `N${i}["Step ${i}: check & ship"]`)}\n${lines(180, (i) => `N${i % 150} -- yes --> N${(i * 7 + 3) % 150}`)}`,
    ],
    [
      'an ER diagram of 45 tables with 8 columns',
      `erDiagram\n${lines(45, (i) => `T${i} {\n${lines(8, (j) => `  int col${j}`)}\n}`)}\n${lines(45, (i) => `T${i} ||--o{ T${(i * 7 + 3) % 45} : has`)}`,
    ],
    [
      'an ER diagram of 45 tables with 15 columns',
      `erDiagram\n${lines(45, (i) => `T${i} {\n${lines(15, (j) => `  int c${i}_${j}`)}\n}`)}\n${lines(45, (i) => `T${i} ||--o{ T${(i * 7 + 3) % 45} : has`)}`,
    ],
    [
      'a class diagram of 50 classes with 8 members',
      `classDiagram\n${lines(50, (i) => `class K${i} {\n${lines(8, (j) => `  +int c${j}`)}\n}`)}\n${lines(50, (i) => `K${i} --> K${(i * 7 + 3) % 50}`)}`,
    ],
    ['a sequence diagram of 500 messages', `sequenceDiagram\n${lines(500, (i) => `A->>B: m${i}`)}`],
    ['a block diagram', 'block-beta\ncolumns 3\na b c\nspace:2 d\nblock:e\n f\nend'],
    [
      'a gantt with weekends excluded',
      `gantt\ndateFormat YYYY-MM-DD\nexcludes weekends\n${lines(60, (i) => `t${i} : 2024-01-01, 30d`)}`,
    ],
    [
      'a gantt with Dutch dates and a task named after a wait',
      `gantt\ntitle Planning: fase 1\ndateFormat DD-MM-YYYY\nexcludes weekends\n${lines(40, (i) => `Taak ${i} : t${i}, 05-01-2024, 30-11-2024`)}\nWait until approval : after t1, 5d`,
    ],
  ])('lets %s through', (_name, source) => {
    expect(isTooLargeDiagram(source)).toBe(false);
  });
});

// The real mermaid: parsing needs no layout, so this part runs in jsdom.
describe('MERMAID_CONFIG in mermaid itself', () => {
  beforeEach(() => mermaid.initialize(MERMAID_CONFIG));

  it('locks every setting but gitGraph, also one a mermaid upgrade adds', () => {
    const locked = new Set(MERMAID_CONFIG.secure);
    expect(Object.keys(mermaid.mermaidAPI.defaultConfig).filter((key) => !locked.has(key))).toEqual(
      ['gitGraph'],
    );
  });

  it.each([
    ['init', '%%{init: {"sequence":{"wrap":true,"width":0.0001}}}%%\nsequenceDiagram\nA->>B: x'],
    ['wrap', '%%{wrap}%%\nsequenceDiagram\nA->>B: x'],
    [
      'front matter',
      '---\ndisplayMode: compact\nconfig:\n  layout: elk\n  sequence:\n    width: 1\n---\nsequenceDiagram\nA->>B: x',
    ],
  ])('ignores the settings of a diagram (%s)', async (_name, source) => {
    const before = mermaid.mermaidAPI.getConfig();
    await mermaid.parse(source);
    expect(mermaid.mermaidAPI.getConfig()).toEqual(before);
  });
});
