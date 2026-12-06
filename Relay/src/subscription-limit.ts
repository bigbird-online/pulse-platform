/**
 * Recognition of a model subscription limit announced in a runtime's own text,
 * shared by every place that reacts to one (batch failure classification, quota
 * retries, public failure wording).
 *
 * Claude Code words its limits as "You've hit your <window> limit", where the
 * window has been "session", "weekly", "usage", "5-hour", "Opus" and may be
 * absent ("You've hit your limit"); Codex uses "You've hit your usage limit".
 * One bounded pattern takes every such window, so a new wording does not slip
 * through one of several hand-written lists.
 *
 * A notice is a line of its own: it opens the line (after indentation) with
 * "You've hit your", the window name is at most 40 characters and never
 * crosses a line separator, and "limit" ends the line or is followed by the
 * notice's own separator (" · resets …", ". Upgrade …", "|<epoch>"). A reply
 * that quotes the sentence mid-line is not a notice. Callers still pass the
 * runtime's own failure text where they have it, not the model's reply.
 */

/** Characters a notice never spans: every line separator. */
const NOT_BREAK = String.raw`[^\r\n\v\f\u0085\u2028\u2029]`;
/** What follows "limit" on a supported notice: the line's end, " · …", ". …" or "|<epoch>". */
const NOTICE_END = String.raw`(?=[ \t]*(?:[\r\n\v\f\u0085\u2028\u2029]|$)|[ \t]+·[ \t]|\.(?:[ \t]|$)|\|)`;
/** "hit your … limit" (group 1) after "You've": window name ≤ 40 characters, never across a line. */
const NOTICE_HEAD = String.raw`You(?:'|’)ve (hit your (?:${NOT_BREAK}{0,40}? )?limit)`;
/**
 * Regex source of a notice line's opening, for the `im` flags; group 1 is
 * "hit your … limit". Callers append what must follow it.
 */
export const SUBSCRIPTION_NOTICE_SOURCE = String.raw`^[ \t]*` + NOTICE_HEAD;

const NOTICE = new RegExp(SUBSCRIPTION_NOTICE_SOURCE + NOTICE_END, 'im');
/** Older CC wording of the same limit, also a line of its own. */
const LEGACY_NOTICE = new RegExp(String.raw`^[ \t]*(claude (?:ai )?usage limit reached)` + NOTICE_END, 'im');

/** The limit phrase a notice line in `text` carries (as written), or undefined. */
export function subscriptionLimitMatch(text: string): string | undefined {
  return NOTICE.exec(text)?.[1] ?? LEGACY_NOTICE.exec(text)?.[1];
}

const LEADING = new RegExp(String.raw`^\s*` + NOTICE_HEAD + NOTICE_END, 'i');
const LEADING_LEGACY = new RegExp(String.raw`^\s*claude (?:ai )?usage limit reached` + NOTICE_END, 'i');

/**
 * The opening of a runtime's notice when `text` starts with one ("You've hit
 * your 5-hour limit · resets …"), or undefined.
 */
export function leadingSubscriptionLimit(text: string): string | undefined {
  const match = LEADING.exec(text);
  if (match) return `You've ${match[1]}`;
  return LEADING_LEGACY.test(text) ? 'Claude usage limit reached' : undefined;
}
