import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Markdown } from "../src/ui/chat/Markdown";
import { isFenceClosed } from "../src/ui/chat/normalizeDisplayMath";

describe("isFenceClosed", () => {
  it("accepts a closing fence of the same or greater length", () => {
    expect(isFenceClosed("```mermaid\ngraph TD\nA-->B\n```")).toBe(true);
    expect(isFenceClosed("~~~~mermaid\nx\n~~~~")).toBe(true);
    expect(isFenceClosed("````mermaid\nx\n````")).toBe(true);
  });

  it("rejects a block that is still streaming", () => {
    expect(isFenceClosed("```mermaid\ngraph TD\nA-->B\n")).toBe(false);
    expect(isFenceClosed("````mermaid\nx\n```")).toBe(false);
  });
});

describe("Markdown", () => {
  it("renders inline and display LaTeX with KaTeX", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={"Energy: $E = mc^2$\n\n$$\n\\int_0^1 x\\,dx = \\frac{1}{2}\n$$"}
      />,
    );

    expect(html).toContain('class="katex"');
    expect(html).toContain("katex-display");
  });

  it("promotes a single-line $$...$$ line to display math", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"Before\n\n$$E = mc^2$$\n\nAfter"} />,
    );

    expect(html).toContain("katex-display");
  });

  it("keeps $$...$$ inline when it sits inside a sentence", () => {
    const html = renderToStaticMarkup(<Markdown text={"Lift ($$L$$) is fine."} />);

    expect(html).toContain('class="katex"');
    expect(html).not.toContain("katex-display");
  });

  it("does not merge two $$...$$ formulas on one line", () => {
    const html = renderToStaticMarkup(<Markdown text={"$$a$$ and $$b$$"} />);

    expect(html).not.toContain("katex-display");
    expect(html.match(/class="katex"/g)).toHaveLength(2);
  });

  it("does not touch $$...$$ inside fenced code", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"```md\n$$E = mc^2$$\n```"} />,
    );

    expect(html).toContain("language-md");
    expect(html).not.toContain("katex-display");
  });

  it("renders LaTeX \\[...\\] display math with KaTeX", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={
          "\\[ \\boxed{ \\text{CSA2}\n\\text{非重叠序列压缩} + \\text{Top-K 稀疏选择} + \\text{层间 KV / 索引复用} + \\text{Decoder 层级候选池} } \\]"
        }
      />,
    );

    expect(html).toContain("katex-display");
    expect(html).toContain("menclose");
    expect(html).not.toContain("\\[ \\boxed");
  });

  it("keeps indented \\[...\\] math inside list items renderable", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={[
          "1. 被选中的 Main KV：",
          "   \\[",
          "   \\left\\{c_{s(l),j}:j\\in\\mathcal I_{l,i}\\right\\}",
          "   \\]",
          "",
          "其中 \\(s(l)\\) 是当前层使用的主 KV 来源层。",
          "",
          "2. 当前层的 SWA KV：",
          "   \\[",
          "   \\left\\{K_{l,t}^{\\mathrm{swa}}\\right\\}",
          "   \\]",
        ].join("\n")}
      />,
    );

    expect(html).not.toContain("katex-error");
    expect(html).toContain("katex-display");
    expect(html.match(/class="katex-display"/g)).toHaveLength(2);
    expect(html).toContain("其中");
  });

  it("renders LaTeX \\(...\\) inline math with KaTeX", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"Energy: \\(E = mc^2\\)."} />,
    );

    expect(html).toContain('class="katex"');
    expect(html).not.toContain("katex-display");
    expect(html).not.toContain("\\(");
  });

  it("does not convert LaTeX delimiters inside code spans or fences", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={"Inline `\\(x\\)` and\n\n```md\n\\[ y \\]\n```"}
      />,
    );

    expect(html).not.toContain('class="katex"');
    expect(html).toContain("\\[ y \\]");
  });

  it("keeps LaTeX line breaks inside math untouched", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={"$$\\begin{aligned} a &= 1 \\\\[2pt] b &= 2 \\end{aligned}$$"}
      />,
    );

    expect(html).toContain("katex-display");
    expect(html).toContain("aligned");
  });

  it("routes a mermaid fence to the diagram renderer", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"```mermaid\ngraph TD\n  A[Start] --> B[Done]\n```"} />,
    );

    expect(html).toContain('class="mermaid-block"');
    expect(html).toContain("graph TD");
    expect(html).not.toContain("language-mermaid");
    expect(html).not.toContain('class="code-block"');
  });

  it("keeps ordinary fenced code as a pre/code block", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"```ts\nconst answer = 42;\n```"} />,
    );

    expect(html).toContain("<pre>");
    expect(html).toContain("language-ts");
    expect(html).not.toContain("mermaid-block");
    expect(html).toContain('class="code-block"');
    expect(html).toContain('aria-label="Copy code"');
  });
});

describe("Markdown resources", () => {
  it("resolves images through the provided resolver", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={"![diagram](./img/a.png)"}
        resolveImage={() => "raw://a.png"}
      />,
    );

    expect(html).toContain('src="raw://a.png"');
    expect(html).toContain('alt="diagram"');
  });

  it("falls back to alt text when an image is unresolved", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"![diagram](./img/a.png)"} resolveImage={() => null} />,
    );

    expect(html).toContain("diagram");
    expect(html).not.toContain("<img");
  });

  it("opens external links in a new tab", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"[site](https://example.com)"} />,
    );

    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
  });

  it("renders in-app links without a new-tab target", () => {
    const html = renderToStaticMarkup(
      <Markdown
        text={"[guide](./guide.md)"}
        resolveLink={() => ({ href: "raw://guide.md", external: false })}
      />,
    );

    expect(html).toContain('href="raw://guide.md"');
    expect(html).not.toContain('target="_blank"');
  });

  it("renders unresolved links as plain text", () => {
    const html = renderToStaticMarkup(
      <Markdown text={"[guide](./guide.md)"} resolveLink={() => null} />,
    );

    expect(html).toContain("guide");
    expect(html).not.toContain("<a ");
  });
});
