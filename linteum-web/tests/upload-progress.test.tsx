import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { CommandBroker } from "../src/transport/broker";
import { GatewayController } from "../src/transport/controller";
import { UploadProgress } from "../src/ui/composer/UploadProgress";

describe("UploadProgress", () => {
  it("draws a circular ring with the current percentage", () => {
    const html = renderToStaticMarkup(<UploadProgress progress={0.42} />);

    expect(html).toContain('role="progressbar"');
    expect(html).toContain('aria-valuenow="42"');
    expect(html).toContain("42%");
    expect(html).toContain('stroke-dashoffset="58"');
  });

  it("clamps progress outside the 0..1 range", () => {
    expect(renderToStaticMarkup(<UploadProgress progress={-1} />)).toContain(
      'aria-valuenow="0"',
    );
    expect(renderToStaticMarkup(<UploadProgress progress={2} />)).toContain(
      'aria-valuenow="100"',
    );
  });
});

describe("CommandBroker cancellation", () => {
  it("rejects a pending command when its signal aborts", async () => {
    const broker = new CommandBroker(() => {});
    const controller = new AbortController();

    const pending = broker.call(
      "attachment.upload",
      {},
      { signal: controller.signal },
    );
    controller.abort();

    await expect(pending).rejects.toMatchObject({
      errorInfo: { code: "E_CANCELLED" },
    });
    expect(broker.size).toBe(0);
  });
});

describe("image upload progress and cancellation", () => {
  function setupController() {
    store.dispatch({
      type: "gateway/hello",
      hello: {
        instance_id: "progress-test",
        protocol: 1,
        features: ["attachments.user"],
        limits: { max_command_bytes: 2048 },
      },
    });
    const controller = new GatewayController();
    const calls: string[] = [];
    (controller as unknown as {
      client: {
        call: (
          name: string,
          args: unknown,
          options?: { signal?: AbortSignal },
        ) => Promise<unknown>;
      };
    }).client = {
      call: async (name: string, _args: unknown, options?: { signal?: AbortSignal }) => {
        calls.push(name);
        if (options?.signal?.aborted) {
          throw Object.assign(new Error("cancelled"), {
            errorInfo: { code: "E_CANCELLED", source: "client", message: "cancelled" },
          });
        }
        return {
          result: {
            attachment: {
              type: "image",
              ref: `art:${"b".repeat(64)}`,
              mime: "image/png",
              bytes: 10_000,
              width: 1,
              height: 1,
            },
          },
        };
      },
    };
    return { controller, calls };
  }

  it("reports intermediate progress for a chunked upload", async () => {
    const { controller, calls } = setupController();
    const progress: number[] = [];

    const result = await controller.admitImage(
      "s1",
      new Uint8Array(10_000),
      "big.png",
      { onProgress: (fraction) => progress.push(fraction) },
    );

    expect(result.attachment).toBeTruthy();
    expect(calls.length).toBeGreaterThan(1);
    expect(calls.every((name) => name === "attachment.upload")).toBe(true);
    expect(progress[0]).toBe(0);
    expect(progress.some((value) => value > 0 && value < 1)).toBe(true);
    expect(progress[progress.length - 1]).toBe(1);
  });

  it("stops sending further chunks after cancellation", async () => {
    const { controller, calls } = setupController();
    const abort = new AbortController();
    const progress: number[] = [];

    const result = await controller.admitImage(
      "s1",
      new Uint8Array(10_000),
      "big.png",
      {
        signal: abort.signal,
        onProgress: (fraction) => {
          progress.push(fraction);
          if (fraction > 0) abort.abort();
        },
      },
    );

    expect(result.error?.code).toBe("E_CANCELLED");
    expect(calls.length).toBe(1);
    expect(progress.some((value) => value > 0 && value < 1)).toBe(true);
  });

  it("does not start a send when the signal is already aborted", async () => {
    const { controller, calls } = setupController();
    const abort = new AbortController();
    abort.abort();

    const result = await controller.sendImagesMessage("hello", [], {
      signal: abort.signal,
    });

    expect(result.error?.code).toBe("E_CANCELLED");
    expect(calls).toEqual([]);
  });
});
