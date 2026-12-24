import { useEffect, useLayoutEffect, useState } from "react";

const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? useLayoutEffect : useEffect;

interface OwnedUrl {
  blob: Blob;
  url: string;
}

/**
 * Owns an object URL for `blob`.
 *
 * The URL is minted in an effect rather than during render so StrictMode's
 * setup/cleanup/setup mount cycle revokes its first URL and leaves a fresh
 * committed one alive. That keeps cached blobs (for example a user image
 * rendered again after switching sessions) visible after a remount.
 */
export function useObjectUrl(blob: Blob | null): string | null {
  const [owned, setOwned] = useState<OwnedUrl | null>(null);

  useIsomorphicLayoutEffect(() => {
    if (!blob) {
      setOwned(null);
      return;
    }
    const url = URL.createObjectURL(blob);
    setOwned({ blob, url });
    return () => URL.revokeObjectURL(url);
  }, [blob]);

  return blob && owned?.blob === blob ? owned.url : null;
}
