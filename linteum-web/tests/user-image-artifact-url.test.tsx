import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { store } from "../src/state/instance";
import type { UserItem } from "../src/state/types";
import { UserItemView } from "../src/ui/chat/items/UserItem";

const REF = `art:${"a".repeat(64)}`;

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
  store.dispatch({
    type: "gateway/frame",
    frame: {
      kind: "artifact.chunk",
      wire: "artifact.chunk",
      seq: 0,
      ordinal: 0,
      replay: false,
      ephemeral: false,
      chunk: {
        ref: REF,
        offset: 0,
        limit: 1,
        size: 1,
        encoding: "base64",
        data: "AA==",
        eof: true,
        bytes: 1,
      },
    },
  });
});

describe("UserItemView cached image", () => {
  it("does not create object URLs during render", () => {
    const create = vi.spyOn(URL, "createObjectURL");
    const item: UserItem = {
      kind: "user",
      id: "user-1",
      seq: 1,
      ordinal: 0,
      createdAt: 0,
      text: "hello",
      content: [
        { type: "text", text: "hello" },
        {
          type: "image",
          ref: REF,
          mime: "image/png",
          bytes: 1,
          width: 1,
          height: 1,
          name: "photo.png",
        },
      ],
    };

    renderToStaticMarkup(<UserItemView item={item} />);

    expect(create).not.toHaveBeenCalled();
  });
});
