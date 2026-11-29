import { describe, expect, it } from 'vitest';

import { replayReading } from './replayReadingPresentation';

type ReplayReadingInput = {
  numberText: string | null;
  booleanValue: boolean | null;
  textValue: string | null;
};

type ReplayReadingResult = {
  kind: 'number' | 'boolean' | 'text' | 'missing' | 'invalid';
  text: string;
};

const EMPTY_SLOTS: ReplayReadingInput = {
  numberText: null,
  booleanValue: null,
  textValue: null
};

const INVALID_RESULT: ReplayReadingResult = {
  kind: 'invalid',
  text: '—'
};

describe('replayReading lossless numeric strings', () => {
  it.each(['0', '1'])(
    'keeps numeric %j as kind number without coercing to boolean or missing',
    (numberText) => {
      const result: ReplayReadingResult = replayReading({
        ...EMPTY_SLOTS,
        numberText
      });
      expect(result).toEqual({
        kind: 'number',
        text: numberText
      });
    }
  );

  it.each([
    '9007199254740993',
    '9007199254740993.1234567890123456789',
    '48.1234567890123456',
    '100.00',
    '-0.00',
    '-42.5',
    '0.00000000000000000001'
  ])(
    'preserves high-precision decimal string %j byte-for-byte without Number conversion',
    (numberText) => {
      expect(replayReading({ ...EMPTY_SLOTS, numberText })).toEqual({
        kind: 'number',
        text: numberText
      });
    }
  );

  it.each([
    '1.234567890123456789e-12',
    '6.02214076E+23',
    '2.5E8',
    '1e-400',
    '1e+309'
  ])('preserves exponential notation string %j byte-for-byte', (numberText) => {
    expect(replayReading({ ...EMPTY_SLOTS, numberText })).toEqual({
      kind: 'number',
      text: numberText
    });
  });
});

describe('replayReading native booleans', () => {
  it('keeps false and true as distinct boolean readings', () => {
    expect(replayReading({ ...EMPTY_SLOTS, booleanValue: false })).toEqual({
      kind: 'boolean',
      text: 'false'
    });
    expect(replayReading({ ...EMPTY_SLOTS, booleanValue: true })).toEqual({
      kind: 'boolean',
      text: 'true'
    });
  });
});

describe('replayReading literal text values', () => {
  it.each(['I', 'R', 'AUTO'])(
    'keeps text status %j verbatim without interpreting plant status codes',
    (textValue) => {
      expect(replayReading({ ...EMPTY_SLOTS, textValue })).toEqual({
        kind: 'text',
        text: textValue
      });
    }
  );

  it.each(['0', '1', 'true', 'false'])(
    'does not coerce numeric-like or boolean-like text %j into another kind',
    (textValue) => {
      expect(replayReading({ ...EMPTY_SLOTS, textValue })).toEqual({
        kind: 'text',
        text: textValue
      });
    }
  );

  it('keeps empty string and padded text as supplied text readings', () => {
    expect(replayReading({ ...EMPTY_SLOTS, textValue: '' })).toEqual({
      kind: 'text',
      text: ''
    });
    expect(replayReading({ ...EMPTY_SLOTS, textValue: '  I  ' })).toEqual({
      kind: 'text',
      text: '  I  '
    });
  });
});

describe('replayReading missing values', () => {
  it('returns missing only when all three slots are explicitly null', () => {
    const presentReplay: (input: ReplayReadingInput) => ReplayReadingResult =
      replayReading;
    expect(presentReplay(EMPTY_SLOTS)).toEqual({
      kind: 'missing',
      text: '—'
    });
  });
});

describe('replayReading invalid multi-slot combinations', () => {
  it.each<ReplayReadingInput>([
    { numberText: '0', booleanValue: false, textValue: null },
    { numberText: '0', booleanValue: null, textValue: 'I' },
    { numberText: '0', booleanValue: null, textValue: '' },
    { numberText: '1', booleanValue: true, textValue: null },
    { numberText: null, booleanValue: false, textValue: 'I' },
    { numberText: null, booleanValue: false, textValue: '' },
    { numberText: null, booleanValue: true, textValue: 'true' },
    { numberText: '42.5', booleanValue: null, textValue: '42.5' },
    { numberText: '0', booleanValue: false, textValue: '' },
    { numberText: '1', booleanValue: true, textValue: 'R' }
  ])('rejects multiple populated slots as invalid (%j)', (input) => {
    expect(replayReading(input)).toEqual(INVALID_RESULT);
  });
});

describe('replayReading malformed numberText values', () => {
  it.each([
    '',
    '   ',
    ' 42 ',
    '42 ',
    ' 0',
    'NaN',
    'Infinity',
    '-Infinity',
    'inf',
    '0x10',
    '1_000',
    '1,000.5',
    'abc',
    'I',
    'true',
    '12.34.56',
    '1e',
    '.',
    '42.'
  ])('rejects malformed or non-finite numberText %j as invalid', (bad) => {
    expect(replayReading({ ...EMPTY_SLOTS, numberText: bad })).toEqual(
      INVALID_RESULT
    );
  });
});

describe('replayReading runtime type and shape validation', () => {
  it.each<[string, unknown]>([
    ['null', null],
    ['undefined', undefined],
    ['string', '0'],
    ['number', 0],
    ['boolean', false],
    ['array', []]
  ])('rejects non-object runtime input (%s) as invalid', (_label, raw) => {
    expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
      INVALID_RESULT
    );
  });

  it.each<Record<string, unknown>>([
    {},
    { numberText: null, booleanValue: null },
    { numberText: null, textValue: null },
    { booleanValue: null, textValue: null },
    { numberText: '12.5' },
    { booleanValue: false },
    { textValue: 'I' }
  ])(
    'rejects missing slot fields as invalid rather than missing (%j)',
    (raw) => {
      expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
        INVALID_RESULT
      );
    }
  );

  it.each<[string, Record<string, unknown>]>([
    [
      'all undefined',
      { numberText: undefined, booleanValue: undefined, textValue: undefined }
    ],
    [
      'numberText undefined',
      { numberText: undefined, booleanValue: null, textValue: null }
    ],
    [
      'booleanValue undefined',
      { numberText: null, booleanValue: undefined, textValue: null }
    ],
    [
      'textValue undefined',
      { numberText: null, booleanValue: null, textValue: undefined }
    ],
    [
      'numberText populated with booleanValue undefined',
      { numberText: '42', booleanValue: undefined, textValue: null }
    ],
    [
      'booleanValue populated with textValue undefined',
      { numberText: null, booleanValue: false, textValue: undefined }
    ],
    [
      'textValue populated with numberText undefined',
      { numberText: undefined, booleanValue: null, textValue: 'I' }
    ]
  ])(
    'rejects undefined slot fields as invalid rather than missing (%s)',
    (_label, raw) => {
      expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
        INVALID_RESULT
      );
    }
  );

  it.each<[string, unknown]>([
    ['number 0', 0],
    ['number 42.5', 42.5],
    ['NaN', Number.NaN],
    ['Infinity', Number.POSITIVE_INFINITY],
    ['bigint', 9007199254740993n],
    ['boolean false', false],
    ['object', { value: '1' }],
    ['array', ['1']]
  ])(
    'rejects wrong runtime type in numberText slot (%s)',
    (_label, badNumberText) => {
      const raw = {
        numberText: badNumberText,
        booleanValue: null,
        textValue: null
      };
      expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
        INVALID_RESULT
      );
    }
  );

  it.each<[string, unknown]>([
    ['string true', 'true'],
    ['string false', 'false'],
    ['number 0', 0],
    ['number 1', 1],
    ['empty string', ''],
    ['object', {}]
  ])(
    'rejects wrong runtime type in booleanValue slot (%s)',
    (_label, badBooleanValue) => {
      const raw = {
        numberText: null,
        booleanValue: badBooleanValue,
        textValue: null
      };
      expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
        INVALID_RESULT
      );
    }
  );

  it.each<[string, unknown]>([
    ['number 0', 0],
    ['number 1', 1],
    ['boolean true', true],
    ['boolean false', false],
    ['object', { text: 'I' }],
    ['array', ['I']]
  ])(
    'rejects wrong runtime type in textValue slot (%s)',
    (_label, badTextValue) => {
      const raw = {
        numberText: null,
        booleanValue: null,
        textValue: badTextValue
      };
      expect(replayReading(raw as unknown as ReplayReadingInput)).toEqual(
        INVALID_RESULT
      );
    }
  );
});
