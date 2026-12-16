/* Where the views chart puts a day, as plain functions. One day (or none) has no span to divide by: it sits in the middle. */

/** The x position of day `i` of `n` in a plot that starts at `left` and is `width` wide. */
export const chartX = (i: number, n: number, left: number, width: number): number => (n > 1 ? left + (i / (n - 1)) * width : left + width / 2);

/** The day under the pointer at plot x position `x` (the same scale), kept inside 0..n-1. */
export const hoverIndex = (x: number, n: number, left: number, width: number): number => (n > 1 ? Math.max(0, Math.min(n - 1, Math.round(((x - left) / width) * (n - 1)))) : 0);
