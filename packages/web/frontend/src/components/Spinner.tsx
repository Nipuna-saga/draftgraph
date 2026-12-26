/** Small inline spinner for in-progress buttons/panels — pairs with a
 * "Verb-ing…" label so busy state is visible even to someone not
 * paying attention to text (motion catches the eye first). */
export function Spinner({ className = "" }: { className?: string }) {
  return <span className={`spinner ${className}`.trim()} aria-hidden="true" />;
}
