import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { ImagePreview } from "../src/ui/files/ImagePreview";

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("ImagePreview", () => {
  it("renders a raster image with zoom controls and the pan/zoom hint", () => {
    const html = renderToStaticMarkup(
      <ImagePreview src="/raw/pic.png" name="pic.png" onError={() => {}} />,
    );

    expect(html).toContain('src="/raw/pic.png"');
    expect(html).toContain('alt="pic.png"');
    expect(html).toContain("file-image-raster");
    expect(html).toContain('class="file-zoom-controls"');
    expect(html).toContain(en.files.imageHint);
  });

  it("scales vectors through layout width", () => {
    const html = renderToStaticMarkup(
      <ImagePreview
        src="/raw/diagram.svg"
        name="diagram.svg"
        vector
        onError={() => {}}
      />,
    );

    expect(html).toContain("file-image-vector");
    expect(html).toContain("width:100%");
    expect(html).not.toContain("scale(1)");
  });
});
