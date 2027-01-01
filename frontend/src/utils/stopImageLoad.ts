/**
 * Give up on a picture that hasn't arrived. Chromium keeps downloading an <img>
 * that has left the document; dropping its src is what frees the connection and
 * lets the backend skip the work.
 */
export function stopImageLoad(img: HTMLImageElement | null | undefined) {
  if (img && !img.complete) img.removeAttribute('src')
}
