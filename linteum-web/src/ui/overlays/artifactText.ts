/** Decode base64 artifact chunks without assuming a text MIME type. */

export function decodeArtifactChunks(chunks: string[]): Uint8Array {
  const parts: Uint8Array[] = [];
  for (const chunk of chunks) {
    try {
      const binary = atob(chunk);
      const bytes = new Uint8Array(binary.length);
      for (let index = 0; index < binary.length; index += 1) {
        bytes[index] = binary.charCodeAt(index);
      }
      parts.push(bytes);
    } catch {
      // A malformed chunk is skipped; command validation owns the ref.
    }
  }
  const total = parts.reduce((size, part) => size + part.length, 0);
  const output = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    output.set(part, offset);
    offset += part.length;
  }
  return output;
}

export function looksBinary(bytes: Uint8Array): boolean {
  const limit = Math.min(bytes.length, 8192);
  for (let index = 0; index < limit; index += 1) {
    if (bytes[index] === 0) return true;
  }
  return false;
}

export function decodeArtifactText(chunks: string[]): string {
  return new TextDecoder("utf-8", { fatal: false }).decode(
    decodeArtifactChunks(chunks),
  );
}
