/**
 * Test helpers for projects: synthetic files of every type a project holds, built in memory
 * (no fixtures on disk), and a fake agent client. Imported only from *.spec.ts files.
 */

import type { ProjectDocumentExtension } from '@polder-ai/shared-types';

/**
 * A minimal zip archive (stored, no compression, CRC left 0) holding `names` as empty
 * members: enough for the central-directory sniff, nothing a real reader needs.
 */
export function syntheticZip(names: string[], comment = ''): Buffer {
  const locals: Buffer[] = [];
  const centrals: Buffer[] = [];
  let offset = 0;
  for (const name of names) {
    const nameBytes = Buffer.from(name, 'utf-8');
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(nameBytes.length, 26);
    locals.push(local, nameBytes);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(nameBytes.length, 28);
    central.writeUInt32LE(offset, 42);
    centrals.push(central, nameBytes);
    offset += local.length + nameBytes.length;
  }
  const directory = Buffer.concat(centrals);
  const commentBytes = Buffer.from(comment, 'utf-8');
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(names.length, 8);
  end.writeUInt16LE(names.length, 10);
  end.writeUInt32LE(directory.length, 12);
  end.writeUInt32LE(offset, 16);
  end.writeUInt16LE(commentBytes.length, 20);
  return Buffer.concat([...locals, directory, end, commentBytes]);
}

const CFB_MAGIC = Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]);

/** One directory entry of a synthetic Compound File: type 1 storage, 2 stream, 5 root. */
export interface CfbEntry {
  name: string;
  type: number;
}

export interface SyntheticCfbOptions {
  /**
   * 9 (512-byte sectors, version 3) or 12 (4096-byte sectors, version 4), the only sizes a
   * reader accepts; any other value builds a consistent but unsupported layout. Default 9.
   */
  sectorShift?: number;
  /** Number of FAT sectors; above 109 the rest is listed in DIFAT sectors. Default 1. */
  fatSectors?: number;
  /** Unused sectors between the FAT area and the directory. Default 0. */
  gap?: number;
}

const CFB_END = 0xfffffffe;
const CFB_FAT_MARK = 0xfffffffd;
const CFB_DIFAT_MARK = 0xfffffffc;

/**
 * A minimal Compound File Binary container ([MS-CFB]) built in memory: header, FAT sectors,
 * and a directory that holds a root entry plus `streams` (a plain name is a type 2 stream). The
 * streams have no content; enough for the directory sniff, nothing a real reader needs. Tests
 * corrupt the result by writing into it: the directory starts at sector `directorySector`
 * (byte offset `(n + 1) * sectorSize`).
 */
export function syntheticCfb(
  streams: Array<string | CfbEntry>,
  options: SyntheticCfbOptions = {},
): Buffer {
  const shift = options.sectorShift ?? 9;
  const size = 1 << shift;
  const fatCount = options.fatSectors ?? 1;
  const difatCount = fatCount > 109 ? Math.ceil((fatCount - 109) / (size / 4 - 1)) : 0;
  const entries: CfbEntry[] = [
    { name: 'Root Entry', type: 5 },
    ...streams.map((s) => (typeof s === 'string' ? { name: s, type: 2 } : s)),
  ];
  const perSector = size / 128;
  const dirCount = Math.ceil(entries.length / perSector);
  const dirStart = fatCount + difatCount + (options.gap ?? 0);

  const fat = Buffer.alloc(fatCount * size, 0xff);
  for (let i = 0; i < fatCount; i += 1) fat.writeUInt32LE(CFB_FAT_MARK, 4 * i);
  for (let i = 0; i < difatCount; i += 1) fat.writeUInt32LE(CFB_DIFAT_MARK, 4 * (fatCount + i));
  for (let i = 0; i < dirCount; i += 1) {
    fat.writeUInt32LE(i === dirCount - 1 ? CFB_END : dirStart + i + 1, 4 * (dirStart + i));
  }

  const header = Buffer.alloc(size);
  CFB_MAGIC.copy(header, 0);
  header.writeUInt16LE(0x3e, 0x18);
  header.writeUInt16LE(shift === 9 ? 3 : 4, 0x1a);
  header.writeUInt16LE(0xfffe, 0x1c);
  header.writeUInt16LE(shift, 0x1e);
  header.writeUInt16LE(6, 0x20);
  header.writeUInt32LE(shift === 9 ? 0 : dirCount, 0x28);
  header.writeUInt32LE(fatCount, 0x2c);
  header.writeUInt32LE(dirStart, 0x30);
  header.writeUInt32LE(4096, 0x38);
  header.writeUInt32LE(CFB_END, 0x3c);
  header.writeUInt32LE(difatCount > 0 ? fatCount : CFB_END, 0x44);
  header.writeUInt32LE(difatCount, 0x48);
  header.fill(0xff, 0x4c, 512);
  for (let i = 0; i < Math.min(fatCount, 109); i += 1) header.writeUInt32LE(i, 0x4c + 4 * i);

  const difat = Buffer.alloc(difatCount * size, 0xff);
  for (let i = 0; i < difatCount; i += 1) {
    const at = i * size;
    for (let j = 0; j < size / 4 - 1 && 109 + i * (size / 4 - 1) + j < fatCount; j += 1) {
      difat.writeUInt32LE(109 + i * (size / 4 - 1) + j, at + 4 * j);
    }
    difat.writeUInt32LE(i === difatCount - 1 ? CFB_END : fatCount + i + 1, at + size - 4);
  }

  const directory = Buffer.alloc(dirCount * size);
  entries.forEach((entry, i) => {
    const at = i * 128;
    const name = Buffer.from(entry.name, 'utf16le');
    name.copy(directory, at);
    directory.writeUInt16LE(name.length + 2, at + 64);
    directory[at + 66] = entry.type;
  });

  const gap = Buffer.alloc((options.gap ?? 0) * size);
  return Buffer.concat([header, fat, difat, gap, directory]);
}

/**
 * A synthetic file whose leading bytes match `extension`. A `variant` makes the content (and
 * so its sha256) differ from every other variant, for tests that need several distinct
 * documents in one project: a zip gets it as its comment, a Compound File as an extra stream,
 * the other types as a trailing line.
 */
export function syntheticFile(
  extension: ProjectDocumentExtension,
  variant?: string | number,
): Buffer {
  const tail = variant === undefined ? '' : `% variant ${variant}\n`;
  const zipComment = variant === undefined ? '' : `variant ${variant}`;
  const cfbExtra = variant === undefined ? [] : [`V${variant}`];
  switch (extension) {
    case 'pdf':
      return Buffer.from(`%PDF-1.7\n% synthetic\n${tail}`, 'utf-8');
    case 'docx':
      return syntheticZip(['[Content_Types].xml', '_rels/.rels', 'word/document.xml'], zipComment);
    case 'xlsx':
      return syntheticZip(['[Content_Types].xml', '_rels/.rels', 'xl/workbook.xml'], zipComment);
    case 'doc':
      return syntheticCfb(['1Table', 'WordDocument', ...cfbExtra]);
    case 'xls':
      return syntheticCfb(['Workbook', ...cfbExtra]);
    case 'txt':
      return Buffer.from(`Synthetic notes about a fictional project.\n${tail}`, 'utf-8');
    case 'md':
      return Buffer.from(`# Synthetic\n\nA fictional heading.\n${tail}`, 'utf-8');
    case 'html':
      return Buffer.from(`<!doctype html><p>Synthetic page</p>\n${tail}`, 'utf-8');
  }
}
