// What stands between two facts on one line: Console prints a slash (or what
// the line needs there instead), the other views a middle dot.
export function sep(slash = " / ") {
  return globalThis.document?.documentElement?.dataset?.chatView === "console" ? slash : " · ";
}
