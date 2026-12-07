/**
 * Content sniffing of uploads: the declared MIME type or file extension is
 * trivially spoofable by the client, so the leading bytes are always
 * cross-checked before an upload is forwarded (document-tools service,
 * filesystem agent). The checks are intentionally narrow; deeper structural
 * validation is the receiving service's responsibility, which sniffs again.
 *
 *   - PDF (RFC 8118 §8): the first 5 bytes are `%PDF-`.
 *   - OOXML (docx, xlsx): a zip archive whose central directory lists a member
 *     under `word/` (docx) or `xl/` (xlsx), the same rule as the filesystem
 *     agent's `_sniff_ooxml`. Only the directory is read, nothing is inflated.
 *   - Legacy Office (doc, xls): a Compound File Binary container ([MS-CFB]) whose directory
 *     holds a stream named `WordDocument` (doc) or `Workbook`/`Book` (xls). Only the header,
 *     the FAT and the directory sectors are read, all bounded by the uploaded buffer.
 *   - Text (txt, md, html): valid UTF-8 (a BOM is allowed) without NUL bytes.
 */

const PDF_MAGIC = Buffer.from([0x25, 0x50, 0x44, 0x46, 0x2d]); // "%PDF-"

export function isPdfMagic(buf: Buffer): boolean {
  if (!buf || buf.length < PDF_MAGIC.length) {
    return false;
  }
  return buf.subarray(0, PDF_MAGIC.length).equals(PDF_MAGIC);
}

/** Every content kind the sniffer knows, by file extension. */
export type SniffedExtension = 'pdf' | 'docx' | 'xlsx' | 'doc' | 'xls' | 'txt' | 'md' | 'html';

/** The member-name prefix that marks an OOXML package of each kind. */
const OOXML_MARKERS: Readonly<Record<'docx' | 'xlsx', string>> = { docx: 'word/', xlsx: 'xl/' };

const ZIP_LOCAL_HEADER = 0x04034b50;
const ZIP_CENTRAL_HEADER = 0x02014b50;
const ZIP_END_OF_DIRECTORY = 0x06054b50;
/** End-of-central-directory record without its comment. */
const ZIP_EOCD_SIZE = 22;
/** Longest zip comment: the EOCD record starts at most this far before the end, plus its size. */
const ZIP_MAX_COMMENT = 0xffff;
/** Fixed part of a central directory entry, before its name. */
const ZIP_CENTRAL_ENTRY_SIZE = 46;
/** Entries the sniffer reads at most; an OOXML package lists its parts early. */
const ZIP_MAX_ENTRIES = 10_000;

/**
 * True when `buf` is a zip archive whose central directory lists a member
 * whose name starts with `marker`. False for anything malformed, including
 * zip64 archives (an OOXML upload within the size limit never needs one).
 */
export function isZipWithMember(buf: Buffer, marker: string): boolean {
  if (!buf || buf.length < ZIP_EOCD_SIZE || buf.readUInt32LE(0) !== ZIP_LOCAL_HEADER) {
    return false;
  }
  const lowest = Math.max(0, buf.length - ZIP_EOCD_SIZE - ZIP_MAX_COMMENT);
  let eocd = -1;
  for (let at = buf.length - ZIP_EOCD_SIZE; at >= lowest; at -= 1) {
    if (buf.readUInt32LE(at) === ZIP_END_OF_DIRECTORY) {
      eocd = at;
      break;
    }
  }
  if (eocd < 0) return false;
  const entries = buf.readUInt16LE(eocd + 10);
  const offset = buf.readUInt32LE(eocd + 16);
  const wanted = Buffer.from(marker, 'utf-8');
  let at = offset;
  for (let i = 0; i < Math.min(entries, ZIP_MAX_ENTRIES); i += 1) {
    if (at + ZIP_CENTRAL_ENTRY_SIZE > eocd || buf.readUInt32LE(at) !== ZIP_CENTRAL_HEADER) {
      return false;
    }
    const nameLength = buf.readUInt16LE(at + 28);
    const extraLength = buf.readUInt16LE(at + 30);
    const commentLength = buf.readUInt16LE(at + 32);
    const nameStart = at + ZIP_CENTRAL_ENTRY_SIZE;
    if (nameStart + nameLength > eocd) return false;
    const name = buf.subarray(nameStart, nameStart + nameLength);
    if (name.length >= wanted.length && name.subarray(0, wanted.length).equals(wanted)) {
      return true;
    }
    at = nameStart + nameLength + extraLength + commentLength;
  }
  return false;
}

const CFB_SIGNATURE = Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]);
/** The header holds this many FAT sector numbers; more continue in DIFAT sectors. */
const CFB_HEADER_DIFAT_ENTRIES = 109;
/** Sector numbers above this are markers: 0xFFFFFFFC DIFAT, FD FAT, FE end of chain, FF free. */
const CFB_MAX_REGULAR_SECTOR = 0xfffffffa;
const CFB_END_OF_CHAIN = 0xfffffffe;
const CFB_DIRECTORY_ENTRY_SIZE = 128;
/** Stream names are at most 31 UTF-16 characters plus the terminating NUL. */
const CFB_NAME_FIELD_SIZE = 64;
const CFB_TYPE_STREAM = 2;

/** The content streams a legacy Office file of each kind must hold. */
const CFB_STREAMS: Readonly<Record<'doc' | 'xls', readonly string[]>> = {
  doc: ['WordDocument'],
  xls: ['Workbook', 'Book'],
};

/**
 * True when `buf` is a Compound File Binary container (the format of Word 97+ `.doc` and Excel
 * `.xls`) whose directory holds a stream entry (type 2) named like one of `names`, compared
 * case-insensitively. Reads the header, the FAT sectors it lists and the directory chain, never
 * a stream's content, and only inside `buf`: every offset is bounds-checked and the chains are
 * capped at the number of sectors the buffer can hold, so a cyclic or out-of-range chain is
 * refused rather than followed. False for anything malformed (sector size other than 512 or
 * 4096 bytes, truncated header, bad name length).
 */
export function isCfbWithStream(buf: Buffer, names: readonly string[]): boolean {
  if (!buf || buf.length < 512 || !buf.subarray(0, 8).equals(CFB_SIGNATURE)) return false;
  if (buf.readUInt16LE(0x1c) !== 0xfffe) return false;
  const shift = buf.readUInt16LE(0x1e);
  if (shift !== 9 && shift !== 12) return false;
  const sectorSize = 1 << shift;
  // Sector n sits at (n + 1) * sectorSize: the header takes the first sector.
  const sectorCount = Math.floor(buf.length / sectorSize) - 1;
  if (sectorCount < 1) return false;
  const sectorOffset = (n: number): number => (n + 1) * sectorSize;
  const isSector = (n: number): boolean => n <= CFB_MAX_REGULAR_SECTOR && n < sectorCount;

  // The FAT sector numbers: 109 in the header, the rest in a chain of DIFAT sectors.
  const fatCount = buf.readUInt32LE(0x2c);
  if (fatCount < 1 || fatCount > sectorCount) return false;
  const fatSectors: number[] = [];
  for (let i = 0; i < Math.min(fatCount, CFB_HEADER_DIFAT_ENTRIES); i += 1) {
    fatSectors.push(buf.readUInt32LE(0x4c + 4 * i));
  }
  if (fatCount > CFB_HEADER_DIFAT_ENTRIES) {
    const perSector = sectorSize / 4 - 1;
    const difatCount = buf.readUInt32LE(0x48);
    let difat = buf.readUInt32LE(0x44);
    const seen = new Set<number>();
    for (let i = 0; i < difatCount && fatSectors.length < fatCount; i += 1) {
      if (!isSector(difat) || seen.has(difat)) return false;
      seen.add(difat);
      const at = sectorOffset(difat);
      for (let j = 0; j < perSector && fatSectors.length < fatCount; j += 1) {
        fatSectors.push(buf.readUInt32LE(at + 4 * j));
      }
      difat = buf.readUInt32LE(at + 4 * perSector);
    }
    if (fatSectors.length < fatCount) return false;
  }
  if (!fatSectors.every(isSector)) return false;

  const entriesPerFatSector = sectorSize / 4;
  const nextSector = (n: number): number => {
    const fat = fatSectors[Math.floor(n / entriesPerFatSector)];
    // A sector the FAT does not cover reads as free (0xFFFFFFFF), which ends the walk.
    return fat === undefined
      ? 0xffffffff
      : buf.readUInt32LE(sectorOffset(fat) + 4 * (n % entriesPerFatSector));
  };

  const wanted = names.map((n) => n.toLowerCase());
  const visited = new Set<number>();
  let sector = buf.readUInt32LE(0x30);
  while (sector !== CFB_END_OF_CHAIN) {
    if (!isSector(sector) || visited.has(sector)) return false;
    visited.add(sector);
    const base = sectorOffset(sector);
    for (
      let at = base;
      at + CFB_DIRECTORY_ENTRY_SIZE <= base + sectorSize;
      at += CFB_DIRECTORY_ENTRY_SIZE
    ) {
      if (buf[at + 66] !== CFB_TYPE_STREAM) continue;
      // The length counts bytes including the terminating NUL: even, 2 to 64.
      const nameLength = buf.readUInt16LE(at + CFB_NAME_FIELD_SIZE);
      if (nameLength < 2 || nameLength > CFB_NAME_FIELD_SIZE || nameLength % 2 !== 0) continue;
      if (buf.readUInt16LE(at + nameLength - 2) !== 0) continue;
      const name = buf.toString('utf16le', at, at + nameLength - 2).toLowerCase();
      if (wanted.includes(name)) return true;
    }
    sector = nextSector(sector);
  }
  return false;
}

const UTF8 = new TextDecoder('utf-8', { fatal: true });

/** True when `buf` is non-empty, valid UTF-8 (a BOM is allowed) and holds no NUL byte. */
export function isUtf8Text(buf: Buffer): boolean {
  if (!buf || buf.length === 0 || buf.includes(0x00)) return false;
  try {
    UTF8.decode(buf);
    return true;
  } catch {
    return false;
  }
}

/** True when the content of `buf` matches the file type of `extension`. */
export function contentMatchesExtension(buf: Buffer, extension: SniffedExtension): boolean {
  switch (extension) {
    case 'pdf':
      return isPdfMagic(buf);
    case 'docx':
    case 'xlsx':
      return isZipWithMember(buf, OOXML_MARKERS[extension]);
    case 'doc':
    case 'xls':
      return isCfbWithStream(buf, CFB_STREAMS[extension]);
    case 'txt':
    case 'md':
    case 'html':
      return isUtf8Text(buf);
  }
}
