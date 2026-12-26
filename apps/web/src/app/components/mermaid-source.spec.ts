/** Which Mermaid sources reach mermaid, and as what text (#362, #513). */

import mermaid from 'mermaid';

import { MERMAID_CONFIG } from './mermaid-diagrams.service';
import { drawableText, withoutWebLinks } from './mermaid-source';

const URL = 'https://example.com/a.png';
const lines = (n: number, line: (i: number) => string) =>
  Array.from({ length: n }, (_, i) => line(i)).join('\n');

describe('drawableText refuses what would load something', () => {
  it.each([
    ['an image shape', 'flowchart TD\n  A@{ img: "https://example.com/a.png", label: "x" }'],
    ['an image shape, quoted and spaced key', "flowchart TD\n  A@{ 'IMG' :  'a.png' }"],
    ['an image shape over lines', 'flowchart TD\n  A@{\n    shape: image\n    Img: x.png\n  }'],
    ['a YAML-escaped key', 'flowchart TD\n  A@{ "i\\x6dg": "a.png" }'],
    ['a URL in shape data', 'flowchart TD\n  A@{ icon: "//example.com/a" }'],
    ['a data: URL in shape data', 'flowchart TD\n  A@{ label: "data:image/png;base64,AAAA" }'],
    ['an href link', 'flowchart TD\n  A-->B\n  click A href "//example.com/"'],
    ['an actor icon', 'sequenceDiagram\n  participant A\n  properties A: {"icon": "a.png"}'],
    ['a style url()', 'flowchart TD\n  A-->B\n  style A fill:url(https://example.com/a.png)'],
    ['a classDef escape', 'flowchart TD\n  A-->B\n  classDef c fill:u\\72l(x)'],
    ['a classDef image-set', 'flowchart TD\n  classDef c fill:image-set("a.png" 1x)'],
    ['a linkStyle image()', 'flowchart TD\n  A-->B\n  linkStyle 0 stroke:image(a.png)'],
    ['a C4 style', 'C4Context\n  Person(a, "A")\n  UpdateElementStyle(a, $bgColor="url(a.png)")'],
    [
      'a C4 border color',
      'C4Context\n  Person(a, "A")\n  UpdateRelStyle(a, b, $borderColor="\\72")',
    ],
    [
      'front matter with url()',
      '---\nconfig:\n  themeVariables:\n    primaryColor: url(a)\n---\nflowchart TD\n  A-->B',
    ],
    // Statements that do not start a line.
    [
      'properties after a statement',
      `sequenceDiagram\nparticipant A; properties A: {"icon": "${URL}"}`,
    ],
    ['properties after the type', `sequenceDiagram properties A: {"icon": "${URL}"}`],
    [
      'properties after end',
      `sequenceDiagram\nloop x\nA->>A: x\nend properties A: {"icon": "${URL}"}`,
    ],
    [
      'properties after a description',
      `sequenceDiagram\naccDescr { x } properties A: {"icon": "${URL}"}`,
    ],
    ['properties with an escaped key', 'sequenceDiagram\nproperties A: {"\\u0069con": "a.png"}'],
    ['details, read from the page', 'sequenceDiagram\nparticipant A\ndetails A: some-id'],
    ['a classDef after the type', `stateDiagram-v2 classDef x mask-image:url(${URL})\na --> b`],
    ['a classDef after a block', `block-beta a classDef x mask-image:url(${URL})\nclass a x`],
    ['a classDef over lines', `stateDiagram-v2\na --> b\nclassDef x\nmask-image:url(${URL})`],
    [
      'an escape in a classDef over lines',
      `stateDiagram-v2\na\nclassDef x\nmask-image:u\\72l(${URL})`,
    ],
    ['a CSS comment in url()', `stateDiagram-v2\na\nclassDef x --y:u/**/rl(${URL})`],
    // Text that mermaid changes before it parses it.
    ['a quote in a tag', `flowchart TD\nA@{ label: "<b c="}">", "i\\x6dg": "${URL}" }`],
    ['a quote in a comment', `flowchart TD\nA@{ label: "a\n%% "}\nb", "i\\x6dg": "${URL}" }`],
    ['an img key around a ;', `flowchart TD\nA["style:#"] --> B@{ i;mg: "a.png" }`],
    [
      'url() around a ;',
      `stateDiagram-v2\na --> b\nclassDef x fill:#fff,mask-image:u;rl(${URL})\nclass a x`,
    ],
    ['image-set() around a ;', 'block-beta\na\nclassDef x\nbackground:image;-set("a.png" 1x)'],
    [
      'properties around a ;',
      `sequenceDiagram\naccDescr {style:#}proper;ties A: {"icon": "${URL}"}`,
    ],
    // With a formula in it, mermaid makes HTML of a label.
    ['an image beside a formula', `sequenceDiagram\nA->>B: <img src='${URL}'> $$x$$`],
    [
      'an SVG image beside a formula',
      `sequenceDiagram\nA->>B: <svg><image href='${URL}'/></svg> $$x$$`,
    ],
    [
      'an escaped url() in a tag',
      `classDiagram\nclass A["<b style='x:&#117rl(${URL})'>x</b> $$x$$"]`,
    ],
  ])('%s', (_name, source) => {
    expect(drawableText(source)).toBeNull();
  });

  // The same for another host and for the app's own address.
  describe.each(['https://example.com/a.png', '/api/items?n=1'])('from %s', (url) => {
    it.each([
      ['an image beside a formula in a class', `classDiagram\n  class A["$$x$$ <img src=${url}>"]`],
      [
        'an image beside a formula in a message',
        `sequenceDiagram\n  A->>B: $$x$$ <img src=${url}>`,
      ],
      ['an image as an icon', `architecture-beta\n  service db "<img src='${url}'>"[DB]`],
      [
        'a classDef after a ;',
        `stateDiagram-v2\n  [*] --> s1\n  s1 --> s2; classDef k mask:url(${url})\n  class s1 k`,
      ],
      [
        'a classDef after the type',
        `stateDiagram-v2 classDef k mask:url(${url})\n  [*] --> s1\n  class s1 k`,
      ],
      [
        'a classDef over lines in a block diagram',
        `block-beta\n  a["x"]\n  classDef k\n  mask:url(${url})\n  class a k`,
      ],
      ['properties after the type', `sequenceDiagram properties A: {"icon": "${url}"}\n  A->>A: x`],
      [
        'a classDef between bare carriage returns',
        `stateDiagram-v2\r [*] --> s1\r classDef k mask:url(${url})\r class s1 k`,
      ],
    ])('%s', (_name, source) => {
      expect(drawableText(source)).toBeNull();
    });

    // Refused, or left with a line end that the diagram parser or the YAML of the shape data refuses.
    it.each([
      [
        'properties around a directive',
        `sequenceDiagram\n  participant A\n  prop%%{a}%%erties A: {"icon": "${url}"}\n  A->>A: x`,
        'prop\nerties',
      ],
      [
        'an img key around a directive',
        `flowchart LR\n  A@{ i%%{a}%%mg: "${url}", h: 60, w: 60 }`,
        'i\nmg',
      ],
    ])('%s', async (_name, source, split) => {
      const text = drawableText(source);
      if (text === null) return;
      expect(text).toContain(split);
      expect(text).not.toContain('%%');
      mermaid.initialize(MERMAID_CONFIG);
      await expect(mermaid.mermaidAPI.getDiagramFromText(text)).rejects.toThrow(
        /parse error|end of the stream/i,
      );
    });
  });
});

describe('drawableText refuses what would hold the page', () => {
  it.each([
    [
      'behind front matter that mermaid ends sooner',
      '---\n\n---\nflowchart TD\n---\nblock-beta\nspace:100000',
    ],
    [
      'behind a non-breaking space after ---',
      `---\ntitle: x\n---\u00a0\ntimeline\n${lines(9, (i) => `${i} : ${'word '.repeat(300)}`)}\n---\nflowchart TD\nA`,
    ],
    ['after a comment and a directive', '%% note\n%%{init: {}}%%\nblock-beta\nspace:100000'],
    ['after front matter', '---\ntitle: x\n---\n\n  block-beta\nspace:100000'],
    ['in a pattern that mermaid searches for', `flowchart TD\nstyle ${':#'.repeat(990)}`],
    ['a directive that is not closed', 'flowchart TD\nA-->B\n%%{init: {}'],
    [
      'excludes around a ;',
      'gantt\ndateFormat DD-MM-YYYY\naccDescr {style:#} exclu;des 25-12-2024\nt : 01-01-1000, 31-12-9999',
    ],
  ])('%s', (_name, source) => {
    expect(drawableText(source)).toBeNull();
  });
});

const ORDINARY: [string, string][] = [
  ['an ER diagram', 'erDiagram\n    CUSTOMER ||--o{ ORDER : places'],
  ['shape data', 'flowchart TD\n  A@{ shape: rect, label: "Start" }'],
  [
    'plain styles',
    'flowchart TD\n  A-->B\n  style A fill:#f9f,stroke:#333;\n  classDef c fill:#eee;',
  ],
  ['a callback-free click', 'flowchart TD\n  A-->B\n  click A callback'],
  ['a URL in a label', 'flowchart TD\n  A["see https://example.com/"]-->B'],
  [
    'a styled label',
    'flowchart TD\n  A["<b style=\'color:red\'>Let op</b><br/>100%% & meer; #quot;x#quot;"]',
  ],
  ['front matter', '---\ntitle: Orders & customers\n---\nflowchart TD\nA-->B'],
  ['a path in a label', 'flowchart TD\n  A["docs\\new\\url"]-->B\n  classDef c fill:#eee'],
  ['a method named url', 'classDiagram\n  class Page {\n    +url() String\n    +get_url(id)\n  }'],
  ['a docker image', 'flowchart TD\n  A["Docker image (v2)"]-->B\n  classDef c fill:#eee'],
  [
    'actors named after properties and details',
    'sequenceDiagram\n  participant D as Order details page\n  U->>Order details service: read properties of x\n  Note over D: details follow',
  ],
];

describe('drawableText', () => {
  it.each(ORDINARY)('lets %s through as it is', (_name, source) => {
    expect(drawableText(source)).toBe(source);
  });

  it('takes out line ends, comments and directives, and keeps the front matter', () => {
    expect(
      drawableText(
        '%% note\r\n---\r\ntitle: x\r\n---\r\n%%{init: {"theme": "dark"}}%%\r\nflowchart TD\r\n  %% first\r\nA-->B',
      ),
    ).toBe('---\ntitle: x\n---\n\n\nflowchart TD\nA-->B');
  });

  // Mermaid ends a directive sooner than its `}%%`, or joins the text around it.
  it.each([
    [`sequenceDiagram\nprop%%{x: y}%%erties A: {"icon": "${URL}"}`, 'prop\nerties'],
    [`flowchart TD\nA@%%{x: y}%%{ img: "${URL}" }`, 'A@\n{'],
    ['%%{a: b\nblock-beta\nspace:100000\n%% }%%\nflowchart TD\nA', 'flowchart TD\nA'],
  ])('puts a line end in the place of a directive: %s', (source, expected) => {
    const text = drawableText(source);
    expect(text).toContain(expected);
    expect(text).not.toMatch(/%%|space/);
  });

  // The real mermaid: what it parses must be the text that was checked.
  it.each([
    ...ORDINARY.filter(([, source]) => !/^(?:---|class)/.test(source)),
    ['a comment', 'flowchart TD\n%% x\n\n  %% y\nA-->B'],
    ['a directive', '%%{init: {"theme": "dark"}}%%\nflowchart TD\nA["x %%{wrap}%% y"]'],
    ['quotes in a tag', 'flowchart TD\nA[a<b c="d">x]-->B'],
    ['front matter', '---\ntitle: a - b\nconfig:\n  theme: dark\n---   \n\n  flowchart TD\nA-->B'],
  ])('is the text mermaid parses, for %s', async (_name, source) => {
    mermaid.initialize(MERMAID_CONFIG);
    const text = drawableText(source)!;

    const { text: parsed } = await mermaid.mermaidAPI.getDiagramFromText(text);
    expect(parsed.replace(/ﬂ°°?|¶ß/g, '').replace(/[#;\s]/g, '')).toBe(
      text.replace(/^---\n[\s\S]*?\n---[ ]*\n/, '').replace(/[#;\s]/g, ''),
    );
  });
});

describe('withoutWebLinks', () => {
  const g = 'flowchart TD\n  A-->B\n  ';

  it.each([
    ['a relative link', 'click B "/orders"'],
    ['a relative link with a tooltip', 'click B href "orders/1?a=b#c" "Open" _blank'],
    ['a web link', 'click B "https://example.com/"'],
  ])('takes out %s', (_name, line) => {
    expect(withoutWebLinks(g + line)).toBe(g.trimEnd() + '\n');
  });

  it.each([
    'click B "//example.com/"',
    'click B "data:text/html,x"',
    'click B "javascript:alert(1)"',
    'click B "mailto:a@example.com"',
    'click B "\\\\example.com"',
    'click B callback',
  ])('leaves %s', (line) => {
    expect(withoutWebLinks(g + line)).toBe(g + line);
  });

  it('is quick on a long run of spaces', () => {
    const start = performance.now();
    withoutWebLinks(`flowchart TD\nlink${' '.repeat(19_900)}`);
    expect(performance.now() - start).toBeLessThan(100);
  });
});
