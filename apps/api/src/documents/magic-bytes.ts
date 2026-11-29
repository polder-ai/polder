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
export type SniffedExtension = 'pdf' | 'docx' | 'xlsx' | 'txt' | 'md' | 'html';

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
    case 'txt':
    case 'md':
    case 'html':
      return isUtf8Text(buf);
  }
}
