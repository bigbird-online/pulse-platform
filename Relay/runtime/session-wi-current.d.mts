/** Types of runtime/session-wi-current.mjs for the TypeScript sources that import it. */
export declare const CURRENT_SCHEMA: string;
export declare const SESSION_ID: RegExp;
export declare function wiEvidenceRoot(): string;
export declare function currentPath(sessionId: unknown, root?: string, runtime?: string): string | undefined;
export declare function sessionCurrentWi(sessionId: unknown, root?: string, runtime?: string): string | undefined;
