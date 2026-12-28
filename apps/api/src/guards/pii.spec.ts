/**
 * redactPii: what counts as a BSN, IBAN, email address or phone number, and, as important, which
 * long numbers of ordinary business documents do not. All values are synthetic: the BSNs and
 * IBANs are the well-known examples that only pass their check digits.
 */

import { PII_KINDS, type PiiKind } from './guards.config';
import { redactPii } from './pii';

const ALL = new Set(PII_KINDS);
const only = (...kinds: PiiKind[]): ReadonlySet<PiiKind> => new Set(kinds);

describe('redactPii', () => {
  it.each([
    ['Pay to NL91 ABNA 0417 1643 00 today', 'Pay to IBAN-REMOVED today'],
    ['nl91abna0417164300', 'IBAN-REMOVED'],
    ['IBAN:NL91.ABNA.0417.1643.00.', 'IBAN:IBAN-REMOVED.'],
    ['IBANNL91ABNA0417164300', 'IBANIBAN-REMOVED'],
    ['NL91 ABNA\r\n0417 1643 00', 'IBAN-REMOVED'],
    ['BE68 5390 0754 7034 and DE89 3704 0044 0532 0130 00', 'IBAN-REMOVED and IBAN-REMOVED'],
    ['invoice_NL91ABNA0417164300_2.pdf', 'invoice_IBAN-REMOVED_2.pdf'],
  ])('IBAN: %j', (text, expected) => {
    expect(redactPii(text, only('iban'))).toBe(expected);
  });

  it.each([
    ['a wrong check digit', 'NL92 ABNA 0417 1643 00'],
    ['too short', 'NL91 ABNA 0417 1643'],
    ['a VAT number', 'VAT NL123456782B01 1234'],
    ['part of a longer code', 'NL91ABNA0417164300X7'],
  ])('IBAN: not %s', (_what, text) => {
    expect(redactPii(text, only('iban'))).toBe(text);
  });

  it.each([
    ['BSN: 123456782', 'BSN: BSN-REMOVED'],
    ['BSN,123456782', 'BSN,BSN-REMOVED'],
    ['burgerservicenummer van de medewerker is 1234.56.782.', 'BSN-REMOVED.'],
    ['Sofi-nummer 111 222 333', 'Sofi-nummer BSN-REMOVED'],
  ])('BSN: %j', (text, expected) => {
    expect(redactPii(text, only('bsn'))).toContain(expected);
    expect(redactPii(text, only('bsn'))).not.toMatch(/\d{3}/);
  });

  it.each([
    ['without a label', 'Order 123456782'],
    ['with a label too far away', `BSN ${'x'.repeat(45)} 123456782`],
    ['with the label after it', '123456782 is not a BSN'],
    ['failing the 11-test', 'BSN: 123456789'],
    ['zeros only', 'BSN: 000000000'],
    ['an amount', 'BSN: 123456782,50'],
  ])('BSN: not %s', (_what, text) => {
    expect(redactPii(text, ALL)).toBe(text);
  });

  it.each([
    ['Mail jan.jansen+hr@example.com.', 'Mail EMAIL-REMOVED.'],
    ['<mailto:info@mail.example.test>', '<mailto:EMAIL-REMOVED>'],
    ['|jan@example.com|', '|EMAIL-REMOVED|'],
    ['jan\\_jansen@example.com', 'EMAIL-REMOVED'],
    ['rené@example.com', 'EMAIL-REMOVED'],
    ['jan@example.com.msg', 'EMAIL-REMOVED.msg'],
  ])('email: %j', (text, expected) => {
    expect(redactPii(text, only('email'))).toBe(expected);
  });

  it.each(['python@3.14', '@example.com', `logo@${'2x.png'}`, '10 pieces @ 2.50', 'a@b'])(
    'email: not %j',
    (text) => {
      expect(redactPii(text, ALL)).toBe(text);
    },
  );

  it.each([
    '+31 20 123 45 67',
    '+31 (0)20 123 4567',
    '+31612345678',
    '0031612345678',
    '+32 2 123 45 67',
    '+49 (30) 123456',
    '0049 30 123456',
    '0612345678',
    '06-12345678',
    '06 12 34 56 78',
    '020-1234567',
    '(020) 123 45 67',
    '020 - 123 45 67',
    '0182-123456',
    '0182 12 34 56',
    '088 123 4567',
  ])('phone: %j without a label', (number) => {
    expect(redactPii(`Reach us: ${number}, all day`, only('phone'))).toBe(
      'Reach us: PHONE-REMOVED, all day',
    );
  });

  it.each(['Tel. 0201234567', 'telefoon Jan: 0201234567', 'T: 020/1234567', 'Phone: +4512345678'])(
    'phone: %j because of its label',
    (text) => {
      expect(redactPii(text, only('phone'))).toMatch(/PHONE-REMOVED$/);
    },
  );

  it.each([
    ['a date and a time', '06-12-2026 14:30 and 01-02-2026 12:15'],
    ['a date and a quantity', '06-12-2026 1200 stuks'],
    ['a zero-padded article number', 'Article 0012345678'],
    ['a GTIN with leading zeros', '00012345678905'],
    ['an order number', 'INV-0612345678'],
    ['ten digits without a label', 'Customer 0201234567'],
    ['a commodity code', '0406 90 01 00, 0406.90.01.00, 0602 90 50 00 and 0602905000'],
    ['an amount', '+1.234.567,89 and +12 500 000 and +12.345.678'],
    ['a decimal', '0.0612345678'],
    ['a coordinate', '+52.3702157'],
    ['a row of pairs', '30 06 13 20 27 04 11'],
    ['an unlabeled IBAN part', 'NL91 ABNA 0417 1643 00'],
    ['a reference with a year', '010/2026/123'],
  ])('phone: not %s', (_what, text) => {
    expect(redactPii(text, only('phone'))).toBe(text);
  });

  it.each([
    ['a soft hyphen in a BSN', 'BSN: 1234\u00ad56782', 'BSN: BSN-REMOVED'],
    ['one in the label', 'burger\u00adservice\u00adnummer 123456782', /nummer BSN-REMOVED$/],
    ['non-breaking hyphens in a BSN', 'BSN 1234\u201156\u2010782', 'BSN BSN-REMOVED'],
    [
      'a zero-width space in an email address',
      'Mail jan@exam\u200bple.com.',
      'Mail EMAIL-REMOVED.',
    ],
    ['one around the @', 'jan\u200b@\u2060example.com', 'EMAIL-REMOVED'],
    ['a non-breaking hyphen in a name', 'a jan\u2011piet@example.com', 'a EMAIL-REMOVED'],
    ['a zero-width space in an IBAN', 'NL91\u200bABNA\u200b0417164300', 'IBAN-REMOVED'],
    ['hyphens in an IBAN', 'NL91\u2011ABNA\u20110417\u20111643\u201100', 'IBAN-REMOVED'],
    ['a variation selector in a phone number', '06\u{E0101}12345678', 'PHONE-REMOVED'],
    ['a word joined by one', 'Jan\u200b0612345678', 'Jan\u200bPHONE-REMOVED'],
    ['the characters around a value', '\u200b06-12345678\u200b!', '\u200bPHONE-REMOVED\u200b!'],
  ])('sees through %s', (_what, text, expected) => {
    expect(redactPii(text, ALL)).toEqual(
      typeof expected === 'string' ? expected : expect.stringMatching(expected),
    );
  });

  it('leaves invisible characters and hyphens alone where there is no value', () => {
    for (const text of [
      'soft\u00adhyphen \u{1F468}\u200d\u{1F469} non\u2011breaking',
      'On 06\u201112\u20112026 14:30',
      'Order 1234\u00ad56782',
    ]) {
      expect(redactPii(text, ALL)).toBe(text);
    }
    expect(redactPii('co\u00adop\u2011x 06-12345678 co\u00adop\u2011x', ALL)).toBe(
      'co\u00adop\u2011x PHONE-REMOVED co\u00adop\u2011x',
    );
  });

  it('replaces only the kinds asked for, and nothing without a kind', () => {
    const text = 'BSN 123456782, jan@example.com, NL91ABNA0417164300, 06-12345678';
    expect(redactPii(text, new Set())).toBe(text);
    expect(redactPii(text, only('email'))).toBe(
      'BSN 123456782, EMAIL-REMOVED, NL91ABNA0417164300, 06-12345678',
    );
    expect(redactPii(text, ALL)).toBe(
      'BSN BSN-REMOVED, EMAIL-REMOVED, IBAN-REMOVED, PHONE-REMOVED',
    );
  });

  it('keeps the figure a calculation read, and only that number', () => {
    const text = 'Total 0612345678 | tel 06-87654321';
    expect(redactPii(text, only('phone'), { figure: '612345678' })).toBe(
      'Total 0612345678 | tel PHONE-REMOVED',
    );
    // A small figure is not "in" a phone number.
    expect(redactPii('020 1234567 for 20', only('phone'), { figure: '20' })).toBe(
      'PHONE-REMOVED for 20',
    );
  });

  it('stays fast on long hostile text', () => {
    const texts = [
      '1',
      '1 ',
      '@',
      'a@',
      'a.',
      '+1',
      '06 ',
      'NL91 ',
      'BSN 1',
      '- ',
      'tel ',
      '1\u200b',
    ].map((s) => s.repeat(Math.ceil(100_000 / s.length)));
    const start = performance.now();
    for (const text of texts) redactPii(text, ALL);
    expect(performance.now() - start).toBeLessThan(5_000);
  });
});
