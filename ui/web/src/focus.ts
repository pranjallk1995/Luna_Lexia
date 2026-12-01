/** Give an element the focus as it appears: a dialog's first field or button, as the WAI-ARIA dialog pattern asks. */
export function focusOnMount(element: HTMLElement | null): void {
  element?.focus();
}
