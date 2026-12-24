import { useEffect, useMemo, useState } from "react";
import { useStrings } from "../../../hooks/useStrings";
import { useAppState } from "../../../hooks/useStore";
import type { UserImageBlock } from "../../../protocol/frames";
import type { UserItem as UserItemModel } from "../../../state/types";
import { controller } from "../../../transport/controller";
import { Dialog } from "../../common/Dialog";
import { ImagePreview } from "../../files/ImagePreview";
import { decodeArtifactChunks } from "../../overlays/artifactText";

function UserImageThumb({ image }: { image: UserImageBlock }) {
  const strings = useStrings();
  const state = useAppState();
  const artifact = state.ui.artifacts[image.ref];
  const [enlarged, setEnlarged] = useState(false);
  const label = image.name || "image";

  useEffect(() => {
    if (!artifact) controller.readArtifact(image.ref);
  }, [artifact, image.ref]);

  const blobUrl = useMemo(() => {
    if (!artifact || artifact.chunks.length === 0) return null;
    const bytes = decodeArtifactChunks(artifact.chunks);
    if (bytes.length === 0) return null;
    const copy = new Uint8Array(bytes.length);
    copy.set(bytes);
    return URL.createObjectURL(
      new Blob([copy.buffer as ArrayBuffer], { type: image.mime }),
    );
  }, [artifact, artifact?.chunks, image.mime]);

  useEffect(
    () => () => {
      if (blobUrl) URL.revokeObjectURL(blobUrl);
    },
    [blobUrl],
  );

  if (blobUrl) {
    return (
      <>
        <button
          type="button"
          className="msg-user-image-button"
          title={strings.chat.enlargeImage}
          aria-label={strings.chat.enlargeImage}
          onClick={() => setEnlarged(true)}
        >
          <img
            className="msg-user-image"
            src={blobUrl}
            alt={label}
          />
        </button>
        {enlarged ? (
          <Dialog
            title={image.name || strings.chat.imageViewerTitle}
            onClose={() => setEnlarged(false)}
            wide
          >
            <div className="msg-user-image-viewer">
              <ImagePreview
                src={blobUrl}
                name={label}
                onError={() => setEnlarged(false)}
              />
            </div>
          </Dialog>
        ) : null}
      </>
    );
  }
  if (artifact?.error) {
    return (
      <span className="msg-user-image-placeholder">
        [image: {image.name || image.ref}]
      </span>
    );
  }
  return (
    <span className="msg-user-image-placeholder">
      [image: {image.name || image.ref}]
    </span>
  );
}

export function UserItemView({ item }: { item: UserItemModel }) {
  const images = (item.content ?? [])
    .filter((part): part is UserImageBlock => part.type === "image");
  const text = item.text || (item.content ?? [])
    .filter((part) => part.type === "text")
    .map((part) => (part.type === "text" ? part.text : ""))
    .join("");
  return (
    <div className="msg msg-user">
      {text ? <div className="bubble">{text}</div> : null}
      {images.length > 0 ? (
        <div className="msg-user-images">
          {images.map((image, index) => (
            <UserImageThumb key={`${image.ref}-${index}`} image={image} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
