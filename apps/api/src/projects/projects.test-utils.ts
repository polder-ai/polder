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

/** A synthetic file whose leading bytes match `extension`. */
export function syntheticFile(extension: ProjectDocumentExtension): Buffer {
  switch (extension) {
    case 'pdf':
      return Buffer.from('%PDF-1.7\n% synthetic\n', 'utf-8');
    case 'docx':
      return syntheticZip(['[Content_Types].xml', '_rels/.rels', 'word/document.xml']);
    case 'xlsx':
      return syntheticZip(['[Content_Types].xml', '_rels/.rels', 'xl/workbook.xml']);
    case 'txt':
      return Buffer.from('Synthetic notes about a fictional project.\n', 'utf-8');
    case 'md':
      return Buffer.from('# Synthetic\n\nA fictional heading.\n', 'utf-8');
    case 'html':
      return Buffer.from('<!doctype html><p>Synthetic page</p>\n', 'utf-8');
  }
}
