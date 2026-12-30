// CLI stderr is matched here and never shown; callers map a match to fixed text.
export const clean = (text: string): string => text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/g, '');

export function unsupportedOption(stderr: string, option: string): boolean {
  return clean(stderr).split('\n').some(line => line.includes(option)
    && /no such option|unknown (?:option|argument)|unrecognized arguments?/i.test(line));
}
