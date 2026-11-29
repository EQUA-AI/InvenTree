/** A replay value must arrive as exact text, not an already-rounded JS number. */
export type ReplayReadingInput = Readonly<{
  numberText: string | null;
  booleanValue: boolean | null;
  textValue: string | null;
}>;

export type ReplayReadingResult = Readonly<{
  kind: 'number' | 'boolean' | 'text' | 'missing' | 'invalid';
  text: string;
}>;

// JSON number spelling, validated without coercing to binary floating point.
const DECIMAL = /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$/;

/** Present one typed recorded value without interpreting or rounding it.
 *
 * This pure helper is not a replay reader or authorization boundary. Its
 * caller must obtain numberText losslessly from an authorized response.
 */
export function replayReading(input: ReplayReadingInput): ReplayReadingResult {
  const invalid: ReplayReadingResult = { kind: 'invalid', text: '—' };
  if (typeof input !== 'object' || input === null || Array.isArray(input)) {
    return invalid;
  }
  const { numberText, booleanValue, textValue } = input;
  if (
    (numberText !== null && typeof numberText !== 'string') ||
    (booleanValue !== null && typeof booleanValue !== 'boolean') ||
    (textValue !== null && typeof textValue !== 'string')
  ) {
    return invalid;
  }
  const count = [numberText, booleanValue, textValue].filter(
    (value) => value !== null
  ).length;
  if (count > 1) return invalid;
  if (numberText !== null) {
    if (numberText.trim() !== numberText || !DECIMAL.test(numberText)) {
      return invalid;
    }
    return { kind: 'number', text: numberText };
  }
  if (booleanValue !== null) {
    return { kind: 'boolean', text: booleanValue ? 'true' : 'false' };
  }
  if (textValue !== null) return { kind: 'text', text: textValue };
  return { kind: 'missing', text: '—' };
}
